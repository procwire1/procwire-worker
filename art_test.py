"""Branch art-test only: the complete process the live worker uses (script, drawings, voice, render). No database writes."""
import base64
import json
import os
import shutil
import zlib

import director as d
import radar
import worker_video as v

d.install()
post = v.read_post("https://fineshopdesign.com/2026/03/drizzle-kit-cloudflare-d1-local.html")
ai = radar.load_config().get("ai") or {}
config = {"length": 90, "_post": f"Title: {post['title']}\n{post['text'][:12000]}", "_script": "", "anim_visuals": "mix",
          "style": "animated"}
plan = v.write_scenes(config, radar.models_of(ai), os.environ["GEMINI_API_KEY"], post["title"], [], [])
config["_scenes"] = plan["scenes"]
print("LAYOUTS", [s["layout"] for s in plan["scenes"]])
path = v.animate_video(config, "test", lambda: None, lambda m: None)
os.makedirs("out", exist_ok=True)
shutil.copy(path, "out/drizzle.mp4")
print("MADE seconds", int(v.duration_of(path)))
print("DRAWINGS drizzle", base64.b64encode(zlib.compress(json.dumps(plan["scenes"]).encode(), 9)).decode())
token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("ADMIN_CHAT_ID")
if token and chat:
    try:
        print("TELEGRAM", v.send_video(token, chat, v.shrink(path, v.PHONE_BYTES), "TEST ONLY, not live: new drawings, full process"))
    except Exception as ex:
        print("TELEGRAM failed", type(ex).__name__)
