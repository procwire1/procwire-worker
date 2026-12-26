"""Plan limits. If they cannot be read (e.g. migration 023 not applied) nothing is limited."""


def status(db, uid):
    try:
        s = db("POST", "rpc/plan_status", {"p_user": uid})
        return s if isinstance(s, dict) and "plan" in s else None
    except Exception as ex:  # noqa: BLE001
        print(f"plan limits not read: {type(ex).__name__}", flush=True)
        return None


def left(s, kind):
    return max(0, int(s[f"{kind}_limit"]) - int(s[f"{kind}_used"]))


def add_ai(db, uid, n):
    if n:
        try:
            db("POST", "rpc/add_ai_usage", {"p_user": uid, "p_n": n})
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


def pro_first(db, users):
    """Priority runs: Pro users go first, the others keep their order."""
    return sorted(users, key=lambda u: (status(db, u["user_id"]) or {}).get("plan") != "pro")
