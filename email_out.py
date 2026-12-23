"""
Email delivery: send each downloaded EIS file as its own email attachment,
so a Power Automate flow (email trigger -> SharePoint) can file them.

One file per email keeps each message under the ~25 MB mailbox limit and makes
the PA side trivial (one attachment per message).

Enabled only when these env vars are set (GitHub Actions secrets):
  SMTP_USER            sender mailbox (e.g. the Gmail konkursi already uses)
  SMTP_PASS            app password
  MAIL_TO              destination the PA flow watches (your Swedbank address)
Optional:
  SMTP_HOST            default smtp.gmail.com
  SMTP_PORT            default 587 (STARTTLS); use 465 for implicit SSL
  MAIL_FROM            default = SMTP_USER
  MAIL_SUBJECT_TAG     default "[EIS-DOC]" — what PA filters the subject on

Subject format (so PA can route into per-tender folders):
  <TAG> <eis_id> | <filename>
"""

import mimetypes
import os
import pathlib
import smtplib
import ssl
from email.message import EmailMessage

# Unset GitHub secrets arrive as "" (not absent), so coalesce empties.
HOST = os.getenv("SMTP_HOST") or "smtp.gmail.com"
PORT = int(os.getenv("SMTP_PORT") or "587")
USER = os.getenv("SMTP_USER") or None
PASS = os.getenv("SMTP_PASS") or None
MAIL_TO = os.getenv("MAIL_TO") or None
MAIL_FROM = os.getenv("MAIL_FROM") or USER
TAG = os.getenv("MAIL_SUBJECT_TAG") or "[EIS-DOC]"

MAX_BYTES = 24 * 1024 * 1024  # skip files that would bust the mailbox limit


def configured():
    return all([USER, PASS, MAIL_TO])


def _connect():
    if PORT == 465:
        return smtplib.SMTP_SSL(HOST, PORT, context=ssl.create_default_context())
    s = smtplib.SMTP(HOST, PORT)
    s.starttls(context=ssl.create_default_context())
    return s


def send_files(paths):
    skipped = []
    with _connect() as s:
        s.login(USER, PASS)
        sent = 0
        for p in paths:
            p = pathlib.Path(p)
            if not p.exists():
                continue
            data = p.read_bytes()
            if len(data) > MAX_BYTES:
                skipped.append((p.name, len(data)))
                print(f"SKIP (too big for email): {p.name} ({len(data)} B)")
                continue
            eis_id = p.parent.name
            msg = EmailMessage()
            msg["From"] = MAIL_FROM
            msg["To"] = MAIL_TO
            msg["Subject"] = f"{TAG} {eis_id} | {p.name}"
            msg.set_content(f"EIS procurement: {eis_id}\nFile: {p.name}\n")
            ctype, _ = mimetypes.guess_type(str(p))
            maintype, subtype = (ctype.split("/", 1) if ctype
                                 else ("application", "octet-stream"))
            msg.add_attachment(data, maintype=maintype, subtype=subtype,
                               filename=p.name)
            s.send_message(msg)
            sent += 1
            print(f"emailed {p.name} ({len(data)} B) -> {MAIL_TO}")
    print(f"Emailed {sent} file(s).")
    if skipped:
        print(f"{len(skipped)} file(s) too large for email; still in the "
              f"workflow artifact: {[n for n, _ in skipped]}")
