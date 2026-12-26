"""Email Reply Agent module (automation id 'email'). The user's agent (email_mailbox / email_ai / email_rules) running for every
user who switched it on. Settings come from user_automations.config, the mailbox password and AI keys from user_secrets,
what it did is saved in email_activity, and handled emails are remembered in email_seen (instead of data/log.csv and data/state.json)."""
import plans
import datetime as dt
import re
import smtplib
import time

import keypool
import radar
import worker
import worker_common as wc
import email_rules as rules
from email_ai import AIClient, AIError
from email_mailbox import Mailbox, build_reply

AUTO = "email"
KEY_COL = worker.KEY_COL                      # provider -> user_secrets column
MAX_SEEN = 5000
HARD_CAP = 20                                 # most emails handled per run, whatever the user asks for

PRESETS = {
    "gmail": dict(imap_host="imap.gmail.com", smtp_host="smtp.gmail.com", smtp_port=465, smtp_security="ssl", drafts_folder="[Gmail]/Drafts"),
    "yahoo": dict(imap_host="imap.mail.yahoo.com", smtp_host="smtp.mail.yahoo.com", smtp_port=465, smtp_security="ssl", drafts_folder="Draft"),
    "zoho": dict(imap_host="imap.zoho.com", smtp_host="smtp.zoho.com", smtp_port=465, smtp_security="ssl", drafts_folder="Drafts"),
    "zoho_pro": dict(imap_host="imappro.zoho.com", smtp_host="smtppro.zoho.com", smtp_port=465, smtp_security="ssl", drafts_folder="Drafts"),
    "zoho_eu": dict(imap_host="imap.zoho.eu", smtp_host="smtp.zoho.eu", smtp_port=465, smtp_security="ssl", drafts_folder="Drafts"),
    "zoho_eu_pro": dict(imap_host="imappro.zoho.eu", smtp_host="smtppro.zoho.eu", smtp_port=465, smtp_security="ssl", drafts_folder="Drafts"),
    "icloud": dict(imap_host="imap.mail.me.com", smtp_host="smtp.mail.me.com", smtp_port=587, smtp_security="starttls", drafts_folder="Drafts"),
    "custom": {},
}
MICROSOFT_HOSTS = ("outlook.", "office365.", "hotmail.", "live.com", "microsoft.com")
MICROSOFT_DOMAINS = ("outlook.com", "hotmail.com", "live.com", "msn.com")
MICROSOFT_MESSAGE = ("Outlook, Hotmail and Microsoft 365 mailboxes are not supported in this version. "
                     "Microsoft now requires its own sign-in (OAuth) instead of a password. "
                     "Use Gmail, Yahoo, Zoho, iCloud or another IMAP mailbox.")
DEFAULT_ESCALATE = ["refund", "chargeback", "lawyer", "legal action", "sue", "fraud", "scam", "complaint",
                    "unacceptable", "cancel my account", "gdpr"]
ORDER = ["escalated", "error", "drafted", "replied", "skipped"]
LABELS = {"escalated": "🚨 Needs you", "error": "⚠️ Error", "drafted": "✍️ Draft ready (check your Drafts folder)",
          "replied": "✅ Reply sent", "skipped": "⏭ Skipped"}
DEFAULT_NOTIFY_ON = ["escalated", "error", "drafted", "replied"]
MAX_LEN, MAX_ITEMS = 3800, 15


class ConfigError(Exception):
    pass


# ---------- settings ----------
def _txt(v, n):
    return str(v if v is not None else "").strip()[:n]


def _list(v, n=50, w=100):
    return [str(x).strip()[:w] for x in v if str(x).strip()][:n] if isinstance(v, list) else []


def _int(v, default, lo, hi):
    try:
        x = int(v)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, x))


def _is_microsoft(address, mail):
    host = (mail.get("imap_host") or "").lower() + " " + (mail.get("smtp_host") or "").lower()
    return any(h in host for h in MICROSOFT_HOSTS) or address.lower().split("@")[-1] in MICROSOFT_DOMAINS


def build_cfg(u, base, shared_key=None):
    """Turn one user's saved settings into the agent's cfg dict. Returns (cfg, knowledge, chain, models).
    chain = [(provider, key), ...] in the user's order. Raises ConfigError with a message the user can act on."""
    c = u.get("config") or {}
    mode = c.get("mode") or "draft"
    if mode not in ("draft", "send"):
        raise ConfigError("mode must be 'draft' or 'send'.")
    m_in = c.get("mail") or {}
    preset = _txt(m_in.get("preset") or "gmail", 30).lower()
    if preset == "outlook":
        raise ConfigError(MICROSOFT_MESSAGE)
    if preset not in PRESETS:
        raise ConfigError(f"Unknown mail preset '{preset}'. Use one of: {', '.join(PRESETS)}")
    mail = {"inbox_folder": _txt(m_in.get("inbox_folder"), 200) or "INBOX", "imap_host": _txt(m_in.get("imap_host"), 200),
            "imap_port": m_in.get("imap_port") or 993, "smtp_host": _txt(m_in.get("smtp_host"), 200),
            "smtp_port": m_in.get("smtp_port") or "", "smtp_security": _txt(m_in.get("smtp_security"), 10).lower(),
            "drafts_folder": _txt(m_in.get("drafts_folder"), 200)}
    send_as = _txt(m_in.get("send_as"), 200).lower()
    mail["send_as"] = send_as if re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", send_as) else ""
    mail["drafts_folder_explicit"] = bool(mail["drafts_folder"])
    for k, v in PRESETS[preset].items():
        if not mail.get(k):
            mail[k] = v
    address = _txt(m_in.get("address"), 200)
    password = str(u.get("email_password") or "")
    if not address or not password:
        raise ConfigError("The mailbox is not connected. Add your email address and app password in Email Reply Agent > Settings.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
        raise ConfigError("The mailbox address does not look like an email address.")
    if _is_microsoft(address, mail):
        raise ConfigError(MICROSOFT_MESSAGE)
    if not mail["imap_host"] or not mail["smtp_host"] or not mail["smtp_port"]:
        raise ConfigError("The IMAP server, SMTP server and SMTP port are required for a custom mail server.")
    if mail["smtp_security"] not in ("ssl", "starttls"):
        raise ConfigError("The SMTP security must be 'ssl' or 'starttls'.")
    try:
        mail["smtp_port"], mail["imap_port"] = int(mail["smtp_port"]), int(mail["imap_port"])
    except (TypeError, ValueError):
        raise ConfigError("The mail server ports must be numbers.") from None

    knowledge = _txt(c.get("knowledge"), 20000)
    if not knowledge:
        raise ConfigError("Your business info is empty. Add it in Email Reply Agent > Settings first (the AI only answers from it).")

    em = (base.get("email") or {}) if isinstance(base, dict) else {}
    providers = [p for p in (c.get("ai_providers") if isinstance(c.get("ai_providers"), list) else []) if p in KEY_COL] or ["gemini"]
    providers = list(dict.fromkeys(providers))
    chain = [(p, keypool.key_for(u.get(KEY_COL[p]), shared_key if p == "gemini" else None)) for p in providers]
    chain = [(p, k) for p, k in chain if k]
    if not chain:
        raise ConfigError(f"No AI key found for {radar.AI_NAMES[providers[0]]}. Connect Gemini, OpenAI or Anthropic in Settings > Integrations.")
    models = {p: [str(x) for x in v] for p, v in (em.get("ai_models") or {}).items() if isinstance(v, list)}

    b_in, r_in = c.get("business") or {}, c.get("rules") or {}
    cap = min(HARD_CAP, int(em.get("max_emails_hard_cap", HARD_CAP)))
    notify_on = [a for a in _list(c.get("notify_on"), 10, 20) if a in ORDER] if "notify_on" in c else DEFAULT_NOTIFY_ON
    escalate_to = _txt(r_in.get("escalate_to"), 200)
    cfg = {
        "mode": mode, "max_emails_per_run": _int(c.get("max_emails_per_run"), 10, 1, cap),
        "only_last_days": _int(c.get("only_last_days"), 3, 0, 60),
        "mark_as_read_after_reply": c.get("mark_as_read_after_reply", True) is not False,
        "quote_original": c.get("quote_original", True) is not False,
        "business": {"name": _txt(b_in.get("name"), 100) or "My Business",
                     "tone": _txt(b_in.get("tone"), 200) or "friendly and professional",
                     "language": _txt(b_in.get("language"), 100) or "same language as the incoming email",
                     "signature": _txt(b_in.get("signature"), 500)},
        "ai": {"temperature": 0.3, "max_reply_words": _int(c.get("max_reply_words"), 150, 20, 400)},
        "mail": mail,
        "rules": {"skip_senders_containing": _list(r_in.get("skip_senders_containing")),
                  "skip_subject_containing": _list(r_in.get("skip_subject_containing")),
                  "allow_only_domains": _list(r_in.get("allow_only_domains")),
                  "block_domains": _list(r_in.get("block_domains")),
                  "max_replies_per_sender_per_day": _int(r_in.get("max_replies_per_sender_per_day"), 3, 1, 50),
                  "escalate_keywords": _list(r_in.get("escalate_keywords")) if "escalate_keywords" in r_in else list(DEFAULT_ESCALATE),
                  "escalate_to": escalate_to if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", escalate_to) else ""},
        "notify_on": notify_on, "preview_chars": _int(c.get("preview_chars"), 200, 0, 500),
        "secrets": {"email": address, "password": password, "imap_user": _txt(m_in.get("imap_username"), 200)},
    }
    return cfg, knowledge, chain, models


# ---------- several AI providers in a row ----------
class ChainAI:
    """The user's AI providers in order. If one fails (bad key, quota, all models down) the next one answers.
    If every provider fails, AIError is raised and the email is NOT marked as handled (it is tried again next run)."""

    def __init__(self, cfg, chain, models, log=None, factory=AIClient):
        self.clients = [(p, factory(cfg, p, k, models.get(p))) for p, k in chain]
        self.active, self.log = 0, log or (lambda *a, **k: None)
        self.calls, self.budget = {}, {}  # answers per provider, and the most each may give (none = no limit)

    @property
    def model(self):
        return self.clients[self.active][1].model

    def generate(self, inc, knowledge):
        last = None
        for i in range(self.active, len(self.clients)):
            name, client = self.clients[i]
            if self.calls.get(name, 0) >= self.budget.get(name, float("inf")):
                last = "your monthly credits are used up"
                continue
            try:
                out = client.generate(inc, knowledge)
            except AIError as e:
                last = e
                nxt = self.clients[i + 1][0] if i + 1 < len(self.clients) else None
                self.log("warn", f"{radar.AI_NAMES[name]} could not answer ({str(e).replace(chr(10), ' ')[:120]})"
                                 + (f". Trying {radar.AI_NAMES[nxt]}." if nxt else "."))
                continue
            self.active = i
            self.calls[name] = self.calls.get(name, 0) + 1
            return out
        raise AIError(f"No AI could answer. Last error: {last}")


# ---------- memory: handled emails and replies per sender (database instead of data/state.json) ----------
class DbState:
    def __init__(self, db, uid, now):
        self.db, self.uid = db, uid
        rows = db("GET", f"email_seen?user_id=eq.{uid}&select=key&order=created_at.desc&limit={MAX_SEEN}") or []
        self.keys = {r["key"] for r in rows}
        since = wc.iso(now - dt.timedelta(days=1))
        acts = db("GET", f"email_activity?user_id=eq.{uid}&action=in.(drafted,replied)&created_at=gte.{since}&select=sender&limit=1000") or []
        self.replies = [a["sender"] for a in acts if a.get("sender")]

    def seen(self, key):
        return key in self.keys

    def add(self, key):
        """Remember this email NOW (saved at once, so a later hiccup can never make the agent answer it twice)."""
        if key in self.keys:
            return
        self.db("POST", "email_seen", headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
                json=[{"user_id": self.uid, "key": key}])
        self.keys.add(key)

    def release(self, key):
        """Undo add() when the draft or reply could not be made, so the email is tried again next run."""
        self.keys.discard(key)
        try:
            self.db("DELETE", f"email_seen?user_id=eq.{self.uid}&key=eq.{wc.q(key)}")
        except Exception:  # noqa: BLE001
            pass

    def replies_last_day(self, sender):
        return sum(1 for s in self.replies if s == sender)

    def note_reply(self, sender):
        self.replies.append(sender)

    def trim(self):
        """Keep the newest MAX_SEEN keys."""
        try:
            old = self.db("GET", f"email_seen?user_id=eq.{self.uid}&select=created_at&order=created_at.desc&offset={MAX_SEEN}&limit=1")
            if old:
                self.db("DELETE", f"email_seen?user_id=eq.{self.uid}&created_at=lte.{old[0]['created_at']}")
        except Exception:  # noqa: BLE001
            pass


# ---------- end-of-run summary to the user's alert places ----------
def clip(text, n):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: max(n - 1, 0)].rstrip() + "…"


class Summary:
    """One message per run (only when something happened) to every connected chosen place. Same wording as the agent's Telegram alert."""

    def __init__(self, notify_on, preview):
        self.notify_on, self.preview, self.events = notify_on, preview, []

    def add(self, action, inc, reason="", reply=""):
        if action not in self.notify_on:
            return
        about_reply = action in ("drafted", "replied")
        snippet = reply if about_reply else inc.body
        self.events.append({"action": action, "sender": inc.sender_email or "(unknown sender)", "subject": inc.subject,
                            "reason": reason, "snippet": clip(snippet, self.preview) if self.preview else "",
                            "label": "Draft" if action == "drafted" else ("Reply" if about_reply else "They wrote")})

    def add_note(self, action, title, reason=""):
        if action in self.notify_on:
            self.events.append({"action": action, "sender": "(agent)", "subject": title, "reason": reason, "snippet": "", "label": ""})

    def messages(self):
        if not self.events:
            return []
        blocks = [f"Email agent: {len(self.events)} item(s) this run"]
        for action in ORDER:
            items = [e for e in self.events if e["action"] == action]
            if not items:
                continue
            blocks.append(f"\n{LABELS[action]} ({len(items)})")
            for e in items[:MAX_ITEMS]:
                lines = [f"• {e['sender']} - {clip(e['subject'], 80)}"]
                if e["reason"]:
                    lines.append(f"  Why: {clip(e['reason'], 160)}")
                if e["snippet"]:
                    lines.append(f"  {e['label']}: {e['snippet']}")
                blocks.append("\n".join(lines))
            if len(items) > MAX_ITEMS:
                blocks.append(f"  ...and {len(items) - MAX_ITEMS} more (see the Activity page)")
        out, cur = [], ""
        for b in blocks:
            b = b[:MAX_LEN]
            if cur and len(cur) + len(b) + 1 > MAX_LEN:
                out.append(cur)
                cur = ""
            cur = f"{cur}\n{b}" if cur else b
        if cur:
            out.append(cur)
        return out

    def flush(self, send, u, token, redact, log):
        texts = self.messages()
        self.events = []
        if not texts or not worker.channels_of(u):
            return 0
        sent = 0
        for t in texts:
            delivered, tried, names = send(u, token, redact(t))
            sent += 1 if delivered else 0
            if not delivered:
                log("warn", f"Could not send the run summary to {' and '.join(names)}.")
        return sent


# ---------- one email ----------
def sender_refused(exc) -> bool:
    """True when the mail server refused the message because of the "From" address (not the recipient, not a lost connection)."""
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return True
    if isinstance(exc, smtplib.SMTPResponseException) and 500 <= int(exc.smtp_code) < 600:
        err = exc.smtp_error
        text = (err.decode("utf-8", "ignore") if isinstance(err, bytes) else str(err)).lower()
        return any(w in text for w in ("sender", "from address", "send as", "not authorized to send", "not allowed to send"))
    return False


def process_email(inc, cfg, mailbox, ai, state, knowledge, record):
    """Returns replied, drafted, escalated, skipped or duplicate. record(action, reason, reply) saves and reports it."""
    mode = cfg["mode"]
    if state.seen(inc.message_id):
        return "duplicate"
    reason = rules.skip_reason(inc, cfg, state, mailbox.user)
    if reason:
        return record("skipped", reason)

    def escalate(why):
        to = cfg["rules"]["escalate_to"]
        if to:
            try:
                mailbox.notify(to, f"[Needs a human] {inc.subject}",
                               f"From: {inc.sender_email}\nReason: {why}\n\n{inc.body[:1500]}")
            except Exception as e:  # noqa: BLE001  a failed notice must not stop the run
                print(f"  could not send escalation notice: {type(e).__name__}")
        return record("escalated", why)       # stays unread in the inbox

    why = rules.escalation_reason(inc, cfg)
    if why:
        return escalate(why)
    result = ai.generate(inc, knowledge)
    if result["action"] == "skip":
        return record("skipped", f"AI: {result['reason']}")
    if result["action"] == "escalate":
        return escalate(f"AI: {result['reason']}")
    send = mode == "send"          # anything but exactly "send" only saves a draft
    def make(auto_sent):
        return build_reply(inc, result["reply"], mailbox.user, cfg["business"]["signature"], cfg["quote_original"], auto_sent=auto_sent,
                           send_as=cfg["mail"].get("send_as", ""), business_name=cfg["business"].get("name", ""))
    reason_text = result["reason"]
    state.add(inc.message_id)      # remembered BEFORE sending: a database hiccup afterwards can never cause a second reply
    try:
        if send:
            try:
                mailbox.send(make(True))
            except Exception as e:  # noqa: BLE001
                if not sender_refused(e):
                    raise
                # The mail server does not accept the "From" address (for example a business alias it does not know).
                # Never send from another address: keep the reply as a draft so the owner can send it.
                send = False
                mailbox.save_draft(make(False))
                reason_text = clip(f"Not sent: the mail server refused the sender address, so the reply was saved as a draft. {result['reason']}", 300)
        else:
            mailbox.save_draft(make(False))
    except Exception:
        state.release(inc.message_id)
        raise
    if cfg["mark_as_read_after_reply"]:
        try:
            mailbox.mark_seen(inc.uid)
        except Exception:  # noqa: BLE001  the reply is already made
            pass
    state.note_reply(inc.sender_email)
    return record("replied" if send else "drafted", reason_text, result["reply"])


# ---------- all users ----------
def run(base, token, shared_key, db=worker.sb, send=wc.send_text, only_user=None, now=None,
        mailbox_factory=Mailbox, ai_factory=ChainAI):
    """only_user: run just that user right now (manual "Run now"). Otherwise run every user who is due."""
    now = now or dt.datetime.now(dt.timezone.utc)
    users = [u for u in wc.load_users(db, AUTO) if not only_user or u["user_id"] == only_user]
    due, errors = [], []
    for u in users:
        u["plan"] = plans.status(db, u["user_id"])
        if not u["plan"]:  # not claimed, so the next run tries again
            errors.append(f"{u['user_id'][:8]}: plan limits not read")
            continue
        minutes = plans.minutes(u, u["plan"])
        try:
            if wc.claim(db, u["user_id"], AUTO, wc.cutoff_for(now, minutes, only_user), now):
                due.append(u)
        except Exception as ex:  # noqa: BLE001
            errors.append(f"{u['user_id'][:8]}: {ex}")
            print(f"  user {u['user_id'][:8]} schedule check failed: {ex}")
    due = plans.pro_first(due)
    print(f"email: {len(due)} user(s) to run now")
    for u in due:
        _run_user(db, u, base, token, shared_key, send, only_user, now, mailbox_factory, ai_factory)
    try:  # the activity list keeps activity_retention_days (default 90)
        days = int((base.get("email") or {}).get("activity_retention_days", 90))
        db("DELETE", f"email_activity?created_at=lt.{wc.iso(now - dt.timedelta(days=days))}")
    except Exception as ex:  # noqa: BLE001
        print(f"  could not clean old email activity: {type(ex).__name__}")
    if errors:
        raise RuntimeError("could not check the schedule for: " + "; ".join(errors))


def _summary_text(counts):
    total = sum(counts.values())
    if not total:
        return "No new emails"
    names = {"drafted": "drafted", "replied": "replied", "escalated": "need you", "skipped": "skipped", "error": "error(s)"}
    if set(counts) == {"error"}:
        return f"Failed: {counts['error']} email(s) could not be processed"
    return f"{total} email(s) handled: " + ", ".join(f"{counts[k]} {names[k]}" for k in ORDER if counts.get(k))


def _run_user(db, u, base, token, shared_key, send, manual, now, mailbox_factory, ai_factory):
    uid = u["user_id"]
    redact = wc.make_redactor(u)
    L = wc.ModuleLog(db, uid, AUTO, "manual" if manual else "scheduled", redact)
    L("info", "Run started (you asked for it)." if manual else "Run started (scheduled).")
    try:
        cfg, knowledge, chain, models = build_cfg(u, base, shared_key)
    except ConfigError as e:
        L("error", f"Setup problem: {e}")
        wc.finish(db, uid, AUTO, f"Failed: {e}"[:200])
        return
    st = u["plan"]
    price, shared = plans.cost(st, AUTO), False
    if plans.blocked(st, AUTO):
        L("warn", plans.BLOCKED_TEXT)
        wc.finish(db, uid, AUTO, "Not in your plan")
        return
    if st:
        replies = plans.left(st, "reply")
        if not replies:
            L("warn", f"Your {st['reply_limit']} email replies for this month are used up. They reset on {st['resets']}.")
            wc.finish(db, uid, AUTO, "Monthly reply limit used up")
            return
        cfg["max_emails_per_run"] = min(cfg["max_emails_per_run"], replies)
        shared = bool(price) and not u.get(KEY_COL["gemini"]) and any(c[0] == "gemini" for c in chain)
        if shared:
            affordable = plans.left(st, "ai") // price
            if affordable:
                if chain[0][0] == "gemini":
                    cfg["max_emails_per_run"] = min(cfg["max_emails_per_run"], affordable)
            else:
                chain, shared = [c for c in chain if c[0] != "gemini"], False
                if not chain:
                    L("warn", f"Your {st['ai_limit']} credits for this month are used up. They reset on {st['resets']}.")
                    wc.finish(db, uid, AUTO, "Monthly credits used up")
                    return
    summary = Summary(cfg["notify_on"], cfg["preview_chars"])
    counts, ai = {}, None
    try:
        wc.stop_if_cancelled(db, uid, AUTO)
        state = DbState(db, uid, now)
        ai = ai_factory(cfg, chain, models, L)
        if shared:
            ai.budget = {"gemini": affordable}  # most emails the shared key may read for this user
        limit, days = cfg["max_emails_per_run"], cfg["only_last_days"]

        def make_record(inc):
            def record(action, reason="", reply=""):
                state.add(inc.message_id)
                try:
                    db("POST", "email_activity", headers={"Prefer": "return=minimal"},
                       json=[{"user_id": uid, "sender": inc.sender_email, "subject": clip(redact(inc.subject), 200), "action": action,
                              "mode": cfg["mode"], "reason": clip(redact(reason), 300),
                              "reply_preview": redact((reply or "").replace("\n", " "))[:200], "email_received": inc.received}])
                except Exception as ex:  # noqa: BLE001  the email itself is already handled
                    print(f"  user {uid[:8]} could not save the activity row: {type(ex).__name__}")
                who, subj = inc.sender_email, clip(inc.subject, 60)
                if action == "drafted" and cfg["mode"] == "send":
                    L("warn", f"Draft saved for {who}: {subj} (not sent: {clip(reason, 140)})")
                elif action == "drafted":
                    L("ok", f"Draft saved for {who}: {subj}")
                elif action == "replied":
                    L("ok", f"Reply sent to {who}: {subj}")
                elif action == "escalated":
                    L("warn", f"Needs you: {who} - {subj} ({clip(reason, 120)})")
                else:
                    L("info", f"Skipped {who}: {subj} ({clip(reason, 120)})", None, True)
                summary.add(action, inc, reason, reply)
                return action
            return record

        with mailbox_factory(cfg) as mb:
            uids = mb.search_unseen(days, cap=max(100, limit * 10))   # newest first
            window = f"from the last {days} day(s)" if days > 0 else "(no date limit)"
            L("info", f"Found {len(uids)} unread email(s) {window}. Mode: {cfg['mode']}.")
            handled = 0
            for mid in uids:
                if handled >= limit:
                    break
                wc.stop_if_cancelled(db, uid, AUTO)  # between emails: an email that is being answered is always finished
                inc = mb.fetch_one(mid)
                if inc is None or state.seen(inc.message_id):
                    continue        # already handled in an earlier run: does not use up the limit
                handled += 1
                try:
                    outcome = process_email(inc, cfg, mb, ai, state, knowledge, make_record(inc))
                except AIError as e:
                    L("error", f"AI problem for {clip(inc.subject, 40)}: {clip(redact(e), 150)}. Will retry next run.")
                    outcome = "error"
                    summary.add("error", inc, f"AI problem, will retry next run: {clip(redact(e), 150)}")
                except Exception as e:  # noqa: BLE001  one bad email must never stop the others
                    L("error", f"Error with {clip(inc.subject, 40)}: {clip(redact(e), 150)}")
                    outcome = "error"
                    summary.add("error", inc, clip(redact(e), 150))
                counts[outcome] = counts.get(outcome, 0) + 1
        state.trim()
        total = sum(counts.values())
        L("ok", "Finished: " + (", ".join(f"{counts[k]} {k}" for k in ORDER if counts.get(k)) if total else "no new emails") + ".")
        wc.finish(db, uid, AUTO, _summary_text(counts))
    except wc.Cancelled:
        L("warn", "Finished: cancelled by you. Emails not handled yet stay unread and are picked up on the next run.")
        wc.finish(db, uid, AUTO, "Cancelled by you")
    except Exception as ex:  # noqa: BLE001  one user's problem never stops the others
        msg = clip(redact(ex), 200)
        print(f"  user {uid[:8]} email run failed: {type(ex).__name__}")
        L("error", f"Run failed: {msg}")
        summary.add_note("error", "The agent could not finish its run", msg)
        wc.finish(db, uid, AUTO, f"Failed: {msg}")
    if shared:  # also after a cancel or a failure: every email the shared AI read is counted, also skips and escalations
        plans.add_ai(db, uid, price * getattr(ai, "calls", {}).get("gemini", 0))
    try:
        summary.flush(send, u, token, redact, L)
    except Exception as ex:  # noqa: BLE001
        print(f"  user {uid[:8]} could not send the run summary: {type(ex).__name__}")
