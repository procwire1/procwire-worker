#!/usr/bin/env python3
"""Niche Radar - watch RSS feeds, score buying intent with Gemini, alert on Telegram."""
import argparse
import functools
import html
import json
import os
import re
import smtplib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import requests

import keypool
import yaml

ROOT = Path(__file__).parent
SEEN_FILE = ROOT / "state" / "seen.json"
MAX_SEEN = 5000
print = functools.partial(print, flush=True)  # show logs live in GitHub
UA = "Mozilla/5.0 (compatible; NicheRadar/1.0)"

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "score": {"type": "INTEGER"},
        "pain_point": {"type": "STRING"},
        "suggested_reply": {"type": "STRING"},
    },
    "required": ["score", "pain_point", "suggested_reply"],
}
SYSTEM_PROMPT = (
    "You judge sales leads honestly. Never inflate a score. "
    "Write replies like a helpful person, not a salesperson."
)


# ---------- config & small helpers ----------
def load_config(path=None):
    with open(path or ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg.setdefault("min_score", 7)
    cfg.setdefault("feed_retry_wait_seconds", 10)
    cfg.setdefault("ai_retry_wait_seconds", 30)
    ai = cfg.setdefault("ai", {})
    ai.setdefault("batch_size", 2)
    ai.setdefault("batch_delay_seconds", 10)
    models = cfg.setdefault("ai_models", {})  # model names for the other AI providers (change here if a model is retired)
    models.setdefault("openai", {"primary_model": "gpt-4o-mini", "fallback_model": "gpt-4.1-mini"})
    models.setdefault("anthropic", {"primary_model": "claude-haiku-5-5", "fallback_model": "claude-sonnet-5-5"})
    if isinstance(cfg.get("keywords"), list):
        cfg["keywords"] = ",".join(cfg["keywords"])
    return cfg


def parse_feed_lines(lines):
    """['url | kw1,kw2', 'url2'] -> [{'rss_url':..., 'feed_keywords':...}]"""
    if isinstance(lines, str):
        lines = lines.splitlines()
    out = []
    for line in lines:
        line = str(line).strip()
        if not line:
            continue
        url, _, kws = line.partition("|")
        out.append({"rss_url": url.strip(), "feed_keywords": kws.strip()})
    return out


def esc(s):
    return html.escape(str(s or ""), quote=False)


def strip_html(s):
    s = re.sub(r"<(script|style).*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def matches_keywords(post, default_keywords):
    words = [k.strip().lower() for k in str(post.get("feed_keywords") or default_keywords).split(",")]
    words = [w for w in words if w]
    text = f"{post.get('title', '')} {post.get('text', '')}".lower()
    return any(w in text for w in words)


def dedupe_key(post):
    return post.get("link") or post.get("guid") or post.get("title")


def load_seen():
    try:
        return list(json.loads(SEEN_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        return []


def save_seen(seen):
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen[-MAX_SEEN:], indent=0))


# ---------- feeds ----------
MAX_FEED_BYTES = 5_000_000


def fetch_feed(feed):
    """Reads one feed. Only public web addresses are allowed: every address on the way (including redirects) is checked,
    so a feed can never point the worker at an internal address. A feed bigger than 5 MB is cut off."""
    import worker_common as wc                      # here, because worker_common itself imports radar
    cur = feed["rss_url"]
    for _ in range(6):
        why = wc.public_url_error(cur)
        if why:
            raise RuntimeError(f"address not allowed: {why}")
        r = requests.get(cur, headers={"User-Agent": UA}, timeout=30, allow_redirects=False, stream=True)
        loc = r.headers.get("location") if r.status_code in wc.REDIRECTS else None
        if not loc:
            break
        r.close()
        cur = urljoin(cur, loc)
    else:
        raise RuntimeError("too many redirects")
    if r.status_code >= 400:
        r.close()
        raise RuntimeError(f"status code {r.status_code}")
    body = b""
    for part in r.iter_content(65536):
        body += part
        if len(body) > MAX_FEED_BYTES:
            r.close()
            raise RuntimeError("feed is too big (over 5 MB)")
    parsed = feedparser.parse(body)
    if parsed.bozo and not parsed.entries:
        raise RuntimeError(f"not a valid feed: {parsed.bozo_exception}")
    posts = []
    for e in parsed.entries:
        body = e.get("summary") or (e.get("content") or [{}])[0].get("value", "")
        posts.append({
            "title": strip_html(e.get("title", "")),
            "link": e.get("link", ""),
            "guid": e.get("id", ""),
            "text": strip_html(body)[:1500],
            "feed_keywords": feed["feed_keywords"],
        })
    return posts


def fetch_all(feeds, wait):
    posts, failed = [], []
    for feed in feeds:
        for attempt in (1, 2):
            try:
                got = fetch_feed(feed)
                posts += got
                print(f"  feed ok ({len(got)} posts): {feed['rss_url'][:80]}")
                break
            except Exception as ex:  # noqa: BLE001
                print(f"  feed problem ({ex}): {feed['rss_url'][:80]}")
                if attempt == 1:
                    time.sleep(wait)
                else:
                    failed.append({"rss_url": feed["rss_url"], "error": str(ex)})
    return posts, failed


# ---------- AI ----------
def build_prompt(business, post):
    return (
        f"Business that will reply to this post:\n{business}\n\n"
        f"Post title:\n{post['title']}\n\nPost text:\n{post['text']}\n\n"
        "Give me JSON with three fields:\n"
        "- score: integer 1-10. How likely is the author to pay for what my business offers? "
        "1 = no intent, 10 = actively trying to hire or buy right now.\n"
        "- pain_point: one sentence on the problem the author has.\n"
        "- suggested_reply: 2-4 friendly sentences that give real help first. "
        "No hype, no hard sell. Mention my business only if it fits naturally."
    )


def finish_result(obj):
    """Same clean-up for every AI provider."""
    obj["score"] = max(1, min(10, int(obj["score"])))
    obj["pain_point"] = str(obj["pain_point"]).strip()
    obj["suggested_reply"] = str(obj["suggested_reply"]).strip()
    return obj


def json_from_text(text):
    """OpenAI / Anthropic may wrap the JSON in text or code fences. Take the first {...} block."""
    text = (text or "").strip()
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise RuntimeError("the AI did not answer with JSON")
    return json.loads(text[a:b + 1])


JSON_ASK = (
    "\n\nAnswer with ONLY a JSON object with exactly these keys: "
    '"score" (integer 1-10), "pain_point" (string), "suggested_reply" (string). No other text.'
)


def call_gemini(model, prompt, api_key):
    return _gemini_once(model.removeprefix("models/"), prompt, api_key)


def _gemini_once(model, prompt, api_key):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": SCHEMA,
                "temperature": 0.3,
            },
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise keypool.HttpError(f"{model}: HTTP {r.status_code} {r.text[:150]}", r.status_code, r.text[:2000])
    return finish_result(json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"]))


def call_openai(model, prompt, api_key):
    r = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt + JSON_ASK}],
            "response_format": {"type": "json_object"},
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"{model}: HTTP {r.status_code} {r.text[:150]}")
    return finish_result(json_from_text(r.json()["choices"][0]["message"]["content"]))


def call_anthropic(model, prompt, api_key):
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
        json={
            "model": model,
            "max_tokens": 800,
            "temperature": 0.3,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt + JSON_ASK}],
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"{model}: HTTP {r.status_code} {r.text[:150]}")
    text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
    return finish_result(json_from_text(text))


AI_CALLS = {"gemini": call_gemini, "openai": call_openai, "anthropic": call_anthropic}
AI_NAMES = {"gemini": "Gemini", "openai": "OpenAI", "anthropic": "Anthropic"}


def models_of(ai):
    """The models to try, best first: ai.models (a list) or, in older settings, primary_model then fallback_model."""
    m = ai.get("models")
    m = [m] if isinstance(m, str) else (m or [])
    out = []
    for x in list(m) or [ai.get("primary_model"), ai.get("fallback_model")]:
        x = str(x or "").strip()
        if x and x not in out:
            out.append(x)
    return out


def score_post(post, cfg, api_key, gemini=call_gemini):
    """First key: every model in turn (best first); when the last model failed too, the next key starts again from the first model.
    If everything failed, wait and do one more round."""
    ai, err = cfg["ai"], "unknown error"
    prompt = build_prompt(cfg["business_description"], post)
    for rnd in (1, 2):
        try:
            return keypool.run(models_of(ai), api_key, lambda model, key: gemini(model, prompt, key)), None
        except Exception as ex:  # noqa: BLE001
            err = str(ex)
        if rnd == 1:
            time.sleep(cfg["ai_retry_wait_seconds"])
    return None, err


def score_all(posts, cfg, api_key, gemini=call_gemini, log=None, deadline=None):
    """Score in small groups. Stop early if the AI keeps failing (quota/key problem).
    Returns (results, skipped) - skipped posts were never tried and can be retried next run."""
    size = max(1, int(cfg["ai"]["batch_size"]))
    delay = cfg["ai"]["batch_delay_seconds"]
    results, bad_groups = [], 0
    for i in range(0, len(posts), size):
        if deadline and time.monotonic() > deadline:
            print("  AI: time limit for this user reached; the rest waits for the next run.")
            if log:
                log("warn", "This run reached its time limit, so the remaining posts wait for the next run.")
            return results, posts[i:]
        chunk = posts[i:i + size]
        print(f"  AI: scoring posts {i + 1}-{i + len(chunk)} of {len(posts)}")
        if log:
            log("info", f"AI is scoring post(s) {i + 1}-{i + len(chunk)} of {len(posts)}...")
        with ThreadPoolExecutor(max_workers=size) as pool:
            outs = list(pool.map(lambda p: score_post(p, cfg, api_key, gemini), chunk))
        for p, (res, err) in zip(chunk, outs):
            if res is None:
                print(f"    AI failed on one post -> {err[:200]}")
                if log:
                    log("warn", f"The AI could not score \"{p['title'][:60]}\": {err[:120]}")
        results += [(p, res, err) for p, (res, err) in zip(chunk, outs)]
        bad_groups = bad_groups + 1 if all(res is None for res, _ in outs) else 0
        if bad_groups >= 2:
            print(f"  AI keeps failing ({outs[0][1][:120]}). Stopping early; the rest waits for the next run.")
            if log:
                log("warn", "The AI keeps failing, so the remaining posts wait for the next run.")
            return results, posts[i + size:]
        if i + size < len(posts):
            time.sleep(delay)
    return results, []


# ---------- outputs ----------
def telegram(token, chat_id, text, parse_mode=None):
    data = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
    if parse_mode:
        data["parse_mode"] = parse_mode
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30)
    return r.status_code == 200, r.text


def md_escape(s):  # Telegram legacy Markdown special chars
    return re.sub(r"([_*`\[])", r"\\\1", str(s or ""))


def send_lead(token, chat_id, post, res):
    md = (
        f"🎯 *New Lead — Score {res['score']}/10*\n\n"
        f"*Post:* {md_escape(post['title'])}\n\n"
        f"*Pain point:* {md_escape(res['pain_point'])}\n\n"
        f"🔗 [Open post]({post['link']})\n\n"
        f"*Suggested reply:*\n{md_escape(res['suggested_reply'])}"
    )
    ok, _ = telegram(token, chat_id, md, "Markdown")
    if ok:
        return True
    plain = (
        f"🎯 <b>New Lead — Score {res['score']}/10</b>\n\n"
        f"<b>Post:</b> {esc(post['title'])}\n\n<b>Pain point:</b> {esc(res['pain_point'])}\n\n"
        f"<b>Link:</b> {esc(post['link'])}\n\n<b>Suggested reply:</b>\n{esc(res['suggested_reply'])}"
    )
    return telegram(token, chat_id, plain, "HTML")[0]


def lead_text(post, res):
    return (
        f"🎯 New Lead — Score {res['score']}/10\n\n"
        f"Post: {post['title']}\n\n"
        f"Pain point: {res['pain_point']}\n\n"
        f"Link: {post['link']}\n\n"
        f"Suggested reply:\n{res['suggested_reply']}"
    )


def html_to_text(t):
    """The error messages are written for Telegram HTML; Discord and Slack get plain text."""
    return html.unescape(re.sub(r"</?[a-z][^>]*>", "", str(t)))


LAST_WEBHOOK_FAIL = {}  # webhook url -> (status code, reply text) of its latest failed send (kept in memory only)


def webhook_text(channel, url, text):
    """Post plain text to a Discord or Slack incoming webhook. Returns True/False, never raises."""
    if channel == "discord":
        body = {"content": text[:1900], "allowed_mentions": {"parse": []}}  # no @everyone pings from post titles
    else:
        body = {"text": text[:3500].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")}
    try:
        r = requests.post(url, json=body, timeout=30)
    except requests.RequestException:
        LAST_WEBHOOK_FAIL[url] = (None, "")  # a network problem says nothing about the webhook itself
        return False
    if r.status_code in (200, 204):
        LAST_WEBHOOK_FAIL.pop(url, None)
        return True
    LAST_WEBHOOK_FAIL[url] = (r.status_code, r.text[:200])
    return False


# Slack replies that clearly mean "this webhook will never work again" (deleted webhook, uninstalled app, gone channel)
SLACK_DEAD = {"no_service", "channel_is_archived", "channel_not_found", "invalid_token"}


def webhook_is_dead(channel, url):
    """True only when the latest failed send to this webhook clearly says it is gone. Timeouts and outages are never 'dead'."""
    status, body = LAST_WEBHOOK_FAIL.get(url, (None, ""))
    if channel == "slack":
        return status in (403, 404, 410) and body.strip() in SLACK_DEAD
    return channel == "discord" and status == 404


def check_destination(channel, dest, token):
    """Quiet health check of one alert place. Returns 'ok', 'dead' or 'unknown'.
    'dead' only for a clear answer (blocked bot, deleted Discord webhook). Timeouts, 429, 5xx and anything odd = 'unknown'
    (nobody is disconnected for a short outage). Slack has no quiet check, so it is only found out when a send fails."""
    try:
        if channel == "telegram":
            # 'typing' shows nothing in the chat history; a blocked bot gets 403 instead
            r = requests.post(f"https://api.telegram.org/bot{token}/sendChatAction",
                              data={"chat_id": dest, "action": "typing"}, timeout=20)
            if r.status_code == 200:
                return "ok"
            why = (r.json().get("description") or "").lower() if r.headers.get("content-type", "").startswith("application/json") else ""
            if (r.status_code == 403 and ("blocked" in why or "deactivated" in why)) or (r.status_code == 400 and "chat not found" in why):
                return "dead"
            return "unknown"
        if channel == "discord":
            r = requests.get(dest, timeout=20)  # reading a webhook with its token sends nothing
            return "ok" if r.status_code == 200 else "dead" if r.status_code == 404 else "unknown"
    except (requests.RequestException, ValueError):
        pass
    return "unknown"


def send_webhook(channel, url, post, res):
    return webhook_text(channel, url, lead_text(post, res))


def feed_error_text(failed):
    lines = "\n".join(f"- {esc(f['rss_url'])} : {esc(f['error'][:120])}" for f in failed)
    return (f"⚠️ Niche Radar: {len(failed)} feed(s) failed to load after a retry\n\n{lines}\n\n"
            "Check the URLs. The site may also be rate-limiting GitHub's servers. "
            "Feeds that loaded were still processed.")


def ai_error_text(failed, provider="Gemini"):
    lines = "\n".join(f"- {esc(p['title'][:90])}\n  {esc(p['link'])}" for p, _ in failed[:15])
    more = f"\n...and {len(failed) - 15} more." if len(failed) > 15 else ""
    return (f"⚠️ Niche Radar: {len(failed)} post(s) could not be scored because the AI models failed. "
            f"Open them yourself so no lead is lost:\n\n{lines}{more}\n\n"
            f"Last error: {esc(failed[0][1][:200])}\n\nCheck your {provider} key, quota and model names.")


def email_lead(post, res):
    host = os.getenv("SMTP_HOST")
    if not (host and os.getenv("EMAIL_TO")):
        return
    msg = EmailMessage()
    msg["From"] = os.getenv("EMAIL_FROM") or os.getenv("SMTP_USER")
    msg["To"] = os.getenv("EMAIL_TO")
    msg["Subject"] = f"New lead ({res['score']}/10): {post['title']}"
    msg.set_content(
        f"Score: {res['score']}/10\n\nPost: {post['title']}\nLink: {post['link']}\n\n"
        f"Pain point: {res['pain_point']}\n\nSuggested reply:\n{res['suggested_reply']}")
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        s.send_message(msg)


def sheet_lead(post, res):
    sheet_id, creds = os.getenv("GOOGLE_SHEET_ID"), os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not (sheet_id and creds):
        return
    import gspread
    gc = gspread.service_account_from_dict(json.loads(creds))
    ws = gc.open_by_key(sheet_id).sheet1
    ws.append_row([datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), res["score"],
                   post["title"], post["link"], res["pain_point"], res["suggested_reply"]])


# ---------- main run ----------
def run(cfg, dry_run=False, gemini=call_gemini):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    api_key = os.getenv("GEMINI_API_KEY")
    if not dry_run and not (token and chat and api_key):
        sys.exit("Missing secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY")

    feeds = parse_feed_lines(cfg["rss_urls"])
    posts, failed_feeds = fetch_all(feeds, cfg["feed_retry_wait_seconds"])
    print(f"Fetched {len(posts)} posts from {len(feeds) - len(failed_feeds)}/{len(feeds)} feeds")
    if failed_feeds and not dry_run:
        telegram(token, chat, feed_error_text(failed_feeds), "HTML")

    seen = load_seen()
    seen_set = set(seen)
    fresh, cap = [], int(cfg.get("max_posts_per_run", 10))
    for p in posts:  # keyword filter first, so only matching posts are remembered
        key = dedupe_key(p)
        if not key or key in seen_set or not matches_keywords(p, cfg["keywords"]):
            continue
        if len(fresh) >= cap:  # leave the rest for the next run
            continue
        seen_set.add(key)
        seen.append(key)
        fresh.append(p)
    print(f"{len(fresh)} new posts to score (max {cap} per run; the rest wait for the next run)")

    scored, skipped = [], []
    try:
        if fresh:
            scored, skipped = score_all(fresh, cfg, api_key, gemini)
    finally:
        skipped_keys = {dedupe_key(p) for p in skipped}
        seen = [k for k in seen if k not in skipped_keys]
        if not dry_run:
            save_seen(seen)

    failed_ai = [(p, err) for p, res, err in scored if res is None]
    sent = 0
    for p, res, err in scored:
        if res is None:
            continue
        print(f"  score {res['score']}")
        if res["score"] < cfg["min_score"]:
            continue
        if dry_run:
            print(f"    LEAD -> {p['link']}\n    {res['suggested_reply']}")
            continue
        send_lead(token, chat, p, res)
        sent += 1
        for extra in (email_lead, sheet_lead):  # optional outputs never block alerts
            try:
                extra(p, res)
            except Exception as ex:  # noqa: BLE001
                print(f"  optional output failed: {ex}")
    if failed_ai and not dry_run:
        telegram(token, chat, ai_error_text(failed_ai), "HTML")
    print(f"Done. {sent} lead(s) sent, {len(failed_ai)} AI failure(s).")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print leads, send nothing, remember nothing")
    ap.add_argument("--clear-seen", action="store_true", help="forget all seen posts first")
    ap.add_argument("--config", default=None)
    a = ap.parse_args()
    if a.clear_seen:
        save_seen([])
    run(load_config(a.config), dry_run=a.dry_run)
