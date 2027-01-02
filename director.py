"""Video Maker: the "edited" look for drawing videos. An add-on to animate.py and worker_video.py; video.yml runs this file.

Every spoken sentence gets a shot that suits what it says (number card, connected steps, clock, cost bars, broken chain,
thinking person, roadmap, call to action), with transitions, a slow camera push and captions that use the user's colour.
Numbered lists are read from the narration itself ("First ...", "Sign two ..."), so each step gets its own card.
Football pitch and computer screen videos, and any failure here, use animate.render."""
import io
import math
import os
import random
import re
import subprocess
import tempfile
import traceback
import wave
from array import array

import animate as a
import artist
import composer
import keypool
import visuals as vis
import radar
import worker_common as wc
import worker_video as v

WHITE, DARK = "#ffffff", "#111318"
THEMES = (("#14213d", WHITE, "#fca311"), ("#f4efe4", DARK, "#e4572e"), ("#0f5132", WHITE, "#ffd166"),
          ("#3c1874", WHITE, "#4cd7d0"), ("#a4161a", WHITE, "#ffd166"), ("#101418", WHITE, "#7ae582"))
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "first": 1, "firstly": 1, "second": 2, "secondly": 2, "third": 3, "thirdly": 3, "fourth": 4, "fifth": 5, "sixth": 6,
           "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10}
STEP = re.compile(r"^\s*(?:(?:sign|step|tip|rule|mistake|reason|number)\s+(\w+)|(first(?:ly)?|second(?:ly)?|third(?:ly)?|"
                  r"fourth|fifth|sixth|seventh|eighth|ninth|tenth))\b[\s,:.\-]*", re.I)
STOP = set("a an and are as at be before but by can do does for from has have here how if in into is it its more most not "
           "of on only or other our so than that the their them then there these they this those to too up us very was we "
           "what when which who why will with you your any all every each also just first second third fourth fifth sixth "
           "task tasks perform takes take relies make makes create creating keep keeps end ends need needs often".split())
TOPICS = (("money", r"\b(cost|costs|money|price|pay|subscription|budget|saved?|savings)\b"),
          ("chain", r"\b(break|breaks|broke|fix|fail|fails|change|changes|unstable|monitor\w*|maintain\w*)\b"),
          ("think", r"\b(human|judg\w+|decision|decide|think|careful)\b"),
          ("clock", r"\b(time|often|seconds?|minutes?|hours?|daily|weekly|frequen\w+)\b"))
LOOK = {"visuals": ""}          # the user's "drawing visuals" setting


def step_of(line):
    """(number, the line without its opening) for "First ..." or "Step two: ...", else (None, line)."""
    m = STEP.match(line)
    word = (m.group(1) or m.group(2)).lower() if m else ""
    n = NUMBERS.get(word) or (int(word) if word.isdigit() and 0 < int(word) <= 10 else None)
    return (n, line[m.end():]) if n else (None, line)


def plan(lines, labels, wanted=()):
    """One dict per spoken line: kind, step number, total, titles of its list. `wanted` is the AI's (visual, parts) per line."""
    out, lists = [], []
    for i, (line, label) in enumerate(zip(lines, labels)):
        n, rest = step_of(line)
        if n and (n == 1 or not lists):
            lists.append({})
        if n:
            lists[-1][n] = (label or " ".join(keywords(rest)[:2])).upper()
        out.append({"line": line, "step": n, "list": len(lists) - 1 if n else None})
    for k, found in enumerate(lists):
        rows = [i for i, s in enumerate(out) if s["list"] == k]
        total = max(found)
        titles = [found.get(n, "") for n in range(1, total + 1)]
        for i in rows:
            out[i].update(total=total, titles=titles)
        for i, kind in ((rows[0] - 1, "intro"), (rows[-1] + 1, "recap")):
            if 0 < i < len(out) and out[i]["step"] is None and "kind" not in out[i] and total > 1:
                out[i].update(kind=kind, total=total, titles=titles)
        # a line inside a list that lost its number still belongs to it
        for i in range(rows[0], rows[-1]):
            if out[i]["step"] is None:
                out[i].pop("kind", None)
    used = ""
    for i, s in enumerate(out):
        low = s["line"].lower()
        if re.search(r"\b(link|description|read the|follow|subscribe|full post)\b", low) and i >= len(out) - 3:
            kind = "cta"
        elif i == 0:
            kind = "hook"
        elif i < len(wanted) and vis.usable(*wanted[i]) and not (s.get("kind") in ("intro", "recap") and wanted[i][0] == "spotlight"):
            kind = wanted[i][0]
        else:
            words = step_of(s["line"])[1].lower()          # "Second, ..." is a number, not a unit of time
            kind = s.get("kind") or next((name for name, pattern in TOPICS if re.search(pattern, words) and name != used), None)
            kind = kind or next(x for x in (("flow", "orbit", "hook") if i % 2 else ("orbit", "flow", "hook")) if x != used)
        s["kind"] = used = kind
    return out


def keywords(line):
    return [w for w in re.findall(r"[^\W\d_]{3,}|\d+", line) if w.lower() not in STOP]


def nodes(line, cues, fallback, times, tokens, most=3):
    """Up to `most` pictures for a line: (icon, label, time the word is spoken)."""
    found = []
    cued = {re.sub(r"\W+", "", w.lower()): icon for w, icon in cues}
    for token, at in zip(tokens, times):
        word = re.sub(r"\W+", "", token)
        if len(word) < 3 or word.lower() in STOP:
            continue
        icon = cued.get(word.lower()) or a.pick_icon(word, default=None)
        found.append((0 if word.lower() in cued else 1 if icon else 2, len(found), icon, word.upper(), at))
    picked = sorted(sorted(found)[:most], key=lambda x: x[1])
    spare = [x for x in (fallback, "target", "bulb", "circle-check", "puzzle") if x]
    out, used = [], set()
    for _, _, icon, word, at in picked:
        if not icon or icon in used:
            icon = next(x for x in spare + ["flag", "star"] if x not in used)
        used.add(icon)
        out.append((icon, word[:14], at))
    return out


# ---------- drawing kit ----------
def rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def readable(c):
    r, g, b = rgb(c)
    return DARK if r * 0.299 + g * 0.587 + b * 0.114 > 140 else WHITE


def ease(x):
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 3


def bounce(x):
    x = min(1.0, max(0.0, x))
    return max(0.0, 1 + 2.7 * (x - 1) ** 3 + 1.7 * (x - 1) ** 2)    # at 0 the sum is just below 0, which Pillow refuses to draw


class Kit:
    def __init__(self, assets, painter, box):
        self.W, self.H = box["size"]
        self.u = min(self.W, self.H) / 1080
        self.S = min(self.W * 0.94, self.H * 0.58)
        self.cx, self.cy = self.W / 2, self.H * 0.43
        self.painter, self.cache = painter, {}
        self.fonts = os.path.join(assets, "node_modules", "@fontsource", "montserrat", "files")

    def at(self, x, y):
        """A point of the square stage, x and y from 0 to 1."""
        return self.cx + (x - 0.5) * self.S, self.cy + (y - 0.5) * self.S

    def font(self, size, weight=900):
        from PIL import ImageFont
        key = ("font", int(size), weight)
        if key not in self.cache:
            self.cache[key] = ImageFont.truetype(os.path.join(self.fonts, f"montserrat-latin-{weight}-normal.woff"), int(size))
        return self.cache[key]

    def text(self, value, size, colour, width=None, weight=900):
        from PIL import Image, ImageDraw
        key = ("text", value, int(size), colour, int(width or 0), weight)
        if key not in self.cache:
            rows, f = self.fit(str(value), size, width, weight)
            up, down = f.getmetrics()
            im = Image.new("RGBA", (max(1, int(max(f.getlength(r) for r in rows)) + 8), (up + down) * len(rows) + 8))
            d = ImageDraw.Draw(im)
            for n, row in enumerate(rows):
                d.text(((im.width - f.getlength(row)) / 2, 4 + (up + down) * n), row, font=f, fill=rgb(colour))
            self.cache[key] = im
        return self.cache[key]

    def fit(self, value, size, width, weight=900):
        """(rows, font): shrink to fit, but below a readable size break into lines instead."""
        least = min(size, 44 * self.u)
        f = self.font(size, weight)
        while width and f.getlength(value) > width and size - 3 >= least:
            size -= 3
            f = self.font(size, weight)
        rows = [value]
        if width and f.getlength(value) > width:
            rows = []
            for word in value.split():
                if rows and f.getlength(rows[-1] + " " + word) <= width:
                    rows[-1] += " " + word
                else:
                    rows.append(word)
            while max(f.getlength(r) for r in rows) > width and size > 16:      # one very long word
                size -= 3
                f = self.font(size, weight)
        return rows, f

    def svg(self, key, body):
        if key not in self.cache:
            self.cache[key] = self.painter.layer(body)[0]
        return self.cache[key]

    def icon(self, name, colour, size):
        size = int(size)
        return self.svg(("icon", name, colour, size), a._icon(self.painter.icons, name, size, size, size, colour))

    def disc(self, name, r, fill, ink):
        """An icon on a filled circle with a soft shadow."""
        from PIL import Image, ImageDraw
        key = ("disc", name, int(r), fill, ink)
        if key not in self.cache:
            r = int(r)
            im = Image.new("RGBA", (r * 4 + 40, r * 4 + 40))
            d = ImageDraw.Draw(im)
            d.ellipse((20, 44, r * 4 + 20, r * 4 + 44), fill=(0, 0, 0, 60))
            d.ellipse((20, 20, r * 4 + 20, r * 4 + 20), fill=rgb(fill) + (255,))
            im = im.resize((im.width // 2, im.height // 2), Image.LANCZOS)
            icon = self.icon(name, ink, r * 1.2)
            im.alpha_composite(icon, ((im.width - icon.width) // 2, (im.height - icon.height) // 2))
            self.cache[key] = im
        return self.cache[key]

    def put(self, canvas, sprite, x, y, scale=1.0, angle=0.0, alpha=1.0):
        """Paste a sprite centred on x,y."""
        from PIL import Image
        if scale <= 0.02 or alpha <= 0.02:
            return
        if abs(scale - 1) > 0.005:
            sprite = sprite.resize((max(1, int(sprite.width * scale)), max(1, int(sprite.height * scale))), Image.BILINEAR)
        if angle:
            sprite = sprite.rotate(angle, resample=Image.BILINEAR, expand=True)
        mask = sprite.getchannel("A")
        if alpha < 0.98:
            mask = mask.point(lambda p: int(p * alpha))
        canvas.paste(sprite, (int(x - sprite.width / 2), int(y - sprite.height / 2)), mask)

    def line(self, d, p, q, colour, width, part=1.0, arrow=False, dot=None):
        """A connector drawn from p towards q; `part` is how much of it exists yet."""
        if part <= 0:
            return
        end = (p[0] + (q[0] - p[0]) * part, p[1] + (q[1] - p[1]) * part)
        width = int(width * self.u)
        d.line((p, end), fill=rgb(colour), width=width)
        for x, y in (p, end):
            d.ellipse((x - width / 2, y - width / 2, x + width / 2, y + width / 2), fill=rgb(colour))
        if arrow and part > 0.9:
            ang = math.atan2(q[1] - p[1], q[0] - p[0])
            mid = (p[0] + (q[0] - p[0]) * 0.56, p[1] + (q[1] - p[1]) * 0.56)
            size = 34 * self.u
            d.polygon([(mid[0] + size * math.cos(ang), mid[1] + size * math.sin(ang))] +
                      [(mid[0] + size * math.cos(ang + k), mid[1] + size * math.sin(ang + k)) for k in (2.4, -2.4)], fill=rgb(colour))
        if dot is not None and part >= 1:
            x, y = p[0] + (q[0] - p[0]) * dot, p[1] + (q[1] - p[1]) * dot
            r = 15 * self.u
            d.ellipse((x - r, y - r, x + r, y + r), fill=rgb(colour), outline=rgb(WHITE), width=int(5 * self.u))

    def background(self, theme, seed, style="blobs"):
        from PIL import Image, ImageDraw
        key = ("bg", theme, seed % 3, style)
        if key not in self.cache:
            base, ink, accent = THEMES[theme]
            im = Image.new("RGB", (self.W, self.H), rgb(base))
            vis.backdrop(ImageDraw.Draw(im, "RGBA"), style, self.W, self.H, ink, accent, seed % 3 + theme * 7)
            self.cache[key] = im
        return self.cache[key].copy()


# ---------- the shots: each draws itself `t` seconds after it began ----------
def shot_hook(k, c, d, s, t, ink, accent):
    words = [(re.sub(r"[^\w'?!%-]", "", w), at) for w, at in zip(s["tokens"], s["times"])]
    words = [(w.upper(), at) for w, at in words if w and w.lower() not in STOP][:5] or [("WAIT", s["begin"])]
    k.put(c, k.disc(s["icon"], k.S * 0.13, accent, readable(accent)), *k.at(0.5, 0.14), bounce(t / 0.35), 8 * math.sin(t * 3))
    gap = min(0.16, 0.74 / len(words))
    for i, (word, at) in enumerate(words):
        age = s["begin"] + t - at
        if age < 0:
            continue
        x, y = k.at(0.5, 0.36 + i * gap)
        sprite = k.text(word, k.S * min(0.14, gap * 0.85), accent if i % 2 else ink, k.S * 0.95)
        k.put(c, sprite, x + (1 - ease(age / 0.18)) * k.W * (1 if i % 2 else -1), y, 1 + 0.25 * (1 - ease(age / 0.25)))


def shot_number(k, c, d, s, t, ink, accent):
    x, y = k.at(0.5, 0.36)
    r = k.S * 0.33 * bounce(t / 0.4)
    for i in range(12):
        ang = i * math.pi / 6 + t * 1.2
        k.line(d, (x + math.cos(ang) * r * 1.15, y + math.sin(ang) * r * 1.15),
               (x + math.cos(ang) * r * 1.32, y + math.sin(ang) * r * 1.32), accent, 14)
    d.ellipse((x - r, y - r, x + r, y + r), fill=rgb(accent))
    k.put(c, k.text(str(s["step"]), k.S * 0.46, readable(accent)), x, y, bounce((t - 0.08) / 0.35), -10 * (1 - ease(t / 0.4)))
    k.put(c, k.text(f"OF {s['total']}", k.S * 0.07, ink), *k.at(0.5, 0.76), ease((t - 0.2) / 0.2))
    title = s["titles"][s["step"] - 1]
    px, py = k.at(0.5, 0.9)
    k.put(c, k.text(title, k.S * 0.11, ink, k.S * 0.96), px - (1 - ease((t - 0.25) / 0.3)) * k.W, py)


def shot_flow(k, c, d, s, t, ink, accent):
    spots = [k.at(0.22, 0.14), k.at(0.74, 0.47), k.at(0.28, 0.82)]
    items = s["nodes"]
    born = [min(max(at - s["begin"], 0), 0.1 + i * 0.8) for i, (_, _, at) in enumerate(items)]
    for i in range(1, len(items)):
        k.line(d, spots[i - 1], spots[i], ink, 14, ease((t - born[i] + 0.3) / 0.35), True, (t * 0.9 + i * 0.4) % 1)
    for i, (icon, label, _) in enumerate(items):
        x, y = spots[i]
        age = t - born[i]
        if age < 0:
            continue
        k.put(c, k.disc(icon, k.S * 0.125, accent if i % 2 == 0 else WHITE, readable(accent) if i % 2 == 0 else DARK), x, y, bounce(age / 0.35))
        tag = k.text(label, k.S * 0.055, ink, k.S * 0.4)
        side = x + k.S * 0.33 if x < k.cx else x - k.S * 0.33
        k.put(c, tag, side, y, ease((age - 0.1) / 0.2))


def shot_orbit(k, c, d, s, t, ink, accent):
    centre = k.at(0.5, 0.48)
    items = s["nodes"]
    for i, (icon, label, at) in enumerate(items):
        ang = -math.pi / 2 + i * 2 * math.pi / max(1, len(items)) + t * 0.18
        x, y = centre[0] + math.cos(ang) * k.S * 0.35, centre[1] + math.sin(ang) * k.S * 0.35
        age = t - min(max(at - s["begin"], 0), 0.15 + i * 0.6)
        k.line(d, centre, (x, y), ink, 10, ease(age / 0.3), dot=(t * 1.1 + i * 0.3) % 1)
        if age > 0.15:
            k.put(c, k.disc(icon, k.S * 0.1, WHITE, DARK), x, y, bounce((age - 0.15) / 0.3))
            k.put(c, k.text(label, k.S * 0.045, ink, k.S * 0.34), x, y + k.S * 0.14)
    k.put(c, k.disc(s["icon"], k.S * 0.16, accent, readable(accent)), *centre, bounce(t / 0.35) * (1 + 0.04 * math.sin(t * 6)))


def shot_clock(k, c, d, s, t, ink, accent):
    x, y = k.at(0.5, 0.44)
    r = k.S * 0.36 * bounce(t / 0.35)
    d.ellipse((x - r, y - r, x + r, y + r), fill=rgb(WHITE), outline=rgb(accent), width=int(30 * k.u))
    for i in range(12):
        ang = i * math.pi / 6
        k.line(d, (x + math.cos(ang) * r * 0.76, y + math.sin(ang) * r * 0.76), (x + math.cos(ang) * r * 0.86, y + math.sin(ang) * r * 0.86), DARK, 9)
    spin = 9 * ease(t / 2.2) + t * 0.8
    for length, speed, width, colour in ((0.7, 1.0, 16, DARK), (0.48, 1 / 12, 24, accent)):
        k.line(d, (x, y), (x + math.sin(spin * speed) * r * length, y - math.cos(spin * speed) * r * length), colour, width)
    for i, (icon, label, at) in enumerate(s["nodes"][:2]):
        age = t - min(max(at - s["begin"], 0), 0.5 + i * 0.9)
        if age >= 0:
            px, py = k.at(0.24 + 0.52 * i, 0.92)
            k.put(c, k.text(label, k.S * 0.065, ink, k.S * 0.46), px, py + (1 - ease(age / 0.25)) * 90, alpha=ease(age / 0.2))
            k.put(c, k.disc(icon, k.S * 0.075, accent, readable(accent)), *k.at(0.1 + 0.8 * i, 0.16 + 0.1 * i), bounce(age / 0.3))


def shot_money(k, c, d, s, t, ink, accent):
    low = s["line"].lower()
    first, second = ("COST", "SAVED") if re.search(r"cost|subscription|price|pay", low) else ("EFFORT", "VALUE")
    floor = k.at(0, 0.84)[1]
    for i, (label, height, colour) in enumerate(((first, 0.66, "#ff5a4d"), (second, 0.26, "#37d67a"))):
        x = k.at(0.27 + 0.46 * i, 0)[0]
        h = k.S * height * ease((t - 0.15 - i * 0.55) / 0.8)
        d.rounded_rectangle((x - k.S * 0.15, floor - h - 20, x + k.S * 0.15, floor), radius=28, fill=rgb(colour))
        k.put(c, k.text(label, k.S * 0.07, ink, k.S * 0.4), x, floor + k.S * 0.08)
        if h > 40:
            k.put(c, k.disc("coin" if i else "coins", k.S * 0.085, WHITE, DARK), x, floor - h - k.S * 0.11, 1 + 0.06 * math.sin(t * 7 + i))
    k.line(d, (k.at(0.05, 0)[0], floor), (k.at(0.95, 0)[0], floor), ink, 12)
    for i in range(7):                                  # coins dropping onto the taller bar
        fall = (t * 0.9 + i / 7) % 1
        k.put(c, k.icon("coin", accent, k.S * 0.08), k.at(0.08 + 0.05 * (i % 3), 0)[0], k.at(0, fall * 0.7)[1], angle=fall * 360, alpha=1 - fall * 0.5)


def shot_chain(k, c, d, s, t, ink, accent):
    broke = t - 1.0
    xs = (0.14, 0.5, 0.86)
    shake = math.sin(t * 45) * 14 * k.u if 0 < broke < 0.5 else 0
    pts = [k.at(x, 0.42 + (0.07 * ease(broke / 0.3) if i == 1 and broke > 0 else 0)) for i, x in enumerate(xs)]
    for i in (0, 1):
        p, q = pts[i], pts[i + 1]
        if broke < 0:
            k.line(d, p, q, ink, 18, ease((t - 0.2 - i * 0.3) / 0.3), dot=(t * 1.4) % 1)
        else:
            gap = 0.32 - 0.1 * ease(broke / 0.25)
            k.line(d, p, (p[0] + (q[0] - p[0]) * gap, p[1] + (q[1] - p[1]) * gap - 40 * k.u), "#ff5a4d", 18)
            k.line(d, q, (q[0] - (q[0] - p[0]) * gap, q[1] - (q[1] - p[1]) * gap + 40 * k.u), "#ff5a4d", 18)
    names = ("settings", "alert-triangle" if broke > 0 else "refresh", "circle-check" if broke < 0 else "tools")
    for i, (x, y) in enumerate(pts):
        bad = broke > 0 and i == 1
        k.put(c, k.disc(names[i], k.S * 0.12, "#ff5a4d" if bad else WHITE, WHITE if bad else DARK), x + shake, y, bounce((t - i * 0.15) / 0.35), t * 60 if i == 0 else 0)
    for i, (_, label, at) in enumerate(s["nodes"]):
        age = t - min(max(at - s["begin"], 0), 0.3 + i * 0.7)
        if age >= 0:
            x, y = k.at(0.5, 0.72 + i * 0.11)
            k.put(c, k.text(label, k.S * 0.085, accent if i == 1 else ink, k.S * 0.9), x, y, bounce(age / 0.3))


def shot_think(k, c, d, s, t, ink, accent):
    px, py = k.at(0.5, 0.97)
    if LOOK["visuals"] == "icons":
        k.put(c, k.disc("user", k.S * 0.17, accent, readable(accent)), *k.at(0.5, 0.74), bounce(t / 0.35))
    else:
        size = int(k.S * 0.5)
        body = a._person(size, size * 1.1, {"pose": "talk" if int(t * 2) % 2 else "worried", "mood": "ok"}, size / 260, DARK)
        d.ellipse((px - k.S * 0.25, k.at(0, 0.48)[1], px + k.S * 0.25, py), fill=rgb(WHITE))
        k.put(c, k.svg(("person", int(t * 2) % 2, size), body), px, k.at(0, 0.73)[1], bounce(t / 0.35))
    spots = (k.at(0.17, 0.3), k.at(0.5, 0.1), k.at(0.83, 0.3))
    for i, (icon, label, at) in enumerate(s["nodes"]):
        age = t - min(max(at - s["begin"], 0), 0.3 + i * 0.6)
        x, y = spots[i]
        k.line(d, k.at(0.5, 0.48), (x, y), ink, 7, ease(age / 0.3), dot=(t + i * 0.3) % 1)
        if age > 0.15:
            k.put(c, k.disc(icon, k.S * 0.105, accent, readable(accent)), x, y + 10 * math.sin(t * 3 + i), bounce((age - 0.15) / 0.3))
            k.put(c, k.text(label, k.S * 0.045, ink, k.S * 0.3), x, y + k.S * 0.15)


def shot_roadmap(k, c, d, s, t, ink, accent, done):
    titles = s["titles"]
    gap = 0.96 / len(titles)
    r = min(k.S * 0.065, k.S * gap * 0.4)
    x = k.at(0.1, 0)[0]
    step = min(0.35, max(0.18, (s["seconds"] - 0.8) / len(titles)))
    for i, title in enumerate(titles):
        y = k.at(0, 0.02 + gap * (i + 0.5))[1]
        age = t - 0.15 - i * step
        if i:
            k.line(d, (x, y - k.S * gap), (x, y), ink, 12, ease((age + 0.15) / 0.2))
        if age < 0:
            continue
        d.rounded_rectangle((x, y - r, x + k.S * 0.85 * ease(age / 0.3), y + r), radius=int(r), fill=rgb(WHITE))
        k.put(c, k.disc("check" if done else "help-circle", r, accent, readable(accent)), x, y, bounce(age / 0.3))
        if age > 0.15:
            label = f"{i + 1}. {title}" if done else f"SIGN {i + 1}" if "sign" in s["line"].lower() else f"STEP {i + 1}"
            sprite = k.text(label, r * 0.85, DARK, k.S * 0.68)
            k.put(c, sprite, x + r * 1.6 + sprite.width / 2, y, alpha=ease((age - 0.15) / 0.2))


def shot_cta(k, c, d, s, t, ink, accent):
    (x0, y0), (x1, y1) = k.at(0.22, 0.0), k.at(0.78, 1.0)
    lift = (1 - ease(t / 0.4)) * k.H * 0.6
    d.rounded_rectangle((x0, y0 + lift, x1, y1 + lift), radius=70, fill=rgb(DARK))
    d.rounded_rectangle((x0 + 18, y0 + 18 + lift, x1 - 18, y1 - 18 + lift), radius=54, fill=rgb(WHITE))
    k.put(c, k.disc("file-text", k.S * 0.11, accent, readable(accent)), k.cx, k.at(0, 0.24)[1] + lift)
    for i, width in enumerate((0.4, 0.34, 0.38, 0.22)):
        y = k.at(0, 0.44 + i * 0.07)[1] + lift
        k.line(d, (x0 + k.S * 0.08, y), (x0 + k.S * (0.08 + width * ease((t - 0.3 - i * 0.12) / 0.3)), y), "#c9ced6", 20)
    press = 1 - 0.08 * max(0, math.sin((t - 1.1) * 6)) if t > 1.1 else 1
    bx, by = k.at(0.5, 0.8)
    w, h = k.S * 0.22 * press, k.S * 0.065 * press
    d.rounded_rectangle((bx - w, by - h + lift, bx + w, by + h + lift), radius=int(h), fill=rgb(accent))
    k.put(c, k.text("READ THE POST", k.S * 0.045, readable(accent), w * 1.8), bx, by + lift)
    if t > 0.7:
        move = ease((t - 0.7) / 0.5)
        if t > 1.2:
            ring = (t - 1.2) % 1 * k.S * 0.18
            d.ellipse((bx - ring, by - ring, bx + ring, by + ring), outline=rgb(accent), width=int(9 * k.u))
        k.put(c, k.icon("hand-finger", DARK, k.S * 0.17), bx + k.S * 0.05 + (1 - move) * k.S * 0.5, by + k.S * 0.09 + (1 - move) * k.S * 0.3)


SHOTS = {"hook": shot_hook, "number": shot_number, "flow": shot_flow, "orbit": shot_orbit, "clock": shot_clock,
         "money": shot_money, "chain": shot_chain, "think": shot_think, "cta": shot_cta,
         "intro": lambda *x: shot_roadmap(*x, False), "recap": lambda *x: shot_roadmap(*x, True), **vis.SHOTS, "compose": composer.compose, "drawing": artist.show}


def build_shots(scenes, parts, starts, words, total):
    """The edit: [{kind, begin, seconds, line, tokens, times, nodes, ...}]. A numbered step opens with its number card."""
    items = [scenes[n]["items"][i] if i is not None else None for n, i, _ in parts]
    steps = plan([line for _, _, line in parts], [it["label"] if it else "" for it in items],
                 [(it.get("visual", ""), it.get("parts", [])) if it else ("", []) for it in items])
    style = vis.look(" ".join(line for _, _, line in parts))
    shots = []
    for k, (s, it, begin) in enumerate(zip(steps, items, starts)):
        art = it.get("art") if it else scenes[parts[k][0]].get("art")
        drawing = it.get("drawing") if it else scenes[parts[k][0]].get("drawing")
        end = starts[k + 1] if k + 1 < len(starts) else total
        tokens = s["line"].split()
        times = a.token_times(tokens, [w for w in words if begin - 0.01 <= w[0] < end], begin, end)
        icon = it["icon"] if it else a.pick_icon(s["line"])
        s.update(style, tokens=tokens, times=times, icon=icon, nodes=nodes(s["line"], it["cues"] if it else [], icon, times, tokens))
        if s["step"]:
            cut = begin + min(1.6, (end - begin) * 0.34)
            shots.append({**s, "kind": "number", "begin": begin, "seconds": cut - begin})
            begin = cut
        if drawing and s["kind"] != "cta":                              # the AI's own illustration of this line
            s.update(kind="drawing", drawing=artist.timed(drawing, tokens, times, begin, end))
        elif art and s["kind"] not in ("intro", "recap", "cta"):     # the art director's own scene for this line
            s.update(kind="compose", art=composer.timed(art, tokens, times, begin, end))
        elif s["kind"] in vis.SHOTS:
            s["parts"] = picture_parts(it, icon, times, tokens, begin, end)
        shots.append({**s, "begin": begin, "seconds": end - begin})
    return shots


def picture_parts(item, icon, times, tokens, begin, end):
    """(icon, label, seconds into the shot when it appears): on its spoken word if it has one, else evenly spread."""
    out, used, said_at = [], set(), {re.sub(r"\W+", "", w.lower()): at for w, at in zip(tokens, times)}
    labels, chosen = item["parts"], item.get("part_icons", [])
    for i, label in enumerate(labels):
        even = i * min(0.8, max(0.15, (end - begin) * 0.6 / len(labels)))
        heard = next((said_at[w] for w in re.findall(r"\w+", label.lower()) if w in said_at), None)
        born = even if heard is None else min(max(heard - begin, 0), max(0.0, end - begin - 1.0))      # never before it is said
        picture = next((x for x in [chosen[i] if i < len(chosen) else None, a.pick_icon(label, default=None), icon if not i else None, "bulb", "target", "circle-check",
                                    "puzzle", "star", "flag"] if x and x not in used))
        used.add(picture)
        out.append((picture, label.upper(), born))
    return out


def sound_effects(audio, folder, shots, total, rate=22050):
    """A soft whoosh at every cut, and a higher ping on each number card."""
    buf, rnd = array("h", bytes(int(total * rate) * 2)), random.Random(1)
    for s in shots[1:]:
        start, last = int(s["begin"] * rate), 0.0
        for i in range(int(0.22 * rate)):
            p = i / (0.22 * rate)
            last += (rnd.uniform(-1, 1) - last) * (0.05 + 0.4 * p)
            value = last * math.sin(math.pi * p) ** 2 * 5000
            if s["kind"] == "number":
                value += math.sin(2 * math.pi * 880 * i / rate) * (1 - p) ** 3 * 3500
            if start + i < len(buf):
                buf[start + i] = int(max(-32000, min(32000, value)))
    fx, mixed = os.path.join(folder, "fx.wav"), os.path.join(folder, "with-fx.wav")
    with wave.open(fx, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(buf.tobytes())
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", audio, "-i", fx, "-filter_complex",
                    "[0:a][1:a]amix=inputs=2:duration=first:normalize=0[a]", "-map", "[a]", "-ar", "44100", "-ac", "2", mixed],
                   check=True, timeout=300)
    return mixed


def captions(kit, groups, colour, size):
    """For each phrase, one image per word: the phrase with that word boxed in the user's colour."""
    from PIL import Image, ImageDraw
    font = kit.font(size)
    space, row_h, widest = font.getlength(" "), int(size * 1.4), kit.W * 0.86
    out = []
    for tokens, times in groups:
        rows, row, wide = [], [], 0
        for token in (t.upper() for t in tokens):
            w = font.getlength(token)
            if row and wide + space + w > widest:
                rows.append((row, wide))
                row, wide = [], 0
            wide += w + (space if row else 0)
            row.append((token, w))
        rows.append((row, wide))
        width = int(max(w for _, w in rows) + size)
        images = []
        for lit in range(len(tokens)):
            im = Image.new("RGBA", (width, row_h * len(rows) + int(size * 0.4)))
            d = ImageDraw.Draw(im)
            d.rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius=int(size * 0.5), fill=rgb(DARK) + (232,))
            n = 0
            for r, (row, wide) in enumerate(rows):
                x, y = (im.width - wide) / 2, size * 0.2 + row_h * (r + 0.5)
                for token, w in row:
                    if n == lit:
                        d.rounded_rectangle((x - space / 2, y - row_h * 0.46, x + w + space / 2, y + row_h * 0.46), radius=int(size * 0.25), fill=rgb(colour))
                    d.text((x, y), token, font=font, anchor="lm", fill=rgb(readable(colour) if n == lit else WHITE))
                    x, n = x + w + space, n + 1
            images.append(im)
        out.append((times, images))
    return out


def edited(scenes, out_path, assets, voice="en-US-AriaNeural", rate="+0%", subtitles=True, colour="#ffd60a", size=120,
           speak=a.edge_speak, check=lambda: None, progress=lambda minutes: None, aspect="9:16", music="none", music_volume=0.2):
    """The same arguments as animate.render."""
    import time

    from PIL import Image, ImageDraw
    parts = a.segments(scenes)
    if not parts:
        raise RuntimeError("there is nothing to say in this video")
    folder = os.path.dirname(out_path)
    audio, starts, words, total = a.voice_track(parts, folder, voice, rate, speak, check)
    if total > 200:
        raise RuntimeError("the script is too long for an animated video; choose a shorter length")
    shots = build_shots(scenes, parts, starts, words, total)
    if music in a.MUSIC:
        audio = sound_effects(a.add_music(audio, folder, music, music_volume, total), folder, shots, total)
    box = a.BOXES.get(aspect, a.BOXES["9:16"])
    painter = a.Painter(assets, box["size"])
    try:
        kit = Kit(assets, painter, box)
        groups = []
        for k, (_, _, line) in enumerate(parts):
            end = starts[k + 1] if k + 1 < len(starts) else total
            tokens = line.split()
            times = a.token_times(tokens, [w for w in words if starts[k] - 0.01 <= w[0] < end], starts[k], end)
            done = 0
            for group in a.phrases(line, 4):
                groups.append((group, times[done:done + len(group)]))
                done += len(group)
        subs = captions(kit, groups, colour, int(size * 0.55 * kit.u)) if subtitles else []
        encoder = subprocess.Popen(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{kit.W}x{kit.H}", "-r", str(a.FPS), "-i", "-",
             "-i", audio, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-maxrate", "3M", "-bufsize", "6M", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", out_path], stdin=subprocess.PIPE)
        try:
            began, noted, n, g, before, last = time.monotonic(), 0, 0, 0, None, None
            for f in range(int(total * a.FPS)):
                t = f / a.FPS
                if f % 150 == 0:
                    check()
                    if int((time.monotonic() - began) // 180) > noted:
                        noted = int((time.monotonic() - began) // 180)
                        progress(noted * 3)
                while n + 1 < len(shots) and shots[n + 1]["begin"] <= t:
                    n, before = n + 1, last
                s = shots[n]
                age = max(0.0, t - s["begin"])
                theme = (n + s["theme"]) % len(THEMES)
                _, ink, accent = THEMES[theme]
                if s["kind"] == "drawing":                                      # the colours the drawing was made for
                    bg, ink, accent = s["drawing"]["colours"][:3]
                    canvas = Image.new("RGB", (kit.W, kit.H), rgb(bg))
                else:
                    canvas = kit.background(theme, n, s["backdrop"])
                SHOTS[s["kind"]](kit, canvas, ImageDraw.Draw(canvas), s, age, ink, accent)
                zoom = 0.045 * min(1.0, age / max(1.0, s["seconds"]))          # the slow camera push
                if zoom > 0.002:
                    mx, my = kit.W * zoom / 2, kit.H * zoom / 2
                    canvas = canvas.resize((kit.W, kit.H), Image.BILINEAR, box=(mx, my, kit.W - mx, kit.H - my))
                if s.get("step") and s["kind"] != "number":                    # where we are in the list
                    d = ImageDraw.Draw(canvas)
                    wide = kit.W * 0.8 / s["total"]
                    for i in range(s["total"]):
                        x, y = kit.W * 0.1 + i * wide, kit.H * 0.065
                        d.rounded_rectangle((x + 8, y, x + wide - 8, y + 18 * kit.u), radius=9, fill=rgb(accent if i < s["step"] else "#8b8f94"))
                    kit.put(canvas, kit.text(f"{s['step']}. {s['titles'][s['step'] - 1]}", 48 * kit.u, ink, kit.W * 0.85), kit.W / 2, kit.H * 0.115)
                last = canvas.copy()
                if before is not None and age < 0.24:                          # the cut from the previous shot
                    p, kind, new = ease(age / 0.24), (n + s["cut"]) % 3, canvas
                    canvas = before.copy()
                    if kind == 0:
                        canvas.paste(before, (int(-kit.W * p), 0))
                        canvas.paste(new, (int(kit.W * (1 - p)), 0))
                    elif kind == 1:
                        canvas.paste(before, (0, int(-kit.H * p)))
                        canvas.paste(new, (0, int(kit.H * (1 - p))))
                    else:
                        mask = Image.new("L", (kit.W, kit.H))
                        r = math.hypot(kit.W, kit.H) / 2 * p
                        ImageDraw.Draw(mask).ellipse((kit.cx - r, kit.cy - r, kit.cx + r, kit.cy + r), fill=255)
                        canvas.paste(new, (0, 0), mask)
                if subs:
                    while g + 1 < len(subs) and subs[g + 1][0][0] <= t:
                        g += 1
                    times, images = subs[g]
                    lit = max([i for i, at in enumerate(times) if at <= t] or [0])
                    kit.put(canvas, images[lit], kit.W / 2, kit.H * (0.81 if kit.H > kit.W else 0.87), 0.9 + 0.1 * bounce((t - times[0]) / 0.18))
                encoder.stdin.write(canvas.tobytes())
            encoder.stdin.close()
            if encoder.wait(timeout=600) != 0:
                raise RuntimeError("the video could not be encoded")
        finally:
            if encoder.poll() is None:
                encoder.kill()
    finally:
        painter.close()
    return out_path


def tell_owner(text, send=radar.telegram):
    """So that a fallback is seen, not only written in a log."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("ADMIN_CHAT_ID")
    if token and chat:
        try:
            send(token, chat, text)
        except Exception:  # noqa: BLE001 - the video still has to be made
            print("  could not send the alert")


def draw(scenes, out_path, assets, **kw):
    """The edited look. The plain renderer only if the user chose pitch or computer screen visuals, or if this one fails."""
    if LOOK.get("visuals") not in ("pitch", "terminal"):
        # the AI may still call a scene "terminal" or "pitch": that must not switch the whole video to the old look
        scenes = [{**s, "layout": "checklist"} if s["layout"] in a.OWN_LAYOUTS else s for s in scenes]
        try:
            return edited(scenes, out_path, assets, **kw)
        except wc.Cancelled:
            raise
        except Exception as ex:  # noqa: BLE001
            at = traceback.extract_tb(ex.__traceback__)[-1]          # no message: this log is public
            print(f"  edited look failed, using the plain one: {type(ex).__name__} in {at.name}, line {at.lineno}")
            tell_owner(f"Video Maker: the new look failed ({type(ex).__name__} in {at.name}, line {at.lineno}). The old look was used.")
    return a.render(scenes, out_path, assets, **kw)


# ---------- plugging in ----------
LIST_RULE = ("If the narration lists signs, steps, tips or reasons, say the true total first, then give EVERY one its own item and "
             "its own sentence that starts with its number word ('First, ...', 'Second, ...', up to the total). Never split a list "
             "into groups such as 'first three' and 'next three', and never skip a number. The item's 'label' names it in 1 to 3 words. "
             "Keep every item of a list in the source, even if the video gets longer than asked; a list longer than one scene holds "
             "continues in the next scene.")


SCRIPT_RULE = ("Write it like a good short video, not like an article read aloud. Open with a real moment or problem the viewer "
               "knows, not a definition or 'in this video'. Follow one main idea from start to end, and say why something matters "
               "before how it works. Turn abstract words into concrete examples that can be seen. Use one comparison at most and "
               "keep it. Do not announce structure ('here are four reasons') except where a numbered list is required. Vary the "
               "length of sentences. End on what the viewer gains or can do next. Use only facts you were given.")


def direct_art(plan, config, models, key, ai=None):
    """The AI draws a scene for every line. Lines it misses keep the ready-made pictures, and the owner is told."""
    def ask(prompt):
        call = ai or (lambda m, p, k: v.ask_gemini(m, p, k, system=artist.SYSTEM, schema=artist.SCHEMA))
        best = sorted(models, key=lambda m: "lite" in m)          # drawing needs the stronger models first
        return keypool.run(best, key, lambda model, k: call(model, prompt, k))

    try:
        drawn, lines = artist.design(plan["scenes"], plan.get("topic") or "", ask)
    except wc.Cancelled:
        raise
    except Exception as ex:  # noqa: BLE001
        print(f"  no drawings: {type(ex).__name__}")
        drawn, lines = 0, len(a.segments(plan["scenes"]))
    if drawn < lines:
        tell_owner(f"Video Maker: the AI drew only {drawn} of {lines} scenes. Ready-made pictures were used for the rest.")
    return plan


def install():
    old_animate, old_prompt, old_write = v.animate_video, v.build_scene_prompt, v.write_scenes

    def write_scenes(config, models, key, topic, leads, done, ai=None, art_ai=None):
        plan = old_write(config, models, key, topic, leads, done, ai)
        if config.get("anim_visuals") not in ("pitch", "terminal") and (ai is None or art_ai):
            direct_art(plan, config, models, key, art_ai)
        return plan

    def animate_video(config, job_id, check_cancel, progress, assets=None, draw=draw):
        LOOK["visuals"] = config.get("anim_visuals") or ""
        return old_animate(config, job_id, check_cancel, progress, assets=assets, draw=draw)

    def build_scene_prompt(config, topic, own_script, leads, done):
        prompt = old_prompt(config, topic, own_script, leads, done)
        return f"{prompt}\n\n{vis.RULE}" if own_script else f"{prompt}\n\n{SCRIPT_RULE}\n\n{LIST_RULE}\n\n{vis.RULE}"

    v.animate_video, v.build_scene_prompt, v.write_scenes = animate_video, build_scene_prompt, write_scenes


if __name__ == "__main__":
    install()
    v.main()
