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
