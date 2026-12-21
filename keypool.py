"""The owner's pool of Gemini keys. Order of use: the best model is tried on every key in turn (any error -> next key);
when that model failed on every key, the next model is tried on every key, and so on. run(models, keys, fn) does this.
A rejected key (invalid, expired, disabled) is skipped for the rest of the run; with several keys a key/model that is rate limited
rests for a short time (a daily quota: for the run). A model Google no longer has (404) is skipped for the run.
Users bring ONE key per provider (key_for): only the owner's shared key can be a list.
The state lives in memory for one run. No key is ever printed or stored here (keys are only compared by a short hash)."""
import hashlib
import math
import re
import threading
import time

MAX_KEYS = 10
MINUTE_COOLDOWN = 20          # seconds, when Google gives no hint (the Radar waits 30 s before its second round)
LONG_COOLDOWN = 6 * 3600      # daily quota: skip that key for that model for the rest of the run

_lock = threading.RLock()
_dead = {}        # fingerprint -> why (rejected keys)
_cool = {}        # (fingerprint, model) -> monotonic time until which the key is skipped for that model
_sticky = {}      # (fingerprints, model) -> index of the key that worked last
_gone = set()     # models Google no longer has (404): not tried again in this run
_shared = set()   # fingerprints of the owner's shared keys (only these are reported to the owner)
_events = {}      # fingerprint + kind -> text for the owner
_slot = {}        # fingerprint -> position (1, 2, ...) of the owner's shared key in the list; keys are only ever shown by position
_used = {}        # fingerprint -> successful calls in this run (shared keys only)
_hits = {}        # fingerprint -> rate limit / quota hits in this run (shared keys only)
_daily = {}       # fingerprint -> models that hit their daily quota in this run (shared keys only)


class HttpError(RuntimeError):
    """An HTTP failure of an AI call. status and body (the full answer text) are used to decide what to do with the key."""

    def __init__(self, message, status=None, body=""):
        super().__init__(message)
        self.status, self.body = status, body or ""


class AllKeysFailed(RuntimeError):
    def __init__(self, message, status=None, kind="limit"):
        super().__init__(message)
        self.status, self.kind = status, kind        # kind: "dead" (every key rejected) or "limit" (rate limit / quota)


def split_keys(text):
    """'AIza..., AIza...' or one key per line (or pasted together without a separator) -> a clean list, at most MAX_KEYS."""
    out = []
    for token in re.split(r"[\s,;|]+", str(text or "")):
        token = token.strip("\"'")
        for part in re.split(r"(?=AIza)", token):
            if len(part) >= 8 and part not in out:
                out.append(part)
    return out[:MAX_KEYS]


def fingerprint(key):
    return hashlib.sha256(str(key).encode()).hexdigest()[:12]


def reset():
    """Forget everything (tests, and the start of a program)."""
    with _lock:
        for d in (_dead, _cool, _sticky, _events, _slot, _used, _hits, _daily):
            d.clear()
        _gone.clear()
        _shared.clear()


def register_shared(keys):
    """Tell the pool which keys are the owner's shared ones, so only their problems are reported to the owner."""
    with _lock:
        for n, k in enumerate(split_keys(keys), 1):
            fp = fingerprint(k)
            _shared.add(fp)
            _slot[fp] = n


def snapshot():
    """One entry per shared key, by position, for the owner's admin page: {slot, fp, state, detail, used, hits}.
    state: rejected, limited (daily quota reached), ok (worked in this run) or idle (not needed in this run).
    fp is a short one-way hash that only tells the admin page that the key at this position was replaced; never the key."""
    with _lock:
        out = []
        for fp, n in sorted(_slot.items(), key=lambda kv: kv[1]):
            used, hits, daily = _used.get(fp, 0), _hits.get(fp, 0), sorted(_daily.get(fp, ()))
            if fp in _dead:
                state, detail = "rejected", "Rejected by Google (invalid, expired or disabled)"
            elif daily:
                state, detail = "limited", "Daily limit reached on " + ", ".join(daily)
            elif used:
                state, detail = "ok", (f"Rate limited {hits} time{'s' if hits != 1 else ''} in the last run" if hits else None)
            else:
                state, detail = "idle", None
            out.append({"slot": n, "fp": fp, "state": state, "detail": detail, "used": used, "hits": hits})
        return out


def problems(rejected=True, limit=True):
    """Short texts for the owner: shared keys that were rejected or ran out of quota in this run. The owner can switch either kind off."""
    with _lock:
        return sorted({t for k, t in _events.items() if (rejected and k.endswith("dead")) or (limit and "limit:" in k)})


# ---------- what an error means ----------
_DEAD = ("api key not valid", "api_key_invalid", "api key expired", "api key not found", "invalid api key", "reported as leaked",
         "was leaked", "has been suspended", "consumer_suspended", "has not been used in project", "is disabled",
         "service_disabled", "billing account")


def _status(exc):
    s = getattr(exc, "status", None)
    if isinstance(s, int):
        return s
    m = re.search(r"HTTP[ :]+(\d{3})", str(exc))
    return int(m.group(1)) if m else None


def classify(exc):
    """-> (kind, seconds). kind: dead (key rejected), limit (rate limit / quota), noaccess (this key may not use this model),
    gone (model does not exist), other (not the key's fault: timeout, 5xx, bad answer, bad request)."""
    status = _status(exc)
    text = (str(getattr(exc, "body", "") or "") + " " + str(exc)).lower()
    squashed = re.sub(r"[\s_]", "", text)
    if status is None and not getattr(exc, "fatal", False):
        return "other", 0
    if any(h in text for h in _DEAD) and (status in (400, 401, 403) or getattr(exc, "fatal", False)):
        return "dead", 0
    if status == 401:
        return "dead", 0
    if status == 404:
        return "gone", 0
    if status == 429 or "resource_exhausted" in text or "quota" in text:
        if "perday" in squashed or "limit:0" in squashed or "daily" in text:
            return "limit", LONG_COOLDOWN
        m = re.search(r"retry in ([\d.]+)s", text)
        return "limit", (min(120, max(5, math.ceil(float(m.group(1))) + 1)) if m else MINUTE_COOLDOWN)
    if status == 403:
        return "noaccess", LONG_COOLDOWN
    return "other", 0


def _note(fp, kind, text):
    if fp in _shared:
        _events[fp + kind] = text


# ---------- bookkeeping per key and model ----------
def is_dead(key):
    with _lock:
        return fingerprint(key) in _dead


def skip(model, key, multi=True):
    """True if this model is gone, or (with several keys) this key is resting for this model."""
    with _lock:
        if model in _gone:
            return True
        return multi and _cool.get((fingerprint(key), model), 0) > time.monotonic()


def record(model, key, exc, multi=True):
    """Remember what a failure means for this key / model. Returns the kind (see classify)."""
    kind, secs = classify(exc)
    fp = fingerprint(key)
    with _lock:
        if kind == "gone":
            _gone.add(model)
        elif kind == "dead":
            _dead[fp] = "rejected"
            _note(fp, "dead", "A Gemini key was rejected (invalid, expired or disabled). Replace it in the GEMINI_API_KEY secret.")
        elif kind in ("limit", "noaccess"):
            if multi:
                _cool[(fp, model)] = time.monotonic() + secs
            if kind == "limit" and fp in _shared:
                _hits[fp] = _hits.get(fp, 0) + 1
            if secs >= LONG_COOLDOWN and kind == "limit":
                _note(fp, "limit:" + model, f"A Gemini key reached its daily limit on {model}.")
                if fp in _shared:
                    _daily.setdefault(fp, set()).add(model)
    return kind


def run(models, keys, fn):
    """Model by model, key by key: the best model is tried on the first key, then on the second key, and so on; when it failed
    on every key, the next model is tried on every key again. Any error moves to the next key (or the next model after the last key).
    fn(model, key) makes one request. A rejected key is skipped everywhere for the rest of the run.
    Raises AllKeysFailed (with the last error) when nothing worked."""
    ks = split_keys(keys) if isinstance(keys, str) else [k for k in (keys or []) if k]
    if not ks:
        ks = [str(keys).strip()] if isinstance(keys, str) and keys.strip() else [""]   # a short key is used as it is; no key: let the call report it
    models = [m for m in models if m]
    multi = len(ks) > 1
    last, status, tried = None, None, False
    for mi, model in enumerate(models, 1):
        for key in ks:
            if is_dead(key) or skip(model, key, multi):
                continue
            tried = True
            try:
                result = fn(model, key)
                with _lock:
                    fp = fingerprint(key)
                    if fp in _shared:
                        _used[fp] = _used.get(fp, 0) + 1
                return result
            except Exception as e:  # noqa: BLE001
                record(model, key, e, multi)
                last, status = e, _status(e)
        if multi and mi < len(models):
            print(f"  Gemini model #{mi} of {len(models)} failed on every key, trying model #{mi + 1}")
    all_dead = all(is_dead(k) for k in ks)
    if last is not None:
        raise AllKeysFailed(str(last)[:300],
                            status, "dead" if all_dead else "limit")
    raise AllKeysFailed("every key and model is resting or unavailable right now" if tried is False else "failed",
                        None if all_dead else 429, "dead" if all_dead else "limit")


def key_for(user_key, shared_key):
    """Users bring ONE key per provider (only the first is used if several were pasted); the owner's shared key may be a pool."""
    u = str(user_key or "").strip()
    if u:
        first = split_keys(u)[:1]
        return first[0] if first else u
    return shared_key or None
