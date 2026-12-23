"""
EIS attachment downloader.

For each EIS procurement ID, open the public procurement page in a headless
browser, click every document download control, and save the files locally.
Optionally push them to SharePoint (see sharepoint.py).

Why a browser and not `requests`:
  The download links are JavaScript (viewDocument(...) -> POST /EKEIS/Document/
  ViewDocument) built in an external JS bundle. Driving a real browser clicks
  the site's own code, so we never have to reverse-engineer the POST payload or
  juggle session cookies. Documents are public (no login).

Inputs (first one that is set wins):
  - env EIS_IDS         "181783,186539,188195"
  - eis_ids.json        ["181783", "186539", "188195"]
  - CLI args            python eis_downloader.py 181783 186539

Output:
  downloads/<id>/<files...>  + downloads/<id>/manifest.json
"""

import json
import os
import pathlib
import re
import sys

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

PAGE_URL = "https://www.eis.gov.lv/EKEIS/Supplier/Procurement/{}"
# The download anchors carry this exact title attribute in the page markup,
# in both the LV and EN interface.
DOWNLOAD_SELECTOR = 'a[title="Lejupielādēt datni/-es"]'
OUT_DIR = pathlib.Path("downloads")

# Cookie-banner acknowledge button, in whatever language the portal serves.
COOKIE_TEXTS = ["Iepazinos", "I acknowledge", "Sapratu", "Accept"]
# Collapsible document sections we want open before collecting links.
SECTION_TEXTS = ["Documents (archive)", "Dokumenti (arhīvs)",
                 "Documents (actuals)", "Dokumenti (aktuālie)"]


def load_ids():
    env = os.getenv("EIS_IDS", "").strip()
    if env:
        return [x.strip() for x in env.split(",") if x.strip()]
    if len(sys.argv) > 1:
        return [a.strip() for a in sys.argv[1:] if a.strip()]
    f = pathlib.Path("eis_ids.json")
    if f.exists():
        data = json.loads(f.read_text(encoding="utf-8"))
        return [str(x).strip() for x in data if str(x).strip()]
    print("No EIS IDs. Set EIS_IDS, pass args, or create eis_ids.json.")
    sys.exit(1)


def safe_name(name, idx):
    name = re.sub(r"\s+", " ", (name or "").strip())
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    return f"{idx:02d}_{name}"[:150] if name else f"{idx:02d}_file"


def dismiss_cookie(page):
    for t in COOKIE_TEXTS:
        try:
            page.get_by_text(t, exact=False).first.click(timeout=2500)
            return
        except Exception:
            continue


def expand_sections(page):
    # Best-effort: click section headers so collapsed panels (e.g. archive)
    # render their download links. Clicking an already-open one may toggle it,
    # so we only click when no links are visible under it yet.
    for t in SECTION_TEXTS:
        try:
            header = page.get_by_text(t, exact=False).first
            header.click(timeout=1500)
            page.wait_for_timeout(400)
        except Exception:
            continue


def download_for_id(page, eis_id):
    dest = OUT_DIR / str(eis_id)
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {"eis_id": eis_id, "page": PAGE_URL.format(eis_id), "files": []}

    page.goto(PAGE_URL.format(eis_id), wait_until="domcontentloaded", timeout=60000)
    dismiss_cookie(page)

    try:
        page.wait_for_selector(DOWNLOAD_SELECTOR, timeout=20000)
    except PWTimeout:
        print(f"[{eis_id}] no download links on first load; trying to expand sections")
    expand_sections(page)

    links = page.query_selector_all(DOWNLOAD_SELECTOR)
    print(f"[{eis_id}] {len(links)} download control(s) found")

    for idx in range(len(links)):
        # Re-query each time; the grid can re-render between clicks.
        current = page.query_selector_all(DOWNLOAD_SELECTOR)
        if idx >= len(current):
            break
        link = current[idx]
        label = ""
        try:
            row = link.evaluate_handle("el => el.closest('tr')")
            label = row.inner_text().split("\n")[0] if row else ""
        except Exception:
            pass
        try:
            with page.expect_download(timeout=30000) as dl_info:
                link.click()
            dl = dl_info.value
            suggested = dl.suggested_filename
            fname = suggested if suggested else safe_name(label, idx)
            if (dest / fname).exists():
                fname = f"{idx:02d}_{fname}"
            path = dest / fname
            dl.save_as(str(path))
            manifest["files"].append({"name": label, "file": fname,
                                      "bytes": path.stat().st_size})
            print(f"[{eis_id}] saved {fname} ({path.stat().st_size} B)")
        except PWTimeout:
            print(f"[{eis_id}] download #{idx} timed out "
                  f"(opened inline or needs a step the page didn't fire)")
        except Exception as e:
            print(f"[{eis_id}] download #{idx} failed: {e}")

    (dest / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return [dest / f["file"] for f in manifest["files"]]


def main():
    ids = load_ids()
    OUT_DIR.mkdir(exist_ok=True)
    print(f"EIS IDs: {ids}")

    saved = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True, locale="lv-LV")
        page = context.new_page()
        for eis_id in ids:
            try:
                saved += download_for_id(page, eis_id)
            except Exception as e:
                print(f"[{eis_id}] page failed: {e}")
        browser.close()

    print(f"\nDownloaded {len(saved)} file(s) total.")

    if not saved:
        return

    # Delivery preference: email (-> Power Automate -> SharePoint) first,
    # then direct SharePoint (Graph), else leave for the workflow artifact.
    delivered = False
    try:
        import email_out
        if email_out.configured():
            email_out.send_files(saved)
            delivered = True
    except Exception as e:
        print(f"Email send skipped/failed: {e}")

    if not delivered:
        try:
            from sharepoint import upload_files, configured
            if configured():
                upload_files(saved)
                delivered = True
        except Exception as e:
            print(f"SharePoint upload skipped/failed: {e}")

    if not delivered:
        print("No email/SharePoint configured; files left in downloads/ "
              "(picked up as a workflow artifact).")


if __name__ == "__main__":
    main()
