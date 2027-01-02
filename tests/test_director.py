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
