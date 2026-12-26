"""Plan limits. If they cannot be read, the user is NOT run (never run anyone without limits); the next run tries again."""


def status(db, uid):
    for _ in (1, 2):
        try:
            s = db("POST", "rpc/plan_status", json={"p_user": uid})
            if isinstance(s, dict) and "plan" in s:
                return s
        except Exception as ex:  # noqa: BLE001
            print(f"plan limits not read: {type(ex).__name__}", flush=True)
    return None


def left(s, kind):
    return max(0, int(s[f"{kind}_limit"]) - int(s[f"{kind}_used"]))


def add_ai(db, uid, n):
    if n:
        try:
            db("POST", "rpc/add_ai_usage", json={"p_user": uid, "p_n": n})
        except Exception as ex:  # noqa: BLE001
            print(f"AI usage not saved: {type(ex).__name__}", flush=True)


def blocked(s, automation):
    """True when the plan does not let this automation run (Pro only, or too many switched on)."""
    return bool(s) and automation in (s.get("blocked") or [])


def minutes(user, s, wanted=None):
    """Minutes between scheduled runs: what the user chose, never faster than the plan allows."""
    wanted = wanted or user.get("interval_minutes") or (user.get("interval_hours") or 3) * 60
    return max(int(wanted), int((s or {}).get("min_minutes", 0)))


def cost(s, automation):
    """Credits one AI action of this automation costs (owner sets it in the admin site)."""
    return max(0, int((s or {}).get("cost", {}).get(automation, 1)))


BLOCKED_TEXT = "Not run: this automation is Pro only, or you have more automations on than your plan allows. See Settings > Billing."


def pro_first(users):
    """Priority runs: Pro users go first, the others keep their order. Each user carries its plan in u["plan"]."""
    return sorted(users, key=lambda u: (u.get("plan") or {}).get("plan") != "pro")
