"""Branch art-test only: why did one post become a one-sentence script? No database writes, nothing is sent."""
import json
import os

import director as d
import radar
import worker_video as v

d.install()
post = v.read_post("https://fineshopdesign.com/2026/03/drizzle-kit-cloudflare-d1-local.html")
print("POST characters:", len(post["text"]))
print("POST starts:", post["text"][:400])
ai = radar.load_config().get("ai") or {}
models, key = radar.models_of(ai), os.environ["GEMINI_API_KEY"]
config = {"length": 90, "_post": f"Title: {post['title']}\n{post['text'][:12000]}", "_script": "", "promo_look": "animated", "anim_visuals": "mix"}
prompt = v.build_scene_prompt(config, post["title"], "", [], [])
for model in [m for m in models][:3]:
    try:
        got = v.ask_gemini(model, prompt, key.split(",")[0].strip(), system=v.SCENE_SYSTEM, schema=v.SCENE_SCHEMA)
    except Exception as ex:
        print("MODEL", model, "failed", getattr(ex, "status", type(ex).__name__))
        continue
    raw = got.get("scenes") or []
    print("MODEL", model, "raw scenes:", [(s.get("layout"), len(s.get("items") or [])) for s in raw])
    scenes = d.a.no_repeats(d.a.scenes_from(raw))
    print("MODEL", model, "kept words:", len(d.a.narration(scenes).split()), "|", d.a.narration(scenes)[:900])
