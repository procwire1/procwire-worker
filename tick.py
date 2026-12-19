"""Entry point of the GitHub Actions worker (replaces `python worker.py`; worker.py still works on its own for Radar only).
Runs the automations in this order: Uptime Monitor (fast), Email Reply Agent, Niche Radar. Each one is isolated: if one crashes the
others still run, and the run turns red at the end so it is noticed.

Environment: SUPABASE_URL, SUPABASE_SERVICE_KEY (always); TELEGRAM_BOT_TOKEN (Telegram alerts, and Radar needs it);
GEMINI_API_KEY (optional shared key; can hold several keys separated by commas, they are used in turn); ADMIN_CHAT_ID (optional); ONLY_USER_ID and ONLY_AUTOMATION (set by the dashboard "Run now").
"""
import os
import re
import sys

import keypool
import logsafe
import radar
import worker
import worker_email
import worker_uptime

ORDER = ("uptime", "email", "radar")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def parse_env(env):
    """Returns (only_user, only_automation). Exits with a clear message on a bad value."""
    only = (env.get("ONLY_USER_ID") or "").strip().lower() or None
    if only and not UUID.fullmatch(only):
        sys.exit("ONLY_USER_ID is not a valid user id")
    auto = (env.get("ONLY_AUTOMATION") or "").strip().lower() or None
    if auto and auto not in ORDER:
        sys.exit(f"ONLY_AUTOMATION must be one of: {', '.join(ORDER)} (or empty)")
    return only, auto


def tell_owner(token, admin_chat, send=None):
    """If a shared Gemini key was rejected or used up its daily quota during this run, send the owner one short Telegram message."""
    found = keypool.problems()
    if not (found and token and admin_chat):
        return
    try:
        (send or radar.telegram)(token, admin_chat, "Procwire: Gemini key problem\n" + "\n".join("- " + p for p in found))
    except Exception as ex:  # noqa: BLE001  an alert must never break the run
        print(f"could not tell the owner: {type(ex).__name__}")


def report_keys(report=None):
    """Hand the state of the owner's shared Gemini keys (by position, never the key) to the database for the admin page."""
    rows = keypool.snapshot()
    if not rows:
        return
    try:
        (report or (lambda r: worker.sb("POST", "rpc/worker_report_gemini", json={"p_rows": r})))(rows)
    except Exception as ex:  # noqa: BLE001  reporting must never break the run
        print(f"could not save the key status: {type(ex).__name__}")


def run_all(env, runners=None, base=None, report=None):
    """Run the chosen automations. Returns the list of automations that failed."""
    only, auto = parse_env(env)
    token = env.get("TELEGRAM_BOT_TOKEN") or None
    shared = env.get("GEMINI_API_KEY") or None   # one key, or several separated by commas / new lines
    keypool.register_shared(shared)
    base = base if base is not None else radar.load_config()
    runners = runners or {
        "uptime": lambda: worker_uptime.run(base, token, only_user=only),
        "email": lambda: worker_email.run(base, token, shared, only_user=only),
        "radar": lambda: worker.run(base, token, shared, admin_chat=env.get("ADMIN_CHAT_ID"), only_user=only),
    }
    failed = []
    for name in ORDER:
        if auto and name != auto:
            continue
        try:
            if name == "radar" and not token:
                raise RuntimeError("Radar needs TELEGRAM_BOT_TOKEN (missing)")
            print(f"== {name} ==")
            runners[name]()
        except Exception as ex:  # noqa: BLE001  one automation failing never stops the others
            failed.append(name)
            print(f"{name} failed: {type(ex).__name__}: {worker.redact(ex)}")
    tell_owner(token, env.get("ADMIN_CHAT_ID"))
    report_keys(report)
    return failed


def main(env=None):
    logsafe.install()   # the GitHub run log may be public: no addresses, host names, full user ids or emails in it
    env = os.environ if env is None else env
    if not (worker.URL.startswith("http") and worker.KEY):
        sys.exit("Missing SUPABASE_URL or SUPABASE_SERVICE_KEY")
    failed = run_all(env)
    if failed:
        sys.exit(f"These automations failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
