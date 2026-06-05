# Tank BiS Optimizer: web build

A static, browser-only front end for the Blood DK and Protection Paladin gear
optimizers. The verified Python optimizers run unchanged in the browser via
Pyodide (CPython compiled to WebAssembly); no server, no API. Host it on GitHub
Pages as-is.

## How it works

The optimizers normally read a 16 MB `item_template.sql` and several client DBCs
(including a 47 MB `Spell.dbc`) and do a hill-climb search. Shipping those files
and re-parsing them in the browser would be huge and slow, so instead:

1. `build_bundle.py` runs the real disk loaders once (natively) and pickles every
   structure `main()` builds before optimization (items with item-spells applied
   and sockets resolved, set bonuses, gems, the phase map, the enchant catalog) to
   `data/dk_bundle.pkl` and `data/pala_bundle.pkl` (~1 MB each).
2. `py/runner.py` installs fake `wow_dbc` / `phase_gate` modules and monkeypatches
   the tools' loader functions to serve the bundle, so the optimizers do zero disk
   I/O. The verified `.py` files in `py/` are byte-identical copies of the ones in
   `../tools/`. Search runs serial (`--jobs 1`); Pyodide cannot fork.
3. `worker.js` loads Pyodide off the main thread, writes the `.py` files and
   bundles into Pyodide's virtual FS, and calls `runner.run(mod, bundle, argv)`.
4. `index.html` is the UI: it builds an argv from the form and renders the report.

## Parallelism (in-phase)

The optimizer is pure-Python and CPU-bound. WASM/Pyodide threads do **not** help:
Python threads share one GIL (no speedup for pure Python), Emscripten pthreads
need `SharedArrayBuffer` + cross-origin isolation (COOP/COEP headers GitHub Pages
can't set), and `multiprocessing` does not exist in Pyodide. The native tool gets
its parallelism from `multiprocessing` (separate processes), so the browser
mirrors that with a **pool of independent Pyodide workers** (separate
interpreters, separate GILs = real parallel cores) coordinated from JS.

The work is split **within a single phase** (the actual use case: pick a phase,
sim it). `main()` funnels each phase as: rank ALL profession combos
(`rank_restarts`) -> re-optimize the top `prof_sweep_top` (`sweep_restarts`) ->
sweep foods on the winner (full `restarts`) -> report. Each stage is a `_pmap`
over independent `_eval_setup` tasks. The browser:

1. `runner.setup_phase()` runs the real `main()` only up to the first `_pmap`,
   which builds the genuine per-phase context (`_MP`: pools, profile, cfg, set
   data, locks, gem selection) and yields the combo list, then aborts via an
   exception. Every worker does this (deterministic from argv + bundle).
2. The JS coordinator (`index.html`) fans the combo `eval_combos()` calls across
   the pool for each stage, picks winners with the **exact** tie-breaking `main()`
   uses (stable descending sort; first-max argmax), and
3. `runner.finalize()` re-runs the winning (combo, food) at full restarts on one
   worker and reproduces `main()`'s per-phase report verbatim (incl. alternates
   and the trial note).

Result: one optimization is parallelised across all cores, and the output is
byte-identical to the native CLI run for the same pool (verified by diff for DK and
Prot). `POOL_SIZE` is capped at 8 (~hardwareConcurrency). The verified `.py`
tools are never edited; all of this lives in `runner.py` + the JS coordinator.

## Content selection (per-raid / difficulty pool)

The UI is a content tree, not a phase picker: phase masters (prenaxx/preuld/uld/
trial/icc) → per-raid enable + 10/25 size + ToC/ICC heroic + per-Ulduar-boss
hardmode. It builds a `spec` and the optimizer runs once over the resulting pool
(one report). `runner.setup_pool(argv, spec)`:
- `compute_allowed(spec)` selects item entries: an item is in if its `nonraid_phase`
  is an enabled tier OR a `raid_source` passes the raid toggles (size/heroic/boss-
  hardmode). Raid difficulty data is the DB+AtlasLoot hybrid baked into the bundle.
- runs with `--phase <highest enabled tier>` (NOT `--no-phase-gate`): the
  `allowed` set already does the precise filtering, but `pnum` must reflect the tier
  so gem availability (cuttable epic / JC gems unlock at pnum>=3) is correct. The
  `phase<=maxtier` filter is a no-op on `allowed`.

Verified: `compute_allowed` for a spec mirroring `--phase uld` equals the `phase<=2`
item set exactly, and the full WASM pool path (taxonomy→setup_pool→eval→finalize)
reproduces native `--phase uld` byte-for-byte.

Because the actual optimizer code runs, the browser output is identical to the
CLI. This is verified two ways (see below).

## Single source of truth + build

The optimizers in `../tools/` are the **only** source. `web/py/{dk_tank_optimizer,
prot_pala_optimizer,enchants}.py` are **build artifacts** copied verbatim from
there -- do not edit them by hand; edit `tools/` and rebuild. (`web/py/runner.py`
is the one hand-written web-specific file and is never overwritten.)

One command does everything (run natively; needs the SQL + extracted DBCs, same
inputs as the CLI):

    python3 web/build.py

It (1) copies the three optimizer sources `tools/ -> web/py/`, and (2) regenerates
`web/data/*.pkl`. Re-run it after any change to the optimizers, the item DB, or the
DBCs. Paths to the SQL and tools dir are hard-coded at the top of `build.py`;
adjust if your checkout differs.

To confirm the web copies are in sync with the source at any time:

    for f in dk_tank_optimizer.py prot_pala_optimizer.py enchants.py; do
        cmp tools/$f web/py/$f && echo "$f OK"; done

## Verifying fidelity

The stubbed/bundled run must match a real native run exactly:

    # native (real loaders)
    python3 tools/dk_tank_optimizer.py --jobs 1 --phase icc > /tmp/native.txt
    # bundled (what the browser runs), even under Pyodide's Python 3.12
    python3.12 -c "import sys; sys.path.insert(0,'web/py'); from runner import run; \
      print(run('dk_tank_optimizer','web/data/dk_bundle.pkl',['--phase','icc']), end='')" > /tmp/bundled.txt
    diff /tmp/native.txt /tmp/bundled.txt   # must be empty

The optimizer is deterministic at `--jobs 1` (seeded restarts), so the diff is
meaningful. A Node + Pyodide smoke test (`/tmp/pyotest/smoke.mjs` during dev)
exercises the real WASM path end to end.

## Local preview

    cd web && python3 -m http.server 8000
    # open http://localhost:8000

Must be served over HTTP (not file://) so the worker and fetches work.

## Deploy to GitHub Pages

Put the contents of `web/` at the Pages root (or set Pages to serve from a `web/`
or `docs/` folder). The only external dependency is the Pyodide runtime, loaded
from the jsDelivr CDN and pinned to v0.27.2 in `worker.js`.

## Files

    build.py          single build: copies tool sources + regenerates data/*.pkl
    index.html        UI + in-phase parallel coordinator (main thread)
    worker.js         one Pyodide interpreter per worker (setup/eval/finalize RPC)
    py/runner.py      web source: loader stubs + main() driver + parallel funnel
    py/dk_tank_optimizer.py    GENERATED by build.py (copy of tools/ — do not edit)
    py/prot_pala_optimizer.py  GENERATED by build.py (copy of tools/ — do not edit)
    py/enchants.py             GENERATED by build.py (copy of tools/ — do not edit)
    data/*.pkl        pre-extracted item/gem/set/phase data (GENERATED by build.py)
