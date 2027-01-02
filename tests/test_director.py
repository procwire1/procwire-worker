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
