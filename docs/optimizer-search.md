# Gear Optimizer — Search Method Investigation

Status: **foundation validated on DK; not yet ported to production.**
Last updated: 2026-06-10.

---

## 1. Goal

Replace the optimizer's gear search with a state-of-the-art method that **outperforms
the current approach in both quality (finds better builds) and total wall time** — and
do it on a *sound foundation* (understood, measured, defensible), before touching the
production optimizers or the web build.

The trigger was a suspicion that the current approach — running the search "fresh" for
each race/profession — "isn't sound." That intuition was correct, though the root cause
turned out to be **search under-convergence**, not the cross-grid redundancy originally
hypothesized.

Success bar (as refined during the work):
- **Quality:** equal-or-better recommended build on every progression phase.
- **Speed:** equal-or-less **total** wall time for the whole optimization (not per-solve).

---

## 2. How the optimizer works (context)

- Pick 1 item per slot (~14 slots; `finger`/`trinket` pick an unordered pair). Per-slot
  pools are Pareto-pruned and capped (`pool_cap`, default 60).
- The gear search (`optimize()` in `tools/dk_tank_optimizer.py` /
  `prot_pala_optimizer.py`) is **greedy single-slot hill-climbing with N random restarts**
  (`--restarts`, default 40); best restart wins.
- A per-phase **funnel** (`main()` → `run()` → `_eval_setup`): rank all profession combos
  at low restarts → re-optimize the top few harder → sweep foods on the winner → report.
  Each `_eval_setup` jointly optimizes gear + enchants and calls the gear search twice.
- Runs per phase (preuld/uld/trial/icc), per profession combo, per food, and (web "Auto")
  per race — so the **total** wall time is dominated by this grid, and one gear-search
  call is run hundreds of times per full run.

## 3. The problem, formally

A **nonlinear Multiple-Choice Knapsack over a partition matroid**:
- Objective `score()` (survival): `EH / (1 − w·avoidance) × (1 + t·threat)`, where
  `EH ≈ health(stam) × (1 + armor/K)`. Monotone in every beneficial stat but **non-convex**
  (bilinear health×armor; *convex* `1/(1−avoid)`; diminishing-return rating curves).
- Hard constraints (linear/threshold): crit-immunity, hit floor, optional avoidance cap.
- Threshold side-rewards: set bonuses (2pc/4pc), meta-gem activation.
- Objective is **cheap** (closed-form, microseconds — not a simulation).

---

## 4. Core finding

**The current greedy + 40-restart search is ~1–3% suboptimal on the early/smaller-pool
phases.** Confirmed by finding strictly better builds (`tools/_cmp_diff.py`):

- On preuld, basin-hopping found a build trading raw EH (81.2k→80.3k) for avoidance
  (47.0%→49.4%) across **4 simultaneous slot swaps** — a multi-slot move single-slot
  greedy cannot make (each swap alone loses EH; only the coordinated move pays off).
- best-of-40 is a **lucky lottery**: preuld's best was found by only **1/40** restarts;
  the deterministic proxy start alone was −4.6%. So restarts can't simply be cut, and 40
  is itself marginal.

## 5. Methods explored

| Method | Verdict |
|---|---|
| Greedy + N random restarts (current) | Suboptimal on early phases; lottery |
| **Exact branch-and-bound (pure Python)** | **Dead.** Even a tight linear-surrogate (Lagrangian) bound — global or per-node — can't prune the non-convex objective; doesn't close even at `pool_cap=8`. |
| MIP / CP-SAT (academic SOTA exact) | The right exact tool, but OR-Tools/python-mip/PuLP aren't installed and the browser target is pure-Python (only scipy/HiGHS available). Not pursued for shipping. |
| Annealed (Metropolis) basin-hopping | Hurt the peak at small budget (exploit beats explore here). |
| **Multi-start basin-hopping / ILS** | **Winner.** Finds the multi-slot builds reliably; near-optimal. |

### SOTA research (this session)
- **Practitioner:** AskMrRobot is the only gear optimizer with *provable* optimality — it
  uses **branch-and-bound over a fast closed-form scoring model** (<100 ms, verified vs
  brute force on 200k characters). Same method we reached for; theirs has a far more
  refined bound/engine. Pawn = linear stat-weights = the per-slot greedy baseline that set
  bonuses/caps provably break (our exact failure mode). Raidbots/SimC = simulate-and-race,
  "good enough," no guarantee.
- **Academic:** problem class = nonlinear MCKP over a partition matroid. Rank-1 exact =
  CP-SAT/MIP with piecewise-linear reformulation; Rank-2 = **iterated local search (ILS)**
  with multi-slot perturbation — i.e. what we built. Why our first B&B failed is a known
  failure mode (naive LP bound on a nonlinear objective).

---

## 6. The validated solution

**Multi-start basin-hopping applied only at the funnel's thorough stage.**

`optimize_hybrid` (in `tools/dk_tank_optimizer_exact.py`):
- A proxy-anchored deterministic start + several random restarts (basin **diversity**),
  each polished by *perturb-k-slots-then-re-climb* (basin-hopping **valley-crossing**),
  plus an **intensify** pass from the global best. Take the best.
- Wired into `_eval_setup`'s `gear()` (gated by `_USE_HYBRID`): used **only when
  `restarts >= 20`** (the thorough stage that re-optimizes the winning combo and produces
  the reported build). The cheap **rank** stage stays plain best-of-N — it only ranks
  combos, and the winner gets the hybrid pass anyway. This captures the quality win
  without inflating total wall time.

### Results — DK, full funnel (gear + gems + enchants), end-to-end

| phase | baseline score | hybrid score | quality Δ | total wall time |
|---|---|---|---|---|
| preuld | 125,639 | 127,751 | **+1.68%** | 145s → 132s (**−9%**) |
| uld | 150,785 | 155,497 | **+3.13%** | ≈ equal |
| trial | 207,446 | 207,358 | −0.04% (tie/noise) | ≈ equal |
| icc | 266,884 | 267,068 | +0.07% (tie) | ≈ equal |

Better on early/mid phases, tied where the old optimizer was already optimal, equal-or-
faster total wall time throughout. (A `max(hybrid, best-of-N)` "never-worse" guarantee was
tried but cost +15% wall time to recover the 0.04% trial noise-tie — not worth it; reverted.)

---

## 7. Limits / open questions

- **No formal optimality certificate.** Pure-Python exact is infeasible for this non-convex
  objective; a certificate would need a MIP solver we can't ship to the browser. Evidence
  the hybrid is at/near the optimum is strong but empirical (exact search, millions of
  nodes deep from the hybrid incumbent, never beat it).
- **Only DK is validated.** The method is class-agnostic, but the **paladin** (block
  mechanic, extra interactions) is unverified.
- **Determinism:** the hybrid uses a fixed seed (deterministic, like the current optimizer).

## 8. Remaining goals / next steps

1. **Validate on the paladin** via a `prot_pala_optimizer` copy (same harnesses).
2. **Port** `optimize_basin` / `optimize_hybrid` + the `gear()` thorough-stage gate into the
   canonical `tools/dk_tank_optimizer.py` and `tools/prot_pala_optimizer.py`.
3. `python3 web/build.py` to regenerate the `web/py/` mirror and bundles.
4. (Optional, bigger speed lever) Because the hybrid reliably converges on the thorough
   stage, the funnel's **rank/reopt restart counts could be cut** — potentially making the
   hybrid version *faster* than baseline overall, not just equal. Not yet explored.
5. (Optional) Offline-only MIP oracle (scipy/HiGHS, CLI) to get a one-time optimality
   certificate per phase, if proof is wanted.

## 9. Artifacts (all uncommitted, experimental)

- `tools/dk_tank_optimizer_exact.py` — copy of the DK optimizer with `optimize` (now
  accepts a warm `start`), `optimize_basin`, `optimize_hybrid`, `optimize_bnb` (exact B&B,
  shelved), and the `_USE_HYBRID` gate in `gear()`.
- `tools/_cmp_solvers.py`, `_cmp_basin.py`, `_cmp_hybrid.py`, `_cmp_hybrid_par.py`,
  `_cmp_robust.py`, `_cmp_diff.py` — measurement harnesses.
- `tools/run_phase.py` (also `/tmp/run_phase.py`) — full-pipeline timing driver.

Unrelated fix shipped this session: added the missing **Blackened Dragonfin (+40 agi,
+40 sta)** food to `tools/enchants.py` (+ rebuilt `web/`).
