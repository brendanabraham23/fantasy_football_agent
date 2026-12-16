# Event backtest

Question: do facts in news articles (status, role changes, teammate absences) predict when Sleeper's projection
misses? The sentiment and narrative studies scored opinions ("start him", "smash spot"), found no signal
(docs/narratives.md), and opinions are already in the projection anyway. Facts can arrive before the projection
or the official status catches up. In Week 12 of 2026, Brock Bowers was reported unlikely at 10:58 a.m. and
Denzel Boston "not expected to play" before 1 p.m. Both were still Questionable in Sleeper at the 12:47 run, and
were declared inactive at 6:50 p.m.

## What it does (`ffa/events.py`, `python -m ffa events`)

1. **Articles.** Every distinct article any archived run in `--weeks` saw, for any player (not only the rows being
   scored), so a Bowers headline can inform Mayer's row. Hub pages are skipped by title (`narratives.skip_titles`).
2. **Fetch.** Same as the narrative backtest (Google News decode, trafilatura, `http.py` cache). If a fetch fails the
   headline alone is read; status headlines often carry the fact. The first `events.text_chars` of the body are used.
3. **Effective time.** An article counts from the later of its publish time and the page's declared last edit, so a
   live-updates page edited after kickoff can't leak results. Pages that declare no edit time can't be checked.
4. **Read.** Batches of `events.batch` articles per Claude call. For each article, a list of events about any named
   player: `event` (status: ruled_out, unlikely, doubtful, game_time_decision, questionable, expected_to_play,
   practice_dnp/limited/full, placed_on_ir, activated, suspended; role: named_starter, role_expanded, demoted,
   committee, snap_limit, qb_change), `player`, `team`, `beneficiary` (who the text says absorbs the work),
   `snap_pct` (only if stated), a short quote, and for role events a `basis`: `new` (a change for this week stated
   as fact), `unchanged` ("remains the starter"), `speculative` ("could see more snaps") or `recap` (past games).
   The prompt forbids opinions and inference. The cache key includes a hash of the prompt and schema, so changing
   either rereads every article. Cached per article in
   `reports/events/llm_cache.json`, so later weeks only pay for new links. The cache is saved every
   `events.llm.save_every` batches, and a usage-limit error (`events.llm.stop_on`) stops all reads, saves, and exits
   with an error; rerunning continues from the saved cache, so large ranges can be read in chunks of weeks.
5. **Match.** Names resolve to Sleeper ids (case, punctuation and Jr./III ignored; team breaks ties; ambiguous names
   are dropped).
6. **Features**, from events whose effective time is within `events.window_days` before the player's kickoff:

| Feature | Definition |
|---|---|
| `p_play` | latest status event mapped through `events.p_play` |
| `teammate_out` | recent targets + carries per game of same-pool teammates (`context_break.pools`) whose latest status is out-like, / `events.vacated_scale`, capped at 1 |
| `beneficiary` | 1 if an article reporting a player out/unlikely/doubtful/IR/suspended names him as the one taking that player's work |
| `role` | +1 named starter / role expanded, -1 demoted / committee / snap limit / stated snap share under `events.snap_limit_pct`; only `basis: new` facts count, and 0 when the week's facts disagree |
| `qb_change` | 1 when the team's QB is reported out or a QB change is reported (`basis: new`) |

Usage features are scored and tested only for `events.positions` (RB/WR/TE): QB and kicker rows would otherwise
dominate the fit, and a QB "named starter" mostly restates what Sleeper already projects.

7. **Test.** Two parts:
   - **Availability:** for each latest status event, how often the player played and his points vs projection. Then
     MAE and Brier score of `proj x Sleeper status multiplier` vs `proj x p_play`, and a count of player-weeks
     where articles said out or unlikely while the run's Sleeper status didn't.
   - **Usage features:** on players who played, `pred = proj x (1 + w x s)` per feature with the narrative
     backtest's evaluator: w by least squares, player-bootstrap CI, leave-one-week-out CV MAE.

The baseline is Sleeper's projection (`proj`), not the run's `adj`, because the projection is what has to be beaten.

## Results

Weeks 10-12 of 2026, first prompt (no `basis`, all positions): no usage feature came close, and the `role` flags
were mostly noise. Of 43 flagged rows, 20 were QBs restated as the starter, 6 were hedges ("could see most of the
snaps"), 6 were recaps of past games, and 13 had facts in both directions that week. That led to `basis`, the
position filter and the agreement rule above.

Weeks 6-12 of 2026, current prompt (run 2026-12-16; `reports/events/` on `data`): 174 player-weeks, 86 of them
RB/WR/TE who played. Of 2,310 role facts, 38% were `new`, 26% `unchanged`, 23% `recap`, 13% `speculative`.

| feature | rows | w (95% CI) | P(w>0) | CV MAE (w=0: 5.628) |
|---|---|---|---|---|
| `teammate_out` | 23 | +0.15 [-0.18, +0.47] | 0.87 | 5.686 |
| `beneficiary` | 18 | +0.17 [-0.13, +0.50] | 0.88 | 5.768 |
| `role` | 5 | +0.35 [-0.72, +1.83] | 0.95 | 5.590 |
| `qb_change` | 10 | +0.00 [-0.36, +0.07] | 0.48 | 5.703 |

Availability: `p_play` from articles matched Sleeper's status on MAE (6.064 vs 6.047) and was worse on Brier
(0.016 vs 0.009); articles said out or unlikely ahead of Sleeper in 4 player-weeks, and 2 of those players sat.

No feature meets the bar, so none goes into the ranker. `teammate_out` and `beneficiary` lean positive but their CIs
cross 0 and their CV MAE is worse than w = 0: candidates to record live at weight 0 and retest at season's end.
`role` beats w = 0 on CV MAE but rests on 5 rows. `qb_change` shows nothing. The weeks were read in two chunks
(6-9, 10-12) and the halves disagreed in sign for `beneficiary` and `qb_change`, which is what noise looks like at
this size.

## Reading the result

- `p_play` is worth wiring into the ranker if the event MAE and Brier beat Sleeper's status, and `ahead_of_sleeper`
  is nonzero with mostly non-players. Recalibrate `events.p_play` from the availability table first.
- A usage feature earns a multiplier only with w's CI clear of 0 and CV MAE below MAE at w = 0. Expect `teammate_out`
  and `beneficiary` to be sparse (dozens of rows over 7 weeks), so only a large effect will show.
- If a feature is promising but not conclusive, record it live with weight 0 and re-test later, as with narratives.

## Outputs (`reports/events/`)

`events.md` (coverage, availability table, feature results), `rows.csv` (one row per player-week with features),
`events.csv` (every extracted event with its quote and URL; skim it to check the extraction), `llm_cache.json`.

## Running

- GitHub Actions: `events backtest` (`.github/workflows/events.yml`), manual dispatch with optional `weeks`. Needs
  `SLEEPER_USERNAME` and the `CLAUDE_CODE_OAUTH_TOKEN` secret; commits `reports/events/` to `data`. The workflow
  file must be on the default branch before it can be dispatched.
- Locally: `python -m ffa events --username USER --archive <data checkout>/reports/archive --weeks 6-12`.

Cost: every archived article for the weeks (a few thousand links for weeks 6-12), one Sonnet call per
`events.batch` articles.
