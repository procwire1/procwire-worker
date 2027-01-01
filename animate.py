"""Video Maker, style "Animated drawings": the whole video is drawn by us, no stock clips.

Gemini plans scenes (layouts, icons, stick figures, short labels). Every line of narration is voiced on its own, so a drawing
appears at the exact moment its sentence starts. Layers are rasterised once in a headless browser (JavaScript off, network
blocked), animated with Pillow and encoded by ffmpeg. Portrait 1080x1920 only.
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

W, H, FPS = 1080, 1920, 30
INK, GREEN, RED, GREY, PAPER = "#1d1f21", "#1f7a3a", "#c0271d", "#8b8f94", "#fbfaf7"
TONES = {"good": GREEN, "bad": RED}
LAYOUTS = ("statement", "steps", "checklist", "compare")
MAX_SCENES, MAX_ITEMS = 10, {"statement": 1, "steps": 4, "checklist": 5, "compare": 2}
GAP_LINE, GAP_SCENE, TAIL = 0.15, 0.4, 0.8

# Names from the Tabler icon set (MIT). The AI picks from this list; anything else becomes "point".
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
vaccine mask-face paw dog cat fish coffee chef-hat tools-kitchen-2 scissors needle shirt diamond crown confetti point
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
                          "icon": it.get("icon") if it.get("icon") in ICONS else "point",
                          "pose": it.get("pose") if it.get("pose") in POSES else "",
                          "mood": it.get("mood") if it.get("mood") in MOUTHS else "ok",
                          "bubble": clip(it.get("bubble"), 24), "tone": it.get("tone") if it.get("tone") in TONES else "plain"})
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


def header_svg(scene):
    kicker, _ = _text(540, 262, scene["kicker"].upper(), 54, 820, INK, max_lines=1)
    heading, _ = _text(540, 350 if scene["kicker"] else 310, scene["heading"].upper(), 80, 820, GREEN, max_lines=1 if scene["kicker"] else 2)
    return f'<rect x="100" y="200" width="880" height="220" rx="20" fill="none" stroke="{INK}" stroke-width="7"/>' + kicker + heading


def item_svg(icons_dir, scene, i):
    it, layout, n = scene["items"][i], scene["layout"], len(scene["items"])
    colour = TONES.get(it["tone"], INK)
    if layout == "statement":
        g = _figure(icons_dir, it, 540, 800, 220, colour)
        g += _text(540, 1180, it["label"].upper(), 110, 860, colour)[0] + _text(540, 1370, it["sub"], 60, 840, GREY)[0]
    elif layout == "compare":
        x = 310 if i == 0 else 770
        colour = TONES.get(it["tone"], RED if i == 0 else GREEN)
        mark = (_line([(x - 16, 504), (x + 16, 536)], colour, 10) + _line([(x + 16, 504), (x - 16, 536)], colour, 10)) if colour == RED \
            else _line([(x - 18, 520), (x - 4, 535), (x + 20, 506)], colour, 10)
        g = _circle(x, 520, 44, PAPER, colour, 8) + mark + _figure(icons_dir, it, x, 810, 150, colour)
        g += _text(x, 1100, it["label"].upper(), 66, 400, colour, max_lines=3)[0] + _text(x, 1320, it["sub"], 48, 390, GREY, max_lines=3)[0]
        if i == 1:
            g += _line([(540, 480), (540, 1480)], GREY, 5, "18 18")
    else:
        step = 1060 / n
        y = int(490 + step * i + step / 2)
        r = int(min(112, step * 0.36))
        x = 270
        g = _figure(icons_dir, it, x, y, r, colour)
        if layout == "checklist":
            g += _circle(x + r, y + r - 14, 30, PAPER, colour if it["tone"] != "plain" else GREEN, 7)
            mark = colour if it["tone"] != "plain" else GREEN
            g += (_line([(x + r - 11, y + r - 25), (x + r + 11, y + r - 3)], mark, 8) + _line([(x + r + 11, y + r - 25), (x + r - 11, y + r - 3)], mark, 8)) \
                if it["tone"] == "bad" else _line([(x + r - 13, y + r - 14), (x + r - 3, y + r - 4), (x + r + 14, y + r - 24)], mark, 8)
        elif i < n - 1:
            g += _arrow(x, y + r + 16, int(y + step - r - 16))
        left = x + r + 50
        width = 960 - left
        if it["bubble"]:
            g += f'<rect x="{left}" y="{y - 112}" width="{width - 40}" height="84" rx="36" fill="{PAPER}" stroke="{colour}" stroke-width="6"/>'
            g += _text(left + (width - 40) / 2, y - 70, it["bubble"], 44, width - 90, colour, max_lines=1)[0]
            g += _text(left, y + 22, it["label"].upper(), 56, width, colour, "start", 1)[0] + _text(left, y + 82, it["sub"], 40, width, GREY, "start", 1)[0]
        else:
            g += _text(left, y - (34 if it["sub"] else 0), it["label"].upper(), 76, width, colour, "start")[0]
            g += _text(left, y + 64, it["sub"], 52, width, GREY, "start")[0]
    return g


def background_svg():
    grid = "".join(f'<path d="M{i},0 V{H}"/>' for i in range(0, W + 1, 108)) + "".join(f'<path d="M0,{i} H{W}"/>' for i in range(0, H + 1, 108))
    return (f'<rect width="{W}" height="{H}" fill="#26282b"/><g stroke="#3c4045" stroke-width="3">{grid}</g>'
            f'<rect x="50" y="150" width="980" height="1440" rx="22" fill="{PAPER}"/>')


def word_svg(word, colour, size):
    rows, size = wrap(word.upper(), size, 980, 1)
    return (f'<text x="540" y="1760" font-size="{size}" text-anchor="middle" fill="{colour}" stroke="#000" stroke-width="12" '
            f'stroke-linejoin="round" paint-order="stroke">{html.escape(rows[0] if rows else "")}</text>')


class Painter:
    """SVG -> transparent PIL layer cropped to what was drawn: (image, x, y)."""

    def __init__(self, assets):
        from playwright.sync_api import sync_playwright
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
        context = self.browser.new_context(viewport={"width": W, "height": H}, java_script_enabled=False)
        context.route("**/*", lambda route: route.abort() if route.request.url.startswith("http") else route.continue_())
        self.page = context.new_page()

    def layer(self, body):
        from PIL import Image
        self.page.set_content(f'{self.style}<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}">{body}</svg>')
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
        shown, last = {}, begin + 0.25
        for i in range(len(scenes[n]["items"])):
            last = said.get(i, last)
            shown[i] = last
        out[n] = (begin, end, shown)
    return out


def render(scenes, out_path, assets, voice="en-US-AriaNeural", rate="+0%", subtitles=True, colour="#ffd60a", size=130,
           speak=edge_speak, check=lambda: None, progress=lambda minutes: None):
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
    painter = Painter(assets)
    try:
        background = painter.layer(background_svg())[0].convert("RGB")
        headers = {n: painter.layer(header_svg(scenes[n])) for n in plan}
        items = {(n, i): painter.layer(item_svg(painter.icons, scenes[n], i)) for n in plan for i in range(len(scenes[n]["items"]))}
        cache, shown_words = {}, []
        if subtitles:
            for i, (a, b, word) in enumerate(words):
                key = word.upper()
                if key not in cache:
                    cache[key] = painter.layer(word_svg(word, colour, size))
                nxt = words[i + 1][0] if i + 1 < len(words) else total
                shown_words.append((a, min(max(b, nxt), b + 0.6), cache[key]))
    finally:
        painter.close()

    encoder = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
         "-i", audio, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-maxrate", "3M", "-bufsize", "6M", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", out_path], stdin=subprocess.PIPE)
    began, noted, w = time.monotonic(), 0, 0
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
            for i, at in appear.items():
                if t >= at:
                    scale, alpha = _pop(t - at)
                    _stamp(canvas, items[(n, i)], scale, alpha, round(5 * math.sin((t - at) * 2.4)) if t - at > 0.32 else 0)
            while w < len(shown_words) and shown_words[w][1] <= t:
                w += 1
            if w < len(shown_words) and shown_words[w][0] <= t:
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
