"""Uptime Monitor module (automation id 'uptime'). Port of the user's single-user monitor to the multi-user platform.
Per user: reads config {sites, interval_minutes, retries, retry_delay, timeout, alert_channels}, checks every site, stores what it
measured (uptime_state / uptime_checks / uptime_incidents) and alerts when a site goes down and when it is back."""
import plans
import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import worker
import worker_common as wc

AUTO = "uptime"
DEFAULTS = {"timeout": 10, "retries": 2, "retry_delay": 3}
MAX_PARALLEL = 8


def _num(v, default, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return default
    return min(hi, max(lo, v))


def interval_minutes(config):
    return int(_num(config.get("interval_minutes"), 30, 15, 1440))


def settings(config):
    return {"timeout": _num(config.get("timeout"), DEFAULTS["timeout"], 1, 60),
            "retries": int(_num(config.get("retries"), DEFAULTS["retries"], 0, 5)),
            "retry_delay": _num(config.get("retry_delay"), DEFAULTS["retry_delay"], 0, 30)}


def normalize_sites(config, cap):
    """Valid sites (max `cap`, duplicates dropped) plus a list of problems to show in the log."""
    st, sites, problems, seen = settings(config), [], [], set()
    for item in config.get("sites") or []:
        if isinstance(item, str):
            item = {"url": item}
        url = str(item.get("url") or "").strip() if isinstance(item, dict) else ""
        if not url.startswith(("http://", "https://")):
            problems.append(f"Skipped a site without a valid address: {url[:80] or '(empty)'}")
            continue
        if url in seen:
            continue
        seen.add(url)
        if len(sites) >= cap:
            problems.append(f"Skipped {url[:80]}: only {cap} sites are checked per account.")
            continue
        exp = item.get("expected_status")
        exp = [exp] if isinstance(exp, int) and not isinstance(exp, bool) else exp
        exp = [c for c in exp if isinstance(c, int) and not isinstance(c, bool)] if isinstance(exp, list) else None
        sites.append({"url": url, "name": str(item.get("name") or url)[:100],
                      "timeout": _num(item.get("timeout"), st["timeout"], 1, 60), "expected_status": exp or None})
    return sites, problems


def check_site(site, retries, retry_delay, sleep=time.sleep, get=wc.safe_get):
    """Same retry rules and wording as the original monitor. Returns (is_up, error_message, status_code, response_ms)."""
    name, expected = site["name"], site["expected_status"]
    last_error, code, ms = None, None, None
    for attempt in range(1 + retries):
        try:
            code, ms = get(site["url"], site["timeout"])
            if (code in expected) if expected else code < 400:
                return True, None, code, ms
            last_error = f"Website issue detected: {name} returned {code}"
        except wc.UnsafeURL as e:
            return False, f"Blocked: {name} - {e}", None, None      # no point in retrying
        # SSLError is a kind of ConnectionError, so it has to be caught first.
        except requests.exceptions.SSLError:
            code, ms = None, None
            last_error = f"SSL certificate error for {name} — certificate may be expired or invalid"
        except requests.exceptions.Timeout:
            code, ms = None, None
            last_error = f"Timeout detected for {name}"
        except requests.exceptions.ConnectionError:
            code, ms = None, None
            last_error = f"Connection error for {name}"
        except Exception as e:  # noqa: BLE001
            code, ms = None, None
            last_error = f"Unexpected error for {name}: {type(e).__name__}"
        if attempt < retries:
            sleep(retry_delay)
    return False, last_error, code, ms


def _alert_text(status, site, error):
    return f"🚨 Website DOWN: {error}" if status == "down" else f"✅ Incident Resolved: {site['name']} is back online."


def run(base, token, db=worker.sb, send=wc.send_text, get=wc.safe_get, only_user=None, now=None, sleep=time.sleep):
    """only_user: run just that user right now (manual "Run now"). Otherwise run every user who is due."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cfg = (base.get("uptime") or {}) if isinstance(base, dict) else {}
    cap = int(cfg.get("max_sites", 20))
    users = [u for u in wc.load_users(db, AUTO) if not only_user or u["user_id"] == only_user]
    due, errors = [], []
    for u in users:
        u["plan"] = plans.status(db, u["user_id"])
        if not u["plan"]:  # not claimed, so the next run tries again
            errors.append(f"{u['user_id'][:8]}: plan limits not read")
            continue
        try:
            if wc.claim(db, u["user_id"], AUTO, wc.cutoff_for(now, plans.minutes(u, u["plan"], interval_minutes(u["config"])), only_user), now):
                due.append(u)
        except Exception as ex:  # noqa: BLE001
            errors.append(f"{u['user_id'][:8]}: {ex}")
            print(f"  user {u['user_id'][:8]} schedule check failed: {ex}")
    due = plans.pro_first(due)
    print(f"uptime: {len(due)} user(s) to run now")
    for u in due:
        _run_user(db, u, token, send, get, cap, only_user, now, sleep)
    try:  # check history is kept for check_retention_days (default 30), then removed here
        days = int(cfg.get("check_retention_days", 30))
        db("DELETE", f"uptime_checks?checked_at=lt.{wc.iso(now - dt.timedelta(days=days))}")
    except Exception as ex:  # noqa: BLE001
        print(f"  could not clean old uptime checks: {type(ex).__name__}")
    if errors:
        raise RuntimeError("could not check the schedule for: " + "; ".join(errors))


def _run_user(db, u, token, send, get, cap, manual, now, sleep):
    uid, config = u["user_id"], u["config"]
    redact = wc.make_redactor(u)
    L = wc.ModuleLog(db, uid, AUTO, "manual" if manual else "scheduled", redact)
    L("info", "Run started (you asked for it)." if manual else "Run started (scheduled).")
    try:
        wc.stop_if_cancelled(db, uid, AUTO)
        st = u["plan"]
        if plans.blocked(st, AUTO):
            L("warn", plans.BLOCKED_TEXT)
            wc.finish(db, uid, AUTO, "Not in your plan")
            return
        sites, problems = normalize_sites(config, min(cap, st["site_limit"]) if st else cap)
        for p in problems:
            L("warn", p)
        if not sites:
            L("warn", "No sites to check. Add a site on the Sites page.")
            _forget_removed(db, uid, set(), now)
            wc.finish(db, uid, AUTO, "No sites to check")
            return
        st = settings(config)
        with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(sites))) as pool:
            results = list(pool.map(lambda s: check_site(s, st["retries"], st["retry_delay"], sleep, get), sites))
        wc.stop_if_cancelled(db, uid, AUTO)  # the checks themselves cannot be interrupted; stop before anything is saved or sent
        state = {r["site_url"]: r for r in db("GET", f"uptime_state?user_id=eq.{uid}&select=*") or []}
        opened = {r["site_url"] for r in db("GET", f"uptime_incidents?user_id=eq.{uid}&ended_at=is.null&select=site_url") or []}
        chans = worker.channels_of(u)
        up_n = down_n = 0
        for site, (is_up, error, code, ms) in zip(sites, results):
            wc.stop_if_cancelled(db, uid, AUTO)  # between sites: no more saving or alerts after Cancel
            url, name = site["url"], site["name"]
            status = "up" if is_up else "down"
            prev = state.get(url)
            alerted = prev["alerted_status"] if prev else "up"
            changed = (prev["status"] != status) if prev else (status == "down")
            since = prev["since"] if prev and prev["status"] == status and prev.get("since") else wc.iso(now)
            up_n += is_up
            down_n += not is_up
            if is_up:
                L("ok", f"{name} is up" + (f" ({ms} ms)." if ms is not None else "."), None, True)
            else:
                L("error", error)
            db("POST", "uptime_checks", headers={"Prefer": "return=minimal"},
               json=[{"user_id": uid, "site_url": url, "checked_at": wc.iso(now), "up": is_up, "status_code": code,
                      "response_ms": ms, "error": redact(error)[:300] if error else None}])
            if not is_up and url not in opened:
                db("POST", "uptime_incidents", headers={"Prefer": "return=minimal"},
                   json=[{"user_id": uid, "site_url": url, "name": name, "started_at": wc.iso(now),
                          "error": redact(error)[:300]}])
            if is_up and url in opened:
                db("PATCH", f"uptime_incidents?user_id=eq.{uid}&site_url=eq.{wc.q(url)}&ended_at=is.null",
                   json={"ended_at": wc.iso(now)})
            if changed:
                wc.notify(db, uid, f"Site down: {name}" if not is_up else f"Back online: {name}",
                          redact(error) if error else "Your site is responding again.", "uptime-overview", "View sites")
            # What the user has been TOLD: only moves when an alert was delivered (or when there is nowhere to send it).
            need = "down" if (status == "down" and alerted == "up") else "up" if (status == "up" and alerted == "down") else None
            if need:
                if not chans:
                    alerted = status
                else:
                    delivered, tried, names = send(u, token, redact(_alert_text(status, site, error)))
                    where = " and ".join(names)
                    if delivered:
                        alerted = status
                        L("ok", f"{'Down' if need == 'down' else 'Recovered'} alert sent to {where}: {name}")
                    else:
                        L("warn", f"Alert not delivered to {where} for {name}. It will be tried again on the next check. "
                                  "Check the connection in Settings > Integrations.")
            db("POST", "uptime_state?on_conflict=user_id,site_url", headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
               json=[{"user_id": uid, "site_url": url, "name": name, "status": status, "alerted_status": alerted,
                      "since": since, "last_checked_at": wc.iso(now), "last_status_code": code, "last_response_ms": ms,
                      "last_error": redact(error)[:300] if error else None}])
        _forget_removed(db, uid, {s["url"] for s in sites}, now, state)
        L("ok", f"Finished: {len(sites)} site(s) checked, {up_n} up, {down_n} down.")
        wc.finish(db, uid, AUTO, f"{len(sites)} site(s) checked, {up_n} up, {down_n} down")
    except wc.Cancelled:
        L("warn", "Finished: cancelled by you. Sites not handled yet were skipped and no more alerts were sent.")
        wc.finish(db, uid, AUTO, "Cancelled by you")
    except Exception as ex:  # noqa: BLE001  one user's problem never stops the others
        print(f"  user {uid[:8]} uptime failed: {type(ex).__name__}")
        L("error", f"Run failed: {ex}")
        wc.finish(db, uid, AUTO, f"Failed: {redact(ex)}")


def _forget_removed(db, uid, keep, now, state=None):
    """Sites that are no longer in the settings disappear from the live status (history stays). Their open incidents are closed."""
    try:
        if state is None:
            state = {r["site_url"]: r for r in db("GET", f"uptime_state?user_id=eq.{uid}&select=site_url") or []}
        for url in state:
            if url not in keep:
                db("DELETE", f"uptime_state?user_id=eq.{uid}&site_url=eq.{wc.q(url)}")
                db("PATCH", f"uptime_incidents?user_id=eq.{uid}&site_url=eq.{wc.q(url)}&ended_at=is.null",
                   json={"ended_at": wc.iso(now)})
    except Exception as ex:  # noqa: BLE001
        print(f"  user {uid[:8]} could not tidy removed sites: {type(ex).__name__}")
