# Tankgearer

Browser-based BiS gear optimizer for WotLK 3.3.5a (ChromieCraft) tanks: Blood Death
Knight and Protection Paladin. The verified Python optimizers run entirely in the
browser via Pyodide (CPython compiled to WebAssembly). Static, hostable on GitHub
Pages, no server.

This file documents the whole system for future work sessions. Read it first.

## Layout

```
tankgearer/
  tools/                 SOURCE OF TRUTH (edit here)
    dk_tank_optimizer.py     Blood DK optimizer (mechanics, search, report, CLI)
    prot_pala_optimizer.py   Protection Paladin optimizer (adds block / unhittable)
    enchants.py              shared enchant / profession / food data
    phase_gate.py            item sourcing: phase + per-raid/difficulty tags
    wow_dbc.py               client DBC extraction (set bonuses, gems, enchants)
  web/                   THE APP (host this)
    index.html               UI + coordinator (controls tree, worker pool, race sweep)
    worker.js                one Pyodide interpreter per worker (setup/eval/finalize RPC)
    build.py                 single build: copies tool sources + regenerates bundles
    py/
      runner.py              web-only: disk-I/O stubs, pool filter, funnel driver
      dk_tank_optimizer.py   GENERATED copy of tools/ (do not edit)
      prot_pala_optimizer.py GENERATED copy of tools/ (do not edit)
      enchants.py            GENERATED copy of tools/ (do not edit)
    data/
      dk_bundle.pkl          pre-extracted items/gems/sets/phase/raid data (~1.2 MB)
      pala_bundle.pkl        (~1.3 MB)
  README.md
```

`tools/` is canonical. `web/py/{dk,prot,enchants}.py` are build artifacts copied from
`tools/` by `build.py`. `web/py/runner.py` is the only hand-written web-specific Python.

## External data dependencies (rebuilds only)

The hosted app needs only the `web/` tree (the `.pkl` bundles already hold the data).
Rebuilding the bundles (`build.py`) reads game data that is NOT in this repo (it is
large client/server data, not our work). Paths are currently hard-coded:

- item DB SQL: `/home/august/projects/chromiecraft/data/sql/base/db_world/` (item_template.sql, creature*, gameobject*, npc_vendor, reference_loot_template, player_*_stats)
- extracted DBC cache: `/home/august/projects/chromiecraft/data/dbc/`
- DBC source (client MPQs extracted via wow_dbc): `/media/bigfaststore/games/chromie/Data`
- AtlasLoot addon: `/media/bigfaststore/games/chromie/Interface/AddOns/AtlasLoot_WrathoftheLichKing/wrathofthelichking.lua`

If that data moves, update the paths at the top of `web/build.py`, `tools/phase_gate.py`
(CACHE, ATLASLOOT, the `__main__` sqldir) and `tools/wow_dbc.py`.

## Build and run

```
python3 web/build.py          # copies tools -> web/py, regenerates web/data/*.pkl
cd web && python3 -m http.server 8137   # then open http://localhost:8137
```

Edit loop: change `tools/*.py` -> `python3 web/build.py` -> hard-reload the page
(Ctrl/Cmd-Shift-R; workers cache the .py/.pkl otherwise).

Requires Python 3.x for the build. The browser uses Pyodide v0.27.2 (Python 3.12)
from the jsDelivr CDN, pinned in `worker.js`.

## How it runs in the browser

The optimizers normally read a 16 MB SQL dump and a 47 MB `Spell.dbc` and hill-climb.
Shipping/parsing that in-browser would be huge, so instead:

1. `build.py` runs the real disk loaders once (natively) and pickles every structure
   `main()` builds before optimization (items with item-spells applied and sockets
   resolved, set bonuses, gems, the phase map, the per-raid source tags, the enchant
   catalog) into `web/data/*.pkl`.
2. `runner.py` installs fake `wow_dbc` / `phase_gate` modules and monkeypatches the
   tool's `parse_items` / `parse_gems` / `apply_item_spells` / `resolve_socket_bonuses`
   / `_cached_parse` / `ENCH.build_catalog` to serve the bundle (zero disk I/O), then
   drives the unchanged `main()`.
3. `worker.js` loads Pyodide, writes the `.py` files + bundles into Pyodide's virtual
   FS, and serves RPC ops to the page.
4. `index.html` builds the controls into a spec + argv and renders the report.

Because the actual optimizer code runs, browser output is identical to the CLI. This
is the core invariant; see Verification.

## Parallelism (in-phase, real cores)

Pure-Python CPU-bound work, so WASM threads do not help: Python threads share one GIL,
Emscripten pthreads need SharedArrayBuffer + COOP/COEP headers GitHub Pages cannot set,
and `multiprocessing` does not exist in Pyodide. The native tool gets parallelism from
`multiprocessing` (separate processes); the browser mirrors that with a POOL of
independent Pyodide web workers (separate interpreters, separate GILs = real cores),
coordinated from JS. `POOL_SIZE` is capped at 8 (~hardwareConcurrency).

The optimizer funnels per pool: rank ALL profession combos (rank_restarts) -> reopt the
top `prof_sweep_top` (sweep_restarts) -> sweep foods on the winner (full restarts) ->
report. Each stage is a `_pmap` over independent `_eval_setup` tasks. The browser:

- `runner.setup_pool()` runs the real `main()` only up to the first `_pmap` (after the
  per-pool context `_MP` and the combo list are built), then aborts via an exception.
  Every worker does this (deterministic from argv + bundle).
- the JS coordinator fans the combo `eval_combos()` calls across the pool per stage and
  picks winners with the EXACT tie-breaking `main()` uses (stable descending sort;
  first-max argmax).
- `runner.finalize()` re-runs the winning (combo, food) at full restarts on one worker
  and reproduces `main()`'s report verbatim (incl. alternates).

## Content selection (the pool filter)

The UI is a content tree, not a phase picker: phase masters (Phase 0-4) -> per-raid
rows. Phase tiers: 0/1 = phase 1 (pre-Naxx sub-tier / pre-Ulduar), 2 = Ulduar, 3 = ToC,
4 = ICC. Each raid row has 10/25 size toggles; ToC/ICC add a heroic toggle; Ulduar has a
sibling row "Ulduar Hardmodes" (own 10/25 + per-boss list). Children grey out when a
parent is unchecked.

`build.py` bakes per-item source facts into the bundle (from `phase_gate.pool_sources`):

- `raid_sources[item]` = set of `(raid, boss, size, mode)`. mode in normal/heroic/
  hardmode. boss is kept only for Ulduar hardmode (the one per-boss toggle).
- `nonraid_phase[item]` = earliest phase reachable WITHOUT the six toggleable raids
  (heroics, 5-mans, crafts, emblem vendors, PvP, specialty, Onyxia, Ruby Sanctum).
- `raid_taxonomy`, `raids_by_phase`: drive the UI tree.

`runner.compute_allowed(spec)` selects entries: an item is in if its `nonraid_phase` is
an enabled tier OR a raid source passes its toggles. `setup_pool` then runs the funnel
gated to `--phase <highest enabled tier>` (NOT `--no-phase-gate`): the `allowed` set does
the precise filtering, but `pnum` must reflect the tier so gem availability (cuttable
epic / JC gems unlock at pnum>=3) is correct. The `phase<=maxtier` filter is a no-op on
`allowed`.

### Difficulty tagging (DB + AtlasLoot hybrid)

Each source is used where it is authoritative (`phase_gate.raid_sources_hybrid`):

- creature drops via the DB: `creature_template.difficulty_entry_1/2/3` -> each variant's
  lootid -> `creature_loot`. The 10N base spawns in the raid map (Naxx 533, Ulduar 603,
  ICC 631); diff_1=25N, diff_2=10H, diff_3=25H (ICC). Covers on-creature drops incl.
  trash/BoE.
- AtlasLoot fills chest/script loot the DB lacks: EoE (Malygos has no creature loot, it
  drops via the Alexstrasza's Gift chest), ToC (script-summoned, unspawned), Ulduar
  hardmode caches, ICC Gunship/Dreamwalker. AtlasLoot table KEYS encode raid+boss+size+
  heroic.
- Ulduar hardmode has no separate table; it is recovered by item level within a size's
  table: 10-man normal=219, hardmode>=226; 25-man normal=226/232, hardmode>=239. The
  size from the source disambiguates the 226/232 overlap.
- tier pieces get raid_sources by propagating raid tokens (e.g. Wayward Conqueror)
  through npc_vendor/ItemExtendedCost to the pieces they buy.

## Profile knobs and racials

`compute()` works on summed `totals` + a `Profile` of multipliers/flat bonuses
(talents, presence, racials) + an `extra` dict from `evaluate()` (set bonuses, enchant/
profession/food flats, weapon-conditional racial expertise). Notable inputs:

- Race: `--race`. DK = all 10; Paladin = Human/Dwarf/Draenei/BloodElf. Base stats =
  player_class_stats[class] + player_race_stats[race] (authoritative). Racials: Tauren
  +5% health, Night Elf +2% dodge, Draenei +1% hit, and weapon-conditional expertise
  (Human sword/mace +3, Dwarf mace +3, Orc axe +5) applied in `evaluate()` via the
  equipped mainhand's `Item.subclass`. UI default "Auto" = full simulation: the
  coordinator runs the whole funnel per race and keeps the best by score.
- Chill of the Throne: `--cott`, both tools, flat -20% dodge (ICC debuff). UI default on
  when the ICC phase is enabled. Shown in the AVOIDANCE totals.
- Unhittable: paladin = block cap (miss+dodge+parry+block fills the level-83 combat
  table; `--unhittable`, `--unhittable-target`, Holy Shield via `--bonus-block-pct`).
  DK = avoidance-only cap (no block), same flags, reported as "avoidance cap".
- Holy Shield (paladin): block display is split into gear block + Holy Shield (counted
  once, in the cap not the gear number).

## Verification (the gate for any change)

Output must stay byte-identical to the native CLI for the same pool. Three checks:

```
# native CLI
python3 tools/dk_tank_optimizer.py --jobs 1 --phase uld > /tmp/native.txt

# bundled run under Pyodide's Python 3.12 (the browser path, sans WASM)
python3.12 -c "import sys,json; sys.path.insert(0,'web/py'); import runner; \
  print(runner.run('dk_tank_optimizer','web/data/dk_bundle.pkl',['--phase','uld']), end='')" > /tmp/bundled.txt
diff /tmp/native.txt /tmp/bundled.txt    # must be empty

# real WASM end to end: Node + pyodide npm, mimic the coordinator (setup_pool ->
# eval_combos -> finalize) and diff vs native. See git history for smoke scripts.
```

The optimizer is deterministic at `--jobs 1` (seeded restarts), so diffs are meaningful.
`compute_allowed` for a spec mirroring `--phase X` must equal that phase's item set
exactly.

## Invariants and gotchas (do not relearn the hard way)

- The web runner monkeypatches functions ON the tool module and `main()` calls them, so
  `main()` and the stubbed loaders must stay importable as names in each tool's module
  namespace. Do not move `main()` or the data loaders into a shared module without
  re-routing the stubs.
- `_MP` (the per-pool context) is a module-level dict mutated by `main()` and read by
  `_eval_setup`. Keep it shared by identity.
- Pyodide cannot fork: always run `--jobs 1` (serial `_pmap`). The pool gives the
  parallelism, in JS.
- Gem availability is gated by `pnum`. Never gate the pool with `--no-phase-gate` (it
  sets pnum=99 and unlocks epic gems); gate to the highest enabled tier instead.
- `phase_gate._item_ilvls` must use the quote-aware `_split_fields`, not a naive comma
  split: item names contain commas ("Voldrethar, Dark Blade of Oblivion") and a bad
  split yields the wrong ilvl -> wrong hardmode tag.
- Emblems are catch-up currency that drop in old raids; strip `EMBLEM_IDS` from
  raid_sources before vendor propagation or a raid smears onto every emblem-bought piece.
- Cross-version pickle: bundles are pickled protocol 4 (Python 3.x build) and unpickled
  by Pyodide's 3.12. Keep bundle contents to dataclasses + builtins.
- Bundle must be rebuilt whenever an `Item` field is added (old pickles lack the attr).

## Deploy (GitHub Pages)

Serve the `web/` tree at the Pages root (or point Pages at a `web/`/`docs/` folder). The
generated `web/py/*.py` and `web/data/*.pkl` must be committed (no build step on Pages).
Only external dependency at runtime is the Pyodide CDN.
