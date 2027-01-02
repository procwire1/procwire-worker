"""Video Maker, style "Animated drawings": the whole video is drawn by us, no stock clips.

Gemini plans scenes (layouts, icons, stick figures, short labels). Every line of narration is voiced on its own, so a drawing
appears at the exact moment its sentence starts. Layers are rasterised once in a headless browser (JavaScript off, network
blocked), animated with Pillow and encoded by ffmpeg. Shapes 9:16, 16:9 and 1:1. The music is composed here (no licences).
Needs: playwright (chromium), Pillow, edge-tts, and PW_ASSETS = a folder whose node_modules holds @tabler/icons and
@fontsource/patrick-hand (see video.yml)."""
import asyncio
import base64
import html
import io
import math
import os
import re
import subprocess
import wave
from array import array

FPS = 30
# Where things go for each shape: canvas, white card (x, y, w, h), title box (y, h), drawing area (x, y, w, h), subtitle line.
BOXES = {
    "9:16": {"size": (1080, 1920), "card": (50, 150, 980, 1440), "head": (200, 220), "body": (110, 470, 860, 1080), "sub": 1760},
    "16:9": {"size": (1920, 1080), "card": (160, 30, 1600, 870), "head": (60, 180), "body": (220, 270, 1480, 610), "sub": 1010},
    "1:1": {"size": (1080, 1080), "card": (30, 25, 1020, 880), "head": (50, 190), "body": (70, 265, 940, 620), "sub": 1010},
}
INK, GREEN, RED, GREY, PAPER = "#1d1f21", "#1f7a3a", "#c0271d", "#8b8f94", "#fbfaf7"
TONES = {"good": GREEN, "bad": RED}
LAYOUTS = ("statement", "steps", "checklist", "compare", "pitch", "terminal")
MAX_SCENES, MAX_ITEMS = 10, {"statement": 1, "steps": 4, "checklist": 5, "compare": 2, "pitch": 4, "terminal": 5}
MUSIC = ("calm", "upbeat")
# Football: fixed spots as (across, towards the opponent's goal), so the AI only chooses which move to show.
SPOTS = {"you": (0.5, 0.45), "left": (0.14, 0.68), "right": (0.86, 0.68), "back": (0.5, 0.16), "front": (0.5, 0.83)}
OPPONENTS = ((0.32, 0.57), (0.68, 0.57))
MOVES = ("pass_left", "pass_right", "pass_back", "pass_forward", "dribble", "run", "press", "scan", "space", "shoot")
GAP_LINE, GAP_SCENE, TAIL = 0.15, 0.4, 0.8

# Names from the Tabler icon set (MIT). The AI picks from this list; otherwise one is chosen from the words (pick_icon).
ICONS = """user users user-check user-x users-group friends mood-smile mood-sad brain bulb target flag trophy medal star heart
thumb-up thumb-down check x alert-triangle help-circle info-circle question-mark clock calendar hourglass bell eye ear message
messages mail phone device-mobile device-laptop device-desktop keyboard mouse wifi world cloud server database code terminal-2
bug lock lock-open key shield shield-check fingerprint search zoom-scan file file-text file-certificate clipboard
clipboard-check list-check notes pencil book books school certificate briefcase building building-store home shopping-cart
shopping-bag package truck credit-card cash coin coins wallet pig-money chart-line chart-bar chart-pie trending-up
trending-down calculator receipt discount gift rocket plane car bike bus run walk barbell ball-football ball-basketball
ball-tennis stretching activity heartbeat apple salad bread meat cup bottle droplet flame bolt sun moon cloud-rain leaf plant
plant-2 tree seedling recycle tools tool hammer settings adjustments robot cpu video camera photo microphone headphones music
player-play speakerphone hash at link share send download upload refresh repeat arrows-shuffle route map map-pin
compass stairs ladder door key-off puzzle cube dice chess scale gavel pray cross bed zzz first-aid-kit stethoscope pill
vaccine paw dog cat fish coffee chef-hat tools-kitchen-2 scissors needle shirt diamond crown confetti point
circle-check circle-x plus minus equal percentage infinity ban hand-stop hand-finger mood-happy mood-nervous""".split()

# A stick person 250 units tall with the feet at 0,0: arm and leg joints per pose.
POSES = {
    "stand":   (((-40, -120), (-52, -78)), ((40, -120), (52, -78)), ((-24, -40), (-34, 0)), ((24, -40), (34, 0))),
    "worried": (((-66, -148), (-34, -205)), ((66, -148), (34, -205)), ((-26, -42), (-36, 0)), ((26, -42), (36, 0))),
    "calm":    (((-48, -128), (-30, -92)), ((48, -128), (30, -92)), ((-22, -40), (-30, 0)), ((22, -40), (30, 0))),
    "talk":    (((-40, -118), (-50, -76)), ((56, -128), (98, -158)), ((-22, -40), (-30, 0)), ((22, -40), (30, 0))),
    "cheer":   (((-52, -182), (-70, -232)), ((52, -182), (70, -232)), ((-30, -42), (-46, 0)), ((30, -42), (46, 0))),
    "walk":    (((-34, -122), (-62, -92)), ((36, -118), (62, -132)), ((-20, -44), (-52, 0)), ((34, -48), (44, 0))),
}
MOUTHS = {"happy": "M-14,-193 Q0,-178 14,-193", "sad": "M-14,-186 Q0,-200 14,-186", "ok": "M-12,-190 L12,-190"}


# Word beginnings that suggest an icon, for when the AI names none (or one that does not exist).
HINTS = (("eye watch look see observ scan notic", "eye"), ("listen hear voice vocal tone sound", "ear"), ("ask question wonder curious", "help-circle"),
         ("talk speak say word conversation message reply", "messages"), ("mind brain think psycholog memor learn bias", "brain"),
         ("posture body stance gesture person people personal behav", "user"), ("group team friend family others social", "users"),
         ("goal target focus aim baseline normal", "target"), ("context environment world global", "world"), ("book read library stud lesson", "book"),
         ("time hour day daily schedule wait", "clock"), ("money price pay cash cost save sav budget", "coin"), ("grow increase profit sale result", "trending-up"),
         ("feel love care emotion heart kind", "heart"), ("happy smile comfort", "mood-smile"), ("sad stress anger angry fear", "mood-sad"),
         ("safe protect secur guard trust", "shield-check"), ("password lock private", "lock"), ("check verify confirm correct", "circle-check"),
         ("avoid stop never mistake wrong", "ban"), ("warn danger risk careful", "alert-triangle"), ("search find discover decode secret hidden signal clue", "search"),
         ("write note plan list", "clipboard-check"), ("phone mobile app", "device-mobile"), ("computer laptop online", "device-laptop"),
         ("idea tip insight master", "bulb"), ("win success best achiev", "trophy"), ("start launch begin", "rocket"),
         ("automat robot bot", "robot"), ("task todo chore checklist", "list-check"), ("report invoice document file", "file-text"),
         ("minute second quick fast slow", "clock"), ("week month year monday", "calendar"), ("build setup tool fix maintain broke break", "tools"),
         ("chang updat", "refresh"), ("sign warning", "alert-triangle"), ("sales chart data numbers", "chart-bar"), ("email inbox", "mail"), ("rare rarely seldom occasional", "hourglass"), ("step habit practice repeat", "repeat"))


def pick_icon(*words, default="bulb"):
    """The first hint matching a word: the label before the other text, its last word first."""
    for value in words:
        for word in reversed(re.findall(r"[a-z]+", str(value or "").lower())):      # the noun usually comes last
            for starts, icon in HINTS:
                if any(word == s or (len(s) > 3 and word.startswith(s)) for s in starts.split()):
                    return icon
    return default


# ---------- scenes ----------
def clip(value, limit):
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return s if len(s) <= limit else (s[:limit].rsplit(" ", 1)[0] or s[:limit])


def scenes_from(raw):
    """Whatever the AI returned, trimmed to what can be drawn. A scene without anything to say is dropped."""
    out = []
    for sc in (raw if isinstance(raw, list) else [])[:MAX_SCENES]:
        if not isinstance(sc, dict):
            continue
        layout = sc.get("layout") if sc.get("layout") in LAYOUTS else "steps"
        items = []
        for it in (sc.get("items") if isinstance(sc.get("items"), list) else [])[:MAX_ITEMS[layout]]:
            if not isinstance(it, dict):
                continue
            items.append({"say": clip(it.get("say"), 300), "label": clip(it.get("label"), 30), "sub": clip(it.get("sub"), 40),
                          "icon": it.get("icon") if it.get("icon") in ICONS and it.get("icon") != "point"
                          else pick_icon(it.get("label"), it.get("sub"), it.get("say"), sc.get("heading")),
                          "pose": it.get("pose") if it.get("pose") in POSES else "",
                          "mood": it.get("mood") if it.get("mood") in MOUTHS else "ok",
                          "bubble": clip(it.get("bubble"), 24), "tone": it.get("tone") if it.get("tone") in TONES else "plain",
                          "move": it.get("move") if it.get("move") in MOVES else "scan", "code": clip(it.get("code"), 34),
                          "visual": clip(it.get("visual"), 20).lower(),
                          "part_icons": [x if x in ICONS and x != "point" else "" for x in (it.get("part_icons") if isinstance(it.get("part_icons"), list) else [])[:4]],
                          "parts": [p for p in (clip(x, 22) for x in (it.get("parts") if isinstance(it.get("parts"), list) else [])[:4]) if p],
                          "cues": [(clip(c.get("word"), 30), c["icon"]) for c in (it.get("cues") if isinstance(it.get("cues"), list) else [])[:8]
                                   if isinstance(c, dict) and c.get("icon") in ICONS and c.get("icon") != "point"]})
        scene = {"layout": layout, "kicker": clip(sc.get("kicker"), 28), "heading": clip(sc.get("heading"), 36),
                 "say": clip(sc.get("say"), 400), "items": items}
        if scene["say"] or any(i["say"] for i in items):
            out.append(scene)
    return out


def segments(scenes):
    """One entry per spoken line: (scene index, item index or None, text)."""
    out = []
    for n, sc in enumerate(scenes):
        if sc["say"]:
            out.append((n, None, sc["say"]))
        out += [(n, i, it["say"]) for i, it in enumerate(sc["items"]) if it["say"]]
    return out


def no_repeats(scenes):
    """The AI sometimes writes a sentence twice (a scene's lead-in and again as its item). Say each sentence once."""
    def split(line):
        return [(s, tuple(re.findall(r"\w+", s.lower()))) for s in re.split(r"(?<=[.!?])\s+", line) if s]
    heard, out = set(), []

    def fresh(line, later=()):
        kept = []
        for sentence, key in split(line):
            if len(key) < 3 or (key not in heard and key not in later):     # short ones ("Yes.") may come again
                kept.append(sentence)
                heard.add(key)
        return " ".join(kept)

    for sc in scenes:
        say = fresh(sc["say"], {key for it in sc["items"] for _, key in split(it["say"])})
        items = []
        for it in sc["items"]:
            line = fresh(it["say"])
            if line or not it["say"]:
                items.append({**it, "say": line})
        if say or any(i["say"] for i in items):
            out.append({**sc, "say": say, "items": items})
    return out


def narration(scenes):
    return " ".join(t for _, _, t in segments(scenes))


# ---------- drawing (SVG strings; all text from the AI is escaped) ----------
def _line(pts, c=INK, w=11, dash=""):
    d = "M" + " L".join(f"{x},{y}" for x, y in pts)
    return f'<path d="{d}" fill="none" stroke="{c}" stroke-width="{w}" stroke-linecap="round" stroke-linejoin="round" stroke-dasharray="{dash}"/>'


def _circle(x, y, r, fill="none", c=INK, w=9):
    return f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}" stroke="{c}" stroke-width="{w}"/>'


def wrap(value, size, width, max_lines=2):
    """(lines, size): shrink the text until it fits the width."""
    words = value.split()
    while True:
        per = max(1, int(width / (size * 0.52)))
        out = []
        for word in words:
            if out and len(out[-1]) + 1 + len(word) <= per:
                out[-1] += " " + word
            else:
                out.append(word)
        if (len(out) <= max_lines and all(len(x) <= per for x in out)) or size <= 26:
            return out[:max_lines], size
        size -= 3


def _text(x, y, value, size, width, c=INK, anchor="middle", max_lines=2):
    """Text centred vertically on y. Returns (svg, height)."""
    if not value:
        return "", 0
    rows, size = wrap(value, size, width, max_lines)
    top = y - (len(rows) - 1) * size * 0.5 + size * 0.35
    return "".join(f'<text x="{x}" y="{top + i * size:.0f}" font-size="{size}" fill="{c}" text-anchor="{anchor}">{html.escape(r)}</text>'
                   for i, r in enumerate(rows)), len(rows) * size


def _arrow(x, y1, y2):
    return _line([(x, y1), (x, y2)], w=9) + _line([(x - 17, y2 - 22), (x, y2), (x + 17, y2 - 22)], w=9)


def _person(x, y, it, scale=1.0, c=INK):
    la, ra, ll, rl = POSES[it["pose"] or "stand"]
    g = "".join(_line(p, c) for p in ([(0, -168), (0, -82)], [(0, -150), *la], [(0, -150), *ra], [(0, -82), *ll], [(0, -82), *rl]))
    g += _circle(0, -204, 34, PAPER, c, 10) + _circle(-12, -210, 4, c, c, 2) + _circle(12, -210, 4, c, c, 2)
    g += f'<path d="{MOUTHS[it["mood"]]}" fill="none" stroke="{c}" stroke-width="6" stroke-linecap="round"/>'
    return f'<g transform="translate({x},{y}) scale({scale})">{g}</g>'


def _icon(icons_dir, name, x, y, size, c):
    with open(os.path.join(icons_dir, name + ".svg"), encoding="utf-8") as f:
        s = f.read()
    inner = s[s.index(">", s.index("<svg")) + 1:s.rindex("</svg>")]
    return (f'<g transform="translate({x - size / 2},{y - size / 2}) scale({size / 24})" fill="none" stroke="{c}" stroke-width="1.7" '
            f'stroke-linecap="round" stroke-linejoin="round">{inner}</g>')


def _figure(icons_dir, it, x, y, r, colour):
    """A stick person when a pose was asked for, else the icon in a circle. Centred on x,y, about 2r tall."""
    if it["pose"]:
        return _person(x, y + r, it, r * 2 / 250, INK)
    return _circle(x, y, r, PAPER, colour, 7) + _icon(icons_dir, it["icon"], x, y, r * 1.25, colour)


def header_svg(scene, box=BOXES["9:16"]):
    cx, cy, cw, _ = box["card"]
    y, h = box["head"]
    mid, width = cx + cw / 2, cw - 160
    kicker, _ = _text(mid, y + h * 0.28, scene["kicker"].upper(), min(54, h * 0.27), width, INK, max_lines=1)
    heading, _ = _text(mid, y + h * (0.68 if scene["kicker"] else 0.5), scene["heading"].upper(), min(80, h * 0.4), width, GREEN,
                       max_lines=1 if scene["kicker"] else 2)
    return f'<rect x="{cx + 50}" y="{y}" width="{cw - 100}" height="{h}" rx="20" fill="none" stroke="{INK}" stroke-width="7"/>' + kicker + heading


def _badge(x, y, r, bad, c):
    d = r * 0.4
    mark = (_line([(x - d, y - d), (x + d, y + d)], c, 9) + _line([(x + d, y - d), (x - d, y + d)], c, 9)) if bad \
        else _line([(x - d, y), (x - d * 0.2, y + d * 0.8), (x + d, y - d * 0.7)], c, 9)
    return _circle(x, y, r, PAPER, c, 7) + mark


def _statement(icons_dir, it, box, colour):
    bx, by, bw, bh = box["body"]
    if bw > bh * 1.3:                                   # wide: drawing on the left, words on the right
        r = min(bh * 0.4, bw * 0.17)
        g = _figure(icons_dir, it, bx + bw * 0.24, by + bh * 0.5, r, colour)
        x, width = bx + bw * 0.7, bw * 0.52
        return g + _text(x, by + bh * 0.4, it["label"].upper(), 96, width, colour)[0] + _text(x, by + bh * 0.68, it["sub"], 54, width, GREY)[0]
    g = _figure(icons_dir, it, bx + bw / 2, by + bh * 0.31, bh * 0.2, colour)
    return g + _text(bx + bw / 2, by + bh * 0.66, it["label"].upper(), 110, bw, colour)[0] \
        + _text(bx + bw / 2, by + bh * 0.84, it["sub"], 60, bw - 20, GREY)[0]


def _compare(icons_dir, it, i, box, colour):
    bx, by, bw, bh = box["body"]
    x, width = bx + bw * (0.25 if i == 0 else 0.75), bw * 0.46
    r = min(bh * 0.17, width * 0.35)
    g = _badge(x, by + 44, 40, colour == RED, colour) + _figure(icons_dir, it, x, by + bh * 0.38, r, colour)
    g += _text(x, by + bh * 0.68, it["label"].upper(), 66, width, colour, max_lines=2)[0]
    g += _text(x, by + bh * 0.86, it["sub"], 46, width, GREY, max_lines=2)[0]
    if i == 1:
        g += _line([(bx + bw / 2, by + 10), (bx + bw / 2, by + bh - 10)], GREY, 5, "18 18")
    return g


def _columns(icons_dir, scene, i, box, colour):
    """Steps side by side, for wide and square videos."""
    it, n = scene["items"][i], len(scene["items"])
    bx, by, bw, bh = box["body"]
    col = bw / n
    x, r = bx + col * (i + 0.5), min(col * 0.3, bh * 0.2)
    y = by + bh * 0.38
    g = _figure(icons_dir, it, x, y, r, colour)
    if it["bubble"]:
        g += f'<rect x="{x - col * 0.46}" y="{by}" width="{col * 0.92}" height="70" rx="32" fill="{PAPER}" stroke="{colour}" stroke-width="6"/>'
        g += _text(x, by + 35, it["bubble"], 38, col * 0.82, colour, max_lines=1)[0]
    g += _text(x, by + bh * 0.70, it["label"].upper(), 60, col - 30, colour)[0] + _text(x, by + bh * 0.88, it["sub"], 40, col - 30, GREY)[0]
    if i < n - 1 and n < 4:
        a, b = x + col * 0.36, x + col * 0.64
        g += _line([(a, y), (b, y)], w=9) + _line([(b - 20, y - 16), (b, y), (b - 20, y + 16)], w=9)
    return g


def _rows(icons_dir, scene, i, box, colour):
    """Steps or a checklist, one under the other."""
    it, layout, n = scene["items"][i], scene["layout"], len(scene["items"])
    bx, by, bw, bh = box["body"]
    step = bh / n
    y, r = int(by + step * (i + 0.5)), int(min(112, step * 0.36))
    k = min(1.0, step / 170)                            # smaller text when the rows are tight
    x = int(bx + max(r, 80) + (bw - 860) * 0.25 + 40)
    g = _figure(icons_dir, it, x, y, r, colour)
    if layout == "checklist":
        g += _badge(x + r, y + r - 12 * k, max(20, 30 * k), it["tone"] == "bad", colour if it["tone"] != "plain" else GREEN)
    elif i < n - 1:
        g += _arrow(x, y + r + 12, int(y + step - r - 12))
    left = x + r + 50
    width = bx + bw - left - 10
    if it["bubble"] and step >= 230:
        g += f'<rect x="{left}" y="{y - 112}" width="{width - 40}" height="84" rx="36" fill="{PAPER}" stroke="{colour}" stroke-width="6"/>'
        g += _text(left + (width - 40) / 2, y - 70, it["bubble"], 44, width - 90, colour, max_lines=1)[0]
        g += _text(left, y + 22, it["label"].upper(), 56, width, colour, "start", 1)[0] + _text(left, y + 82, it["sub"], 40, width, GREY, "start", 1)[0]
    else:
        size, small = max(40, 76 * k), max(30, 52 * k)
        g += _text(left, y - (size * 0.45 if it["sub"] else 0), it["label"].upper(), size, width, colour, "start", 1)[0]
        g += _text(left, y + small * 1.1, it["sub"], small, width, GREY, "start", 1)[0]
    return g


# ---------- football pitch ----------
def _pitch_area(box):
    """(x, y, w, h, upright): the grass, with room under it for one caption."""
    bx, by, bw, bh = box["body"]
    upright = bh >= bw
    w = min(bw, 780 if upright else 1100)
    h = bh - (190 if upright else 110)
    return bx + (bw - w) / 2, by, w, h, upright


def _spot(area, across, forward):
    x, y, w, h, upright = area
    if upright:
        return round(x + across * w), round(y + (1 - forward) * h)
    return round(x + forward * w), round(y + across * h)


def _move_arrow(a, b, c="#ffd60a", dash="", short=52):
    length = math.dist(a, b) or 1
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    a2 = (round(a[0] + ux * short), round(a[1] + uy * short))
    b2 = (round(b[0] - ux * short), round(b[1] - uy * short))
    angle = math.atan2(uy, ux)
    head = [(round(b2[0] - 30 * math.cos(angle + d)), round(b2[1] - 30 * math.sin(angle + d))) for d in (0.55, -0.55)]
    return _line([a2, b2], c, 11, dash) + _line([head[0], b2, head[1]], c, 11)


def pitch_base(box):
    area = _pitch_area(box)
    x, y, w, h, upright = area
    stripes = "".join(f'<rect x="{x}" y="{y + i * h / 4}" width="{w}" height="{h / 8}" fill="#46995a"/>' for i in range(4))

    def rect(a, f, a2, f2):
        p, q = _spot(area, a, f), _spot(area, a2, f2)
        return f'<rect x="{min(p[0], q[0])}" y="{min(p[1], q[1])}" width="{abs(q[0] - p[0])}" height="{abs(q[1] - p[1])}"/>'
    half = _line([_spot(area, 0.03, 0.5), _spot(area, 0.97, 0.5)], "#fff", 5)
    cx, cy = _spot(area, 0.5, 0.5)
    g = f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="#3d8b4f"/>' + stripes + half
    g += (f'<g stroke="#fff" stroke-width="5" fill="none">{rect(0.03, 0.02, 0.97, 0.98)}{rect(0.28, 0.02, 0.72, 0.14)}'
          f'{rect(0.28, 0.86, 0.72, 0.98)}<circle cx="{cx}" cy="{cy}" r="{round(min(w, h) * 0.11)}"/></g>')
    for name, (a, f) in SPOTS.items():
        px, py = _spot(area, a, f)
        g += _circle(px, py, 40, "#1d4ed8" if name != "you" else "#0b2a7a", "#ffd60a" if name == "you" else "#fff", 8)
        if name == "you":
            g += _text(px, py, "YOU", 30, 90, "#fff", max_lines=1)[0]
    for a, f in OPPONENTS:
        g += _circle(*_spot(area, a, f), 40, RED, "#fff", 8)
    bx, by = _spot(area, 0.56, 0.42)
    return g + _circle(bx, by, 17, "#fff", INK, 5)


def pitch_move(box, move):
    area = _pitch_area(box)
    you = _spot(area, *SPOTS["you"])
    target = {"pass_left": "left", "pass_right": "right", "pass_back": "back", "pass_forward": "front"}.get(move)
    if target:
        return _move_arrow(you, _spot(area, *SPOTS[target]))
    if move == "dribble":
        return _move_arrow(you, _spot(area, 0.5, 0.68), "#fff", "24 18")
    if move == "run":
        return _move_arrow(_spot(area, *SPOTS["left"]), _spot(area, 0.24, 0.94), "#fff", "24 18")
    if move == "press":
        return "".join(_move_arrow(_spot(area, *o), you, "#ff5a4d") for o in OPPONENTS)
    if move == "scan":
        return "".join(_line([you, _spot(area, *SPOTS[n])], "#fff", 5, "6 20") for n in ("left", "right", "back", "front"))
    if move == "space":
        x, y = _spot(area, 0.8, 0.42)
        return f'<circle cx="{x}" cy="{y}" r="86" fill="#ffd60a" fill-opacity="0.45"/>' + _text(x, y, "SPACE", 42, 170, INK, max_lines=1)[0]
    return _move_arrow(_spot(area, *SPOTS["front"]), _spot(area, 0.5, 1.02), "#ffd60a", "", 30)


def _caption(box, it, colour, top):
    bx, by, bw, bh = box["body"]
    room = by + bh - top
    if room < 150 or not it["sub"]:
        joined = it["label"].upper() + (f" - {it['sub']}" if it["sub"] else "")
        return _text(bx + bw / 2, top + room / 2, joined, 54, bw, colour, max_lines=1)[0]
    return _text(bx + bw / 2, top + room * 0.35, it["label"].upper(), 66, bw, colour, max_lines=1)[0] \
        + _text(bx + bw / 2, top + room * 0.75, it["sub"], 44, bw, GREY, max_lines=1)[0]


# ---------- computer screen ----------
def _screen_area(box):
    bx, by, bw, bh = box["body"]
    w = min(bw, 1200)
    return bx + (bw - w) / 2, by, w, bh * (0.72 if bh >= bw else 0.78)


def screen_base(box):
    x, y, w, h = _screen_area(box)
    dots = "".join(_circle(x + 36 + i * 34, y + 32, 10, c, c, 1) for i, c in enumerate((RED, "#f4c542", GREEN)))
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="20" fill="#17191c"/>' + dots


def screen_line(box, i, n, it):
    x, y, w, h = _screen_area(box)
    row = min(96, (h - 90) / max(1, n))
    colour = {"good": "#6ee7a0", "bad": "#ff7b72"}.get(it["tone"], "#fff")
    value = "> " + (it["code"] or it["label"])
    return _text(x + 40, y + 80 + row * (i + 0.5), value, min(52, row * 0.7), w - 70, colour, "start", 1)[0]


# ---------- beats: one picture for every few spoken words ----------
OWN_LAYOUTS = ("pitch", "terminal")      # these already draw what each sentence says
WEAK = {"a", "an", "the", "to", "of", "and", "or", "is", "in", "on", "for", "with", "your", "you", "it", "that", "if", "but"}


def phrases(line, most=5):
    """The line cut into short runs of its own words, at punctuation first."""
    out, now = [], []
    for token in line.split():
        now.append(token)
        stop = token[-1] in ".,;:!?\u2014" and len(now) >= 2
        if stop or (len(now) >= most and token.lower() not in WEAK) or len(now) >= most + 2:
            out.append(now)
            now = []
    if now:
        if len(now) == 1 and out and out[-1][-1][-1] not in ".!?":
            out[-1] += now
        else:
            out.append(now)
    return out


def token_times(tokens, heard, begin, end):
    """When each written word starts, from the voice's own word times. Words it does not report are spread evenly."""
    def plain(s):
        return re.sub(r"\W+", "", s.lower())
    times, at = [None] * len(tokens), 0
    for i, token in enumerate(tokens):
        for j in range(at, min(at + 4, len(heard))):
            a, b = plain(token), plain(heard[j][2])
            if a and b and (a.startswith(b) or b.startswith(a)):
                times[i], at = heard[j][0], j + 1
                break
    last, k = begin, 0
    while k < len(times):
        if times[k] is None:
            m = k
            while m < len(times) and times[m] is None:
                m += 1
            upto = times[m] if m < len(times) else end
            for n in range(k, m):
                times[n] = last + (upto - last) * (n - k + (1 if k else 0)) / (m - k + 1)
            k = m
        else:
            last = times[k]
            k += 1
    return times


def beats(scenes, parts, starts, words, total):
    """[{at, scene, item, words, times, icon, colour, chip, pose}] for every layout that has no drawing of its own."""
    out, used = [], ""
    for k, ((n, i, line), begin) in enumerate(zip(parts, starts)):
        scene = scenes[n]
        if scene["layout"] in OWN_LAYOUTS:
            continue
        end = starts[k + 1] if k + 1 < len(starts) else total
        it = scene["items"][i] if i is not None else None
        colour = TONES.get(it["tone"], INK) if it else INK
        if it and scene["layout"] == "compare" and it["tone"] == "plain":
            colour = RED if i == 0 else GREEN
        groups = phrases(line)
        times = token_times(line.split(), [w for w in words if begin - 0.01 <= w[0] < end], begin, end)
        done = 0
        for g, group in enumerate(groups):
            said = {re.sub(r"\W+", "", w.lower()) for w in group}
            cued = next((icon for word, icon in (it["cues"] if it else []) if re.sub(r"\W+", "", word.lower()) in said), None)
            icon = cued or pick_icon(" ".join(group), default=None) or (it["icon"] if it else pick_icon(scene["heading"]))
            if not cued and icon == used:      # never the same picture twice in a row
                icon = next((x for x in ((it["icon"] if it else "bulb"), "point", "hand-finger", "bulb") if x != used and x != "point"), "bulb")
            used = icon
            out.append({"at": begin if g == 0 else times[done], "scene": n, "item": i, "words": group,
                        "times": times[done:done + len(group)], "icon": icon, "colour": colour,
                        "chip": (it["label"] if it else scene["kicker"]).upper(),
                        "pose": it["pose"] if it and g == 0 else "", "mood": it["mood"] if it else "ok"})
            done += len(group)
    return out


def beat_picture(icons_dir, beat, box):
    """The big drawing of one beat, with its small title above."""
    bx, by, bw, bh = box["body"]
    wide = bw > bh * 1.3
    x, y = bx + bw * (0.24 if wide else 0.5), by + bh * (0.55 if wide else 0.37)
    r = min(bh * (0.34 if wide else 0.24), bw * 0.3)
    colour = beat["colour"]
    g = "".join(_line([(round(x + math.cos(a) * r * 1.18), round(y + math.sin(a) * r * 1.18)),
                       (round(x + math.cos(a) * r * 1.34), round(y + math.sin(a) * r * 1.34))], colour, 9)
                for a in (math.pi * k / 4 + math.pi / 8 for k in range(8)))
    it = {"pose": beat["pose"], "icon": beat["icon"], "mood": beat["mood"]}
    return g + _figure(icons_dir, it, x, y, r, colour)


def beat_chip(beat, box):
    bx, by, bw, bh = box["body"]
    if not beat["chip"]:
        return ""
    text, _ = _text(bx + bw / 2, by + 34, beat["chip"], 48, bw - 80, PAPER, max_lines=1)
    w = min(bw, len(beat["chip"]) * 26 + 90)
    return f'<rect x="{bx + (bw - w) / 2}" y="{by}" width="{w}" height="72" rx="36" fill="{beat["colour"]}"/>' + text


def beat_words(beat, lit, box):
    """The words being spoken, large, with word number `lit` highlighted."""
    bx, by, bw, bh = box["body"]
    wide = bw > bh * 1.3
    x, y, width = bx + bw * (0.72 if wide else 0.5), by + bh * (0.55 if wide else 0.81), bw * (0.52 if wide else 1.0)
    rows, size = wrap(" ".join(beat["words"]).upper(), 92, width - 20, 3)
    top = y - (len(rows) - 1) * size * 0.55 + size * 0.35
    out, n = "", 0
    for r, row in enumerate(rows):
        spans = []
        for word in row.split():
            fill = (RED if beat["colour"] == RED else GREEN) if n == lit else INK
            spans.append(f'<tspan fill="{fill}">{html.escape(word)}</tspan>')
            n += 1
        out += f'<text x="{x}" y="{top + r * size * 1.1:.0f}" font-size="{size}" text-anchor="middle">{" ".join(spans)}</text>'
    return out


# ---------- one scene ----------
def base_svg(scene, box):
    """What is on the card as soon as the scene starts."""
    extra = pitch_base(box) if scene["layout"] == "pitch" else screen_base(box) if scene["layout"] == "terminal" else ""
    return header_svg(scene, box) + extra


def item_svg(icons_dir, scene, i, box=BOXES["9:16"]):
    """(drawing that stays, caption that is replaced by the next item's caption or "")."""
    it, layout = scene["items"][i], scene["layout"]
    colour = TONES.get(it["tone"], INK)
    bx, by, bw, bh = box["body"]
    if layout == "statement":
        return _statement(icons_dir, it, box, colour), ""
    if layout == "compare":
        return _compare(icons_dir, it, i, box, TONES.get(it["tone"], RED if i == 0 else GREEN)), ""
    if layout == "pitch":
        area = _pitch_area(box)
        return pitch_move(box, it["move"]), _caption(box, it, colour, area[1] + area[3])
    if layout == "terminal":
        _, y, _, h = _screen_area(box)
        return screen_line(box, i, len(scene["items"]), it), _caption(box, it, colour, y + h)
    if layout == "steps" and bw > bh * 1.3:
        return _columns(icons_dir, scene, i, box, colour), ""
    return _rows(icons_dir, scene, i, box, colour), ""


def background_svg(box=BOXES["9:16"]):
    w, h = box["size"]
    grid = "".join(f'<path d="M{i},0 V{h}"/>' for i in range(0, w + 1, 108)) + "".join(f'<path d="M0,{i} H{w}"/>' for i in range(0, h + 1, 108))
    cx, cy, cw, ch = box["card"]
    return (f'<rect width="{w}" height="{h}" fill="#26282b"/><g stroke="#3c4045" stroke-width="3">{grid}</g>'
            f'<rect x="{cx}" y="{cy}" width="{cw}" height="{ch}" rx="22" fill="{PAPER}"/>')


def word_svg(word, colour, size, box=BOXES["9:16"]):
    w = box["size"][0]
    rows, size = wrap(word.upper(), size, w - 100, 1)
    return (f'<text x="{w / 2}" y="{box["sub"]}" font-size="{size}" text-anchor="middle" fill="{colour}" stroke="#000" stroke-width="12" '
            f'stroke-linejoin="round" paint-order="stroke">{html.escape(rows[0] if rows else "")}</text>')


class Painter:
    """SVG -> transparent PIL layer cropped to what was drawn: (image, x, y)."""

    def __init__(self, assets, size=(1080, 1920)):
        from playwright.sync_api import sync_playwright
        self.size = size
        mods = os.path.join(assets, "node_modules")
        self.icons = os.path.join(mods, "@tabler", "icons", "icons", "outline")
        with open(os.path.join(mods, "@fontsource", "patrick-hand", "files", "patrick-hand-latin-400-normal.woff2"), "rb") as f:
            font = base64.b64encode(f.read()).decode()
        self.style = (f"<style>@font-face{{font-family:PH;src:url(data:font/woff2;base64,{font}) format('woff2')}}"
                      "html,body{margin:0;background:transparent}svg{font-family:PH,sans-serif;display:block}</style>")
        self.play = sync_playwright().start()
        # the browser gets none of the app's secrets
        clean = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH") if os.environ.get(k)}
        self.browser = self.play.chromium.launch(env=clean)
        context = self.browser.new_context(viewport={"width": size[0], "height": size[1]}, java_script_enabled=False)
        context.route("**/*", lambda route: route.abort() if route.request.url.startswith("http") else route.continue_())
        self.page = context.new_page()

    def layer(self, body):
        from PIL import Image
        self.page.set_content(f'{self.style}<svg xmlns="http://www.w3.org/2000/svg" width="{self.size[0]}" height="{self.size[1]}">{body}</svg>')
        image = Image.open(io.BytesIO(self.page.screenshot(omit_background=True))).convert("RGBA")
        box = image.getchannel("A").getbbox() or (0, 0, 1, 1)
        return image.crop(box), box[0], box[1]

    def close(self):
        self.browser.close()
        self.play.stop()


# ---------- voice ----------
def edge_speak(text, path, voice, rate):
    """Write one line as MP3. Returns [(start seconds, end seconds, word)] from the voice itself."""
    import edge_tts
    words = []

    async def go():
        call = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
        with open(path, "wb") as f:
            async for chunk in call.stream():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    start = chunk["offset"] / 1e7
                    words.append((start, start + chunk["duration"] / 1e7, html.unescape(chunk["text"])))
    for attempt in (1, 2, 3):
        words.clear()
        try:
            asyncio.run(asyncio.wait_for(go(), 60))
            if os.path.getsize(path) > 0:
                return words
        except Exception:  # noqa: BLE001  the voice service drops a request now and then
            if attempt == 3:
                raise
    raise RuntimeError("the voice service returned no sound")


def _seconds(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=60, check=True)
    return float(r.stdout.strip())


def voice_track(parts, folder, voice, rate, speak, check):
    """Voice every line and join them. Returns (wav path, [start of each line], [(start, end, word)], total seconds)."""
    starts, words, files, t = [], [], [], 0.0
    for n, (scene, _, line) in enumerate(parts):
        check()
        mp3, wav = os.path.join(folder, f"l{n}.mp3"), os.path.join(folder, f"l{n}.wav")
        found = speak(line, mp3, voice, rate)
        last = n == len(parts) - 1
        pause = TAIL if last else GAP_SCENE if parts[n + 1][0] != scene else GAP_LINE
        seconds = _seconds(mp3) + pause
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", mp3, "-af", "apad", "-t", f"{seconds:.3f}", "-ar", "44100", "-ac", "2", wav],
                       check=True, timeout=120)
        starts.append(t)
        words += [(t + a, t + b, w) for a, b, w in found]
        files.append(wav)
        t += seconds
    listing = os.path.join(folder, "lines.txt")
    with open(listing, "w", encoding="utf-8") as f:
        f.write("".join(f"file '{os.path.basename(p)}'\n" for p in files))
    joined = os.path.join(folder, "voice.wav")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", joined],
                   check=True, timeout=300)
    return joined, starts, words, t


# ---------- music (composed here, so there is nothing to license) ----------
def _tone(buf, rate, at, length, freq, volume, attack, harmonics=((1, 1.0), (2, 0.25))):
    start, n = int(at * rate), int(length * rate)
    for i in range(n):
        t = i / rate
        env = min(1.0, t / attack) * min(1.0, (length - t) / (length * 0.45))
        v = sum(a * math.sin(2 * math.pi * freq * h * t) for h, a in harmonics)
        buf[(start + i) % len(buf)] += v * env * volume


def music_loop(path, mood, rate=22050):
    """A four-chord loop (C, A minor, F, G) as a WAV file."""
    chords = ((261.6, 329.6, 392.0), (220.0, 261.6, 329.6), (174.6, 220.0, 261.6), (196.0, 246.9, 293.7))
    bar = 2.2 if mood == "upbeat" else 3.6
    buf = [0.0] * int(bar * len(chords) * rate)
    for c, notes in enumerate(chords):
        at = c * bar
        for f in notes:
            _tone(buf, rate, at, bar * 1.15, f, 0.07 if mood == "calm" else 0.04, bar * 0.3, ((1, 1.0),))
        _tone(buf, rate, at, bar, notes[0] / 2, 0.14, 0.05)
        beats = 8 if mood == "upbeat" else 4
        for k in range(beats):
            _tone(buf, rate, at + k * bar / beats, bar / beats * 1.3, notes[(0, 1, 2, 1)[k % 4]] * 2, 0.09, 0.008)
        if mood == "upbeat":
            for k in range(4):                          # a soft low drum on every beat
                start, n = int((at + k * bar / 4) * rate), int(0.12 * rate)
                for i in range(n):
                    t = i / rate
                    buf[(start + i) % len(buf)] += 0.3 * math.sin(2 * math.pi * (90 - 300 * t) * t) * (1 - i / n) ** 2
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array("h", (int(max(-1.0, min(1.0, v)) * 30000) for v in buf)).tobytes())


def add_music(voice, folder, mood, volume, total):
    loop, mixed = os.path.join(folder, "loop.wav"), os.path.join(folder, "mixed.wav")
    music_loop(loop, mood)
    graph = (f"[1:a]volume={volume:.2f},afade=t=out:st={max(0.0, total - 1.5):.2f}:d=1.5[m];"
             "[0:a][m]amix=inputs=2:duration=first:normalize=0[a]")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", voice, "-stream_loop", "-1", "-i", loop, "-filter_complex", graph,
                    "-map", "[a]", "-ar", "44100", "-ac", "2", mixed], check=True, timeout=300)
    return mixed


# ---------- animation ----------
def _pop(age, length=0.32):
    """0..1 progress with a small overshoot."""
    p = min(1.0, max(0.0, age / length))
    return 1 + 2.4 * (p - 1) ** 3 + 1.4 * (p - 1) ** 2, min(1.0, p * 1.8)


def _stamp(canvas, layer, scale=1.0, alpha=1.0, dy=0):
    from PIL import Image
    image, x, y = layer
    if abs(scale - 1) > 0.005:
        w, h = max(1, round(image.width * scale)), max(1, round(image.height * scale))
        x, y = x + (image.width - w) // 2, y + (image.height - h) // 2
        image = image.resize((w, h), Image.BILINEAR)
    mask = image.getchannel("A")
    if alpha < 0.999:
        mask = mask.point(lambda v: int(v * alpha))
    canvas.paste(image, (x, y + dy), mask)


def timeline(parts, starts, total, scenes):
    """[(scene start, scene end, {item index: time it appears})]. A line-less item appears with the one before it."""
    first = {}
    for (scene, _, _), at in zip(parts, starts):
        first.setdefault(scene, at)
    order = sorted(first)
    out = {}
    for k, n in enumerate(order):
        begin, end = first[n], first[order[k + 1]] if k + 1 < len(order) else total
        said = {i: at for (scene, i, _), at in zip(parts, starts) if scene == n and i is not None}
        if scenes[n]["layout"] == "statement":   # one big drawing: never leave the card empty while the lead-in is spoken
            said = {i: begin + 0.2 for i in said}
        if 0 in said:                            # likewise for the first item of any card
            said[0] = begin + 0.2
        shown, last = {}, begin + 0.2
        for i in range(len(scenes[n]["items"])):
            last = said.get(i, last)
            shown[i] = last
        out[n] = (begin, end, shown)
    return out


def render(scenes, out_path, assets, voice="en-US-AriaNeural", rate="+0%", subtitles=True, colour="#ffd60a", size=130,
           speak=edge_speak, check=lambda: None, progress=lambda minutes: None, aspect="9:16", music="none", music_volume=0.2):
    """Draw and voice the scenes into out_path (MP4). check() raises to stop."""
    import time
    parts = segments(scenes)
    if not parts:
        raise RuntimeError("there is nothing to say in this video")
    folder = os.path.dirname(out_path)
    audio, starts, words, total = voice_track(parts, folder, voice, rate, speak, check)
    if total > 200:
        raise RuntimeError("the script is too long for an animated video; choose a shorter length")
    plan = timeline(parts, starts, total, scenes)
    if music in MUSIC:
        audio = add_music(audio, folder, music, music_volume, total)
    box = BOXES.get(aspect, BOXES["9:16"])
    width, height = box["size"]
    if height < 1920:
        size = min(size, 120)                           # less room under the card
    painter = Painter(assets, box["size"])
    try:
        background = painter.layer(background_svg(box))[0].convert("RGB")
        headers = {n: painter.layer(base_svg(scenes[n], box)) for n in plan}
        items, captions = {}, {}
        shots = beats(scenes, parts, starts, words, total)
        art = [(painter.layer(beat_picture(painter.icons, b, box)), painter.layer(beat_chip(b, box)) if b["chip"] else None,
                [painter.layer(beat_words(b, k, box)) for k in range(len(b["words"]))] if subtitles else []) for b in shots]
        for n in plan:
            for i in range(len(scenes[n]["items"]) if scenes[n]["layout"] in OWN_LAYOUTS else 0):
                drawing, caption = item_svg(painter.icons, scenes[n], i, box)
                items[(n, i)] = painter.layer(drawing)
                if caption:
                    captions[(n, i)] = painter.layer(caption)
        cache, shown_words = {}, []
        if subtitles:
            for i, (a, b, word) in enumerate(words):
                key = word.upper()
                if key not in cache:
                    cache[key] = painter.layer(word_svg(word, colour, size, box))
                nxt = words[i + 1][0] if i + 1 < len(words) else total
                shown_words.append((a, min(max(b, nxt), b + 0.6), cache[key]))
    finally:
        painter.close()

    encoder = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(FPS), "-i", "-",
         "-i", audio, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-maxrate", "3M", "-bufsize", "6M", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", out_path], stdin=subprocess.PIPE)
    began, noted, w, s = time.monotonic(), 0, 0, 0
    order = sorted(plan)
    try:
        for f in range(int(total * FPS)):
            t = f / FPS
            if f % 150 == 0:
                check()
                if int((time.monotonic() - began) // 180) > noted:
                    noted = int((time.monotonic() - began) // 180)
                    progress(noted * 3)
            n = next((k for k in reversed(order) if plan[k][0] <= t), order[0])
            begin, _, appear = plan[n]
            canvas = background.copy()
            scale, alpha = _pop(t - begin)
            _stamp(canvas, headers[n], scale, alpha)
            layout, current = scenes[n]["layout"], None
            drawn = layout in OWN_LAYOUTS
            for i, at in (appear.items() if drawn else ()):
                if t < at or (layout == "pitch" and any(at < later <= t for later in appear.values())):
                    continue                            # the pitch shows only the move being talked about
                current, age = i, t - at
                if layout == "terminal":                # typed from left to right
                    image, x, y = items[(n, i)]
                    shown = max(1, round(image.width * min(1.0, age / 0.7)))
                    _stamp(canvas, (image.crop((0, 0, shown, image.height)), x, y))
                elif layout == "pitch":
                    _stamp(canvas, items[(n, i)], 1.0, min(1.0, age / 0.35))
                else:
                    scale, alpha = _pop(age)
                    _stamp(canvas, items[(n, i)], scale, alpha, round(5 * math.sin(age * 2.4)) if age > 0.32 else 0)
            if (n, current) in captions:
                scale, alpha = _pop(t - appear[current])
                _stamp(canvas, captions[(n, current)], scale, alpha)
            while w < len(shown_words) and shown_words[w][1] <= t:
                w += 1
            if not drawn and shots:
                while s + 1 < len(shots) and shots[s + 1]["at"] <= t:
                    s += 1
                beat, (picture, chip, lines) = shots[s], art[s]
                age = max(0.0, t - beat["at"])
                scale, alpha = _pop(age, 0.2)
                slide = round((1 - min(1.0, age / 0.16)) ** 2 * 140) * (1 if s % 2 else -1)
                image, x, y = picture
                _stamp(canvas, (image, x + slide, y), (0.55 + 0.45 * scale) * (1 + 0.025 * math.sin(age * 9)), alpha)
                if chip:
                    _stamp(canvas, chip)
                if lines:
                    lit = max([k for k, at in enumerate(beat["times"]) if at <= t] or [0])
                    _stamp(canvas, lines[lit], 1.0, alpha, round((1 - min(1.0, age / 0.15)) * 50))
            if drawn and w < len(shown_words) and shown_words[w][0] <= t:
                scale, alpha = _pop(t - shown_words[w][0], 0.16)
                _stamp(canvas, shown_words[w][2], 0.85 + 0.15 * scale, alpha)
            encoder.stdin.write(canvas.tobytes())
        encoder.stdin.close()
        if encoder.wait(timeout=600) != 0:
            raise RuntimeError("the video could not be encoded")
    finally:
        if encoder.poll() is None:
            encoder.kill()
    return out_path
