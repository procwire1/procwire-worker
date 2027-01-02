import datetime as dt

import pytest

import animate as a
import worker_video as v
from fakedb import FakeDB

NOW = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.timezone.utc)
UID = "11111111-1111-1111-1111-111111111111"
BASE = {"ai": {"models": ["m"]}}


class DB(FakeDB):
    def __init__(self, used=0, keys=None, **tables):
        super().__init__(**tables)
        self.used = used
        self.keys = {"pixabay": "p" * 20} if keys is None else keys

    def __call__(self, method, path, headers=None, json=None, **kw):
        if path == "rpc/video_quota_of":
            return {"limit": 1, "used": self.used}
        if path == "rpc/worker_load_stock_keys":
            return self.keys
        return super().__call__(method, path, headers=headers, json=json, **kw)


def db_for(config, **kw):
    return DB(user_automations=[{"user_id": UID, "automation_id": "video", "enabled": True, "config": config}],
              user_secrets=[{"user_id": UID, "gemini_key": "k" * 20}], **kw)


AI = lambda model, prompt, key: {"topic": "AI topic", "script": "Hello. World.", "terms": ["office, desk"], "caption": "c #a"}  # noqa: E731


def go(db, tmp_path, only=UID, make=None):
    stored = []

    def fake_make(config, script, terms, job_id, check, progress):
        d = tmp_path / job_id
        d.mkdir()
        f = d / "final-1.mp4"
        f.write_bytes(b"x" * 100)
        return str(f)

    v.run(BASE, None, None, "mpt", db=db, only_user=only, now=NOW, make=make or fake_make,
          store=lambda o, p: stored.append(o), ai=AI, send=lambda *a: ([], []))
    return stored


def summary(db):
    return db.rows("automation_runs")[0]["last_summary"]


def test_makes_a_video_from_the_next_unused_topic(tmp_path):
    db = db_for({"topics": ["First", "Second"]}, video_jobs=[{"id": "a", "user_id": UID, "status": "deleted", "topic": "first", "duration_seconds": 30}])
    stored = go(db, tmp_path)
    job = db.rows("video_jobs")[-1]
    assert job["status"] == "ready" and job["topic"] == "Second" and stored == [f"{UID}/{job['id']}.mp4"]
    assert summary(db) == "Video ready" and any(n["title"] == "Video ready" for n in db.rows("notifications"))


def test_daily_limit_stops_before_any_work(tmp_path):
    db = db_for({"topics": ["A"]}, used=1)
    assert go(db, tmp_path) == [] and summary(db) == "Daily video limit reached"


def test_no_topic_without_ai_topics(tmp_path):
    db = db_for({})
    go(db, tmp_path)
    assert summary(db) == "No new topic"


def test_ai_picks_a_topic(tmp_path):
    db = db_for({"ai_topics": True, "about": "shop"})
    go(db, tmp_path)
    assert db.rows("video_jobs")[0]["topic"] == "AI topic"


def test_scheduled_run_skips_manual_only_users(tmp_path):
    db = db_for({"topics": ["A"], "schedule": "off"})
    assert go(db, tmp_path, only=None) == []
    db = db_for({"topics": ["A"], "schedule": "daily"})
    assert len(go(db, tmp_path, only=None)) == 1


def test_a_failed_render_is_recorded(tmp_path):
    def boom(*a):
        raise RuntimeError("no clips found")
    db = db_for({"topics": ["A"]})
    go(db, tmp_path, make=boom)
    assert db.rows("video_jobs")[0]["status"] == "failed" and summary(db).startswith("Failed: no clips")


def test_renderer_gets_no_secrets():
    env = v.clean_env({"PATH": "/bin", "SUPABASE_SERVICE_KEY": "s", "TELEGRAM_BOT_TOKEN": "t", "GEMINI_API_KEY": "g"})
    assert set(env) == {"PATH", "PYTHONUNBUFFERED"}


@pytest.mark.parametrize("bad", ["--stop-at=script", "; rm -rf /", None, 7])
def test_user_values_cannot_add_arguments(bad):
    cmd = v.command({"aspect": bad, "voice": bad, "font": bad, "text_color": bad, "music": bad, "font_size": bad}, "s", ["a"], "id")
    assert str(bad) not in cmd


def test_errors_are_cleaned_for_the_log():
    out = "12:00 | ERROR | x - failed for key=PIXKEY at /home/runner/work/a/b/file.py"
    msg = v.why_it_failed(out, ("PIXKEY",))
    assert "PIXKEY" not in msg and "/home/runner" not in msg


def test_cleanup_keeps_the_newest_three():
    rows = [{"id": str(i), "user_id": UID, "status": "ready", "topic": "t", "file_path": f"{i}.mp4",
             "created_at": f"2026-12-31T0{9 - i}:00:00Z"} for i in range(5)]
    db, gone = DB(video_jobs=rows), []
    v.cleanup(db, NOW, remove_files=gone.extend)
    assert gone == ["3.mp4", "4.mp4"]


def test_no_stock_key_stops_before_the_script(tmp_path):
    db = db_for({"topics": ["A"]}, keys={})
    assert go(db, tmp_path) == [] and summary(db) == "Failed: no stock key" and not db.rows("video_jobs")


def test_source_choice_prefers_own_keys_then_shared_then_another_provider():
    own, shared = {"pexels": "a1,a2"}, {"pexels": "s1", "pixabay": "s2"}
    assert v.choose_source("pexels", own, shared) == ("pexels", ["a1", "a2"], "your")
    assert v.choose_source("pixabay", own, shared) == ("pixabay", ["s2"], "the shared")
    assert v.choose_source("coverr", own, {}) == ("pexels", ["a1", "a2"], "your")
    assert v.choose_source("x", {}, {}) == (None, [], "")


def test_chosen_provider_reaches_the_renderer_and_the_config(tmp_path):
    (tmp_path / "config.example.toml").write_text('llm_provider = "openai"\npexels_api_keys = []\n')
    v.write_config(str(tmp_path), "pexels", ["k1", "k2"])
    assert 'pexels_api_keys = ["k1", "k2"]' in (tmp_path / "config.toml").read_text()
    cmd = v.command({"_source": "pexels"}, "s", ["a"], "id")
    assert cmd[cmd.index("--video-source") + 1] == "pexels"


def test_failed_video_upload_still_sends_the_link(tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")

    def boom(*a):
        raise ConnectionError("https://api.telegram.org/botSECRET/sendVideo")
    notes = []
    user = {"user_id": UID, "telegram_chat_id": "123456", "config": {"alert_channels": ["telegram"]}}
    chans, sent = v.deliver(user, "t", str(f), "caption", send_file=boom, send_text=lambda u, t, m: (notes.append(m), (1, 0))[1])
    assert sent == ["Telegram (link only)"] and v.DASHBOARD in notes[0]


SCENES = {"topic": "T", "caption": "c", "scenes": [
    {"layout": "steps", "heading": "H", "say": "Lead in.", "items": [{"say": "One.", "label": "One", "icon": "nonsense", "pose": "fly"},
                                                                    {"say": "Two.", "label": "Two", "pose": "calm"}]},
    {"layout": "bad", "heading": "X", "say": "", "items": []}]}


def test_scenes_are_trimmed_to_what_can_be_drawn():
    sc = a.scenes_from(SCENES["scenes"])
    assert len(sc) == 1 and sc[0]["items"][0]["icon"] == a.pick_icon(sc[0]["items"][0]["label"], "") and sc[0]["items"][0]["pose"] == ""
    assert a.narration(sc) == "Lead in. One. Two." and a.scenes_from("junk") == []
    assert "&lt;script&gt;" in a.header_svg({"kicker": "", "heading": "<script>"}).lower()


def test_drawings_appear_when_their_sentence_starts():
    sc = a.scenes_from(SCENES["scenes"])
    assert a.timeline(a.segments(sc), [0.0, 1.0, 2.0], 3.0, sc)[0] == (0.0, 3.0, {0: 0.2, 1: 2.0})


def test_animated_video_needs_no_stock_key(tmp_path, monkeypatch):
    monkeypatch.setattr(v, "LEAST_SHARE", 0)      # the sample script is only four words
    db = db_for({"topics": ["A"], "style": "animated", "aspect": "16:9"}, keys={})
    seen = {}

    def make(config, script, terms, job_id, check, progress):
        seen.update(script=script, scenes=config["_scenes"])
        d = tmp_path / job_id
        d.mkdir()
        (d / "final-1.mp4").write_bytes(b"x")
        return str(d / "final-1.mp4")

    v.run(BASE, None, None, "mpt", db=db, only_user=UID, now=NOW, make=make, store=lambda o, p: None,
          ai=lambda m, p, k: SCENES, send=lambda *x: ([], []))
    job = db.rows("video_jobs")[0]
    assert job["status"] == "ready" and job["aspect"] == "16:9" and seen["script"] == "Lead in. One. Two." and len(seen["scenes"]) == 1


def test_a_one_sentence_script_is_asked_again_and_then_refused():
    asked = []

    def short_then_full(model, prompt, key):
        asked.append(model)
        say = "One short sentence." if len(asked) == 1 else " ".join(["word"] * 60) + "."
        return {"scenes": [{"layout": "statement", "items": [{"say": say, "label": "x"}]}]}

    plan = v.write_scenes({"length": 60}, ["a", "b"], "k", "T", [], [], short_then_full)
    assert asked == ["a", "b"] and len(plan["script"].split()) == 60
    with pytest.raises(RuntimeError, match="too short"):
        v.write_scenes({"length": 60}, ["a"], "k", "T", [], [], lambda *x: {"scenes": [{"items": [{"say": "Hi."}]}]})


def test_animation_settings_reach_the_renderer(tmp_path):
    got = {}

    def draw(scenes, out, assets, **kw):
        got.update(kw)
        return out

    v.animate_video({"_scenes": [], "voice": "en-GB-RyanNeural-Male", "voice_rate": 1.1, "text_color": "red", "font_size": 75},
                    "id", lambda: None, lambda m: None, assets="x", draw=draw)
    assert got["voice"] == "en-GB-RyanNeural" and got["rate"] == "+10%" and got["colour"] == "#ffd60a" and got["size"] == 150


def test_every_layout_draws_in_every_shape(tmp_path):
    for name in ("point", "user"):
        (tmp_path / f"{name}.svg").write_text('<svg xmlns="x" viewBox="0 0 24 24"><path d="M0 0h1"/></svg>')
    item = {"say": "s", "label": "<b>", "sub": "x", "code": "scan <it>", "move": "press", "pose": "calm"}
    for layout in a.LAYOUTS:
        scene = a.scenes_from([{"layout": layout, "heading": "H", "say": "x", "items": [item] * 5}])[0]
        assert len(scene["items"]) == a.MAX_ITEMS[layout]
        for box in a.BOXES.values():
            drawn = a.base_svg(scene, box) + "".join("".join(a.item_svg(str(tmp_path), scene, i, box)) for i in range(len(scene["items"])))
            assert "<b>" not in drawn and "<it>" not in drawn
    for move in a.MOVES:
        assert a.pitch_move(a.BOXES["16:9"], move)


def test_music_is_composed_here(tmp_path):
    a.music_loop(str(tmp_path / "m.wav"), "upbeat", rate=2000)
    assert (tmp_path / "m.wav").stat().st_size > 10000


def test_an_item_without_an_icon_gets_one_from_its_words():
    assert a.pick_icon("Watch eyes") == "eye" and a.pick_icon("Listen to vocal tone") == "ear"
    assert a.pick_icon("", "", "Unmatched zzz") == "bulb"
    assert all(icon in a.ICONS for _, icon in a.HINTS)


def test_said_ignores_punctuation_but_not_words():
    assert v.said("Hello, World!") == v.said("hello world")
    assert v.said("hello world") != v.said("hello there world")


def test_animated_own_script_is_asked_again_when_changed():
    calls = []

    def ai(model, prompt, key):
        calls.append(1)
        return {"scenes": [{"layout": "statement", "say": "Other words.", "items": []}]}

    plan = v.write_scenes({"_script": "My own words."}, ["m"], "k", "t", [], [], ai)
    assert len(calls) == 2 and plan["changed"]


@pytest.mark.parametrize("share,plan,allowed", [("off", "pro", False), ("pro", "free", False), ("pro", "pro", True),
                                                ("all", "free", True), (None, "pro", False)])
def test_shared_stock_keys_follow_the_admin_setting(monkeypatch, share, plan, allowed):
    seen = []
    monkeypatch.setattr(v, "cleanup", lambda *a: None)
    monkeypatch.setattr(v.wc, "load_users", lambda *a: [{"user_id": UID, "config": {}}])
    monkeypatch.setattr(v.plans, "status", lambda *a: {"plan": plan})
    monkeypatch.setattr(v.wc, "claim", lambda *a: True)
    monkeypatch.setattr(v, "_run_user", lambda *a: seen.append(a[-1]))
    v.run({}, None, None, "", db=None, only_user=UID, stock={"pixabay": "k"}, share=share)
    assert seen == [{"pixabay": "k"} if allowed else None]


def test_blog_prompt_gets_the_post_not_the_business():
    p = v.build_prompt({"about": "I sell books", "_post": "Title: T\nSign six is here"}, "T", "", [], [])
    assert "Sign six is here" in p and "I sell books" not in p and "name every one" in p


def test_the_picture_changes_every_few_spoken_words():
    line = "Sign one: the task rarely happens, maybe once every few months."
    sc = a.scenes_from([{"layout": "checklist", "heading": "H", "say": "", "items": [
        {"say": line, "label": "Sign 1", "icon": "hourglass", "cues": [{"word": "months", "icon": "calendar"}, {"word": "x", "icon": "nope"}]}]}])
    got = a.beats(sc, a.segments(sc), [0.0], [], 6.0)
    assert " ".join(w for b in got for w in b["words"]) == line and len(got) >= 3 and got[-1]["icon"] == "calendar"
    assert all(x["at"] < y["at"] and x["icon"] != y["icon"] for x, y in zip(got, got[1:]))


def test_word_times_come_from_the_voice():
    assert a.token_times(["Save", "10", "minutes."], [(1.0, 1.2, "Save"), (1.3, 1.5, "10"), (1.6, 2.0, "minutes")], 1.0, 2.1) == [1.0, 1.3, 1.6]
