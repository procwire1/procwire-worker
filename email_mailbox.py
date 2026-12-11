"""IMAP (read, drafts) and SMTP (send) handling.
(Copy of the Email Reply Agent's mailbox.py. Changes: custom mail servers must be on the public internet, and the messages talk about
the dashboard settings instead of .env / config.yaml.)"""
from __future__ import annotations

import email
import imaplib
import re
import smtplib
import ssl
import time
from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr, parsedate_to_datetime
from html import unescape

import worker_common


@dataclass
class Incoming:
    uid: str
    message_id: str
    sender_name: str
    sender_email: str
    reply_to: str
    subject: str
    date: str
    body: str
    references: str = ""
    headers: dict = field(default_factory=dict)
    received: str = ""      # when it arrived, for example 2026-11-20 13:02 UTC


def _h(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except Exception:
        return str(value).strip()


def _strip_html(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()
    return re.sub(r"\s+([?.!,;:])", r"\1", text)


def _decode_part(part) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def extract_body(msg) -> str:
    plain = html = None
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and plain is None:
            plain = _decode_part(part)
        elif ctype == "text/html" and html is None:
            html = _decode_part(part)
    text = plain if plain and plain.strip() else (_strip_html(html) if html else "")
    return clean_body(text)


def clean_body(text: str) -> str:
    """Drop quoted history so the AI sees only the newest message."""
    text = text.replace("\r\n", "\n")
    m = re.search(r"\n\s*On .{0,200}?wrote:\s*\n", text, re.S)
    if m:
        text = text[: m.start()]
    text = re.split(r"\n-{2,}\s*Original Message\s*-{2,}", text, flags=re.I)[0]
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def parse_message(uid: str, raw: bytes) -> Incoming:
    msg = email.message_from_bytes(raw)
    name, addr = parseaddr(_h(msg.get("From")))
    _, reply_to = parseaddr(_h(msg.get("Reply-To")))
    headers = {k.lower(): _h(v) for k, v in msg.items()}
    message_id = _h(msg.get("Message-ID")) or f"<no-id-{uid}>"
    date_header = _h(msg.get("Date"))
    try:
        received = format_received(parsedate_to_datetime(date_header)) if date_header else ""
    except (TypeError, ValueError):
        received = ""
    return Incoming(uid=uid, message_id=message_id, sender_name=name, sender_email=addr.lower(),
                    reply_to=reply_to.lower(), subject=_h(msg.get("Subject")) or "(no subject)",
                    date=date_header, body=extract_body(msg), references=_h(msg.get("References")),
                    headers=headers, received=received)


def sent_to_address(inc: Incoming, own_address: str) -> str:
    """The address the customer wrote to, when it is not the mailbox itself (for example a business address that forwards into
    a Gmail box). Looks at the delivery headers first, then at the To line only if it holds a single address (a Cc or a
    long To list could name someone else). Returns '' when there is nothing better than the mailbox address."""
    own = (own_address or "").lower()
    h = inc.headers or {}

    def addrs(key):
        return [a.lower() for _, a in getaddresses([h.get(key, "")]) if a and "@" in a]

    for key in ("x-original-to", "x-forwarded-to", "delivered-to"):
        for a in addrs(key):
            if a != own:
                return a
    to = addrs("to")
    if len(to) == 1 and to[0] != own:
        return to[0]
    return ""


def build_reply(inc: Incoming, reply_text: str, from_addr: str, signature: str,
                quote_original: bool, auto_sent: bool, send_as: str = "", business_name: str = "") -> EmailMessage:
    body = reply_text.strip()
    if signature.strip():
        body += "\n\n" + signature.strip()
    if quote_original and inc.body:
        quoted = "\n".join("> " + ln for ln in inc.body.splitlines()[:40])
        body += f"\n\nOn {inc.date or 'an earlier date'}, {inc.sender_name or inc.sender_email} wrote:\n{quoted}"

    msg = EmailMessage()
    send_as = send_as or sent_to_address(inc, from_addr)   # the setting wins; otherwise answer from the address the customer wrote to
    if send_as:   # shown as the sender, and customer replies go back to it
        msg["From"] = formataddr((business_name, send_as)) if business_name else send_as
        msg["Reply-To"] = send_as
    else:
        msg["From"] = from_addr
    msg["To"] = inc.reply_to or inc.sender_email
    msg["Subject"] = inc.subject if inc.subject.lower().startswith("re:") else f"Re: {inc.subject}"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg["In-Reply-To"] = inc.message_id
    msg["References"] = f"{inc.references} {inc.message_id}".strip()
    if auto_sent:   # tells other auto-responders not to answer us (prevents email loops)
        msg["Auto-Submitted"] = "auto-replied"
        msg["X-Auto-Response-Suppress"] = "All"
        msg["Precedence"] = "bulk"
    msg.set_content(body)
    return msg


MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def imap_date(d: date) -> str:
    """IMAP wants 20-Nov-2026 with English month names, whatever the computer's language."""
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def parse_internaldate(raw) -> datetime | None:
    """Reads INTERNALDATE "20-Nov-2026 15:02:11 +0200" out of an IMAP response line."""
    text = raw.decode("latin-1") if isinstance(raw, bytes) else str(raw)
    m = re.search(r'INTERNALDATE "\s*(\d{1,2})-(\w{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})"', text)
    if not m:
        return None
    day, mon, year, hh, mm, ss, sign, th, tm = m.groups()
    if mon.title() not in MONTHS:
        return None
    offset = timedelta(hours=int(th), minutes=int(tm)) * (1 if sign == "+" else -1)
    return datetime(int(year), MONTHS.index(mon.title()) + 1, int(day), int(hh), int(mm), int(ss),
                    tzinfo=timezone(offset))


def format_received(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if dt else ""


def newest_first(uids: list, cap: int) -> list:
    """IMAP UIDs grow as mail arrives, so the biggest numbers are the newest emails."""
    return sorted(uids, key=lambda u: int(u), reverse=True)[:cap]


def _q(folder: str) -> str:
    return folder if folder.startswith('"') else f'"{folder}"'


LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.*)$', re.S)


def parse_list_line(item):
    """Reads one line of an IMAP LIST answer. Returns (flags, folder name) or None."""
    line, literal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
    if not isinstance(line, bytes):
        return None
    m = LIST_RE.match(line.strip())
    if not m:
        return None
    flags = {f.lower() for f in m.group("flags").decode("latin-1").split()}
    name = m.group("name").strip()
    if literal is not None and name.endswith(b"}"):      # the name came as a separate literal
        name = literal
    name = name.decode("latin-1")
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return flags, name


def login_problem(detail: str) -> str:
    return (f"Could not log in to the mailbox ({detail}). Check the email address and the app password in "
            "Email Reply Agent > Settings (Gmail, Yahoo and iCloud need an app password, not your normal password) "
            "and make sure IMAP is switched on for the mailbox.")


class Mailbox:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.mail = cfg["mail"]
        self.user = cfg["secrets"]["email"]
        self.imap_user = cfg["secrets"].get("imap_user") or self.user     # some hosts want a short login name
        self._password = cfg["secrets"]["password"]
        self.imap: imaplib.IMAP4_SSL | None = None
        self._drafts: str | None = None

    # -- connection ----------------------------------------------------
    def __enter__(self):
        host, port = self.mail["imap_host"], self.mail["imap_port"]
        bad = worker_common.public_host_error(host)      # never connect to private / internal addresses
        if bad:
            raise RuntimeError(f"The mail server is not allowed: {bad}.")
        try:
            self.imap = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=60)
        except ssl.SSLError as e:
            raise RuntimeError(f"Secure connection to {host}:{port} failed ({e.reason or e}). "
                               "Check the IMAP server name and port in settings.") from None
        except OSError as e:
            raise RuntimeError(f"Could not connect to {host}:{port} ({e}). Check the server name "
                               "and port in settings.") from None
        try:
            self.imap.login(self.imap_user, self._password)
        except imaplib.IMAP4.error as e:
            raise RuntimeError(login_problem(str(e))) from None
        return self

    def __exit__(self, *exc):
        try:
            if self.imap:
                self.imap.logout()
        except Exception:
            pass

    # -- reading -------------------------------------------------------
    def search_unseen(self, since_days: int, cap: int) -> list:
        """Unread emails, newest first. since_days=0 means no date limit."""
        typ, _ = self.imap.select(_q(self.mail["inbox_folder"]))
        if typ != "OK":
            raise RuntimeError(f"Could not open folder '{self.mail['inbox_folder']}'.")
        criteria = ["UNSEEN"]
        if since_days and int(since_days) > 0:
            criteria += ["SINCE", imap_date(date.today() - timedelta(days=int(since_days)))]
        typ, data = self.imap.uid("SEARCH", None, *criteria)
        if typ != "OK" or not data or not data[0]:
            return []
        uids = newest_first(data[0].split(), cap)          # bounded list, newest IDs first
        arrival = self._arrival_times(uids)
        floor = datetime.min.replace(tzinfo=timezone.utc)
        return sorted(uids, key=lambda u: arrival.get(u, floor), reverse=True)   # newest arrival first

    def _arrival_times(self, uids: list) -> dict:
        """One request for all the arrival times. If it fails we keep the ID order."""
        out: dict = {}
        if not uids:
            return out
        try:
            typ, data = self.imap.uid("FETCH", b",".join(uids), "(INTERNALDATE)")
        except Exception:
            return out
        if typ != "OK":
            return out
        for item in data:
            raw = item[0] if isinstance(item, tuple) else item
            if not isinstance(raw, bytes):
                continue
            m, d = re.search(rb"UID (\d+)", raw), parse_internaldate(raw)
            if m and d:
                out[m.group(1)] = d
        return out

    def fetch_one(self, uid) -> Incoming | None:
        typ, parts = self.imap.uid("FETCH", uid, "(INTERNALDATE BODY.PEEK[])")   # PEEK = stays unread
        if typ != "OK" or not parts or not isinstance(parts[0], tuple):
            return None
        inc = parse_message(uid.decode() if isinstance(uid, bytes) else str(uid), parts[0][1])
        arrived = format_received(parse_internaldate(parts[0][0]))
        if arrived:
            inc.received = arrived
        return inc

    def mark_seen(self, uid: str) -> None:
        self.imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")

    # -- writing -------------------------------------------------------
    def drafts_folder(self) -> str:
        """The folder drafts go into. Your own setting wins; otherwise the server tells us
        which folder is the Drafts folder (works for translated names too)."""
        if self._drafts:
            return self._drafts
        configured = (self.mail.get("drafts_folder") or "").strip()
        if self.mail.get("drafts_folder_explicit") and configured:
            self._drafts = configured
            return configured
        found = None
        try:
            typ, data = self.imap.list()
            for item in (data or []) if typ == "OK" else []:
                parsed = parse_list_line(item)
                if parsed and "\\drafts" in parsed[0]:
                    found = parsed[1]
                    break
        except Exception:
            found = None
        self._drafts = found or configured or "Drafts"
        return self._drafts

    def save_draft(self, msg: EmailMessage) -> None:
        folder = self.drafts_folder()
        args = (_q(folder), "\\Draft", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        typ, resp = self.imap.append(*args)
        if typ != "OK" and "TRYCREATE" in str(resp).upper():       # the folder does not exist yet
            self.imap.create(_q(folder))
            typ, resp = self.imap.append(*args)
        if typ != "OK":
            raise RuntimeError(f"Could not save draft in '{folder}': {resp}. "
                               "Set the Drafts folder name in the Email Reply Agent settings.")

    def _smtp(self):
        bad = worker_common.public_host_error(self.mail["smtp_host"])
        if bad:
            raise RuntimeError(f"The mail server is not allowed: {bad}.")
        ctx = ssl.create_default_context()
        if self.mail["smtp_security"] == "ssl":
            server = smtplib.SMTP_SSL(self.mail["smtp_host"], self.mail["smtp_port"], context=ctx, timeout=30)
        else:
            server = smtplib.SMTP(self.mail["smtp_host"], self.mail["smtp_port"], timeout=30)
            server.starttls(context=ctx)
        server.login(self.user, self._password)
        return server

    def send(self, msg: EmailMessage) -> None:
        server = self._smtp()
        try:
            server.send_message(msg)
        finally:
            try:
                server.quit()
            except Exception:
                pass

    def notify(self, to: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.user, to, subject
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)
        self.send(msg)

    def check_smtp(self) -> None:
        server = self._smtp()
        server.quit()
