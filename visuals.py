"""Video Maker: pictures chosen by how the ideas in a sentence relate, not by its topic. An add-on to director.py.

The AI names a `visual` for each sentence and gives its short `parts`; every shot here draws any words. A video gets its own
look (sketch or solid cards, backdrop, mirrored layouts) from its narration, so two videos do not look the same.

Design ideas: relationship-based layouts as in AntV Infographic (MIT, https://github.com/antvis/Infographic) and stroke-by-stroke,
hand-drawn reveals as in chalkboard (MIT, https://github.com/Atharva-Kanherkar/chalkboard). All drawing code here is our own."""
import math
import random
import re
import zlib

WHITE, DARK, RED, GREEN = "#ffffff", "#111318", "#ff5a4d", "#37d67a"

# name -> (fewest parts it needs, most it shows, what the AI is told)
VISUALS = {
    "exchange": (2, 2, "something passes between two sides: parts = [who sends, who answers]"),
    "versus": (2, 2, "two things compared: parts = [the first or worse one, the second or better one]"),
    "cycle": (3, 4, "steps that repeat in a loop"),
    "timeline": (2, 4, "events or stages over time, in order"),
    "stairs": (2, 4, "growth or levels going up, lowest first"),
    "funnel": (3, 4, "many things narrowed down to one, widest first"),
    "layers": (2, 4, "parts stacked on each other, top first"),
    "tree": (3, 4, "one thing made of smaller things: parts = [the whole, then each piece]"),
    "overlap": (2, 2, "two things that share something"),
    "definition": (2, 2, "a word explained: parts = [the word, its meaning in 2 to 4 words]"),
    "stat": (1, 2, "a number that matters: parts = [the number with its unit or %, what it counts]"),
    "cause": (2, 3, "one thing leads to another, in order"),
    "icons": (2, 4, "a few things, examples or benefits named together"),
    "spotlight": (1, 1, "one single idea"),
}
NAMES = tuple(VISUALS)

RULE = ("For EVERY item also set 'visual' (the picture that fits how its ideas relate) and 'parts' (the short words drawn in that "
        "picture, 1 to 3 words each, taken from what the sentence says, in the narration's language) and 'part_icons' (one icon name "
        "from the list for each part, showing what that part means). Never invent numbers. "
        "Use different visuals through the video. The visuals:\n" + "\n".join(f"- {n}: {v[2]}" for n, v in VISUALS.items()))


def usable(visual, parts):
    """Can this picture be drawn with these words? A wrong choice by the AI falls back to director's own pictures."""
    if visual not in VISUALS or len(parts) < VISUALS[visual][0]:
        return False
    return visual != "stat" or bool(re.search(r"\d", parts[0]))


# ---------- drawing helpers that never receive a negative size ----------
def box(d, x0, y0, x1, y1, r=0, **kw):
    if x1 - x0 >= 2 and y1 - y0 >= 2:
        d.rounded_rectangle((x0, y0, x1, y1), radius=int(min(r, (x1 - x0) / 2 - 1, (y1 - y0) / 2 - 1)) if r else 0, **kw)


def dot(d, x, y, r, **kw):
    if r >= 1:
        d.ellipse((x - r, y - r, x + r, y + r), **kw)


def spring(t, speed=11.0, damp=6.5):
    """0 to 1 with a little overshoot, like a spring let go."""
    if t <= 0:
        return 0.0
    return max(0.0, 1 - math.exp(-damp * t) * math.cos(speed * t))


def ease(x):
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 3


def _rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def sketch(d, points, colour, width, part=1.0, seed=0):
    """A hand-drawn line through the points; `part` is how much of it the pen has drawn."""
    if part <= 0 or len(points) < 2:
        return
    rnd, path = random.Random(seed), []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        n = max(2, int(math.hypot(x1 - x0, y1 - y0) / 45))
        path += [(x0 + (x1 - x0) * i / n + rnd.uniform(-3, 3), y0 + (y1 - y0) * i / n + rnd.uniform(-3, 3)) for i in range(n)]
    path.append(points[-1])
    upto = max(2, int(len(path) * min(1.0, part)))
    d.line(path[:upto], fill=_rgb(colour), width=max(1, int(width)), joint="curve")


def card(k, d, s, x0, y0, x1, y1, fill, edge, age, seed=0):
    """A card that pops in: solid with a shadow, or an outline drawn by hand, depending on the video's look."""
    if age <= 0:
        return
    grow = 0.7 + 0.3 * spring(age)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    w, h = (x1 - x0) / 2 * grow, (y1 - y0) / 2 * grow
    x0, x1, y0, y1 = cx - w, cx + w, cy - h, cy + h
    if s["sketch"]:
        box(d, x0, y0, x1, y1, 18, fill=_rgb(fill))
        for i in (0, 1):
            sketch(d, [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], edge, 5 * k.u, ease(age / 0.45), seed * 7 + i)
    else:
        box(d, x0 + 10, y0 + 14, x1 + 10, y1 + 14, 34, fill=(0, 0, 0))
        box(d, x0, y0, x1, y1, 34, fill=_rgb(fill))


def _ink_on(c):
    r, g, b = _rgb(c)
    return DARK if r * 0.299 + g * 0.587 + b * 0.114 > 140 else WHITE


def _word(k, c, value, x, y, size, colour, width, age, slide=0.0):
    if age > 0:
        k.put(c, k.text(value, k.S * size, colour, k.S * width), x + slide * (1 - ease(age / 0.3)), y, alpha=ease(age / 0.2))


def _parts(s, t, most):
    """(index, icon, label, seconds since it appeared) for each part."""
    return [(i, icon, label, t - born) for i, (icon, label, born) in enumerate(s["parts"][:most])]


def _side(s, x):
    return 1 - x if s["mirror"] else x


# ---------- the pictures ----------
def exchange(k, c, d, s, t, ink, accent):
    ends = [k.at(0.19, 0.45), k.at(0.81, 0.45)]          # never mirrored: the sender is read first
    for i, icon, label, age in _parts(s, t, 2):
        x, y = ends[i]
        card(k, d, s, x - k.S * 0.17, y - k.S * 0.2, x + k.S * 0.17, y + k.S * 0.2, WHITE, accent, t - i * 0.15, i)
        k.put(c, k.disc(icon, k.S * 0.09, accent, _ink_on(accent)), x, y - k.S * 0.05, spring(t - i * 0.15))
        _word(k, c, label, x, y + k.S * 0.12, 0.05, DARK, 0.3, t - i * 0.15)
    y = ends[0][1]
    for lane, (dy, towards) in enumerate(((-0.27, 1), (0.27, -1))):       # there, then back
        age = t - 0.4 - lane * 0.9
        a, b = (ends[0][0], ends[1][0]) if towards > 0 else (ends[1][0], ends[0][0])
        pts = [(a + (b - a) * j / 16, y + k.S * dy + math.copysign(k.S * 0.07, dy) * math.sin(math.pi * j / 16)) for j in range(17)]
        sketch(d, pts, ink, 8 * k.u, ease(age / 0.6), lane)
        if age > 0.6:
            p = (age * 0.8) % 1
            px = a + (b - a) * p
            py = y + k.S * dy + math.copysign(k.S * 0.07, dy) * math.sin(math.pi * p)
            k.put(c, k.disc("mail", k.S * 0.048, accent if lane else WHITE, DARK), px, py, 1.0, 10 * math.sin(age * 9))


def versus(k, c, d, s, t, ink, accent):
    stacked = s["variant"] == 1
    for i, icon, label, age in _parts(s, t, 2):
        x, y = k.at(0.5, 0.22 + 0.56 * i) if stacked else k.at(0.26 + 0.48 * i, 0.46)
        hw, hh = (k.S * 0.45, k.S * 0.18) if stacked else (k.S * 0.215, k.S * 0.33)
        colour = RED if i == 0 else GREEN
        slide = (1 - ease((t - i * 0.5) / 0.35)) * k.W * (-1 if i == 0 else 1)
        card(k, d, s, x - hw + slide, y - hh, x + hw + slide, y + hh, WHITE, colour, t - i * 0.5, i)
        if t > i * 0.5:
            k.put(c, k.disc(icon, k.S * 0.085, colour, WHITE), x + slide, y - hh * 0.32, spring(t - i * 0.5 - 0.1))
            _word(k, c, label, x + slide, y + hh * 0.45, 0.058, DARK, hw * 1.75 / k.S, t - i * 0.5)
    k.put(c, k.disc("bolt", k.S * 0.07, accent, _ink_on(accent)), *k.at(0.5, 0.5 if stacked else 0.46),
          spring(t - 0.8) * (1 + 0.08 * math.sin(t * 6)))


def cycle(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    cx, cy = k.at(0.5, 0.5)
    r, turn = k.S * 0.33, 1 if not s["mirror"] else -1
    angle = [-math.pi / 2 + turn * i * 2 * math.pi / len(parts) for i in range(len(parts))]
    ring = [(cx + r * math.cos(-math.pi / 2 + turn * j / 60 * 2 * math.pi), cy + r * math.sin(-math.pi / 2 + turn * j / 60 * 2 * math.pi)) for j in range(61)]
    sketch(d, ring, ink, 9 * k.u, ease(t / 1.4), 3)
    a = -math.pi / 2 + turn * t * 2.2
    dot(d, cx + r * math.cos(a), cy + r * math.sin(a), 24 * k.u, fill=_rgb(accent), outline=_rgb(WHITE), width=int(6 * k.u))
    for i, icon, label, age in parts:
        if age <= 0:
            continue
        x, y = cx + r * math.cos(angle[i]), cy + r * math.sin(angle[i])
        k.put(c, k.disc(icon, k.S * 0.095, WHITE, DARK), x, y, spring(age))
        card(k, d, s, x - k.S * 0.15, y + k.S * 0.1, x + k.S * 0.15, y + k.S * 0.18, accent, ink, age, i)
        _word(k, c, label, x, y + k.S * 0.14, 0.042, _ink_on(accent), 0.28, age)
    k.put(c, k.icon("refresh", accent, k.S * 0.14), cx, cy, spring(t), -t * 90 * turn)


def timeline(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    gap = 0.94 / len(parts)
    x = k.at(_side(s, 0.16), 0)[0]
    way = -1 if s["mirror"] else 1
    sketch(d, [(x, k.at(0, 0.03)[1]), (x, k.at(0, 0.97)[1])], ink, 10 * k.u, ease(t / 1.2), 5)
    for i, icon, label, age in parts:
        if age <= 0:
            continue
        y = k.at(0, 0.03 + gap * (i + 0.5))[1]
        x0, x1 = sorted((x + way * k.S * 0.11, x + way * k.S * 0.72))
        h = min(k.S * 0.09, k.S * gap * 0.4)
        card(k, d, s, x0, y - h, x1, y + h, WHITE, accent, age, i)
        _word(k, c, label, (x0 + x1) / 2, y, 0.06, DARK, 0.54, age, way * 90)
        k.put(c, k.disc(icon, h * 0.95, accent, _ink_on(accent)), x, y, spring(age))


def stairs(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    wide = 0.96 / len(parts)
    floor = k.at(0, 0.93)[1]
    for i, icon, label, age in parts:
        if age <= 0:
            continue
        x0 = k.at(0.02 + wide * i, 0)[0]
        h = k.S * (0.2 + 0.48 * (i + 1) / len(parts)) * spring(age, 9, 6)
        fill = accent if i == len(parts) - 1 else WHITE
        card(k, d, s, x0 + 8, floor - h, x0 + k.S * wide - 8, floor, fill, ink, 9.0, i)
        k.put(c, k.disc(icon, k.S * 0.062, DARK, WHITE), x0 + k.S * wide / 2, floor - h - k.S * 0.085, spring(age - 0.1))
        _word(k, c, label, x0 + k.S * wide / 2, floor - h + k.S * 0.055, 0.042, _ink_on(fill), wide - 0.04, age - 0.15)
    sketch(d, [k.at(0.02, 0.94), k.at(0.98, 0.94)], ink, 10 * k.u, ease(t / 0.5), 2)


def funnel(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    high = 0.74 / len(parts)
    for i, icon, label, age in parts:
        if age <= 0:
            continue
        top, bot = 0.06 + high * i, 0.06 + high * (i + 1) - 0.025
        w0, w1 = 0.48 - 0.3 * i / len(parts), 0.48 - 0.3 * (i + 1) / len(parts)
        g = spring(age)
        pts = [k.at(0.5 - w0 * g, top), k.at(0.5 + w0 * g, top), k.at(0.5 + w1 * g, bot), k.at(0.5 - w1 * g, bot)]
        d.polygon(pts, fill=_rgb(accent if i == len(parts) - 1 else WHITE))
        if s["sketch"]:
            sketch(d, pts + pts[:1], ink, 6 * k.u, ease(age / 0.4), i)
        _word(k, c, label, *k.at(0.5, (top + bot) / 2), 0.055, _ink_on(accent if i == len(parts) - 1 else WHITE), w1 * 1.8, age)
    for n in range(9):                                  # things falling in at the top
        fall = (t * 0.7 + n / 9) % 1
        x, y = k.at(0.2 + 0.075 * n, -0.06 + fall * 0.12)
        dot(d, x, y, 13 * k.u * (1 - fall), fill=_rgb(accent))
    if t > 0.9:
        k.put(c, k.disc("circle-check", k.S * 0.085, accent, _ink_on(accent)), *k.at(0.5, 0.9 + 0.02 * math.sin(t * 4)), spring(t - 0.9))


def layers(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    gap = 0.86 / len(parts)
    for i, icon, label, age in reversed(parts):
        if age <= 0:
            continue
        x, y = k.at(0.5, 0.07 + gap * (i + 0.5))
        drop = (1 - min(1.0, spring(age))) * k.H * 0.25
        h = k.S * gap * 0.42
        fill = accent if i % 2 == 0 else WHITE
        card(k, d, s, x - k.S * 0.42, y - h - drop, x + k.S * 0.42, y + h - drop, fill, ink, 9.0, i)
        k.put(c, k.disc(icon, min(h * 0.62, k.S * 0.07), DARK, WHITE), x - k.S * 0.31, y - drop)
        _word(k, c, label, x + k.S * 0.08, y - drop, 0.065, _ink_on(fill), 0.56, age)


def tree(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    (_, icon, root, _), rest = parts[0], parts[1:]
    top = k.at(0.5, 0.18)
    card(k, d, s, top[0] - k.S * 0.24, top[1] - k.S * 0.12, top[0] + k.S * 0.24, top[1] + k.S * 0.12, accent, ink, t, 1)
    k.put(c, k.disc(icon, k.S * 0.065, DARK, WHITE), top[0], top[1] - k.S * 0.12, spring(t))
    _word(k, c, root, top[0], top[1] + k.S * 0.03, 0.065, _ink_on(accent), 0.44, t)
    wide = 0.96 / len(rest)
    for n, (i, icon, label, age) in enumerate(rest):
        x, y = k.at(0.02 + wide * (n + 0.5), 0.7)
        mid = k.at(0, 0.44)[1]
        sketch(d, [(top[0], top[1] + k.S * 0.12), (top[0], mid), (x, mid), (x, y - k.S * 0.1)], ink, 8 * k.u, ease(age / 0.5), n)
        if age > 0.35:
            k.put(c, k.disc(icon, k.S * min(0.095, wide * 0.3), WHITE, DARK), x, y, spring(age - 0.35))
            _word(k, c, label, x, y + k.S * 0.16, 0.046, ink, wide - 0.02, age - 0.35)


def overlap(k, c, d, s, t, ink, accent):
    from PIL import Image, ImageDraw
    r = k.S * 0.29
    centres = []
    for i, icon, label, age in _parts(s, t, 2):
        home = 0.34 + 0.32 * i
        x, y = k.at(home + (-0.5 if i == 0 else 0.5) * (1 - min(1.0, spring(t - i * 0.2, 7, 5))), 0.46)
        centres.append((i, icon, label, age, x, y))
    layer = Image.new("RGBA", (k.W, k.H), (0, 0, 0, 0))
    pen = ImageDraw.Draw(layer)
    for i, _, _, _, x, y in centres:
        dot(pen, x, y, r, fill=_rgb(accent if i == 0 else WHITE) + (135,), outline=_rgb(ink) + (255,), width=int(7 * k.u))
        c.paste(layer, (0, 0), layer)
        layer.paste((0, 0, 0, 0), (0, 0, k.W, k.H))
    for i, icon, label, age, x, y in centres:
        x += (-1 if i == 0 else 1) * k.S * 0.08
        k.put(c, k.disc(icon, k.S * 0.075, DARK, WHITE), x, y - k.S * 0.06, spring(age))
        _word(k, c, label, x, y + k.S * 0.09, 0.048, DARK if s["sketch"] else ink, 0.26, age)
    k.put(c, k.disc("star", k.S * 0.06, accent, _ink_on(accent)), *k.at(0.5, 0.86), spring(t - 0.9), t * 40)


def definition(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 2)
    (_, icon, term, _), (_, _, meaning, late) = parts[0], parts[1]
    x0, y0 = k.at(0.04, 0.16)
    x1, y1 = k.at(0.96, 0.84)
    card(k, d, s, x0, y0, x1, y1, WHITE, accent, t, 4)
    k.put(c, k.disc(icon, k.S * 0.11, accent, _ink_on(accent)), k.cx, y0, spring(t), 7 * math.sin(t * 3))
    shown = term[:max(1, int(len(term) * ease(t / 0.6)))]          # typed out
    k.put(c, k.text(shown, k.S * 0.14, DARK, k.S * 0.82), *k.at(0.5, 0.4))
    sketch(d, [k.at(0.2, 0.52), k.at(0.8, 0.52)], accent, 14 * k.u, ease((t - 0.5) / 0.4), 6)
    _word(k, c, meaning, *k.at(0.5, 0.66), 0.075, DARK, 0.82, t - min(0.9, max(0.5, t - late)))


def stat(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 2)
    value = parts[0][2]
    m = re.search(r"\d+(?:[.,]\d+)?", value)
    number = m.group(0)
    counted = float(number.replace(",", ".")) * ease(t / 1.1)
    places = len(re.split(r"[.,]", number)[1]) if re.search(r"[.,]", number) else 0
    shown = value[:m.start()] + (number if t >= 1.1 else f"{counted:.{places}f}") + value[m.end():]
    cx, cy = k.at(0.5, 0.42)
    r = k.S * 0.38
    if r * spring(t) >= 30:
        g = r * spring(t)
        d.arc((cx - g, cy - g, cx + g, cy + g), -90, -90 + 360 * ease(t / 1.3), fill=_rgb(accent), width=int(44 * k.u))
    k.put(c, k.text(shown, k.S * 0.2, ink, k.S * 0.62), cx, cy, spring(t - 0.05))
    if len(parts) > 1:
        _word(k, c, parts[1][2], *k.at(0.5, 0.9), 0.08, ink, 0.94, t - 0.6)
    for n in range(10):
        a = n * math.pi / 5 + t
        dot(d, cx + math.cos(a) * r * 1.2, cy + math.sin(a) * r * 1.2, 11 * k.u * ease(t - 0.5), fill=_rgb(accent))


def cause(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 3)
    gap = 0.96 / len(parts)
    for i, icon, label, age in parts:
        if age <= 0:
            continue
        x, y = k.at(0.5, 0.02 + gap * (i + 0.5))
        h = k.S * min(0.1, gap * 0.31)
        if i:
            py = y - k.S * gap + h
            sketch(d, [(x, py), (x, y - h)], accent, 14 * k.u, ease(age / 0.25), i)
            d.polygon([(x - 24 * k.u, y - h - 30 * k.u), (x + 24 * k.u, y - h - 30 * k.u), (x, y - h)], fill=_rgb(accent))
        card(k, d, s, x - k.S * 0.4, y - h, x + k.S * 0.4, y + h, WHITE, accent, age, i)
        k.put(c, k.disc(icon, h * 0.7, DARK, WHITE), x - k.S * 0.29, y, spring(age))
        _word(k, c, label, x + k.S * 0.08, y, 0.062, DARK, 0.54, age)


def icons(k, c, d, s, t, ink, accent):
    parts = _parts(s, t, 4)
    spots = {2: [(0.5, 0.24), (0.5, 0.74)], 3: [(0.27, 0.24), (0.73, 0.24), (0.5, 0.72)],
             4: [(0.27, 0.24), (0.73, 0.24), (0.27, 0.74), (0.73, 0.74)]}[max(2, len(parts))]
    for i, icon, label, age in parts:
        if age <= 0:
            continue
        x, y = k.at(*spots[i])
        y += 8 * math.sin(t * 3 + i * 1.7)
        card(k, d, s, x - k.S * 0.2, y - k.S * 0.2, x + k.S * 0.2, y + k.S * 0.2, WHITE, accent, age, i)
        k.put(c, k.disc(icon, k.S * 0.095, accent, _ink_on(accent)), x, y - k.S * 0.045, spring(age - 0.05))
        _word(k, c, label, x, y + k.S * 0.125, 0.046, DARK, 0.36, age)


def spotlight(k, c, d, s, t, ink, accent):
    icon, label, _ = s["parts"][0]
    cx, cy = k.at(0.5, 0.4)
    for n in range(3):                                   # rings moving outwards
        p = (t * 0.45 + n / 3) % 1
        dot(d, cx, cy, k.S * (0.2 + 0.28 * p), outline=_rgb(accent), width=max(1, int(12 * k.u * (1 - p))))
    k.put(c, k.disc(icon, k.S * 0.2, accent, _ink_on(accent)), cx, cy, spring(t), 5 * math.sin(t * 2.5))
    _word(k, c, label, *k.at(0.5, 0.9), 0.11, ink, 0.94, t - 0.25)


SHOTS = {n: globals()[n] for n in NAMES}


# ---------- what makes one video unlike another ----------
def look(narration):
    """Chosen from the words, so the same script renders the same way and another script differs."""
    rnd = random.Random(zlib.crc32(narration.encode()))
    return {"sketch": rnd.random() < 0.5, "backdrop": rnd.choice(("blobs", "grid", "rays", "waves")),
            "mirror": rnd.random() < 0.5, "variant": rnd.randrange(2), "theme": rnd.randrange(6), "cut": rnd.randrange(3)}


def backdrop(d, style, w, h, ink, accent, seed):
    rnd = random.Random(seed)
    faint, glow = _rgb(ink) + (22,), _rgb(accent) + (20,)
    if style == "grid":
        for x in range(0, w, 90):
            d.line((x, 0, x, h), fill=faint, width=2)
        for y in range(0, h, 90):
            d.line((0, y, w, y), fill=faint, width=2)
    elif style == "rays":
        cx, cy, far = w / 2, h * 0.43, math.hypot(w, h)
        for n in range(0, 24, 2):
            a, b = n * math.pi / 12 + seed, (n + 1) * math.pi / 12 + seed
            d.polygon([(cx, cy), (cx + math.cos(a) * far, cy + math.sin(a) * far), (cx + math.cos(b) * far, cy + math.sin(b) * far)], fill=glow)
    elif style == "waves":
        for row in range(7):
            base = h * (row + 0.5) / 7
            d.line([(x, base + math.sin(x / 130 + row + seed) * 34) for x in range(0, w + 40, 40)], fill=faint, width=5)
    else:
        for _ in range(5):
            x, y, r = rnd.uniform(0, w), rnd.uniform(0, h), rnd.uniform(0.15, 0.45) * w
            d.ellipse((x - r, y - r, x + r, y + r), fill=glow)
        for x in range(30, w, 72):
            for y in range(30, h, 72):
                d.ellipse((x, y, x + 5, y + 5), fill=faint)
