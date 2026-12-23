"""
EIS attachment downloader.

For each EIS procurement ID, open the public procurement page in a headless
browser and save every document. Optionally deliver by email (-> Power Automate
-> SharePoint) or directly to SharePoint; see email_out.py / sharepoint.py.

Design notes (v2):
  - Downloads are JS (click -> POST /EKEIS/Document/ViewDocument -> file). We
    register a `download` handler and click each control fast, instead of
    waiting a long per-click timeout. Files that the browser downloads are saved
    by the handler, including ones opened in a popup tab.
  - All logs flush immediately so the GitHub Actions log streams live.

Inputs (first one set wins): env EIS_IDS, CLI args, or eis_ids.json.
Output: downloads/<id>/<files...> + downloads/<id>/manifest.json
"""

import json
import os
import pathlib
import re
import sys

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

PAGE_URL = "https://www.eis.gov.lv/EKEIS/Supplier/Procurement/{}"
DOWNLOAD_SELECTOR = 'a[title="Lejupielādēt datni/-es"]'
OUT_DIR = pathlib.Path("downloads")

COOKIE_TEXTS = ["Iepazinos", "I acknowledge", "Sapratu", "Accept"]
SECTION_TEXTS = ["Documents (archive)", "Dokumenti (arhīvs)"]

CLICK_TIMEOUT = 4000      # ms, clicking the control itself
SETTLE_MS = 600           # ms, wait after each click for the download to start
FINAL_SETTLE_MS = 5000    # ms, wait at the end for the last downloads to finish


def log(msg):
    print(msg, flush=True)


def load_ids():
    env = os.getenv("EIS_IDS", "").strip()
    if env:
        return [x.strip() for x in env.split(",") if x.strip()]
    if len(sys.argv) > 1:
        return [a.strip() for a in sys.argv[1:] if a.strip()]
    f = pathlib.Path("eis_ids.json")
    if f.exists():
        return [str(x).strip() for x in json.loads(f.read_text("utf-8")) if str(x).strip()]
    log("No EIS IDs. Set EIS_IDS, pass args, or create eis_ids.json.")
    sys.exit(1)


def dismiss_cookie(page):
    for t in COOKIE_TEXTS:
        try:
            page.get_by_text(t, exact=False).first.click(timeout=2000)
            log("  cookie banner dismissed")
            return
        except Exception:
            continue


def expand_sections(page):
    for t in SECTION_TEXTS:
        try:
            page.get_by_text(t, exact=False).first.click(timeout=1500)
            page.wait_for_timeout(400)
        except Exception:
            continue


def download_for_id(context, page, eis_id):
    dest = OUT_DIR / str(eis_id)
    dest.mkdir(parents=True, exist_ok=True)
    saved = []

    def on_download(dl):
        try:
            name = dl.suggested_filename or f"{eis_id}_{len(saved) + 1:02d}.bin"
            name = re.sub(r'[\\/:*?"<>|]', "_", name)
            path = dest / name
            if path.exists():
                path = dest / f"{len(saved) + 1:02d}_{name}"
            dl.save_as(str(path))
            saved.append(path)
            log(f"[{eis_id}] saved {path.name} ({path.stat().st_size} B)")
        except Exception as e:
            log(f"[{eis_id}] save error: {e}")

    # Catch downloads from the main page and from any popup tab a click opens.
    page.on("download", on_download)
    context.on("page", lambda p: p.on("download", on_download))

    log(f"[{eis_id}] opening page")
    page.goto(PAGE_URL.format(eis_id), wait_until="domcontentloaded", timeout=60000)
    dismiss_cookie(page)
    try:
        page.wait_for_selector(DOWNLOAD_SELECTOR, timeout=15000)
    except PWTimeout:
        log(f"[{eis_id}] no download controls visible yet")
    expand_sections(page)

    n = len(page.query_selector_all(DOWNLOAD_SELECTOR))
    log(f"[{eis_id}] {n} download control(s) found")

    for idx in range(n):
        cur = page.query_selector_all(DOWNLOAD_SELECTOR)
        if idx >= len(cur):
            break
        try:
            cur[idx].click(timeout=CLICK_TIMEOUT)
        except Exception as e:
            log(f"[{eis_id}] #{idx} click failed: {e}")
        page.wait_for_timeout(SETTLE_MS)
        # Close popup tabs so they don't pile up.
        for pg in list(context.pages):
            if pg is not page:
                try:
                    pg.close()
                except Exception:
                    pass

    page.wait_for_timeout(FINAL_SETTLE_MS)
    log(f"[{eis_id}] done — {len(saved)} file(s)")

    (dest / "manifest.json").write_text(json.dumps(
        {"eis_id": eis_id, "page": PAGE_URL.format(eis_id),
         "files": [p.name for p in saved]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    return saved


def main():
    ids = load_ids()
    OUT_DIR.mkdir(exist_ok=True)
    log(f"EIS IDs: {ids}")

    saved = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True, locale="lv-LV")
        page = context.new_page()
        for eis_id in ids:
            try:
                saved += download_for_id(context, page, eis_id)
            except Exception as e:
                log(f"[{eis_id}] page failed: {e}")
        browser.close()

    log(f"\nTotal downloaded: {len(saved)} file(s)")
    if not saved:
        log("No files captured. If controls were found but nothing saved, the "
            "download likely opens inline — tell Claude and we switch to "
            "response-capture.")
        return

    delivered = False
    try:
        import email_out
        if email_out.configured():
            email_out.send_files(saved)
            delivered = True
    except Exception as e:
        log(f"Email send skipped/failed: {e}")

    if not delivered:
        try:
            from sharepoint import configured, upload_files
            if configured():
                upload_files(saved)
                delivered = True
        except Exception as e:
            log(f"SharePoint upload skipped/failed: {e}")

    if not delivered:
        log("No email/SharePoint configured; files are in the workflow artifact.")


if __name__ == "__main__":
    main()
