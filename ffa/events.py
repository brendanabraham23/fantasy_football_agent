"""Event backtest: do facts pulled from articles (status, role, teammate absences) predict misses in Sleeper's projection?

The sentiment and narrative studies scored opinions, and opinions are already priced into the projection
(docs/narratives.md). This reads the same archived pre-kickoff articles but asks the LLM only for facts about any
player an article names: practice and game status, role and snap changes, quarterback changes, and who an article
says inherits an absent player's work. Code then turns the events into per-player-week features and tests them
against actual minus Sleeper's projection:

- `p_play`       latest status event -> chance he plays, scored against whether he played (vs Sleeper's status)
- `teammate_out` recent targets+carries per game of same-pool teammates reported out/unlikely, scaled to 0..1
- `beneficiary`  an article names him as the one who takes the work of a player reported out
- `role`         +1 named starter / role expanded, -1 demoted / committee / snap limit, 0 when the week's facts disagree
- `qb_change`    his team's starting QB reported out, or a QB change reported

Role and QB-change facts count only when the LLM marks them as a change reported for this week (`basis` "new"),
not a restated status quo, a guess or a recap. Usage features are scored for `events.positions` only.

Article reads are cached per article, so later weeks only pay for new links. Writes reports/events/.
Article text is never stored, only short quotes. Details in docs/events.md.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import llm, narratives, sleeper, usage
from .ranker import player_name

STATUS = ["ruled_out", "unlikely", "doubtful", "game_time_decision", "questionable", "expected_to_play",
          "practice_dnp", "practice_limited", "practice_full", "placed_on_ir", "activated", "suspended"]
ROLE = ["named_starter", "role_expanded", "demoted", "committee", "snap_limit", "qb_change"]
OUT_LIKE = {"ruled_out", "unlikely", "doubtful", "placed_on_ir", "suspended"}
UP, DOWN = {"named_starter", "role_expanded"}, {"demoted", "committee", "snap_limit"}
BASIS = ["new", "unchanged", "speculative", "recap"]

SYSTEM = f"""You extract FACTS from NFL news for a fantasy model. Ignore opinions (start/sit, rankings, matchup
takes, "smash spot", "fade"): the model already has those. For each article id, list every event the text reports,
about ANY player it names, as of the article's writing:

event, one of:
  status: {", ".join(STATUS)}
  role:   {", ".join(ROLE)}
    named_starter = takes over a job he did not hold last game; role_expanded = more snaps, routes or touches
    than his recent games; demoted = loses the job or snaps; committee = a backfield or rotation newly split;
    snap_limit = on a snap or pitch count, or a reduced share; qb_change = a different QB from last game will start
    for this player's team
basis: for role events, what the text does:
    new = states, as fact, a change for this week's game (a coach names a new starter, a player is benched)
    unchanged = restates the status quo ("remains the starter", "still the lead back", "will start again")
    speculative = guesses or hedges ("could see more snaps", "should be in line for", "a chance to")
    recap = describes past games ("has led the backfield in carries since Week 6", "played 89% of snaps")
  Status events are always "new".
player: full name as written; team: NFL abbreviation if stated or obvious, else ""
beneficiary: on an event saying a player is out or will miss time, if the text names who takes his work this
             week (e.g. "Mayer is the likely fill-in"), that player's full name, else ""
snap_pct: a number only if the text states an expected snap or route share for this week, else null
quote: up to 15 words copied from the text that state the fact

Rules: only report what the text states, never infer. Game results and box scores are not events. If an article
reports the same player twice, keep the latest. Return every article id, with an empty list when there are none."""
SCHEMA = {"type": "object", "properties": {"articles": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "integer"}, "events": {"type": "array", "items": {"type": "object", "properties": {
        "event": {"type": "string", "enum": STATUS + ROLE}, "player": {"type": "string"}, "team": {"type": "string"},
        "beneficiary": {"type": "string"}, "snap_pct": {"type": ["number", "null"]}, "quote": {"type": "string"},
        "basis": {"type": "string", "enum": BASIS}},
        "required": ["event", "player", "team", "beneficiary", "snap_pct", "quote", "basis"]}}},
    "required": ["id", "events"]}}}, "required": ["articles"]}


@dataclass
class Event:
    event: str
    player_id: str | None
    player: str
    team: str
    beneficiary_id: str | None
    snap_pct: float | None
    published: datetime      # effective time: the later of published and the page's declared last edit
    title: str
    url: str
    quote: str
    basis: str = "new"


# -- names ------------------------------------------------------------------------

def norm(name: str) -> str:
    name = re.sub(r"[.'’]", "", (name or "").lower())
    name = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b", "", name)
    return re.sub(r"[^a-z]+", " ", name).strip()


def name_index(players: dict) -> dict[str, list[tuple[str, str]]]:
    idx: dict[str, list] = defaultdict(list)
    for pid, p in players.items():
        if p.get("position") in ("QB", "RB", "WR", "TE") and (n := norm(player_name(p, pid))):
            idx[n].append((pid, sleeper.norm_team(p.get("team")) or ""))
    return idx


def resolve(name: str, team: str, idx: dict) -> str | None:
    hits = idx.get(norm(name), [])
    if len(hits) > 1 and team:
        hits = [h for h in hits if h[1] == sleeper.norm_team(team.upper())] or hits
    return hits[0][0] if len(hits) == 1 else None


# -- reading ----------------------------------------------------------------------

PROMPT_ID = hashlib.sha1((SYSTEM + json.dumps(SCHEMA)).encode()).hexdigest()[:8]


def article_key(title: str, text: str) -> str:
    """Cache key: the article plus the prompt, so a prompt change rereads everything."""
    return hashlib.sha1(f"{PROMPT_ID}\n{title}\n{text}".encode()).hexdigest()


class Reader:
    """Runs batches against a shared cache: saves it every `save_every` batches and stops all workers on a usage limit."""

    def __init__(self, ecfg: dict, cache: dict, cache_f: Path):
        self.lcfg, self.cache, self.cache_f = ecfg.get("llm", {}), cache, cache_f
        self.stop_re = re.compile(self.lcfg.get("stop_on", r"hit your .*limit|usage limit|rate limit"), re.I)
        self.lock, self.stopped, self.done = threading.Lock(), None, 0

    def save(self) -> None:
        with self.lock:
            blob = json.dumps(self.cache)
        self.cache_f.write_text(blob)

    def read(self, items: list[dict]) -> None:
        """One LLM call over a batch of articles; results land in the cache keyed per article."""
        with self.lock:
            todo = [it for it in items if it["key"] not in self.cache]
        if not todo or self.stopped:
            return
        blob = "\n\n".join(f"[{i}] {it['title']} ({it['published']:%Y-%m-%d %H:%M} UTC)\n{it['text']}" for i, it in enumerate(todo))
        lc = self.lcfg
        for _ in range(1 + lc.get("retries", 2)):
            if self.stopped:
                return
            try:
                out = llm._call(lc.get("command", "claude"), lc.get("model", "sonnet"),
                                f"Return all {len(todo)} article ids.\n\n{blob}", lc.get("timeout", 300), SYSTEM, SCHEMA)
                got = {int(a["id"]): a["events"] for a in out["articles"]}
                if all(i in got for i in range(len(todo))):
                    with self.lock:
                        for i, it in enumerate(todo):
                            self.cache[it["key"]] = [{**e, "quote": str(e.get("quote", ""))[:160]} for e in got[i]]
                        self.done += 1
                        due = self.done % lc.get("save_every", 20) == 0
                    if due:
                        self.save()
                    return
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"[:200]
                if self.stop_re.search(msg):
                    with self.lock:
                        first, self.stopped = self.stopped is None, self.stopped or msg
                    if first:
                        print(f"[warn] stopping LLM reads: {msg}", flush=True)
                    return
                print(f"[warn] event read failed for {len(todo)} articles: {msg}")


def gather_articles(archive: Path, season: int, weeks: list[int], skip: list[str]) -> list[dict]:
    """Every distinct article any run in `weeks` saw (any player), with its publish time."""
    skip_re = re.compile("|".join(skip), re.I) if skip else None
    seen: dict[str, dict] = {}
    for d in sorted(Path(archive).iterdir()):
        m = re.search(r"week(\d+)_(\d{4})$", d.name)
        if not m or int(m.group(2)) != season or int(m.group(1)) not in weeks or not (d / "run.json").exists():
            continue
        for p in json.loads((d / "run.json").read_text())["players"].values():
            for a in p.get("articles") or []:
                pub = narratives._ts(a.get("published"))
                if not a.get("link") or not pub or (skip_re and skip_re.search(a.get("title", ""))):
                    continue
                seen.setdefault(a["link"], {"link": a["link"], "title": a.get("title", ""), "published": pub,
                                            "source": a.get("source")})
    return sorted(seen.values(), key=lambda a: a["published"])


def to_events(arts: list[dict], cache: dict, idx: dict) -> list[Event]:
    out = []
    for a in arts:
        for e in cache.get(a.get("key"), []) or []:
            out.append(Event(e["event"], resolve(e["player"], e.get("team", ""), idx), e["player"], e.get("team", ""),
                             resolve(e["beneficiary"], e.get("team", ""), idx) if e.get("beneficiary") else None,
                             e.get("snap_pct"), a.get("effective") or a["published"], a["title"], a.get("url") or a["link"], e.get("quote", ""),
                             e.get("basis", "new")))
    return out


# -- features ---------------------------------------------------------------------

def window(evs: list[Event], kickoff: datetime, days: float) -> list[Event]:
    return [e for e in evs if kickoff - timedelta(days=days) <= e.published < kickoff]


def latest(evs: list[Event], pid: str, kinds: set[str]) -> Event | None:
    hits = [e for e in evs if e.player_id == pid and e.event in kinds]
    return max(hits, key=lambda e: e.published) if hits else None


def features(row, evs: list[Event], players: dict, recent_opps: dict[str, float], ecfg: dict, cbcfg: dict) -> dict:
    """Per player-week features from the events published in the week before his kickoff."""
    evs = window(evs, row.kickoff, ecfg.get("window_days", 6))
    pid, team = row.player_id, row.team
    st = latest(evs, pid, set(STATUS))
    pmap = ecfg.get("p_play", {})
    pool = set((cbcfg.get("pools") or {}).get(row.position, []))
    usage_pos = row.position in ecfg.get("positions", ["RB", "WR", "TE"])
    gone, qb_out = [], False
    for tid in {e.player_id for e in evs if e.player_id and e.player_id != pid}:
        tp = players.get(tid) or {}
        if sleeper.norm_team(tp.get("team")) != team:
            continue
        last = latest(evs, tid, set(STATUS))
        if last and last.event in OUT_LIKE:
            if tp.get("position") == "QB":
                qb_out = True
            elif tp.get("position") in pool:
                gone.append((tp.get("full_name") or tid, recent_opps.get(tid, 0.0)))
    vacated = sum(o for _, o in gone)
    mine = [e for e in evs if e.player_id == pid and e.basis == "new"]
    signs = {1 for e in mine if e.event in UP} | {-1 for e in mine if e.event in DOWN}
    snap = next((e.snap_pct for e in sorted(evs, key=lambda e: e.published, reverse=True)
                 if e.player_id == pid and e.snap_pct is not None), None)
    if snap is not None and snap < ecfg.get("snap_limit_pct", 60):
        signs.add(-1)
    role = signs.pop() if len(signs) == 1 and usage_pos else 0          # facts that disagree cancel out
    qb_change = qb_out or any(e.event == "qb_change" and e.basis == "new" and (sleeper.norm_team(e.team.upper()) == team or
                              e.player_id and sleeper.norm_team((players.get(e.player_id) or {}).get("team")) == team) for e in evs)
    return {"status_event": st.event if st else "", "status_published": st.published.isoformat() if st else "",
            "p_play": pmap.get(st.event, 1.0) if st else None,
            "teammates_out": "; ".join(n for n, _ in gone), "vacated_opps": round(vacated, 1),
            "teammate_out": round(min(1.0, vacated / ecfg.get("vacated_scale", 12.0)), 3) if usage_pos else 0.0,
            "beneficiary": int(usage_pos and any(e.beneficiary_id == pid and e.event in OUT_LIKE for e in evs)),
            "role": role, "qb_change": int(bool(qb_change) and usage_pos)}


def recent_opportunities(season: int, week: int, n: int) -> dict[str, float]:
    """player_id -> targets + carries per game played over the n weeks before `week`."""
    lines: dict[str, list] = defaultdict(list)
    for w in range(max(1, week - n), week):
        for pid, line in sleeper.stats(season, w).items():
            if line and (line.get("gp", 1) or 0) > 0:
                lines[pid].append(sum(usage._opps(line)))
    return {pid: sum(v) / len(v) for pid, v in lines.items()}


# -- evaluation -------------------------------------------------------------------

def availability(recs: list[dict], inj_mult: dict) -> dict:
    """Does the latest status event say more about whether he plays than Sleeper's status in the run?"""
    by: dict[str, list] = defaultdict(list)
    for r in recs:
        by[r["status_event"] or "(none)"].append(r)
    table = {k: {"n": len(v), "played": float(np.mean([x["played"] for x in v])),
                 "pts_vs_proj": float(np.mean([x["actual"] - x["proj"] for x in v]))} for k, v in by.items()}
    act = np.array([r["actual"] for r in recs], float)
    proj = np.array([r["proj"] for r in recs], float)
    m_sleeper = np.array([inj_mult.get(r["injury_status"] or "", 1.0) for r in recs])
    m_event = np.array([r["p_play"] if r["p_play"] is not None else inj_mult.get(r["injury_status"] or "", 1.0)
                        for r in recs])
    played = np.array([r["played"] for r in recs], float)
    ahead = [r for r in recs if r["status_event"] in OUT_LIKE and (r["injury_status"] or "") not in ("Out", "Doubtful", "IR")]
    return {"table": table, "n": len(recs),
            "mae_sleeper_status": float(np.abs(act - proj * m_sleeper).mean()) if len(recs) else None,
            "mae_event_status": float(np.abs(act - proj * m_event).mean()) if len(recs) else None,
            "brier_sleeper_status": float(((np.minimum(m_sleeper, 1) - played) ** 2).mean()) if len(recs) else None,
            "brier_event_status": float(((np.minimum(m_event, 1) - played) ** 2).mean()) if len(recs) else None,
            "ahead_of_sleeper": len(ahead), "ahead_did_not_play": sum(not r["played"] for r in ahead)}


def render(av: dict, ev: dict, funnel: dict, label: str, grid: list[float]) -> str:
    f = narratives._f
    L = [f"# Event backtest: {label}", "",
         "Facts read from pre-kickoff articles (status, role, teammate absences) tested against actual minus "
         "Sleeper's projection. Positive `w` means the feature explains points Sleeper missed in the expected direction.",
         "", "## Coverage", "", "| step | count |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in funnel.items()]
    L += ["", "## Availability: latest status event before kickoff", "",
          "| latest event | player-weeks | played | actual - proj |", "|---|---|---|---|"]
    L += [f"| {k} | {v['n']} | {v['played']:.0%} | {v['pts_vs_proj']:+.2f} |"
          for k, v in sorted(av["table"].items(), key=lambda t: -t[1]["n"])]
    L += ["", f"Projection x Sleeper status multiplier: MAE {f(av['mae_sleeper_status'], 3, False)}, "
          f"Brier (played) {f(av['brier_sleeper_status'], 3, False)}.",
          f"Projection x event p_play (status fallback): MAE {f(av['mae_event_status'], 3, False)}, "
          f"Brier {f(av['brier_event_status'], 3, False)}.",
          f"Player-weeks where articles said out/unlikely but the run's Sleeper status wasn't Out/Doubtful: "
          f"{av['ahead_of_sleeper']} ({av['ahead_did_not_play']} didn't play).", "",
          "## Usage features vs Sleeper's miss (players at `events.positions` who played)", "",
          "| feature | rows | nonzero | Spearman (p) | best w (95% CI) | P(w>0) | MAE w=0 | CV MAE | beat proj: s>0 / s<0 / all |",
          "|---|---|---|---|---|---|---|---|---|"]
    for name, e in ev.items():
        nz = e.get("nonzero", "")
        if "w" not in e:
            L.append(f"| {name} | {e['n']} | {nz} | too few | | | {f(e['base_mae'], 2, False)} | | |")
            continue
        bp = f"{e['beat_pos'][0]:.0%} (n={e['beat_pos'][1]})" if e["beat_pos"] else "–"
        bn = f"{e['beat_neg'][0]:.0%} (n={e['beat_neg'][1]})" if e["beat_neg"] else "–"
        L.append(f"| {name} | {e['n']} | {nz} | {f(e['spearman'])} ({e['spearman_p']:.2f}) | "
                 f"{f(e['w'], 2)} [{f(e['ci'][0], 2)}, {f(e['ci'][1], 2)}] | {e['p_pos']:.2f} | "
                 f"{f(e['base_mae'], 3, False)} | {f(e['cv_mae'], 3, False)} | {bp} / {bn} / {e['beat_all']:.0%} |")
    L += ["", "MAE by weight:", "", "| feature | " + " | ".join(f"w={g}" for g in grid) + " |", "|---|" + "---|" * len(grid)]
    L += [f"| {name} | " + " | ".join(f(e["mae"][g], 3, False) for g in grid) + " |" for name, e in ev.items() if "mae" in e]
    L += ["", "Notes:",
          "- Model per feature: `pred = proj x (1 + w x s)`, w fit by least squares; CI from a player bootstrap; CV MAE "
          "holds out one week at a time. A feature earns a place in the ranker only with w's CI clear of 0 and CV MAE "
          "below MAE w=0.",
          "- Events count only if their article's effective time (publish time, or the page's declared last edit if "
          "later) falls within `events.window_days` before the player's kickoff. Pages that don't declare an edit time "
          "can't be checked. Teammates are matched on Sleeper's current team, so midseason trades can mis-assign.",
          "- `p_play` values come from `events.p_play`; the availability table is what to recalibrate them against."]
    return "\n".join(L) + "\n"


def run(username: str, team_name: str, league_id: str | None, season: int | None, weeks: list[int],
        archive: Path, cfg: dict, out_dir: str | Path = "reports") -> Path:
    ecfg, ncfg = cfg.get("events", {}), cfg.get("narratives", {})
    lg = sleeper.find_my_team(username, team_name, season or int(sleeper.nfl_state()["season"]), league_id)[0]
    season = season or int(lg.get("season") or sleeper.nfl_state()["season"])
    scoring = lg.get("scoring_settings") or {}
    rec = float(scoring.get("rec", 0))
    kick = narratives.kickoffs(season)
    skip = ncfg.get("skip_titles", [])
    rows = [r for r in narratives.collect_rows(Path(archive), season, weeks, kick, skip)
            if r.proj is not None and r.proj >= ecfg.get("min_proj", 1.0)]
    print(f"  - {len(rows)} player-weeks, weeks {weeks[0]}-{weeks[-1]}", flush=True)
    narratives.actuals(rows, season, scoring, rec, lg.get("league_id"))

    arts = gather_articles(Path(archive), season, weeks, skip)
    print(f"  - fetching {len(arts)} articles", flush=True)
    with ThreadPoolExecutor(ncfg.get("fetch_workers", 3)) as pool:
        pages = list(pool.map(lambda link: narratives.fetch(link, ncfg), [a["link"] for a in arts]))
    funnel = {"player-weeks": len(rows), "articles": len(arts), "fetched": 0, "headline only (fetch failed)": 0,
              "edited later than published (dated by last edit)": 0}
    items = []
    for a, pg in zip(arts, pages):
        if "error" in pg or not pg.get("text"):
            text = ""
            funnel["headline only (fetch failed)"] += 1
        else:
            text = pg["text"][: ecfg.get("text_chars", 3000)]
            funnel["fetched"] += 1
        eff = max(a["published"], pg.get("modified") or a["published"])
        funnel["edited later than published (dated by last edit)"] += eff > a["published"]
        a.update(url=pg.get("url"), key=article_key(a["title"], text), text=text, effective=eff)
        items.append(a)

    out = Path(out_dir) / "events"
    out.mkdir(parents=True, exist_ok=True)
    cache_f = out / "llm_cache.json"
    cache = json.loads(cache_f.read_text()) if cache_f.exists() else {}
    bs = ecfg.get("batch", 6)
    batches = [items[i:i + bs] for i in range(0, len(items), bs)]
    print(f"  - reading {len(items)} articles in {len(batches)} LLM calls (cached ones skipped)", flush=True)
    reader = Reader(ecfg, cache, cache_f)
    with ThreadPoolExecutor(ecfg.get("llm", {}).get("workers", 5)) as pool:
        list(pool.map(reader.read, batches))
    reader.save()
    if reader.stopped:
        left = sum(it["key"] not in cache for it in items)
        raise RuntimeError(f"LLM reads stopped ({reader.stopped}); {len(items) - left}/{len(items)} articles read and "
                           f"saved to {cache_f}. Rerun later to continue from there.")
    funnel["articles the LLM couldn't read"] = sum(it["key"] not in cache for it in items)

    players = sleeper.all_players()
    evs = to_events(items, cache, name_index(players))
    funnel["events"] = len(evs)
    funnel["events matched to a player"] = sum(e.player_id is not None for e in evs)

    n_recent, cbcfg = cfg.get("recent_weeks", 3), cfg.get("context_break", {})
    opps = {w: recent_opportunities(season, w, n_recent) for w in sorted({r.week for r in rows})}
    recs = []
    for r in rows:
        ft = features(r, evs, players, opps[r.week], ecfg, cbcfg)
        recs.append({"week": r.week, "player_id": r.player_id, "name": r.name, "pos": r.position, "team": r.team,
                     "group": r.group, "run": r.run, "proj": r.proj, "injury_status": r.injury_status or "",
                     "actual": r.actual, "played": bool(r.played), **ft})
    funnel["player-weeks with a status event"] = sum(bool(x["status_event"]) for x in recs)
    funnel["player-weeks with a teammate reported out"] = sum(x["vacated_opps"] > 0 for x in recs)

    av = availability(recs, cfg.get("injury_multipliers", {}))
    grid = ecfg.get("weights", [0, 0.1, 0.25, 0.5, 1.0])
    nb = ncfg.get("bootstrap", 4000)
    pos = set(ecfg.get("positions", ["RB", "WR", "TE"]))
    played = [x for x in recs if x["played"] and x["proj"] and x["pos"] in pos]
    ev = {}
    for name in ("teammate_out", "beneficiary", "role", "qb_change"):
        cols = ([x["proj"] for x in played], [x["actual"] for x in played], [float(x[name]) for x in played],
                [x["week"] for x in played], [x["player_id"] for x in played])
        ev[name] = {**narratives.evaluate(*cols, grid, nb), "nonzero": sum(1 for x in played if x[name])}
    label = f"{season} weeks {weeks[0]}-{weeks[-1]}"
    md = out / "events.md"
    md.write_text(render(av, ev, funnel, label, grid))
    with open(out / "rows.csv", "w", newline="") as f:
        if recs:
            w = csv.DictWriter(f, fieldnames=list(recs[0]))
            w.writeheader()
            w.writerows(recs)
    with open(out / "events.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["published", "event", "basis", "player", "player_id", "team", "beneficiary_id", "snap_pct", "title", "url", "quote"])
        for e in sorted(evs, key=lambda e: e.published):
            w.writerow([e.published.isoformat(), e.event, e.basis, e.player, e.player_id or "", e.team, e.beneficiary_id or "",
                        e.snap_pct if e.snap_pct is not None else "", e.title, e.url, e.quote])
    return md
