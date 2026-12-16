# Event backtest: 2026 weeks 6-12

Facts read from pre-kickoff articles (status, role, teammate absences) tested against actual minus Sleeper's projection. Positive `w` means the feature explains points Sleeper missed in the expected direction.

## Coverage

| step | count |
|---|---|
| player-weeks | 174 |
| articles | 8429 |
| fetched | 6767 |
| headline only (fetch failed) | 1662 |
| edited later than published (dated by last edit) | 2187 |
| articles the LLM couldn't read | 0 |
| events | 8440 |
| events matched to a player | 7229 |
| player-weeks with a status event | 67 |
| player-weeks with a teammate reported out | 23 |

## Availability: latest status event before kickoff

| latest event | player-weeks | played | actual - proj |
|---|---|---|---|
| (none) | 107 | 100% | -1.87 |
| expected_to_play | 27 | 100% | -0.73 |
| practice_full | 17 | 100% | +0.07 |
| practice_limited | 8 | 100% | +1.03 |
| practice_dnp | 4 | 100% | -0.71 |
| questionable | 4 | 100% | -2.34 |
| activated | 3 | 100% | +3.92 |
| ruled_out | 2 | 0% | -14.50 |
| placed_on_ir | 1 | 100% | +3.05 |
| unlikely | 1 | 100% | -8.22 |

Projection x Sleeper status multiplier: MAE 6.047, Brier (played) 0.009.
Projection x event p_play (status fallback): MAE 6.064, Brier 0.016.
Player-weeks where articles said out/unlikely but the run's Sleeper status wasn't Out/Doubtful: 4 (2 didn't play).

## Usage features vs Sleeper's miss (players at `events.positions` who played)

| feature | rows | nonzero | Spearman (p) | best w (95% CI) | P(w>0) | MAE w=0 | CV MAE | beat proj: s>0 / s<0 / all |
|---|---|---|---|---|---|---|---|---|
| teammate_out | 86 | 23 | +0.172 (0.11) | +0.15 [-0.18, +0.47] | 0.87 | 5.628 | 5.686 | 53% (n=17) / – / 45% |
| beneficiary | 86 | 18 | +0.145 (0.18) | +0.17 [-0.13, +0.50] | 0.88 | 5.628 | 5.768 | 56% (n=18) / – / 45% |
| role | 86 | 5 | +0.078 (0.48) | +0.35 [-0.72, +1.83] | 0.95 | 5.628 | 5.590 | 100% (n=2) / 33% (n=3) / 45% |
| qb_change | 86 | 10 | +0.037 (0.74) | +0.00 [-0.36, +0.07] | 0.48 | 5.628 | 5.703 | 50% (n=10) / – / 45% |

MAE by weight:

| feature | w=0 | w=0.1 | w=0.25 | w=0.5 | w=1.0 |
|---|---|---|---|---|---|
| teammate_out | 5.628 | 5.627 | 5.646 | 5.693 | 5.976 |
| beneficiary | 5.628 | 5.616 | 5.613 | 5.730 | 6.404 |
| role | 5.628 | 5.584 | 5.550 | 5.572 | 5.793 |
| qb_change | 5.628 | 5.660 | 5.734 | 5.974 | 6.733 |

Notes:
- Model per feature: `pred = proj x (1 + w x s)`, w fit by least squares; CI from a player bootstrap; CV MAE holds out one week at a time. A feature earns a place in the ranker only with w's CI clear of 0 and CV MAE below MAE w=0.
- Events count only if their article's effective time (publish time, or the page's declared last edit if later) falls within `events.window_days` before the player's kickoff. Pages that don't declare an edit time can't be checked. Teammates are matched on Sleeper's current team, so midseason trades can mis-assign.
- `p_play` values come from `events.p_play`; the availability table is what to recalibrate them against.
