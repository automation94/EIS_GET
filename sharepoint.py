"""
Optional SharePoint upload via Microsoft Graph (app-only / client credentials).

Enabled only when all of these env vars are set (GitHub Actions secrets):
  GRAPH_TENANT_ID
  GRAPH_CLIENT_ID
  GRAPH_CLIENT_SECRET      app with application permission Sites.Selected
                           (or Sites.ReadWrite.All), admin-consented
  SP_SITE                  e.g. swedbank.sharepoint.com:/sites/Procurement
  SP_FOLDER                target folder in the default library, e.g. "IUB konkursi"
                           (optional; defaults to "IUB konkursi")

Files are uploaded under:  <default drive>/<SP_FOLDER>/<eis_id>/<filename>
Large files (>4 MB) use an upload session.
"""

import os
import pathlib

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
TENANT = os.getenv("GRAPH_TENANT_ID")
CLIENT = os.getenv("GRAPH_CLIENT_ID")
SECRET = os.getenv("GRAPH_CLIENT_SECRET")
SITE = os.getenv("SP_SITE")
FOLDER = os.getenv("SP_FOLDER", "IUB konkursi")

CHUNK = 5 * 1024 * 1024  # 5 MB upload-session chunks
SIMPLE_LIMIT = 4 * 1024 * 1024


def configured():
    return all([TENANT, CLIENT, SECRET, SITE])


def _token():
    r = requests.post(
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
        data={
            "client_id": CLIENT,
            "client_secret": SECRET,
            "scope": "https://graph.microsoft.com/.default",
            "grant_type": "client_credentials",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def _site_id(h):
    r = requests.get(f"{GRAPH}/sites/{SITE}", headers=h, timeout=30)
    r.raise_for_status()
    return r.json()["id"]


def _drive_id(h, site_id):
    r = requests.get(f"{GRAPH}/sites/{site_id}/drive", headers=h, timeout=30)
    r.raise_for_status()
    return r.json()["id"]


def _upload_small(h, drive_id, dest_path, data):
    url = f"{GRAPH}/drives/{drive_id}/root:/{dest_path}:/content"
    r = requests.put(url, headers=h, data=data, timeout=120)
    r.raise_for_status()


def _upload_large(h, drive_id, dest_path, path):
    url = f"{GRAPH}/drives/{drive_id}/root:/{dest_path}:/createUploadSession"
    r = requests.post(url, headers=h, json={"item": {"@microsoft.graph.conflictBehavior": "replace"}}, timeout=30)
    r.raise_for_status()
    upload_url = r.json()["uploadUrl"]
    size = path.stat().st_size
    with open(path, "rb") as f:
        start = 0
        while start < size:
            chunk = f.read(CHUNK)
            end = start + len(chunk) - 1
            headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end}/{size}",
            }
            rr = requests.put(upload_url, headers=headers, data=chunk, timeout=300)
            if rr.status_code not in (200, 201, 202):
                rr.raise_for_status()
            start = end + 1


def upload_files(paths):
    h = {"Authorization": f"Bearer {_token()}"}
    site_id = _site_id(h)
    drive_id = _drive_id(h, site_id)
    put_headers = {**h, "Content-Type": "application/octet-stream"}

    for p in paths:
        p = pathlib.Path(p)
        if not p.exists():
            continue
        # downloads/<eis_id>/<file>  ->  <FOLDER>/<eis_id>/<file>
        eis_id = p.parent.name
        dest = f"{FOLDER}/{eis_id}/{p.name}".replace("//", "/")
        if p.stat().st_size <= SIMPLE_LIMIT:
            _upload_small(put_headers, drive_id, dest, p.read_bytes())
        else:
            _upload_large(h, drive_id, dest, p)
        print(f"  -> SharePoint: {dest}")
    print(f"Uploaded {len(paths)} file(s) to SharePoint.")
