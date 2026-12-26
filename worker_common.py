"""Helpers shared by the Uptime Monitor and Email Reply Agent modules (worker_uptime.py, worker_email.py).
Radar keeps using worker.py unchanged. Nothing here prints or stores a secret."""
import datetime as dt
import ipaddress
import socket
import time
import uuid
from urllib.parse import quote, urljoin, urlsplit

import requests

import keypool
import radar
import worker

SLACK_MIN = worker.SLACK_MIN                  # a scheduled run may start a few minutes late: a user counts as "due" this much early
MANUAL_GAP_SECONDS = worker.MANUAL_GAP_SECONDS
UA = "Mozilla/5.0 (compatible; ProcwireMonitor/1.0; +https://procwire.com)"
SECRET_COLUMNS = ("email_password", "gemini_key", "openai_key", "anthropic_key", "discord_webhook", "slack_webhook")


def iso(t):
    return worker.iso(t)


def q(value):
    """Make a value safe inside a PostgREST filter (urls, addresses ...)."""
    return quote(str(value), safe="")


# ---------- hiding secrets ----------
def make_redactor(secrets):
    """Returns redact(text): hides this user's own secret values (mailbox password, AI keys, webhook URLs) and, after that,
    everything worker.redact already knows (tokens, JWTs, webhook URLs ...). Use it for EVERY string that is logged or printed."""
    values = set()
    for col in SECRET_COLUMNS:
        v = str((secrets or {}).get(col) or "").strip()
        if len(v) >= 4:
            values.add(v)
            if " " in v:                       # Gmail shows app passwords as "abcd efgh ijkl mnop"
                values.add(v.replace(" ", ""))
            if col == "gemini_key":            # several keys in one value: hide each one on its own too
                values.update(k for k in keypool.split_keys(v) if len(k) >= 8)
    ordered = sorted(values, key=len, reverse=True)

    def redact(text):
        t = str(text)
        for v in ordered:
            t = t.replace(v, "[hidden]")
        return worker.redact(t)
    return redact


# ---------- run log for one module ----------
class ModuleLog:
    """Friendly progress lines saved in run_logs WITH the automation id (worker.UserLog always writes 'radar').
    Never raises, never stores a secret."""

    def __init__(self, db, uid, automation_id, kind, redact=None):
        self.db, self.uid, self.automation_id, self.kind = db, uid, automation_id, kind
        self.run_id = str(uuid.uuid4())
        self.redact = redact or worker.redact
        self.errors = []

    def __call__(self, level, msg, detail=None, verbose=False):
        text = self.redact(msg)[:400]
        if level == "error":
            self.errors.append(text[:200])
        try:
            self.db("POST", "run_logs", headers={"Prefer": "return=minimal"},
                    json=[{"user_id": self.uid, "automation_id": self.automation_id, "run_id": self.run_id, "kind": self.kind,
                           "level": level, "message": text, "detail": worker.clean(detail) if detail else None,
                           "detail_only": bool(verbose)}])
        except Exception:  # noqa: BLE001
            pass


# ---------- schedule bookkeeping ----------
def load_users(db, automation_id):
    ua = db("GET", f"user_automations?automation_id=eq.{automation_id}&enabled=eq.true&select=user_id,config,interval_hours,interval_minutes") or []
    if not ua:
        return []
    sec = worker.load_secrets(db, [u["user_id"] for u in ua])
    return [{**u, "config": u.get("config") or {}, **sec.get(u["user_id"], {})} for u in ua]


def cutoff_for(now, minutes, only_user):
    """Manual run: only blocked by a run that started in the last 2 minutes. Scheduled: due when the interval has passed (minus slack)."""
    if only_user:
        return now - dt.timedelta(seconds=MANUAL_GAP_SECONDS)
    return now - dt.timedelta(minutes=minutes) + dt.timedelta(minutes=SLACK_MIN)


def claim(db, uid, automation_id, cutoff, now):
    """Take the right to run this user for this automation. Atomic in the database, so two runs can never both win."""
    db("POST", "automation_runs", headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
       json=[{"user_id": uid, "automation_id": automation_id}])
    got = db("PATCH", f"automation_runs?user_id=eq.{uid}&automation_id=eq.{automation_id}"
                      f"&or=(last_run_at.is.null,last_run_at.lte.{iso(cutoff)})",
             headers={"Prefer": "return=representation"},
             json={"last_run_at": iso(now), "last_finished_at": None, "last_summary": None})
    return bool(got)


def finish(db, uid, automation_id, summary):
    try:
        db("PATCH", f"automation_runs?user_id=eq.{uid}&automation_id=eq.{automation_id}",
           json={"last_finished_at": iso(dt.datetime.now(dt.timezone.utc)), "last_summary": str(summary)[:200],
                 "cancel_requested_at": None})
    except Exception as ex:  # noqa: BLE001
        print(f"  user {uid[:8]} could not save run summary: {type(ex).__name__}")


class Cancelled(Exception):
    """The user pressed "Cancel run" on the Logs page."""


def stop_if_cancelled(db, uid, automation_id):
    """Raise Cancelled if the user asked to stop this run in the last 20 minutes (same rule as Niche Radar in worker.py).
    No request, or a database problem while checking: carry on. finish() clears the request."""
    try:
        row = (db("GET", f"automation_runs?user_id=eq.{uid}&automation_id=eq.{automation_id}&select=cancel_requested_at") or [{}])[0]
        at = dt.datetime.fromisoformat(row["cancel_requested_at"].replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return
    if dt.datetime.now(dt.timezone.utc) - at < dt.timedelta(minutes=20):
        raise Cancelled


def notify(db, uid, title, body, action_id=None, action_label=None):
    """In-app notification (the bell). A problem here never breaks a run."""
    try:
        row = {"user_id": uid, "title": title[:120], "body": body[:480]}
        if action_id:
            row.update(action_id=action_id, action_label=action_label)
        db("POST", "notifications", json=[row])
    except Exception as ex:  # noqa: BLE001
        print(f"  user {uid[:8]} could not save a notification: {type(ex).__name__}")


# ---------- alerts to Telegram / Discord / Slack ----------
def send_text(u, token, text, telegram=radar.telegram, webhook=radar.webhook_text):
    """Send plain text to every connected chosen place. Returns (delivered, tried, names_of_places_tried).
    One broken place never stops the others. Telegram needs the bot token; without it Telegram counts as not delivered."""
    delivered, names = 0, []
    chans = worker.channels_of(u)
    for chan in chans:
        dest = u.get(worker.DEST_COL[chan])
        names.append(worker.CHANNEL_NAME[chan])
        try:
            if chan == "telegram":
                ok = bool(token) and bool(telegram(token, dest, text)[0])
            else:
                ok = bool(webhook(chan, dest, text))
        except Exception as ex:  # noqa: BLE001
            print(f"  send to {chan} failed: {type(ex).__name__}")
            ok = False
        delivered += 1 if ok else 0
    return delivered, len(chans), names


# ---------- public-address guard (SSRF protection) ----------
class UnsafeURL(Exception):
    """The address points somewhere that is not the public internet."""


def _resolve(host):
    """All IP addresses of a host name. Tests replace this so they never need the network."""
    return [ai[4][0] for ai in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def _is_public(ip_text):
    ip = ipaddress.ip_address(str(ip_text).split("%")[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast


def public_host_error(host):
    """None when the host name (or IP) resolves only to public addresses, else a short reason."""
    host = (host or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return "no host name"
    try:
        ips = [host] if _looks_like_ip(host) else _resolve(host)
    except (OSError, UnicodeError):
        return f"{host} could not be found"
    if not ips:
        return f"{host} could not be found"
    if not all(_is_public(i) for i in ips):
        return f"{host} points to a private or internal address, which is not allowed"
    return None


def _looks_like_ip(host):
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        return False


def public_url_error(url):
    """None when the url is http(s) and its host is on the public internet, else a short reason."""
    try:
        p = urlsplit(str(url).strip())
        p.port  # noqa: B018  raises ValueError for a bad port
    except ValueError:
        return "that is not a valid address"
    if p.scheme not in ("http", "https"):
        return "the address must start with http:// or https://"
    if p.username or p.password:
        return "addresses with a user name or password are not allowed"
    return public_host_error(p.hostname)


REDIRECTS = (301, 302, 303, 307, 308)


def safe_get(url, timeout, max_redirects=5, get=requests.get, guard=None):
    """GET without downloading the body. Follows up to max_redirects redirects by hand and checks EVERY hop against the guard,
    so a public site cannot bounce us to an internal address. Returns (status_code, response_ms).
    Raises UnsafeURL, or the usual requests exceptions (Timeout, SSLError, ConnectionError, TooManyRedirects)."""
    guard = guard or public_url_error
    cur, started = url, time.monotonic()
    for _ in range(max_redirects + 1):
        err = guard(cur)
        if err:
            raise UnsafeURL(err)
        r = get(cur, timeout=timeout, allow_redirects=False, stream=True, headers={"User-Agent": UA})
        try:
            loc = r.headers.get("location") if r.status_code in REDIRECTS else None
            if loc:
                cur = urljoin(cur, loc)
                continue
            return r.status_code, int((time.monotonic() - started) * 1000)
        finally:
            r.close()
    raise requests.exceptions.TooManyRedirects("too many redirects")
