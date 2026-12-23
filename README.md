# EIS attachments

Separate job for the IUB konkursi pipeline. Given a list of EIS procurement
IDs, it opens each public EIS procurement page, downloads every attached
document, and (optionally) pushes them to SharePoint.

It runs on GitHub Actions — **outside the bank tenant**, so none of the Power
Automate constraints apply: no DLP, no premium HTTP connector, no RPA machine.

## Why a headless browser (Playwright), not `requests`

EIS download links are JavaScript: clicking one calls
`viewDocument(getDocumentParameters(doc), "/EKEIS/Document/ViewDocument")`,
which POSTs to that endpoint. That code lives in an external JS bundle, so the
exact payload isn't visible in the page. A real (headless) browser runs the
site's own code when it clicks the download control, so we never reverse-engineer
the POST or manage session cookies. Documents are public — no login.

## What it does

For each EIS ID:
1. Open `https://www.eis.gov.lv/EKEIS/Supplier/Procurement/<id>`
2. Dismiss the cookie banner, expand document sections
3. Click every `Lejupielādēt datni/-es` control, save each file to
   `downloads/<id>/`
4. Write `downloads/<id>/manifest.json` (document names, filenames, sizes)
5. If SharePoint secrets are set, upload the files; otherwise they come out as a
   GitHub Actions **artifact**

## Inputs (first one set wins)

- env `EIS_IDS` = `"181783,186539,188195"`
- CLI: `python eis_downloader.py 181783 186539`
- `eis_ids.json` = `["181783","186539","188195"]`

## Run locally

```bash
pip install -r requirements.txt
python -m playwright install chromium
python eis_downloader.py 181783
```

Files land in `downloads/181783/`.

## Run on GitHub Actions

Push the repo, then **Actions → EIS attachments → Run workflow** (optionally type
the IDs). Files download and upload as the `eis-attachments` artifact.

Scheduling: GitHub's own cron is unreliable (konkursi was moved off it), so the
`schedule:` trigger is left commented. Fire this the same way konkursi does — a
cron-job.org job POSTing to the `workflow_dispatch` API on your Mon/Thu cadence.

## Delivery A — Email → Power Automate → SharePoint (no app registration)

Recommended when you can't get an Entra app registration. The GitHub job emails
each file; a Power Automate flow (running as you, with your own SharePoint
access) saves the attachments. PA's SharePoint connector is DLP-allowed — only
the external *fetch* was blocked.

Set these repository **secrets** (reuse the konkursi Gmail sender):

| Secret | Value |
| --- | --- |
| `SMTP_USER` | sender mailbox (the Gmail konkursi uses) |
| `SMTP_PASS` | Gmail app password |
| `MAIL_TO` | the mailbox PA watches (your Swedbank address) |
| `SMTP_HOST` | optional, default `smtp.gmail.com` |
| `SMTP_PORT` | optional, default `587` (use `465` for SSL) |
| `MAIL_SUBJECT_TAG` | optional, default `[EIS-DOC]` |

Each file arrives as its own email, subject `[EIS-DOC] <eis_id> | <filename>`.

**The Power Automate flow (all Standard connectors, DLP-safe):**
1. **When a new email arrives (V3)** — Subject Filter `[EIS-DOC]`, *Include Attachments = Yes*
2. **Apply to each** → `Attachments`
3. **Create file** (SharePoint) → Site + library, File Name `Attachments Name`, File Content `Attachments Content`

Optional: parse the `<eis_id>` out of the Subject to drop files into a per-tender
subfolder. Files over ~24 MB are skipped from email (they stay in the artifact).

## SharePoint upload (optional — fill later)

Set these as repository **secrets**. Until they exist, the upload step is skipped
and files are available as the artifact.

| Secret | Value |
| --- | --- |
| `GRAPH_TENANT_ID` | Entra tenant ID |
| `GRAPH_CLIENT_ID` | app registration (application permission `Sites.Selected` or `Sites.ReadWrite.All`, admin-consented) |
| `GRAPH_CLIENT_SECRET` | app client secret |
| `SP_SITE` | `swedbank.sharepoint.com:/sites/YourSite` |
| `SP_FOLDER` | target folder, e.g. `IUB konkursi` (optional) |

> The app registration + SharePoint permission grant is a bank governance item.
> Until it's approved, run with artifacts.

## Wiring to konkursi.py

`konkursi.py` already matches notices and has their EIS links. Add this after the
matching step so it writes the IDs this job consumes:

```python
import json, re

def write_eis_ids(matched_notices, path="eis_ids.json"):
    ids = []
    for n in matched_notices:
        url = n.get("eis_url") or ""        # the EIS "Skatīt EIS" link
        m = re.search(r"/Supplier/Procurement/(\d+)", url)
        if m:
            ids.append(m.group(1))
    json.dump(sorted(set(ids)), open(path, "w"))
    return ids
```

Then either commit `eis_ids.json`, or pass the IDs straight into the workflow
dispatch body as `eis_ids`.

Note: only notices whose EIS link is a `/Supplier/Procurement/<number>` page
qualify. `/Supplier/Organizer/<n>` links and IUB-only notices are skipped — they
have no EIS procurement page.

## Known limitations — verify on first run

- **Pagination:** the archive document list can span multiple pages; v1 collects
  the links present after expanding sections. If a procurement has a large
  archive, confirm all pages are captured (check `manifest.json` count vs. the
  page).
- **Inline-open docs:** if a control opens a viewer instead of downloading, that
  item is logged as a timeout and skipped.
- **Data residence:** these are public tender documents, downloaded onto GitHub
  runners. Fine for public data, but confirm that's acceptable for your use.
