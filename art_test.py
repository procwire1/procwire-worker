"""Branch art-test only: draw two sample scripts with the real Gemini and voice, and keep the videos. No database writes."""
import base64
import json
import os
import zlib

import animate as a
import director as d
import radar
import worker_video as v

TESTS = {
    "netcat": ["Want to run networking tools on your Android phone without a PC?",
               "Netcat is a powerful tool that reads and writes data through network connections.",
               "First, update your Termux packages to avoid errors.", "Second, install Netcat using the Termux package manager.",
               "Third, check that Netcat is installed and working.", "Start a listener and wait for incoming connections.",
               "Connect to the listener from another session to chat.", "Transfer files between devices using Netcat commands."],
    "bakery": ["Your morning smells better with fresh bread.", "We start baking long before the sun comes up.",
               "Order by phone and collect it on your way to work.", "Come early, because the shelves empty fast."],
}

ai = radar.load_config().get("ai") or {}
models, key = radar.models_of(ai), os.environ["GEMINI_API_KEY"]
print("models:", ", ".join(models))
os.makedirs("out", exist_ok=True)
for name, lines in TESTS.items():
    scenes = a.scenes_from([{"layout": "checklist", "heading": name, "say": "", "items": [{"say": s, "label": "x", "icon": "bulb"} for s in lines[i:i + 5]]}
                            for i in (0,) for _ in (0,)] + ([{"layout": "checklist", "heading": name, "say": "", "items": [{"say": s, "label": "x", "icon": "bulb"} for s in lines[5:]]}] if len(lines) > 5 else []))
    plan = {"topic": name, "scenes": scenes}

    def call(model, prompt, k):
        try:
            return v.ask_gemini(model, prompt, k, system=d.artist.SYSTEM, schema=d.artist.SCHEMA)
        except Exception as ex:
            print(f"  {model} failed: HTTP {getattr(ex, 'status', '?')} {type(ex).__name__}")
            raise

    d.direct_art(plan, {}, models, key, call)
    with open(f"out/{name}.json", "w") as f:
        json.dump(plan["scenes"], f)
    d.edited(plan["scenes"], os.path.abspath(f"out/{name}.mp4"), os.environ["PW_ASSETS"], colour="#ffd60a", music="calm")
    print("made", name)
    print("DRAWINGS", name, base64.b64encode(zlib.compress(json.dumps(plan["scenes"]).encode(), 9)).decode())
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("ADMIN_CHAT_ID")
    if token and chat:
        try:
            v.send_video(token, chat, f"out/{name}.mp4", f"TEST ONLY, not live: {name} drawn by the AI")
            print("sent to Telegram", name)
        except Exception as ex:
            print("  Telegram failed:", type(ex).__name__)
