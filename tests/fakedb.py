"""A tiny in-memory stand-in for the Supabase REST API, enough for worker_uptime / worker_email tests.
Understands: eq. is.null in.(..) gte. gt. lt. lte. filters, or=(a,b), select, order, limit, offset, on_conflict (merge)."""
import re
from urllib.parse import unquote

PK = {"uptime_state": ("user_id", "site_url"), "email_seen": ("user_id", "key"), "automation_runs": ("user_id", "automation_id")}
SKIP = {"select", "order", "limit", "offset", "on_conflict"}


ROOMY = {"plan": "free", "ai_limit": 10**9, "ai_used": 0, "reply_limit": 10**9, "reply_used": 0,
         "feed_limit": 50, "site_limit": 50, "min_minutes": 0, "blocked": [], "cost": {}}


def _one(row, col, expr):
    v = row.get(col)
    op, _, val = expr.partition(".")
    if op == "is":
        return v is None if val == "null" else v is not None
    if op == "in":
        return str(v) in [x.strip() for x in val.strip("()").split(",")]
    if v is None:
        return False
    v = str(v).lower() if isinstance(v, bool) else str(v)
    return {"eq": v == val, "gte": v >= val, "gt": v > val, "lt": v < val, "lte": v <= val}[op]


def _split_top(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


class FakeDB:
    def __init__(self, **tables):
        self.t = {k: list(v) for k, v in tables.items()}
        self.calls = []
        self._id = 0

    def rows(self, name):
        return self.t.setdefault(name, [])

    def _match(self, name, query):
        conds = []
        for part in re.split(r"&", query):
            if not part or "=" not in part:
                continue
            k, _, v = part.partition("=")
            if k in SKIP:
                continue
            v = unquote(v)
            if k == "or":
                alts = [a.partition(".") for a in _split_top(v[1:-1])]
                conds.append(lambda r, alts=alts: any(_one(r, c, e) for c, _, e in alts))
            else:
                conds.append(lambda r, k=k, v=v: _one(r, k, v))
        return [r for r in self.rows(name) if all(c(r) for c in conds)]

    def __call__(self, method, path, headers=None, json=None, **kw):
        name, _, query = path.partition("?")
        self.calls.append((method, path))
        if name == "rpc/worker_load_secrets":   # stand-in for the Vault function: same rows the old select returned
            return [dict(r) for r in self.rows("user_secrets") if str(r.get("user_id")) in [str(x) for x in json["p_user_ids"]]]
        if name == "rpc/plan_status":   # a roomy plan, so tests that are not about limits are not limited
            return dict(ROOMY)
        if name == "rpc/add_ai_usage":
            return None
        if name == "rpc/worker_clear_secret":
            col = {"telegram": "telegram_chat_id", "discord": "discord_webhook", "slack": "slack_webhook"}[json["p_kind"]]
            for r in self.rows("user_secrets"):
                if str(r.get("user_id")) == str(json["p_user"]):
                    r[col] = None
            return None
        if method == "GET":
            out = [dict(r) for r in self._match(name, query)]
            m = re.search(r"order=(\w+)\.(asc|desc)", query)
            if m:
                out.sort(key=lambda r: str(r.get(m.group(1))), reverse=m.group(2) == "desc")
            off = int((re.search(r"offset=(\d+)", query) or [0, 0])[1])
            lim = re.search(r"limit=(\d+)", query)
            return out[off: off + int(lim.group(1))] if lim else out[off:]
        if method == "POST":
            prefer = (headers or {}).get("Prefer", "")
            for row in json:
                row = dict(row)
                keys = PK.get(name)
                existing = next((r for r in self.rows(name) if keys and all(r.get(k) == row.get(k) for k in keys)), None)
                if existing is not None:
                    if "merge-duplicates" in prefer:
                        existing.update(row)
                    continue
                if name not in PK:
                    self._id += 1
                    row.setdefault("id", self._id)
                self.rows(name).append(row)
            return None
        if method == "PATCH":
            hit = self._match(name, query)
            for r in hit:
                r.update(json)
            return [dict(r) for r in hit] if "return=representation" in (headers or {}).get("Prefer", "") else None
        if method == "DELETE":
            gone = self._match(name, query)
            self.t[name] = [r for r in self.rows(name) if r not in gone]
            return None
        raise AssertionError(method)
