"""Several API keys for one provider (Gemini), used one after the other.
call(model, keys, fn) tries the keys in turn: a key that is rate limited or out of quota for that model is skipped for a while,
a key that is rejected (invalid, expired, disabled) is skipped for the rest of the run, and the next key is tried at once.
Only when every key failed does the caller see an error (then the usual fallback to the next MODEL happens).
With a single key nothing changes: the call is made as before and its error is passed on unchanged.
The state lives in memory for one run of the worker. No key is ever printed or stored here (keys are only compared by a short hash)."""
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
        for d in (_dead, _cool, _sticky, _events):
            d.clear()
        _gone.clear()
        _shared.clear()


def register_shared(keys):
    """Tell the pool which keys are the owner's shared ones, so only their problems are reported to the owner."""
    with _lock:
        _shared.update(fingerprint(k) for k in split_keys(keys))


def problems():
    """Short texts for the owner: shared keys that were rejected or ran out of quota in this run."""
    with _lock:
        return sorted(set(_events.values()))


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


# ---------- the call ----------
def call(model, keys, fn):
    """fn(key) makes one request with that key and returns the result (or raises). Tries the keys in turn."""
    ks = split_keys(keys) if isinstance(keys, str) else [k for k in keys if k]
    if not ks:
        raise AllKeysFailed("no API key", kind="dead")
    with _lock:
        if model in _gone:
            raise HttpError(f"{model}: HTTP 404 this model is not available (skipped for this run)", 404)
    fps = tuple(fingerprint(k) for k in ks)
    n = len(ks)

    if n == 1:      # one key: exactly the old behaviour, only note a rejected key for the owner
        try:
            return fn(ks[0])
        except Exception as e:  # noqa: BLE001
            kind, _ = classify(e)
            with _lock:
                if kind == "gone":
                    _gone.add(model)
                elif kind == "dead":
                    _note(fps[0], "dead", "The Gemini key was rejected (invalid, expired or disabled). Replace it in the GEMINI_API_KEY secret.")
                elif kind == "limit":
                    _note(fps[0], "limit:" + model, f"The Gemini key hit its limit on {model}.")
            raise

    with _lock:
        start = _sticky.get((fps, model), 0)
    last, tried_status = None, None
    for off in range(n):
        i = (start + off) % n
        fp = fps[i]
        with _lock:
            if fp in _dead or _cool.get((fp, model), 0) > time.monotonic():
                continue
        try:
            result = fn(ks[i])
        except Exception as e:  # noqa: BLE001
            kind, secs = classify(e)
            if kind == "other":
                raise                                  # not the key's fault: the caller retries / uses the next model
            if kind == "gone":
                with _lock:
                    _gone.add(model)
                raise
            last, tried_status = e, _status(e)
            with _lock:
                if kind == "dead":
                    _dead[fp] = "rejected"
                    _note(fp, "dead", f"Gemini key #{i + 1} of {n} was rejected (invalid, expired or disabled). Replace it in the GEMINI_API_KEY secret.")
                else:
                    _cool[(fp, model)] = time.monotonic() + secs
                    if secs >= LONG_COOLDOWN:
                        _note(fp, "limit:" + model, f"Gemini key #{i + 1} of {n} reached its daily limit on {model}.")
            print(f"  Gemini key #{i + 1} of {n}: {'rejected' if kind == 'dead' else 'at its limit'} on {model}, trying the next key")
            continue
        with _lock:
            _sticky[(fps, model)] = i
        return result

    with _lock:
        all_dead = all(fp in _dead for fp in fps)
    if last is not None:
        raise AllKeysFailed(f"all {n} keys failed for {model}. Last error: {str(last)[:160]}", tried_status, "dead" if all_dead else "limit")
    raise AllKeysFailed(f"all {n} keys are {'rejected' if all_dead else 'at their limit'} for {model} right now",
                        None if all_dead else 429, "dead" if all_dead else "limit")
