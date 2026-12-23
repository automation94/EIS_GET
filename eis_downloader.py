"""
EIS attachment downloader.

For each EIS procurement ID, open the public procurement page in a headless
browser, expand the Documents (actuals) section, and save every document.
Optionally deliver by email (-> Power Automate -> SharePoint) or directly to
SharePoint; see email_out.py / sharepoint.py.

Design notes (v3):
  - The document grid is lazy-loaded: the "Documents (actuals)" section must be
    expanded before its rows (and download links) exist. We click it open, then
    wait for the links.
  - Download links are found by their JavaScript, not the tooltip text, so it
    works whether EIS renders in English or Latvian:
        a[onclick*="viewDocument"]
  - Clicking a link triggers a file download; a `download` handler saves it
    (including from a popup tab).
  - Set ARCHIVE_DOCS=1 to also pull the "Documents (archive)" section.
  - All logs flush immediately so the Actions log streams live.

Inputs (first set wins): env EIS_IDS, CLI args, or eis_ids.json.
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
DOWNLOAD_SELECTOR = 'a[onclick*="viewDocument"]'
OUT_DIR = pathlib.Path("downloads")

COOKIE_TEXTS = ["Iepazinos", "I acknowledge", "Sapratu", "Accept"]
ACTUALS_TEXTS = ["Documents (actuals)", "Dokumenti (aktuālie)"]
ARCHIVE_TEXTS = ["Documents (archive)", "Dokumenti (arhīvs)"]
INCLUDE_ARCHIVE = os.getenv("ARCHIVE_DOCS", "0") == "1"

CLICK_TIMEOUT = 4000
SETTLE_MS = 600
FINAL_SETTLE_MS = 5000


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


def _click_text(page, texts, timeout=2500):
    for t in texts:
        try:
            page.get_by_text(t, exact=False).first.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False


def dismiss_cookie(page):
    if _click_text(page, COOKIE_TEXTS, timeout=2000):
        log("  cookie banner dismissed")


def open_documents(page, eis_id):
    # Links already present? nothing to do.
    if page.query_selector(DOWNLOAD_SELECTOR):
        return
    # Expand "Documents (actuals)" to trigger the lazy grid load.
    if _click_text(page, ACTUALS_TEXTS):
        log(f"[{eis_id}] opened Documents (actuals)")
        try:
            page.wait_for_selector(DOWNLOAD_SELECTOR, timeout=20000)
        except PWTimeout:
            log(f"[{eis_id}] grid did not appear after opening actuals")
    if INCLUDE_ARCHIVE and _click_text(page, ARCHIVE_TEXTS):
        log(f"[{eis_id}] opened Documents (archive)")
        page.wait_for_timeout(1500)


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

    page.on("download", on_download)
    context.on("page", lambda p: p.on("download", on_download))

    log(f"[{eis_id}] opening page")
    page.goto(PAGE_URL.format(eis_id), wait_until="domcontentloaded", timeout=60000)
    dismiss_cookie(page)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    open_documents(page, eis_id)

    n = len(page.query_selector_all(DOWNLOAD_SELECTOR))
    log(f"[{eis_id}] {n} download control(s) found")

    anchors = page.query_selector_all(DOWNLOAD_SELECTOR)
    for idx in range(len(anchors)):
        try:
            # Fire the anchor's own onclick (viewDocument -> download) via the
            # DOM. JS .click() works on hidden/zero-size icon anchors, so we
            # skip Playwright's visibility/scroll checks entirely.
            anchors[idx].evaluate("e => e.click()")
        except Exception as e:
            log(f"[{eis_id}] #{idx} click error: {type(e).__name__}")
        page.wait_for_timeout(SETTLE_MS)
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
    log(f"EIS IDs: {ids}  (archive={'on' if INCLUDE_ARCHIVE else 'off'})")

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
            "download opens inline — tell Claude and we switch to response-capture.")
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
