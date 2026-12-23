"""Send the Monday emails. Run by .github/workflows/weekly-email.yml.

The API writes each email; this only hands it to Gmail, because the API's free
host can't reach mail servers. This repo's logs are public, so never print an
address, a file name or any part of an email. Standard library only.
"""

import json
import os
import smtplib
import sys
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr

API = os.environ["API_URL"].rstrip("/")
SECRET = os.environ.get("REFRESH_SECRET", "")
USER = os.environ["SMTP_USER"]
PASSWORD = "".join(os.environ.get("SMTP_PASSWORD", "").split())  # Google shows it with spaces
MAX_PER_RUN = 300  # a free Gmail account sends about 500 a day, sign-in codes included


def call(path: str, tries: int = 4) -> dict:
    """POST to the API. It may be asleep, so give it time to wake."""
    for attempt in range(tries):
        req = urllib.request.Request(API + path, method="POST", headers={"X-Refresh-Secret": SECRET})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == tries - 1:
                raise
        except OSError:
            if attempt == tries - 1:
                raise
        time.sleep(15 * (attempt + 1))
    raise AssertionError("unreachable")


def to_email(m: dict) -> EmailMessage:
    mail = EmailMessage()
    mail["From"] = formataddr(("Rowmira", USER))
    mail["To"] = m["to"]
    mail["Subject"] = m["subject"]
    mail["List-Unsubscribe"] = f"<{API}/weekly/stop/{m['stop_token']}>"
    mail["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    mail.set_content(m["text"])
    mail.add_alternative(m["html"], subtype="html")
    return mail


def main() -> int:
    early = os.environ.get("EARLY") == "true"
    due = call("/internal/weekly/due" + ("?early=true" if early else ""))["due"][:MAX_PER_RUN]
    if not due:
        print("Nothing to send.")
        return 0
    if not PASSWORD:
        print("::error::The SMTP_PASSWORD repo secret is not set, so no email was sent.")
        return 1
    sent = waiting = failed = 0
    for dataset_id in due:
        try:
            built = call(f"/internal/weekly/{dataset_id}/build")
            message = built["message"]
            if message is None:
                waiting += bool(built.get("retry"))
                continue
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=60) as smtp:
                smtp.starttls()
                smtp.login(USER, PASSWORD)
                smtp.send_message(to_email(message))
            call(f"/internal/weekly/{dataset_id}/sent?week={message['week']}")
            sent += 1
        except smtplib.SMTPAuthenticationError:
            print("::error::Gmail refused the app password. Make a new one and update SMTP_PASSWORD.")
            return 1
        except Exception as exc:  # noqa: BLE001 - one bad sheet must not stop the rest
            failed += 1
            print(f"::warning::One email failed ({type(exc).__name__}).")
        time.sleep(1)
    print(f"Sent {sent}, waiting to retry {waiting}, failed {failed}.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
