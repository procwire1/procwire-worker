"""Multi-user worker: reads every user's Radar settings from Supabase and runs them."""
import datetime as dt
import os
import json
import re
import sys
import time
import uuid

import requests

import keypool
import plans
import radar

URL = os.getenv("SUPABASE_URL", "").rstrip("/") + "/rest/v1"
KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
H = {"apikey": KEY, "Content-Type": "application/json"}
if not KEY.startswith("sb_"):  # old-style JWT service_role key also needs the Authorization header
    H["Authorization"] = f"Bearer {KEY}"


SECRET_PATTERNS = re.compile(r"AIza[0-9A-Za-z_-]{20,}|sb_(?:secret|publishable)_[A-Za-z0-9_-]+|\b\d{8,10}:[A-Za-z0-9_-]{30,}"
                             r"|eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|github_pat_\w+|ghp_\w+|Bearer\s+\S+"
                             r"|sk-[A-Za-z0-9_-]{16,}"
                             r"|https://(?:discord(?:app)?\.com/api/webhooks|hooks\.slack\.com/services)/[^\s\"'<>)]+")


def redact(text):
    return SECRET_PATTERNS.sub("[hidden]", str(text))


def clean(o):
    """Hide secrets in every text value (nested lists/dicts too)."""
    if isinstance(o, str):
        return redact(o)
    if isinstance(o, list):
        return [clean(x) for x in o]
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    return o


def pack(items, shorten, limit=30):
    """Compact, expandable list of posts for the Logs page: title, link, feed and a short note."""
    out = [{"t": (i.get("title") or "(no title)")[:90], "u": i.get("link") or "", "f": shorten(i.get("feed") or ""),
            "n": (i.get("note") or "")[:140]} for i in items[:limit]]
    return {"items": out, "more": max(0, len(items) - limit)}


class UserLog:
    """Friendly progress lines for one user's run, saved in run_logs so the dashboard Logs page can show them live.
    verbose=True lines only show in the page's Detailed mode; detail is an expandable list of posts.
    Never printed to the GitHub log (keeps a public repo quiet), never contains secrets, never breaks a run."""

    def __init__(self, db, uid, kind):
        self.db, self.uid, self.kind, self.run_id = db, uid, kind, str(uuid.uuid4())
        self.errors = []

    def report(self):
        """One notification with this run's errors. Not repeated while the same one is still unread."""
        # these already have their own notification ("Run failed" / "Alert not sent")
        own = ("Run failed", "No AI key", "Alerts not delivered")
        found = [m for m in self.errors if not m.startswith(own) and "did not accept the message" not in m]
        self.errors = []
        if not found:
            return
        body = " | ".join(found[:3])[:460] + (f" (+{len(found) - 3} more)" if len(found) > 3 else "")
        title = "Problem in your radar run"
        try:
            old = self.db("GET", f"notifications?user_id=eq.{self.uid}&status=eq.unread&select=title,body&limit=50") or []
            if any(o.get("title") == title and o.get("body") == body for o in old):
                return
            self.db("POST", "notifications", json=[{"user_id": self.uid, "title": title, "body": body,
                                                    "action_id": "logs", "action_label": "View logs"}])
        except Exception:  # noqa: BLE001  a notification problem never breaks a run
            pass

    def __call__(self, level, msg, detail=None, verbose=False):
        if level == "error":
            self.errors.append(redact(msg)[:200])
        try:
            self.db("POST", "run_logs", headers={"Prefer": "return=minimal"},
                    json=[{"user_id": self.uid, "run_id": self.run_id, "kind": self.kind, "level": level,
                           "message": redact(msg)[:400], "detail": clean(detail) if detail else None, "detail_only": verbose}])
        except Exception:  # noqa: BLE001
            pass


KEY_COL = {"gemini": "gemini_key", "openai": "openai_key", "anthropic": "anthropic_key"}
DEST_COL = {"telegram": "telegram_chat_id", "discord": "discord_webhook", "slack": "slack_webhook"}
CHANNEL_NAME = {"telegram": "Telegram", "discord": "Discord", "slack": "Slack"}


def channel_of(u):
    """Where this user's alerts go (set in the dashboard, default Telegram)."""
    c = (u.get("config") or {}).get("alert_channel")
    return c if c in DEST_COL else "telegram"


def channels_of(u):
    """All chosen alert places that are connected (falls back to the old single setting)."""
    c = (u.get("config") or {}).get("alert_channels")
    c = [x for x in c if x in DEST_COL] if isinstance(c, list) else []
    return [x for x in (c or [channel_of(u)]) if u.get(DEST_COL[x])]


def providers_of(u):
    """AI models in order: the default first, then the backups."""
    p = (u.get("config") or {}).get("ai_providers")
    p = [x for x in p if x in KEY_COL] if isinstance(p, list) else []
    return p or [provider_of(u)]


class Cancelled(Exception):
    """The user pressed Cancel."""


def provider_of(u):
    """Which AI this user's radar uses (set in the dashboard, default Gemini)."""
    p = (u.get("config") or {}).get("ai_provider")
    return p if p in KEY_COL else "gemini"


SLACK_MIN = 10        # a scheduled run may start a few minutes late, so a user counts as "due" this much early
MANUAL_GAP_SECONDS = 120  # a manual run never overlaps a run that started less than this ago


def sb(method, path, headers=None, **kw):
    r = requests.request(method, f"{URL}/{path}", headers={**H, **(headers or {})}, timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.text else None


def load_secrets(db, user_ids):
    """Decrypted secrets (AI keys, webhooks, mailbox password, Telegram chat id) for these users, {user_id: row}.
    They live in Supabase Vault; only this service-key-only function can read them. Never log the result."""
    if not user_ids:
        return {}
    rows = db("POST", "rpc/worker_load_secrets", json={"p_user_ids": list(user_ids)}) or []
    return {s["user_id"]: s for s in rows}


def load_users(db):
    ua = db("GET", "user_automations?automation_id=eq.radar&enabled=eq.true&select=user_id,config,interval_hours,interval_minutes") or []
    if not ua:
        return []
    sec = load_secrets(db, [u["user_id"] for u in ua])
    return [{**u, **sec.get(u["user_id"], {})} for u in ua]


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def claim(db, uid, cutoff, now):
    """Take the right to run this user. Atomic in the database, so two runs can never both win."""
    db("POST", "automation_runs", headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
       json=[{"user_id": uid, "automation_id": "radar"}])
    got = db("PATCH", f"automation_runs?user_id=eq.{uid}&automation_id=eq.radar"
                      f"&or=(last_run_at.is.null,last_run_at.lte.{iso(cutoff)})",
             headers={"Prefer": "return=representation"},
             json={"last_run_at": iso(now), "last_finished_at": None, "last_summary": None})
    return bool(got)


DEAD_TEXT = {
    "telegram": ("Telegram disconnected", "Telegram says the bot was blocked or the chat is gone, so alerts cannot reach you. "
                 "Open Telegram, start the bot again, then connect Telegram again in Settings > Integrations."),
    "discord": ("Discord disconnected", "Discord says this webhook no longer exists (the webhook, channel or server was deleted). "
                "Connect Discord again in Settings > Integrations."),
    "slack": ("Slack disconnected", "Slack says this webhook no longer works (it was removed, the app was uninstalled or the channel was archived). "
              "Connect Slack again in Settings > Integrations."),
}


def drop_place(db, u, chan):
    """A place is clearly dead: show it as Not connected (empty it) and send ONE notification.
    Leads stay saved. The place is emptied first, so the same place is never reported twice."""
    uid = u["user_id"]
    db("POST", "rpc/worker_clear_secret", json={"p_user": uid, "p_kind": chan})
    u[DEST_COL[chan]] = None
    title, body = DEAD_TEXT[chan]
    try:
        db("POST", "notifications", json=[{"user_id": uid, "title": title, "body": body}])
    except Exception as ex:  # noqa: BLE001  the notification is a bonus; the disconnect already happened
        print(f"  user {uid[:8]} could not save the notification: {type(ex).__name__}")
    print(f"  user {uid[:8]}: {chan} is gone, marked as not connected")


def check_places(db, users, token, health):
    """Quiet check of every connected Telegram / Discord place, before any alert is sent.
    Only a clear 'dead' answer disconnects. A failed check never stops the run."""
    for u in users:
        for chan in ("telegram", "discord"):
            dest = u.get(DEST_COL[chan])
            if not dest or chan not in channels_of(u):
                continue
            try:
                if health(chan, dest, token) == "dead":
                    drop_place(db, u, chan)
            except Exception as ex:  # noqa: BLE001
                print(f"  user {u['user_id'][:8]} {chan} check failed: {type(ex).__name__}")


def run(base, token, shared_key, db=sb, gemini=radar.call_gemini, send=radar.send_lead,
        notify=radar.telegram, admin_chat=None, only_user=None, now=None, health=radar.check_destination):
    """only_user: run just that user right now (manual "Run now"). Otherwise run every user who is due."""
    now = now or dt.datetime.now(dt.timezone.utc)
    users = load_users(db)
    check_places(db, [u for u in users if not only_user or u["user_id"] == only_user], token, health)
    users = [u for u in users if channels_of(u)]  # needs somewhere to send alerts
    if only_user:
        users = [u for u in users if u["user_id"] == only_user]
    due, errors = [], []
    for u in users:
        u["plan"] = plans.status(db, u["user_id"])
        if not u["plan"]:  # not claimed, so the next run tries again
            errors.append(f"{u['user_id'][:8]}: plan limits not read")
            continue
        minutes = plans.minutes(u, u["plan"])
        cutoff = (now - dt.timedelta(seconds=MANUAL_GAP_SECONDS) if only_user
                  else now - dt.timedelta(minutes=minutes) + dt.timedelta(minutes=SLACK_MIN))
        try:
            if claim(db, u["user_id"], cutoff, now):
                due.append(u)
        except Exception as ex:  # noqa: BLE001
            errors.append(f"{u['user_id'][:8]}: {ex}")
            print(f"  user {u['user_id'][:8]} schedule check failed: {ex}")
    users = sorted(due, key=lambda u: (u.get("plan") or {}).get("plan") != "pro")  # priority runs: Pro first
    print(f"{len(users)} user(s) to run now")
    kind = "manual" if only_user else "scheduled"
    logs = {u["user_id"]: UserLog(db, u["user_id"], kind) for u in users}
    for u in users:
        logs[u["user_id"]]("info", "Run started (you asked for it)." if only_user else "Run started (scheduled).")

    def stop_if_cancelled(uid):
        try:
            row = (db("GET", f"automation_runs?user_id=eq.{uid}&automation_id=eq.radar&select=cancel_requested_at") or [{}])[0]
            at = dt.datetime.fromisoformat(row["cancel_requested_at"].replace("Z", "+00:00"))
        except Exception:  # noqa: BLE001  (no request, or could not check: keep going)
            return
        if dt.datetime.now(dt.timezone.utc) - at < dt.timedelta(minutes=20):
            raise Cancelled

    def finish(uid, summary):
        logs[uid].report()
        try:
            db("PATCH", f"automation_runs?user_id=eq.{uid}&automation_id=eq.radar",
               json={"last_finished_at": iso(dt.datetime.now(dt.timezone.utc)), "last_summary": summary[:200], "cancel_requested_at": None})
        except Exception as ex:  # noqa: BLE001
            print(f"  user {uid[:8]} could not save run summary: {ex}")
    max_feeds = int(base.get("max_feeds_per_user", 10))

    def feed_lines(u):  # a user's feeds, at most max_feeds (the first ones)
        return radar.parse_feed_lines(u["config"].get("rss_urls", []))[:min(max_feeds, (u.get("plan") or {}).get("feed_limit", max_feeds))]
    for u in users:
        limit = min(max_feeds, (u.get("plan") or {}).get("feed_limit", max_feeds))
        if len(radar.parse_feed_lines(u["config"].get("rss_urls", []))) > limit:
            logs[u["user_id"]]("warn", f"You have more than {limit} feeds. Only the first {limit} are checked; remove some to choose which.")
    # fetch every distinct feed once, even if many users watch it
    feeds, failed, watchers = {}, {}, {}
    for u in users:
        for f in feed_lines(u):
            feeds.setdefault(f["rss_url"], None)
            watchers.setdefault(f["rss_url"], []).append(logs[u["user_id"]])
    short = lambda url: re.sub(r"^https?://(www\.)?", "", url)[:70]  # noqa: E731
    fetch_deadline = time.monotonic() + int(base.get("max_fetch_seconds", 1200))
    for url in feeds:
        if time.monotonic() > fetch_deadline:      # too many slow feeds: the rest wait for the next run
            failed[url] = "skipped: reading feeds took too long this run"
            for w in watchers[url]:
                w("warn", f"Skipped feed {short(url)}: reading feeds took too long this run. It will be tried next run.")
            continue
        for attempt in (1, 2):
            try:
                feeds[url] = radar.fetch_feed({"rss_url": url, "feed_keywords": ""})
                print(f"  feed ok ({len(feeds[url])}): {url[:80]}")
                for w in watchers[url]:
                    w("ok", f"Read feed {short(url)}: {len(feeds[url])} posts.", None, True)
                break
            except Exception as ex:  # noqa: BLE001
                if attempt == 1:
                    for w in watchers[url]:
                        w("warn", f"Could not read feed {short(url)} ({str(ex)[:120]}). Trying once more.")
                    time.sleep(base["feed_retry_wait_seconds"])
                else:
                    failed[url] = str(ex)
                    print(f"  feed failed ({ex}): {url[:80]}")
                    for w in watchers[url]:
                        w("error", f"Could not read feed {short(url)}: {str(ex)[:120]}")
    if failed and admin_chat:
        notify(token, admin_chat, radar.feed_error_text([{"rss_url": k, "error": v} for k, v in failed.items()]), "HTML")

    cap = int(base.get("max_posts_per_run", 10))
    for u in users:
        uid, c = u["user_id"], u["config"]
        user_deadline = time.monotonic() + int(base.get("max_user_seconds", 900))   # this user's time for AI scoring
        chans = channels_of(u)
        where = " and ".join(CHANNEL_NAME[x] for x in chans)
        L = logs[uid]

        # chosen places that are not connected can never receive anything: count them as problems too
        wanted = c.get("alert_channels") if isinstance(c.get("alert_channels"), list) else []
        missing = [CHANNEL_NAME[x] for x in wanted if x in DEST_COL and not u.get(DEST_COL[x])]
        lost = {}  # place name -> alerts it did not accept
        gone = set()  # places that clearly answered "I no longer exist"

        def deliver(p, res, u=u, chans=chans, L=L, lost=lost, gone=gone):  # sent if at least one place accepted it
            ok = False
            for chan in chans:
                dest = u[DEST_COL[chan]]
                try:
                    sent = send(token, dest, p, res) if chan == "telegram" else radar.send_webhook(chan, dest, p, res)
                except Exception as ex:  # noqa: BLE001  one broken place must not stop the others
                    print(f"  send to {chan} failed: {type(ex).__name__}")
                    sent = False
                if sent is False and chan != "telegram" and radar.webhook_is_dead(chan, dest):
                    gone.add(chan)
                if sent is False:
                    lost[CHANNEL_NAME[chan]] = lost.get(CHANNEL_NAME[chan], 0) + 1
                    L("warn", f"{CHANNEL_NAME[chan]} did not accept: {p['title'][:90]}")
                else:
                    ok = True
            return ok

        def tell(text, u=u, chans=chans):  # warnings written for Telegram HTML; plain text for Discord / Slack
            for chan in chans:
                dest = u[DEST_COL[chan]]
                if chan == "telegram":
                    notify(token, dest, text, "HTML")
                else:
                    radar.webhook_text(chan, dest, radar.html_to_text(text))
        try:
            cfg = {**base,
                   "business_description": c.get("business_description", ""),
                   "keywords": c.get("keywords") or base.get("keywords", ""), "min_score": c.get("min_score", 7)}
            stop_if_cancelled(uid)
            seen = {r["key"] for r in db("GET", f"seen?user_id=eq.{uid}&select=key&order=created_at.desc&limit=5000") or []}
            fresh, skipped_seen, skipped_kw, deferred, read, matched = [], [], [], [], 0, 0
            for line in feed_lines(u):
                for p in feeds.get(line["rss_url"]) or []:
                    p = {**p, "feed_keywords": line["feed_keywords"], "feed": line["rss_url"]}
                    read += 1
                    k = radar.dedupe_key(p)
                    if not k:
                        continue
                    if k in seen:
                        skipped_seen.append(p)
                    elif not radar.matches_keywords(p, cfg["keywords"]):
                        skipped_kw.append(p)
                    else:
                        matched += 1
                        if len(fresh) < cap:
                            seen.add(k)
                            fresh.append(p)
                        else:
                            deferred.append(p)
            if skipped_seen:
                L("info", f"{len(skipped_seen)} post(s) skipped: already seen in an earlier run.", pack(skipped_seen, short), True)
            if skipped_kw:
                L("info", f"{len(skipped_kw)} post(s) skipped: none of your keywords matched ({cfg['keywords'][:80]}).",
                  pack(skipped_kw, short), True)
            if deferred:
                L("info", f"{len(deferred)} matching post(s) left for the next run (limit {cap} per run).", pack(deferred, short), True)
            summary = f"{read} post(s) read, {len(skipped_seen)} already seen, {len(skipped_kw)} no keyword match"
            if not fresh:
                L("ok", f"Finished: {summary}. Nothing new to check.")
                finish(uid, "No new posts")
                continue
            L("info", f"{matched} new post(s) match your keywords." + (f" Checking the first {cap} now." if matched > cap else ""))
            if plans.blocked(u.get("plan"), "radar"):
                L("warn", plans.BLOCKED_TEXT)
                finish(uid, "Not in your plan")
                continue
            chain = [(x, keypool.key_for(u.get(KEY_COL[x]), shared_key if x == "gemini" else None)) for x in providers_of(u)]
            chain = [(x, k) for x, k in chain if k]
            if not chain:
                name = radar.AI_NAMES[providers_of(u)[0]]
                L("error", f"No AI key found for {name}, so nothing was checked. Connect Gemini, OpenAI or Anthropic in Settings > Integrations and turn it on.")
                finish(uid, f"Failed: no {name} API key")
                continue
            st, shared = u.get("plan"), not u.get(KEY_COL["gemini"])
            price = plans.cost(st, "radar")
            if st and shared and price and any(x == "gemini" for x, _ in chain):
                left = plans.left(st, "ai") // price
                if not left:
                    chain = [(x, k) for x, k in chain if x != "gemini"]
                    if not chain:
                        L("warn", f"Your {st['ai_limit']} credits for this month are used up. They reset on {st['resets']}.")
                        finish(uid, "Monthly credits used up")
                        continue
                elif chain[0][0] == "gemini":
                    fresh = fresh[:left]
            scored, pending = [], fresh
            for n, (prov, key) in enumerate(chain):
                ai = {**base["ai"], "models": None, **(base.get("ai_models", {}).get(prov) or {})} if prov != "gemini" else base["ai"]
                batch, over = pending, []
                if prov == "gemini" and shared and price:  # also when Gemini is only the backup: never past the credits
                    n_left = plans.left(st, "ai") // price
                    batch, over = pending[:n_left], pending[n_left:]
                got, skipped = radar.score_all(batch, {**cfg, "ai": ai}, key, gemini if prov == "gemini" else radar.AI_CALLS[prov],
                                               log=lambda lv, m: (stop_if_cancelled(uid), L(lv, m, None, lv == "info")),
                                               deadline=user_deadline)
                skipped = list(skipped) + over
                scored += [x for x in got if x[1] is not None]
                if prov == "gemini" and shared:
                    plans.add_ai(db, uid, price * len([x for x in got if x[1] is not None]))
                failed = [x for x in got if x[1] is None]
                pending = [x[0] for x in failed] + skipped
                if not pending:
                    break
                if n + 1 < len(chain):
                    L("warn", f"{radar.AI_NAMES[prov]} failed, trying {radar.AI_NAMES[chain[n + 1][0]]}.")
            scored += failed
            stop_if_cancelled(uid)  # last chance: after this, alerts go out
            skip = {radar.dedupe_key(p) for p in skipped}
            ignore = {"Prefer": "resolution=ignore-duplicates,return=minimal"}
            db("POST", "seen", headers=ignore, json=[{"user_id": uid, "key": radar.dedupe_key(p)} for p in fresh
                                                      if radar.dedupe_key(p) not in skip])
            if skipped:
                L("warn", f"{len(skipped)} post(s) will be tried again next run.")
            rows, below = [], []
            for p, res, err in scored:
                if res is None:
                    continue
                if res["score"] < cfg["min_score"]:
                    below.append({**p, "note": f"Score {res['score']}/10. {res['pain_point']}"})
                    continue
                sent_ok = deliver(p, res)
                if sent_ok is False:
                    L("error", f"{where} did not accept the message for: {p['title'][:90]}")
                else:
                    L("ok", f"Score {res['score']}/10, sent to {where}: {p['title'][:90]}")
                rows.append({"user_id": uid, "automation_id": "radar", "title": p["title"], "link": p["link"],
                             "source_feed": p.get("feed"), "score": res["score"], "pain_point": res["pain_point"],
                             "reply": res["suggested_reply"]})
            if below:
                L("info", f"{len(below)} post(s) scored below your minimum ({cfg['min_score']}), so they were not sent.",
                  pack(below, short), True)
            if rows:
                db("POST", "leads?on_conflict=user_id,link", headers=ignore, json=rows)
            for chan in sorted(gone):  # one clear "disconnected" notice replaces the generic "Alert not sent" for that place
                drop_place(db, u, chan)
                lost.pop(CHANNEL_NAME[chan], None)
                L("warn", f"{CHANNEL_NAME[chan]} is no longer connected. Connect it again in Settings > Integrations.")
            if rows and (lost or missing):
                why = [f"{k}: {n} of {len(rows)} alert(s) failed" for k, n in lost.items()] + [f"{k}: not connected" for k in missing]
                body = ". ".join(why) + ". Your leads are saved in the dashboard. Check the connection in Settings > Integrations."
                L("error", f"Alerts not delivered. {body}")
                try:
                    db("POST", "notifications", json=[{"user_id": uid, "title": "Alert not sent", "body": body[:500],
                                                      "action_id": "logs", "action_label": "View logs"}])
                except Exception as ex:  # noqa: BLE001
                    print(f"  user {uid[:8]} could not save the notification: {type(ex).__name__}")
            bad = [(p, err) for p, res, err in scored if res is None]
            if bad:
                L("error", f"{len(bad)} post(s) could not be scored by the AI. Check your AI key and quota.")
                tell(radar.ai_error_text(bad, radar.AI_NAMES[prov]))
            print(f"  user {uid[:8]}: {len(fresh)} scored, {len(rows)} lead(s)")
            L("ok", f"Finished: {summary}, {len(fresh)} checked by AI, {len(rows)} sent as lead(s)."
                    + (f" {len(deferred)} left for the next run." if deferred else ""))
            finish(uid, f"{len(fresh)} new post(s) checked, {len(rows)} lead(s)")
        except Cancelled:
            L("warn", "Finished: cancelled by you. No alerts were sent.")
            finish(uid, "Cancelled by you")
        except Exception as ex:  # noqa: BLE001  one user's problem never stops the others
            print(f"  user {uid[:8]} failed: {ex}")
            L("error", f"Run failed: {ex}")
            finish(uid, f"Failed: {ex}")
    try:  # logs are kept for log_retention_days (default 7), then removed here
        days = int(base.get("log_retention_days", 7))
        db("DELETE", f"run_logs?created_at=lt.{iso(now - dt.timedelta(days=days))}")
    except Exception as ex:  # noqa: BLE001
        print(f"  could not clean old logs: {ex}")
    if errors:  # make the GitHub run turn red so it is noticed (usually: migration 003 not applied yet)
        raise RuntimeError("could not check the schedule for: " + "; ".join(errors))


if __name__ == "__main__":
    import logsafe
    logsafe.install()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not (URL.startswith("http") and KEY and token):
        sys.exit("Missing SUPABASE_URL, SUPABASE_SERVICE_KEY or TELEGRAM_BOT_TOKEN")
    only = (os.getenv("ONLY_USER_ID") or "").strip().lower() or None  # set by the "Run now" button
    if only and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", only):
        sys.exit("ONLY_USER_ID is not a valid user id")
    run(radar.load_config(), token, os.getenv("GEMINI_API_KEY"), admin_chat=os.getenv("ADMIN_CHAT_ID"), only_user=only)
