"""Event backtest: name matching, features from events, availability scoring and an offline end-to-end run."""
import json
from datetime import datetime, timedelta, timezone


from ffa import events, llm, narratives, sleeper

KO = datetime(2026, 11, 30, 1, 20, tzinfo=timezone.utc)    # SNF
PLAYERS = {
    "9482": {"full_name": "Michael Mayer", "position": "TE", "team": "LV"},
    "8130": {"full_name": "Brock Bowers", "position": "TE", "team": "LV"},
    "9999": {"full_name": "Ashton Jeanty", "position": "RB", "team": "LV"},
    "100": {"full_name": "Geno Smith", "position": "QB", "team": "LV"},
    "13346": {"full_name": "Denzel Boston", "position": "WR", "team": "CLE"},
    "1": {"full_name": "Mike Williams", "position": "WR", "team": "NYJ"},
    "2": {"full_name": "Mike Williams", "position": "WR", "team": "LAC"},
}
CB = {"pools": {"RB": ["RB"], "WR": ["WR", "TE"], "TE": ["WR", "TE"]}}
ECFG = {"window_days": 6, "vacated_scale": 12.0, "snap_limit_pct": 60, "p_play": {"unlikely": 0.15, "ruled_out": 0.0}}


def _row(pid, name, pos, team):
    return narratives.Row(12, pid, name, pos, team, "candidate", "r", KO - timedelta(hours=8), KO, 6.0, 0.0)


def _ev(event, pid, hours_before, team="LV", beneficiary=None, snap=None, basis="new"):
    return events.Event(event, pid, PLAYERS.get(pid, {}).get("full_name", "?"), team, beneficiary, snap,
                        KO - timedelta(hours=hours_before), "t", "u", "q", basis)


def test_names_resolve_with_suffixes_and_team_tiebreak():
    idx = events.name_index(PLAYERS)
    assert events.resolve("Michael Mayer", "", idx) == "9482"
    assert events.resolve("michael mayer jr.", "LV", idx) == "9482"
    assert events.resolve("Mike Williams", "", idx) is None          # ambiguous without a team
    assert events.resolve("Mike Williams", "LAC", idx) == "2"
    assert events.resolve("Nobody Here", "", idx) is None


def test_features_teammate_out_beneficiary_and_window():
    evs = [_ev("unlikely", "8130", 14), _ev("ruled_out", "8130", 200),          # 200h ago: outside the window
           _ev("questionable", "8130", 30), _ev("named_starter", "9482", 10, beneficiary=None),
           _ev("ruled_out", "8130", 9, beneficiary="9482"), _ev("snap_limit", "9999", 5)]
    f = events.features(_row("9482", "Michael Mayer", "TE", "LV"), evs, PLAYERS, {"8130": 9.0}, ECFG, CB)
    assert f["teammates_out"] == "Brock Bowers" and f["vacated_opps"] == 9.0 and f["teammate_out"] == 0.75
    assert f["beneficiary"] == 1 and f["role"] == 1 and f["qb_change"] == 0 and f["status_event"] == ""
    j = events.features(_row("9999", "Ashton Jeanty", "RB", "LV"), evs, PLAYERS, {"8130": 9.0}, ECFG, CB)
    assert j["teammate_out"] == 0.0 and j["role"] == -1                     # TE absence isn't in the RB pool
    b = events.features(_row("8130", "Brock Bowers", "TE", "LV"), evs, PLAYERS, {}, ECFG, CB)
    assert b["status_event"] == "ruled_out" and b["p_play"] == 0.0           # latest status wins
    q = events.features(_row("9482", "Michael Mayer", "TE", "LV"), [_ev("ruled_out", "100", 20)], PLAYERS, {}, ECFG, CB)
    assert q["qb_change"] == 1 and q["teammate_out"] == 0.0
    late = [_ev("unlikely", "8130", -1)]                                     # published after kickoff: ignored
    assert events.features(_row("9482", "Michael Mayer", "TE", "LV"), late, PLAYERS, {"8130": 9.0}, ECFG, CB)["vacated_opps"] == 0


def test_role_needs_a_reported_change_that_the_week_agrees_on():
    mayer = _row("9482", "Michael Mayer", "TE", "LV")
    f = lambda evs, row=mayer: events.features(row, evs, PLAYERS, {}, ECFG, CB)
    assert f([_ev("named_starter", "9482", 10, basis="unchanged")])["role"] == 0      # status quo
    assert f([_ev("role_expanded", "9482", 10, basis="speculative")])["role"] == 0    # a guess
    assert f([_ev("role_expanded", "9482", 10, basis="recap")])["role"] == 0          # past games
    assert f([_ev("role_expanded", "9482", 30), _ev("committee", "9482", 10)])["role"] == 0   # facts disagree
    assert f([_ev("role_expanded", "9482", 30), _ev("named_starter", "9482", 10)])["role"] == 1
    assert f([_ev("named_starter", "100", 10)], _row("100", "Geno Smith", "QB", "LV"))["role"] == 0  # QBs not scored
    assert f([_ev("questionable", "8130", 9, beneficiary="9482")])["beneficiary"] == 0  # absent player not out
    assert f([_ev("qb_change", "100", 9, basis="unchanged")])["qb_change"] == 0


def test_availability_credits_events_that_beat_sleeper():
    recs = [{"status_event": "unlikely", "p_play": 0.15, "injury_status": "Questionable", "proj": 6.0, "actual": 0.0, "played": False},
            {"status_event": "", "p_play": None, "injury_status": "", "proj": 10.0, "actual": 12.0, "played": True}]
    av = events.availability(recs, {"Questionable": 0.85})
    assert av["ahead_of_sleeper"] == 1 and av["ahead_did_not_play"] == 1
    assert av["mae_event_status"] < av["mae_sleeper_status"] and av["brier_event_status"] < av["brier_sleeper_status"]
    assert av["table"]["unlikely"]["played"] == 0.0


def test_run_end_to_end_offline(tmp_path, monkeypatch):
    def player(name, pos, team, proj, arts):
        return {"name": name, "position": pos, "team": team, "on_bye": False, "adj": proj, "proj": proj,
                "mult_sentiment": 1.0, "sentiment": 0.0, "group": "candidate", "injury_status": None, "articles": arts}
    art = lambda t, link, h: {"title": t, "source": "S", "link": link, "published": (KO - timedelta(hours=h)).isoformat()}
    arts = [art("Bowers unlikely to play Sunday", "https://a.com/1", 14), art("Week 12 live updates", "https://a.com/2", 20)]
    run_dir = tmp_path / "archive" / "2026-11-29_174714_week12_2026"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"meta": {"generated_at": (KO - timedelta(hours=8)).isoformat()},
        "players": {"9482": player("Michael Mayer", "TE", "LV", 7.9, arts),
                    "13346": player("Denzel Boston", "WR", "CLE", 5.0, arts[1:])}}))
    monkeypatch.setattr(sleeper, "find_my_team", lambda *a: ({"league_id": "L1", "season": "2026",
                                                              "scoring_settings": {"rec": 1.0, "rec_yd": 0.1}},))
    monkeypatch.setattr(sleeper, "all_players", lambda: PLAYERS)
    monkeypatch.setattr(sleeper, "matchups", lambda lid, w, **k: [])
    monkeypatch.setattr(sleeper, "stats", lambda s, w: {"9482": {"rec": 5, "rec_yd": 73, "rec_tgt": 5, "gp": 1},
                                                        "8130": {"rec_tgt": 8, "gp": 1}} if w == 12 else
                        {"8130": {"rec_tgt": 8, "gp": 1}, "9482": {"rec_tgt": 3, "gp": 1}})
    monkeypatch.setattr(narratives, "kickoffs", lambda season: {(12, "LV"): KO, (12, "CLE"): KO})
    pages = {"https://a.com/1": {"url": "https://a.com/1", "text": "Bowers is unlikely. Mayer is the likely fill-in.",
                                 "modified": None, "published": None},
             "https://a.com/2": {"url": "https://a.com/2", "error": "HTTPError 403"}}
    monkeypatch.setattr(narratives, "fetch", lambda link, ncfg: pages[link])
    calls = []

    def fake_call(cmd, model, prompt, timeout, system, schema):
        calls.append(prompt)
        out = []
        for i, chunk in enumerate(prompt.split("\n\n")[1:]):
            evs = []
            if "Bowers unlikely" in chunk:
                evs = [{"event": "unlikely", "player": "Brock Bowers", "team": "LV", "beneficiary": "Michael Mayer",
                        "snap_pct": None, "quote": "Bowers is unlikely", "basis": "new"}]
            elif "live updates" in chunk:
                evs = [{"event": "ruled_out", "player": "Denzel Boston", "team": "CLE", "beneficiary": "",
                        "snap_pct": None, "quote": "Boston won't play", "basis": "new"}]
            out.append({"id": i, "events": evs})
        return {"articles": out}
    monkeypatch.setattr(llm, "_call", fake_call)

    cfg = {"events": {**ECFG, "batch": 6, "weights": [0, 0.5], "llm": {"workers": 1}},
           "narratives": {"bootstrap": 50}, "context_break": CB, "injury_multipliers": {"Questionable": 0.85}}
    md = events.run("me", "Brendobendo", None, 2026, [12], tmp_path / "archive", cfg, tmp_path)
    text = md.read_text()
    assert "| headline only (fetch failed) | 1 |" in text and "| events matched to a player | 2 |" in text
    rows = {l.split(",")[2]: l for l in (tmp_path / "events" / "rows.csv").read_text().splitlines()[1:]}
    assert ",Brock Bowers,8.0,0.667,1," in rows["Michael Mayer"]
    assert ",ruled_out," in rows["Denzel Boston"] and ",False," in rows["Denzel Boston"]
    assert len(calls) == 1
    events.run("me", "Brendobendo", None, 2026, [12], tmp_path / "archive", cfg, tmp_path)
    assert len(calls) == 1                                                   # second run reads the cache


def test_reader_saves_progress_and_stops_on_usage_limit(tmp_path, monkeypatch):
    items = [{"key": f"k{i}", "title": f"t{i}", "published": KO, "text": ""} for i in range(4)]
    calls = []

    def fake_call(cmd, model, prompt, timeout, system, schema):
        calls.append(prompt)
        if len(calls) > 2:
            raise RuntimeError("You've hit your 5-hour limit · resets 4:40am (UTC)")
        return {"articles": [{"id": 0, "events": []}]}
    monkeypatch.setattr(llm, "_call", fake_call)
    f = tmp_path / "cache.json"
    r = events.Reader({"llm": {"save_every": 1, "retries": 2}}, {}, f)
    for it in items:
        r.read([it])
    assert r.stopped and "5-hour limit" in r.stopped
    assert len(calls) == 3                                   # no retries or further batches after the limit
    assert set(json.loads(f.read_text())) == {"k0", "k1"}    # saved before the stop
