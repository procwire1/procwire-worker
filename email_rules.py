"""Decides whether an email should be skipped or handed to a human. (Copy of the Email Reply Agent's rules.py, unchanged logic.)"""
from __future__ import annotations

NOREPLY_PARTS = ["noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "mailer-daemon",
                 "postmaster", "bounce", "notifications@", "notification@", "newsletter@", "newsletters@",
                 "recommendations@", "marketing@", "news@", "updates@", "offers@", "promo@",
                 "promotions@", "deals@", "digest@", "alerts@", "mailer@", "reminders@"]
# Sender domains that start like this are almost always bulk-mail systems (marketing.brand.com)
BULK_DOMAIN_PREFIXES = ("marketing.", "engage.", "send.", "news.", "newsletter.", "newsletters.",
                        "email.", "mailer.", "mktg.", "discover.", "explore.")
BULK_HEADERS = ("list-unsubscribe", "list-id", "x-autoreply", "x-autorespond", "x-auto-response-suppress",
                "x-campaign", "x-campaignid", "x-mailchimp-id", "x-mc-user", "x-newsletter")
AUTO_SUBJECTS = ["out of office", "automatic reply", "auto-reply", "autoreply", "undeliverable",
                 "delivery status", "delivery failure", "mail delivery", "unsubscribe"]
BULK_PRECEDENCE = {"bulk", "list", "junk", "auto_reply"}


def skip_reason(inc, cfg: dict, state, own_address: str) -> str | None:
    rules = cfg["rules"]
    sender = inc.sender_email
    domain = sender.split("@")[-1] if "@" in sender else ""
    subject = inc.subject.lower()
    h = inc.headers

    if not sender:
        return "no sender address"
    if sender == own_address.lower() or (sender and sender == (cfg.get("mail") or {}).get("send_as", "")):
        return "email from our own address"

    # -- loop protection: automated mail must never get a reply --
    auto = h.get("auto-submitted", "").lower()
    if auto and auto != "no":
        return f"automated email (Auto-Submitted: {auto})"
    if h.get("precedence", "").lower() in BULK_PRECEDENCE:
        return "bulk/list email (Precedence header)"
    for header in BULK_HEADERS:
        if header in h:
            return f"newsletter or automated email ({header} header)"
    if any(p in sender for p in NOREPLY_PARTS):
        return "no-reply / system sender"
    if domain.startswith(BULK_DOMAIN_PREFIXES):
        return "bulk marketing sender (domain)"
    if any(p in subject for p in AUTO_SUBJECTS):
        return "automatic-reply or bounce subject"

    # -- user rules --
    if any(p.lower() in sender for p in rules["skip_senders_containing"]):
        return "sender is on your skip list"
    if any(p.lower() in subject for p in rules["skip_subject_containing"]):
        return "subject is on your skip list"
    if domain in [d.lower() for d in rules["block_domains"]]:
        return "sender domain is blocked"
    allow = [d.lower() for d in rules["allow_only_domains"]]
    if allow and domain not in allow:
        return "sender domain is not in allow_only_domains"
    if len(inc.body.strip()) < 2:
        return "empty email body"

    # -- already answered / flooding --
    if state.replies_last_day(sender) >= int(rules["max_replies_per_sender_per_day"]):
        return "reply limit reached for this sender today"
    return None


def escalation_reason(inc, cfg: dict) -> str | None:
    text = f"{inc.subject}\n{inc.body}".lower()
    for word in cfg["rules"]["escalate_keywords"]:
        if word.lower() in text:
            return f"contains escalation keyword '{word}'"
    return None
