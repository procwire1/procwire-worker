import pytest
import director as d


def test_each_numbered_step_is_found_and_the_total_is_right():
    lines = ["Hook here.", "Watch for these three signs.", "First you rarely do it.", "Other tasks pile up.", "Second it keeps changing.",
             "Sign three: it costs too much.", "Here is what to do.", "Read the full post."]
    got = d.plan(lines, ["", "", "Rare", "", "Changes", "", "", ""])
    assert [s["step"] for s in got] == [None, None, 1, None, 2, 3, None, None]
    assert got[2]["total"] == 3 and got[2]["titles"][:2] == ["RARE", "CHANGES"]
    assert [got[i]["kind"] for i in (0, 1, 6, 7)] == ["hook", "intro", "recap", "cta"]


def test_a_step_opens_with_its_number_card_and_shots_cover_the_video():
    scenes = [{"items": [{"label": "Rare", "icon": "clock", "cues": []}]}]
    shots = d.build_shots(scenes, [(0, 0, "First you rarely do it.")], [0.0], [], 4.0)
    assert [s["kind"] for s in shots][0] == "number" and len(shots) == 2
    assert abs(sum(s["seconds"] for s in shots) - 4.0) < 0.01 and shots[1]["begin"] == shots[0]["seconds"]


def test_the_add_on_adds_the_list_rule_to_the_ai_prompt(monkeypatch):
    monkeypatch.setattr(d.v, "animate_video", d.v.animate_video)
    monkeypatch.setattr(d.v, "build_scene_prompt", d.v.build_scene_prompt)
    d.install()
    assert "never skip a number" in d.v.build_scene_prompt({}, "t", "", [], [])
    assert "never skip a number" not in d.v.build_scene_prompt({}, "t", "My words.", [], [])


def test_nothing_is_ever_drawn_with_a_negative_size():
    assert all(d.bounce(x / 1000) >= 0 for x in range(0, 1001))


def test_a_sentence_written_twice_is_said_once():
    end = "Read the full post. The link is in the description."
    scenes = [{"say": "APIs connect your apps.", "items": [{"say": "APIs connect your apps."}]},
              {"say": "", "items": [{"say": end}]}, {"say": end, "items": [{"say": "Yes."}]}]
    assert d.a.narration(d.a.no_repeats(scenes)) == f"APIs connect your apps. {end} Yes."


def _scenes(*items):
    return d.a.scenes_from([{"layout": "checklist", "heading": "H", "say": "", "items": list(items)}])


def test_the_ai_picture_choice_is_kept_and_a_bad_one_falls_back():
    scenes = _scenes({"say": "Hello there.", "label": "Hi", "icon": "bulb"},
                     {"say": "Your app asks and the server answers.", "label": "Talk", "icon": "bulb", "visual": "exchange", "parts": ["App", "Server"]},
                     {"say": "Second, it costs a lot.", "label": "Cost", "icon": "bulb", "visual": "stat", "parts": ["a lot"]})
    parts = d.a.segments(scenes)
    shots = d.build_shots(scenes, parts, [0.0, 3.0, 6.0], [], 9.0)
    assert shots[1]["kind"] == "exchange" and [p[1] for p in shots[1]["parts"]] == ["APP", "SERVER"]
    assert shots[-1]["kind"] == "money"          # no number to show, and "Second" is not read as a time word


def test_every_picture_draws_at_any_moment():
    from PIL import Image, ImageDraw

    class Kit:
        W, H, S, u, k, cx, cy = 1080, 1920, 1015, 1, None, 540, 825

        def at(self, x, y):
            return self.cx + (x - 0.5) * self.S, self.cy + (y - 0.5) * self.S

        def text(self, *a, **k):
            return None

        icon = disc = text

        def put(self, *a, **k):
            pass

    parts = [("bulb", "1 ONE", 0.0), ("star", "TWO", 0.5), ("flag", "THREE", 1.0), ("target", "FOUR", 1.5)]
    for sketch in (True, False):
        for name, draw in d.vis.SHOTS.items():
            s = {"parts": parts[:d.vis.VISUALS[name][1]], "sketch": sketch, "mirror": sketch, "variant": 0}
            for t in [0, 1e-9, 0.01] + [i / 30 for i in range(1, 120)]:
                im = Image.new("RGB", (1080, 1920))
                draw(Kit(), im, ImageDraw.Draw(im), s, t, "#ffffff", "#fca311")


def test_two_scripts_get_different_looks_and_the_same_script_the_same():
    looks = [d.vis.look(f"script number {i}") for i in range(20)]
    assert d.vis.look("script number 3") == looks[3] and len({tuple(x.values()) for x in looks}) > 10


def test_a_designed_scene_is_cleaned_attached_and_timed_to_its_words():
    co = d.composer
    scenes = _scenes({"say": "Rinse the rice then boil it.", "label": "Rice", "icon": "bulb"})
    answer = {"shots": [{"line": 0, "setting": "moon", "things": [
        {"kind": "icon", "icon": "bowl", "x": 500, "y": -4, "word": "rice", "move": "fly"},
        {"kind": "icon", "icon": "flame", "x": 40, "y": 40, "word": "boil", "size": "big"},
        {"kind": "word", "x": 1, "y": 1}], "links": [{"a": 0, "b": 1}, {"a": 0, "b": 7}]}, {"line": 9, "things": []}]}
    assert co.attach(scenes, answer) == 1
    art = scenes[0]["items"][0]["art"]
    assert art["setting"] == "plain" and len(art["things"]) == 2 and art["links"] == [(0, 1, "")]
    assert art["things"][0]["x"] == 100 and art["things"][0]["move"] == "pop"
    shot = d.build_shots(scenes, d.a.segments(scenes), [0.0], [], 6.0)[0]
    born = [t["born"] for t in shot["art"]["things"]]
    said = dict(zip(shot["tokens"], shot["times"]))
    assert shot["kind"] == "compose" and born[1] <= 0.25 and born[0] == pytest.approx(said["rice"], abs=0.01)
    assert co.clean({"things": []}) is None and co.clean("nonsense") is None


def test_designed_scenes_stay_on_the_stage_without_overlapping():
    co = d.composer
    things = co.clean({"things": [{"kind": "icon", "icon": "sun", "label": "Same", "x": 50, "y": 50} for _ in range(5)]})["things"]
    spots = co.layout(things, 1000, 540, 825)
    for i, (x, y, r) in enumerate(spots):
        assert 40 - 1 <= x - r and x + r <= 1040 + 1
        assert all(abs(x - x2) > 1 or abs(y - y2) > 1 for x2, y2, _ in spots[i + 1:])


def test_a_failed_drawing_request_still_leaves_a_video_and_tells_the_owner(monkeypatch):
    told = []
    monkeypatch.setattr(d, "tell_owner", told.append)
    plan = {"topic": "t", "scenes": _scenes({"say": "Hello there.", "label": "Hi", "icon": "bulb"})}

    def broken(model, prompt, key):
        raise ValueError("no")

    assert d.direct_art(plan, {}, ["m"], "k", broken) is plan and "drawing" not in plan["scenes"][0]["items"][0] and told


def test_the_ai_drawing_is_made_safe_attached_and_timed():
    art = d.artist
    svg = ('<svg viewBox="0 0 1000 1000"><script>x()</script><g data-move="fly"><rect x="1" y="1" width="9" height="9" onload="x()" '
           'fill="url(http://e.vil)"/><image href="http://e.vil/a.png"/></g><g data-word="rice" data-move="rise"><circle r="9"/></g></svg>')
    pieces = art.clean(svg)
    assert [p[1] for p in pieces] == ["pop", "rise"] and not any(w in p[2] for p in pieces for w in ("vil", "onload", "script", "image"))
    assert art.clean("<svg><g/></svg>") is None and art.clean("not svg") is None
    scenes = _scenes({"say": "Rinse the rice now.", "label": "Rice", "icon": "bulb"})
    assert art.design(scenes, "Rice", lambda p: {"shots": [{"line": 0, "svg": svg}]}, lambda *_: None) == (1, 1)
    shot = d.build_shots(scenes, d.a.segments(scenes), [0.0], [], 6.0)[0]
    assert shot["kind"] == "drawing" and 0 < shot["drawing"]["pieces"][1]["born"] <= 5.0


def test_one_screen_scene_does_not_bring_back_the_old_look(monkeypatch):
    used = []
    monkeypatch.setattr(d, "edited", lambda scenes, *x, **kw: used.append([s["layout"] for s in scenes]) or "new")
    monkeypatch.setattr(d.a, "render", lambda *x, **kw: "old")
    scenes = [{"layout": "terminal", "items": []}, {"layout": "steps", "items": []}]
    monkeypatch.setitem(d.LOOK, "visuals", "mix")
    assert d.draw(scenes, "o", "a") == "new" and used == [["checklist", "steps"]] and scenes[0]["layout"] == "terminal"
    monkeypatch.setitem(d.LOOK, "visuals", "terminal")
    assert d.draw(scenes, "o", "a") == "old"
