"""
EIS attachment downloader.

For each EIS procurement ID, open the public procurement page, expand
Documents (actuals), click each document, and save the REAL file bytes.
Delivery: email (-> Power Automate -> SharePoint) or direct SharePoint.

Design notes (v8):
  - Grid is lazy-loaded -> expand "Documents (actuals)" first.
  - Links found by JS (`onclick="...viewDocument..."`), language-proof, scoped
    to the actuals table (falls back to all links).
  - Clicking (viewDocument) returns an HTML wrapper, not the file, and then the
    browser fetches the actual document. So we DO NOT intercept ViewDocument;
    instead we capture any real FILE response (content-disposition attachment,
    or a document content-type: pdf/zip/office/octet-stream) from the main page
    or any popup it opens. Wrapper/HTML and tiny error stubs (<1 KB) are ignored.
  - Browser downloads (attachment) are also saved via a download handler.
  - Real filename from content-disposition, else the document's Name cell;
    duplicates dropped by content hash.
  - Set ARCHIVE_DOCS=1 to also include Documents (archive).

Inputs (first set wins): env EIS_IDS, CLI args, or eis_ids.json.
Output: downloads/<id>/<files...> + downloads/<id>/manifest.json
"""

import hashlib
import json
import os
import pathlib
import re
import sys
import urllib.parse

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

PAGE_URL = "https://www.eis.gov.lv/EKEIS/Supplier/Procurement/{}"
DOWNLOAD_SELECTOR = 'a[onclick*="viewDocument"]'
ACTUALS_XPATH = (
    "xpath=//*[normalize-space(text())='Documents (actuals)' or "
    "normalize-space(text())='Dokumenti (aktuālie)']"
    "/following::table[1]//a[contains(@onclick,'viewDocument')]"
)
OUT_DIR = pathlib.Path("downloads")

COOKIE_TEXTS = ["Iepazinos", "I acknowledge", "Sapratu", "Accept"]
ACTUALS_TEXTS = ["Documents (actuals)", "Dokumenti (aktuālie)"]
ARCHIVE_TEXTS = ["Documents (archive)", "Dokumenti (arhīvs)"]
INCLUDE_ARCHIVE = os.getenv("ARCHIVE_DOCS", "0") == "1"

FILE_CT_HINTS = ("application/pdf", "application/zip", "application/octet-stream",
                 "application/vnd", "application/msword", "application/x-",
                 "image/")
MIN_BYTES = 1024
SETTLE_MS = 1000
FINAL_SETTLE_MS = 8000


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


def _filename_from_cd(cd):
    if not cd:
        return None
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I)
    if m:
        return urllib.parse.unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename="?([^";]+)"?', cd, re.I)
    if m:
        return m.group(1).strip()
    return None


def _ext_for(ct):
    ct = (ct or "").lower()
    if "pdf" in ct:
        return ".pdf"
    if "asic" in ct:
        return ".edoc"
    if "zip" in ct:
        return ".zip"
    if "wordprocessing" in ct or "msword" in ct:
        return ".docx"
    if "spreadsheet" in ct or "excel" in ct:
        return ".xlsx"
    if "presentation" in ct or "powerpoint" in ct:
        return ".pptx"
    return ".bin"


def _sanitize(name):
    name = re.sub(r"\s+", " ", (name or "").strip())
    return re.sub(r'[\\/:*?"<>|]', "_", name)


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
    if not page.query_selector(DOWNLOAD_SELECTOR):
        if _click_text(page, ACTUALS_TEXTS):
            log(f"[{eis_id}] opened Documents (actuals)")
            try:
                page.wait_for_selector(DOWNLOAD_SELECTOR, timeout=20000)
            except PWTimeout:
                log(f"[{eis_id}] grid did not appear after opening actuals")
    if INCLUDE_ARCHIVE and _click_text(page, ARCHIVE_TEXTS):
        log(f"[{eis_id}] opened Documents (archive)")
        page.wait_for_timeout(1500)


def get_anchors(page):
    if not INCLUDE_ARCHIVE:
        scoped = page.query_selector_all(ACTUALS_XPATH)
        if scoped:
            return scoped, "actuals"
    return page.query_selector_all(DOWNLOAD_SELECTOR), "all"


def download_for_id(context, page, eis_id):
    dest = OUT_DIR / str(eis_id)
    dest.mkdir(parents=True, exist_ok=True)
    saved = []
    seen = set()
    state = {"name": ""}

    def save_bytes(data, name_hint, ct):
        if not data or len(data) < MIN_BYTES:
            return
        h = hashlib.sha256(data).hexdigest()
        if h in seen:
            return
        seen.add(h)
        name = _sanitize(name_hint) or f"{eis_id}_{len(saved) + 1:02d}"
        if not os.path.splitext(name)[1]:
            name += _ext_for(ct)
        path = dest / name
        if path.exists():
            path = dest / f"{len(saved) + 1:02d}_{name}"
        path.write_bytes(data)
        saved.append(path)
        log(f"[{eis_id}] saved {path.name} ({len(data)} B)")

    def on_response(resp):
        try:
            cd = resp.headers.get("content-disposition", "") or ""
            ct = resp.headers.get("content-type", "") or ""
            is_file = ("attachment" in cd.lower()
                       or any(h in ct.lower() for h in FILE_CT_HINTS))
            if not is_file:
                return
            data = resp.body()
            name = (_filename_from_cd(cd) or state["name"]
                    or f"{eis_id}_{len(saved) + 1:02d}")
            save_bytes(data, name, ct)
        except Exception:
            pass

    def on_download(dl):
        try:
            with open(dl.path(), "rb") as f:
                save_bytes(f.read(), dl.suggested_filename or state["name"], "")
        except Exception:
            pass

    page.on("response", on_response)
    page.on("download", on_download)
    context.on("page", lambda p: (p.on("response", on_response),
                                  p.on("download", on_download)))

    log(f"[{eis_id}] opening page")
    page.goto(PAGE_URL.format(eis_id), wait_until="domcontentloaded", timeout=60000)
    dismiss_cookie(page)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    open_documents(page, eis_id)

    anchors, scope = get_anchors(page)
    log(f"[{eis_id}] {len(anchors)} download control(s) found ({scope})")

    for idx in range(len(anchors)):
        try:
            state["name"] = anchors[idx].evaluate(
                "e => (e.closest('td')?.innerText || '').trim()")
        except Exception:
            state["name"] = ""
        try:
            anchors[idx].evaluate("e => e.click()")
        except Exception as e:
            log(f"[{eis_id}] #{idx} click error: {type(e).__name__}")
        page.wait_for_timeout(SETTLE_MS)

    page.wait_for_timeout(FINAL_SETTLE_MS)
    for pg in list(context.pages):
        if pg is not page:
            try:
                pg.close()
            except Exception:
                pass

    # Expand any eDoc / ASiC-E containers into their real documents, so the
    # delivered files are the actual PDFs, not the signed ZIP wrapper.
    try:
        import extract_edoc
        expanded = []
        for p in saved:
            if extract_edoc.is_zip(p) and extract_edoc.is_edoc(p):
                inner = extract_edoc.extract(p, dest)
                if inner:
                    log(f"[{eis_id}] extracted {len(inner)} file(s) from {p.name}")
                    expanded.extend(inner)
                    continue
            expanded.append(p)
        saved = expanded
    except Exception as e:
        log(f"[{eis_id}] edoc extract skipped: {type(e).__name__}")

    log(f"[{eis_id}] done — {len(saved)} unique file(s)")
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

    log(f"\nTotal: {len(saved)} file(s)")
    if not saved:
        log("No files captured. Paste the log to Claude.")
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
