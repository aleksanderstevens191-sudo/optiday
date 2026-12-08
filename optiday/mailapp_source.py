"""Emails waiting on you, read from the Mac's Mail app.

For school and work Microsoft 365 (Outlook) accounts, which usually block app passwords, add the
account to Mail (System Settings → Internet Accounts → Microsoft Exchange) and run
`optiday connect-mail-app`. OptiDay then asks Mail, read-only, for the last few days of inbox
messages: sender, subject, time received and whether you already replied. It never opens message
bodies, and never sends, moves or marks anything. macOS asks once for permission.
"""
from __future__ import annotations

import email.utils
import re
import subprocess
import sys
import time

_US, _RS = "\x1f", "\x1e"

SCRIPT = r'''
on joinList(xs)
  set AppleScript's text item delimiters to ","
  set s to xs as text
  set AppleScript's text item delimiters to ""
  return s
end joinList

on clean(v)
  if v is missing value then return ""
  set s to v as text
  set AppleScript's text item delimiters to {(ASCII character 30), (ASCII character 31), return, linefeed}
  set parts to text items of s
  set AppleScript's text item delimiters to " "
  set s to parts as text
  set AppleScript's text item delimiters to ""
  return s
end clean

on run argv
  set daysBack to (item 1 of argv) as integer
  set wanted to {}
  if (count of argv) > 1 then set wanted to items 2 thru -1 of argv
  set nowDate to current date
  set cutoff to nowDate - (daysBack * days)
  set RS to (ASCII character 30)
  set US to (ASCII character 31)
  set out to ""
  tell application "Mail"
    repeat with acc in accounts
      set accName to name of acc
      if (count of wanted) = 0 or wanted contains accName then
        set mine to my joinList(email addresses of acc)
        set ib to missing value
        repeat with nm in {"INBOX", "Inbox"}
          if ib is missing value then
            try
              set ib to mailbox (nm as text) of acc
              get name of ib
            on error
              set ib to missing value
            end try
          end if
        end repeat
        if ib is not missing value then
          set ms to (messages of ib whose date received > cutoff)
          repeat with m in ms
            try
              set secs to ((date received of m) - nowDate)
              set out to out & my clean(accName) & US & my clean(sender of m) & US & my clean(subject of m) & US & secs & US & (was replied to of m) & US & (read status of m) & US & my clean(message id of m) & US & mine & RS
            end try
          end repeat
        end if
      end if
    end repeat
  end tell
  return out
end run
'''

_BULK = re.compile(r"(^|[._+-])(no-?reply|do-?not-?reply|donotreply|notifications?|notify|mailer|bounce|"
                   r"newsletter|news|updates?|alerts?|digest|marketing|info|hello|team|support|billing|"
                   r"receipts?|automated|system|postmaster|calendar)([._+-]|$)", re.I)
_BULK_DOMAINS = ("instructure.com", "canvaslms.com", "linkedin.com", "facebookmail.com", "github.com",
                 "slack.com", "google.com", "apple.com", "amazon.com", "mailchimp", "sendgrid", "hubspot")


def list_accounts(run=subprocess.run) -> list[str]:
    if sys.platform != "darwin":
        return []
    r = run(["osascript", "-e", 'tell application "Mail" to get name of every account'],
            capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "Mail didn't answer").strip()[:200])
    return [a.strip() for a in r.stdout.strip().split(",") if a.strip()]


def fetch_raw(accounts: list[str], days_back: int = 3, run=subprocess.run) -> str:
    if sys.platform != "darwin":
        raise RuntimeError("the Mail app is only on macOS")
    r = run(["osascript", "-", str(int(days_back)), *accounts], input=SCRIPT, capture_output=True, text=True,
            timeout=120)
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "-1743" in err or "Not authorized" in err:
            raise RuntimeError("OptiDay isn't allowed to read Mail yet: System Settings → Privacy & Security → "
                               "Automation → allow Python/OptiDay to control Mail")
        raise RuntimeError(err[:200] or "Mail didn't answer")
    return r.stdout


def is_bulk(addr: str) -> bool:
    local, _, domain = (addr or "").lower().partition("@")
    return bool(_BULK.search(local)) or any(d in domain for d in _BULK_DOMAINS)


def parse(raw: str, now: float | None = None) -> list[dict]:
    now = now or time.time()
    out = []
    for rec in raw.strip("\n").split(_RS):
        f = rec.strip("\n").split(_US)
        if len(f) < 8:
            continue
        acc, sender, subject, secs, replied, read, msg_id, mine = f[:8]
        name, addr = email.utils.parseaddr(sender)
        try:
            ts = now + float(secs.replace(",", "."))
        except ValueError:
            continue
        out.append({"account": acc, "from_name": name or addr, "from_addr": addr.lower(), "subject": subject,
                    "ts": ts, "replied": replied.strip().lower() == "true", "read": read.strip().lower() == "true",
                    "msg_id": msg_id, "mine": [m.strip().lower() for m in mine.split(",") if m.strip()]})
    return out


def waiting_on_you(msgs: list[dict]) -> list[dict]:
    """Human emails you haven't replied to (newest per sender+subject)."""
    seen, out = set(), []
    for m in sorted(msgs, key=lambda x: -x["ts"]):
        k = (re.sub(r"^((re|fwd?)\s*:\s*)+", "", m["subject"].strip(), flags=re.I).lower(), m["from_addr"],
             m["account"])
        if k in seen:
            continue
        seen.add(k)  # the newest message of a thread decides, even if it was answered
        if m["replied"] or m["from_addr"] in m["mine"] or is_bulk(m["from_addr"]):
            continue
        out.append({"from_name": m["from_name"], "from_addr": m["from_addr"], "subject": m["subject"], "ts": m["ts"],
                    "snippet": "", "asks": False, "account": m["account"], "msg_id": m["msg_id"]})
    return out[:12]
