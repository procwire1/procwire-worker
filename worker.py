"""Multi-user worker: reads every user's Radar settings from Supabase and runs them."""
import datetime as dt
import os
import re
import sys
import time

import requests

import radar

URL = os.getenv("SUPABASE_URL", "").rstrip("/") + "/rest/v1"
KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
H = {"apikey": KEY, "Content-Type": "application/json"}
if not KEY.startswith("sb_"):  # old-style JWT service_role key also needs the Authorization header
    H["Authorization"] = f"Bearer {KEY}"


SLACK_MIN = 10        # a scheduled run may start a few minutes late, so a user counts as "due" this much early
MANUAL_GAP_SECONDS = 120  # a manual run never overlaps a run that started less than this ago


def sb(method, path, headers=None, **kw):
    r = requests.request(method, f"{URL}/{path}", headers={**H, **(headers or {})}, timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.text else None


def load_users(db):
    ua = db("GET", "user_automations?automation_id=eq.radar&enabled=eq.true&select=user_id,config,interval_hours") or []
    if not ua:
        return []
    ids = ",".join(u["user_id"] for u in ua)
    sec = {s["user_id"]: s for s in db("GET", f"user_secrets?user_id=in.({ids})&select=*") or []}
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


def run(base, token, shared_key, db=sb, gemini=radar.call_gemini, send=radar.send_lead,
        notify=radar.telegram, admin_chat=None, only_user=None, now=None):
    """only_user: run just that user right now (manual "Run now"). Otherwise run every user who is due."""
    now = now or dt.datetime.now(dt.timezone.utc)
    users = [u for u in load_users(db) if u.get("telegram_chat_id")]
    if only_user:
        users = [u for u in users if u["user_id"] == only_user]
    due, errors = [], []
    for u in users:
        hours = u.get("interval_hours") or 3
        cutoff = (now - dt.timedelta(seconds=MANUAL_GAP_SECONDS) if only_user
                  else now - dt.timedelta(hours=hours) + dt.timedelta(minutes=SLACK_MIN))
        try:
            if claim(db, u["user_id"], cutoff, now):
                due.append(u)
        except Exception as ex:  # noqa: BLE001
            errors.append(f"{u['user_id'][:8]}: {ex}")
            print(f"  user {u['user_id'][:8]} schedule check failed: {ex}")
    users = due
    print(f"{len(users)} user(s) to run now")

    def finish(uid, summary):
        try:
            db("PATCH", f"automation_runs?user_id=eq.{uid}&automation_id=eq.radar",
               json={"last_finished_at": iso(dt.datetime.now(dt.timezone.utc)), "last_summary": summary[:200]})
        except Exception as ex:  # noqa: BLE001
            print(f"  user {uid[:8]} could not save run summary: {ex}")
    # fetch every distinct feed once, even if many users watch it
    feeds, failed = {}, {}
    for u in users:
        for f in radar.parse_feed_lines(u["config"].get("rss_urls", [])):
            feeds.setdefault(f["rss_url"], None)
    for url in feeds:
        for attempt in (1, 2):
            try:
                feeds[url] = radar.fetch_feed({"rss_url": url, "feed_keywords": ""})
                print(f"  feed ok ({len(feeds[url])}): {url[:80]}")
                break
            except Exception as ex:  # noqa: BLE001
                if attempt == 1:
                    time.sleep(base["feed_retry_wait_seconds"])
                else:
                    failed[url] = str(ex)
                    print(f"  feed failed ({ex}): {url[:80]}")
    if failed and admin_chat:
        notify(token, admin_chat, radar.feed_error_text([{"rss_url": k, "error": v} for k, v in failed.items()]), "HTML")

    cap = int(base.get("max_posts_per_run", 10))
    for u in users:
        uid, c, chat = u["user_id"], u["config"], u["telegram_chat_id"]
        try:
            cfg = {**base, "ai": dict(base["ai"]), "business_description": c.get("business_description", ""),
                   "keywords": c.get("keywords") or base.get("keywords", ""), "min_score": c.get("min_score", 7)}
            seen = {r["key"] for r in db("GET", f"seen?user_id=eq.{uid}&select=key&order=created_at.desc&limit=5000") or []}
            fresh = []
            for line in radar.parse_feed_lines(c.get("rss_urls", [])):
                for p in feeds.get(line["rss_url"]) or []:
                    p = {**p, "feed_keywords": line["feed_keywords"]}
                    k = radar.dedupe_key(p)
                    if k and k not in seen and radar.matches_keywords(p, cfg["keywords"]) and len(fresh) < cap:
                        seen.add(k)
                        fresh.append(p)
            if not fresh:
                finish(uid, "No new posts")
                continue
            scored, skipped = radar.score_all(fresh, cfg, u.get("gemini_key") or shared_key, gemini)
            skip = {radar.dedupe_key(p) for p in skipped}
            ignore = {"Prefer": "resolution=ignore-duplicates,return=minimal"}
            db("POST", "seen", headers=ignore, json=[{"user_id": uid, "key": radar.dedupe_key(p)} for p in fresh
                                                      if radar.dedupe_key(p) not in skip])
            rows = []
            for p, res, err in scored:
                if res and res["score"] >= cfg["min_score"]:
                    send(token, chat, p, res)
                    rows.append({"user_id": uid, "automation_id": "radar", "title": p["title"], "link": p["link"],
                                 "score": res["score"], "pain_point": res["pain_point"], "reply": res["suggested_reply"]})
            if rows:
                db("POST", "leads?on_conflict=user_id,link", headers=ignore, json=rows)
            bad = [(p, err) for p, res, err in scored if res is None]
            if bad:
                notify(token, chat, radar.ai_error_text(bad), "HTML")
            print(f"  user {uid[:8]}: {len(fresh)} scored, {len(rows)} lead(s)")
            finish(uid, f"{len(fresh)} new post(s) checked, {len(rows)} lead(s)")
        except Exception as ex:  # noqa: BLE001  one user's problem never stops the others
            print(f"  user {uid[:8]} failed: {ex}")
            finish(uid, f"Failed: {ex}")
    if errors:  # make the GitHub run turn red so it is noticed (usually: migration 003 not applied yet)
        raise RuntimeError("could not check the schedule for: " + "; ".join(errors))


if __name__ == "__main__":
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not (URL.startswith("http") and KEY and token):
        sys.exit("Missing SUPABASE_URL, SUPABASE_SERVICE_KEY or TELEGRAM_BOT_TOKEN")
    only = (os.getenv("ONLY_USER_ID") or "").strip().lower() or None  # set by the "Run now" button
    if only and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", only):
        sys.exit("ONLY_USER_ID is not a valid user id")
    run(radar.load_config(), token, os.getenv("GEMINI_API_KEY"), admin_chat=os.getenv("ADMIN_CHAT_ID"), only_user=only)
