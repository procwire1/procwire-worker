import plans


def test_blocked_and_cost():
    s = {"blocked": ["email"], "cost": {"radar": 2, "uptime": 0}}
    assert plans.blocked(s, "email") and not plans.blocked(s, "radar")
    assert plans.cost(s, "radar") == 2 and plans.cost(s, "uptime") == 0 and plans.cost(s, "new") == 1


def test_no_plan_read_limits_nothing():
    assert not plans.blocked(None, "email")
    assert plans.cost(None, "radar") == 1


def test_minutes_never_faster_than_the_plan():
    free, pro = {"min_minutes": 60}, {"min_minutes": 15}
    assert plans.minutes({"interval_hours": 1, "interval_minutes": 15}, free) == 60
    assert plans.minutes({"interval_hours": 1, "interval_minutes": 15}, pro) == 15
    assert plans.minutes({"interval_hours": 6}, pro) == 360
    assert plans.minutes({}, free, 30) == 60
    assert plans.minutes({"interval_hours": 3}, None) == 180
