"""Keeps the GitHub Actions console clean. Everything the worker prints goes through scrub() first, so web addresses, host names,
full user ids and email addresses never reach the console (the repo's run logs may be public).
The users' own Logs page in the dashboard is separate: it reads the run_logs table in Supabase and is NOT changed by this file."""
import re
import sys

_URL = re.compile(r"(?i)\b(?:https?|wss?|ftp|imaps?|smtps?)://[^\s'\"<>)\]]+")
_PATH_URL = re.compile(r"(?i)\burl: /\S+")
_HOST_KW = re.compile(r"(?i)\b(host|hostname|server)=(['\"]?)[^\s,'\")]+")
_RESOLVE = re.compile(r"(?i)\b(resolve|connect to|lookup of) '[^']+'")
_UUID = re.compile(r"\b([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def scrub(text):
    t = str(text)
    t = _URL.sub("[url]", t)
    t = _PATH_URL.sub("url: [path]", t)
    t = _HOST_KW.sub(lambda m: f"{m.group(1)}={m.group(2)}[host]", t)
    t = _RESOLVE.sub(lambda m: f"{m.group(1)} '[host]'", t)
    t = _UUID.sub(lambda m: m.group(1) + "...", t)
    t = _EMAIL.sub("[email]", t)
    return t


class _Stream:
    """Wraps stdout / stderr: complete lines are scrubbed before they are written."""

    def __init__(self, inner):
        self._inner, self._buf = inner, ""

    def write(self, s):
        self._buf += str(s)
        done = 0
        while "\n" in self._buf[done:]:
            i = self._buf.index("\n", done)
            self._inner.write(scrub(self._buf[done:i]) + "\n")
            done = i + 1
        self._buf = self._buf[done:]
        if done:
            self._inner.flush()
        return len(str(s))

    def flush(self):
        if self._buf:
            self._inner.write(scrub(self._buf))
            self._buf = ""
        self._inner.flush()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def install():
    """Call once at the start of the program. Safe to call twice."""
    for name in ("stdout", "stderr"):
        cur = getattr(sys, name)
        if not isinstance(cur, _Stream):
            setattr(sys, name, _Stream(cur))
