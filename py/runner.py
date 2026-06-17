"""Run the verified optimizers from a pre-extracted bundle, with zero disk I/O.

Installs fake `wow_dbc` / `phase_gate` modules and monkeypatches the tool's
module-level loaders to serve bundled data, then drives the unchanged `main()`
by setting sys.argv and capturing stdout. Works identically natively (for the
validation diff) and under Pyodide.

    from runner import run
    text = run("dk_tank_optimizer", "data/dk_bundle.pkl", ["--phase", "icc"])
"""
import contextlib
import io
import json
import pickle
import sys
import types

import tank_core

_BUNDLES = {}  # path -> unpickled bundle (cache; bundles are read-only)


def _load_bundle(path, mod):
    if path not in _BUNDLES:
        # the bundle pickles reference the tool's Item class, so the module must
        # be importable before unpickling.
        with open(path, "rb") as f:
            _BUNDLES[path] = pickle.load(f)
    return _BUNDLES[path]


def _install_stubs(mod, bundle, allowed=None):
    """Redirect every disk-reading entry point to bundle data. Re-run per call:
    ENCH.build_catalog lives on the shared enchants module, so the last-installed
    bundle must win for the tool about to run."""
    dbc_keys = ["Spell.dbc", "SpellDuration.dbc", "SpellItemEnchantment.dbc",
                "GemProperties.dbc", "SkillLineAbility.dbc", "ItemExtendedCost.dbc",
                "ItemSet.dbc"]
    wd = types.ModuleType("wow_dbc")
    wd.extract = lambda force=False: {k: k for k in dbc_keys}
    wd.load_set_bonuses = lambda force=False: bundle["setdata"]
    wd.parse_enchantments = lambda p: bundle["enchants"]
    wd.parse_gem_properties = lambda p: bundle["gemprops"]
    wd.parse_skill_of_spell = lambda p: {}      # ench_catalog comes pre-built
    wd.parse_enchant_recipes = lambda *a, **k: []
    wd.enchant_to_stats = lambda e: {}
    wd.parse_spell_durations = lambda p: {}
    sys.modules["wow_dbc"] = wd

    pg = types.ModuleType("phase_gate")
    pg.PHASE_NAMES = bundle["PHASE_NAMES"]
    pg.build = lambda *a, **k: bundle["phase_map"]
    pg.prenaxx_excluded = lambda *a, **k: bundle["prenaxx_excl"]
    sys.modules["phase_gate"] = pg

    full = bundle["items"]

    def parse_items(path, min_q, max_q, max_req, min_ilvl=0, max_ilvl=10000):
        # Item carries no req_level; the bundle was built at max_req_level=80 so
        # every item already satisfies any UI request. Filter on quality + ilvl, and
        # (pool mode) restrict to the entries the spec allows.
        return [it for it in full
                if min_q <= it.quality <= max_q and min_ilvl <= it.ilvl <= max_ilvl
                and (allowed is None or it.entry in allowed)]

    # The disk readers now live in (and are called from inside) tank_core, so patch
    # them on the tank_core module, not on the class module.
    tank_core._cached_parse = lambda sql, tag, key_extra, fn: fn()
    tank_core.parse_items = parse_items
    tank_core.parse_gems = lambda *a, **k: bundle["gems_all"]
    tank_core.apply_item_spells = lambda items, spell_path, proc_uptime=0.35: items  # pre-applied
    tank_core.resolve_socket_bonuses = lambda items, enchants: None                  # pre-resolved
    tank_core.ENCH.build_catalog = lambda recipes: bundle["ench_catalog"]


_STAGES = ["ranking professions", "refining top sets", "optimizing food"]


def _install_progress(mod, progress):
    """Wrap the serial _pmap so each evaluated task reports progress. Behaviour is
    identical to the stock _pmap at jobs<=1 (serial, order-preserving), so output
    is unchanged; only progress callbacks are added. Each phase makes exactly three
    _pmap calls (rank, reopt, food), labelled in order."""
    orig_eval = tank_core._eval_setup
    state = {"i": 0}

    def pmap(tasks, jobs):
        label = _STAGES[state["i"]] if state["i"] < len(_STAGES) else "evaluating"
        state["i"] += 1
        n = len(tasks)
        out = []
        for k, t in enumerate(tasks):
            out.append(orig_eval(t))
            progress(f"{label} {k + 1}/{n}")
        return out

    tank_core._pmap = pmap


def run(mod_name, bundle_path, argv, progress=None):
    """Run the optimizer and return its report text (stdout). Always serial
    (--jobs 1) since Pyodide cannot fork. `progress`, if given, is a callable
    (e.g. a JS function) invoked with short status strings during the search.
    Raises nothing for normal --lock/--compare errors; those are returned as the
    captured text."""
    mod = __import__(mod_name)
    bundle = _load_bundle(bundle_path, mod)
    _install_stubs(mod, bundle)
    if progress is not None:
        progress("preparing item pools")
        _install_progress(mod, progress)

    argv = [a for a in argv if a != ""]
    sys.argv = [mod_name, "--jobs", "1"] + list(argv)

    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            mod.main()
    except SystemExit as e:           # argparse / sys.exit() from --lock etc.
        if e.code not in (0, None):
            out.write(f"\n[exit] {e.code}\n")
    return out.getvalue()


# --------------------------------------------------------------------------
# In-phase parallel path: split the profession-combo sweep across workers.
#
# main() funnels per phase: rank ALL combos (rank_restarts) -> reopt the top
# prof_sweep_top (sweep_restarts) -> sweep foods on the winner (full restarts) ->
# report. Each stage is a _pmap over independent _eval_setup tasks. We run main()
# only up to the first _pmap to build the real per-phase context (_MP) and grab
# the combo list, then let the JS coordinator distribute eval_combos() across
# workers and run finalize() on the winner. The winner-selection between stages
# is done in JS but mirrors main()'s exact tie-breaking; finalize() reproduces
# main()'s per-phase report verbatim. Validated by diff against native main().
# --------------------------------------------------------------------------
_SESSION = {}


class _StopCapture(Exception):
    pass


def _parse_argv(argv):
    """Minimal read of the few args we need, mirroring the tools' defaults."""
    d = {"restarts": 40, "prof_sweep_top": 8, "alternates": 3, "raid_buffs": False,
         "no_phase_gate": False, "no_sets": False, "phase": "all"}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--restarts": d["restarts"] = int(argv[i + 1]); i += 2; continue
        if a == "--prof-sweep-top": d["prof_sweep_top"] = int(argv[i + 1]); i += 2; continue
        if a == "--alternates": d["alternates"] = int(argv[i + 1]); i += 2; continue
        if a == "--phase": d["phase"] = argv[i + 1]; i += 2; continue
        if a == "--raid-buffs": d["raid_buffs"] = True; i += 1; continue
        if a == "--no-phase-gate": d["no_phase_gate"] = True; i += 1; continue
        if a == "--no-sets": d["no_sets"] = True; i += 1; continue
        i += 1
    return d


_PHASE_TIER = {"preuld": 1, "uld": 2, "trial": 3, "icc": 4}


def compute_allowed(bundle, spec):
    """Set of item entries passing a pool spec. An item is in if its non-raid phase is
    an enabled tier, OR any of its raid sources passes the raid toggles. spec = {
      tiers:[1..4]            non-raid phase tiers enabled (from the phase masters),
      prenaxx:bool            tier 1 restricted to pre-Naxx gear (apply prenaxx_excl),
      raids:{ name:{sizes:[10,25], heroic:bool, hardmodeBosses:[...]} } }."""
    rs = bundle["raid_sources"]
    nrp = bundle["nonraid_phase"]
    excl = bundle["prenaxx_excl"]
    tiers = set(spec.get("tiers", []))
    prenaxx = spec.get("prenaxx", False)
    raids = spec.get("raids", {})
    allowed = set()
    for it in bundle["items"]:
        e = it.entry
        p = nrp.get(e)
        if p in tiers and not (p == 1 and prenaxx and e in excl):
            allowed.add(e)
            continue
        for (raid, boss, size, mode) in rs.get(e, ()):
            rspec = raids.get(raid)
            if not rspec:
                continue
            if mode == "hardmode":
                # hardmodes are a sibling row with their own sizes + per-boss toggles
                if boss in rspec.get("hardmodeBosses", ()) \
                   and size in rspec.get("hardmodeSizes", rspec.get("sizes", ())):
                    allowed.add(e)
                    break
            elif size in rspec.get("sizes", ()):
                if mode == "normal" or (mode == "heroic" and rspec.get("heroic")):
                    allowed.add(e)
                    break
    return allowed


def _do_setup(mod, bundle, argv, allowed, label_override):
    """Shared capture: run main() to the first _pmap (after _MP + combos are built),
    abort, and stash the funnel state. allowed restricts the item pool (pool mode);
    label_override sets a custom report header."""
    _install_stubs(mod, bundle, allowed)
    opts = _parse_argv(argv)

    cap = {}
    orig_pmap = tank_core._pmap

    def cap_pmap(tasks, jobs):
        cap["combos"] = [t[0] for t in tasks]   # rank stage: one task per combo
        raise _StopCapture()

    tank_core._pmap = cap_pmap
    sys.argv = [mod.__name__, "--jobs", "1"] + argv
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            mod.main()
    except (_StopCapture, SystemExit):
        pass
    finally:
        tank_core._pmap = orig_pmap

    combos = cap.get("combos", [()])
    foods = dict(mod.ENCH.FOODS) if opts["raid_buffs"] else {"no food": {}}
    fkeys = list(foods)
    gate = (not opts["no_sets"]) and (not opts["no_phase_gate"])
    phase = opts["phase"] if gate else "(ungated)"
    r = opts["restarts"]

    _SESSION.clear()
    _SESSION.update(mod=mod, combos=combos, foods=foods, fkeys=fkeys, restarts=r,
                    rank_restarts=max(3, r // 8), sweep_restarts=max(8, r // 3),
                    prof_sweep_top=opts["prof_sweep_top"], alternates=opts["alternates"],
                    raid_buffs=opts["raid_buffs"], gate=gate, phase=phase, label=label_override)
    return json.dumps(dict(
        combos=[list(c) for c in combos], rankRestarts=_SESSION["rank_restarts"],
        sweepRestarts=_SESSION["sweep_restarts"], restarts=r, foodKeys=fkeys,
        defaultFoodKey=fkeys[0], profSweepTop=opts["prof_sweep_top"], gate=gate, phase=phase))


def setup_phase(mod_name, bundle_path, argv):
    """Single-phase setup (legacy --phase path)."""
    argv = [a for a in argv if a != ""]
    mod = __import__(mod_name)
    return _do_setup(mod, _load_bundle(bundle_path, mod), argv, None, None)


_TIER_NAME = {1: "preuld", 2: "uld", 3: "trial", 4: "icc"}
_RAID_PHASE = {"Naxxramas": 1, "Obsidian Sanctum": 1, "Eye of Eternity": 1,
               "Ulduar": 2, "Trial of the Crusader": 3, "Icecrown": 4}


def setup_pool(mod_name, bundle_path, argv, spec_json):
    """Custom-pool setup: restrict the item pool to the spec's allowed entries, and
    gate to the HIGHEST enabled tier so pnum (which drives gem availability:
    cuttable epics / JC gems at pnum>=3) is correct. The phase<=maxtier filter is a
    no-op on the allowed set, which already does the precise difficulty filtering."""
    argv = [a for a in argv if a != ""]
    # strip any --phase the UI sent; we set it from the spec's max tier
    clean, i = [], 0
    while i < len(argv):
        if argv[i] == "--phase":
            i += 2
            continue
        clean.append(argv[i])
        i += 1
    mod = __import__(mod_name)
    bundle = _load_bundle(bundle_path, mod)
    spec = json.loads(spec_json)
    allowed = compute_allowed(bundle, spec)
    maxtier = max([1] + list(spec.get("tiers", []))
                  + [_RAID_PHASE[r] for r in spec.get("raids", {}) if r in _RAID_PHASE])
    return _do_setup(mod, bundle, clean + ["--phase", _TIER_NAME[maxtier]],
                     allowed, spec.get("label") or "CUSTOM POOL")


def get_taxonomy(mod_name, bundle_path):
    """Return the UI tree taxonomy (raids per phase + per-raid sizes/modes/hardmode
    bosses) as JSON. Class-independent, so either bundle works."""
    mod = __import__(mod_name)
    b = _load_bundle(bundle_path, mod)
    return json.dumps({"raids_by_phase": b["raids_by_phase"], "raid_taxonomy": b["raid_taxonomy"],
                       "professions": list(mod.ENCH.PROFESSIONS)})


def eval_combos(combos_json, food_key, restarts, progress=None):
    """Score each combo in the subset via _eval_setup, using this worker's cached
    phase context. Returns a JSON list of floats aligned to the input order."""
    s = _SESSION
    mod = s["mod"]
    food_stats = s["foods"][food_key]
    out = []
    for c in json.loads(combos_json):
        out.append(tank_core._eval_setup((tuple(c), food_stats, int(restarts)))[0])
        if progress is not None:
            progress("+".join(c) if c else "none")   # report which combo finished
    return json.dumps(out)


def finalize(winner_combo_json, food_key):
    """Re-run the winning (combo, food) at full restarts and reproduce main()'s
    per-phase report text exactly (incl. alternates and the trial note)."""
    s = _SESSION
    mod = s["mod"]
    mp = tank_core._MP
    winner = tuple(json.loads(winner_combo_json))
    food_stats = s["foods"][food_key]
    _, lo, eff, chosen = tank_core._eval_setup((winner, food_stats, s["restarts"]))

    alts = {}
    if s["alternates"] > 0:
        fpools = tank_core.filter_pools(mp["pools"], winner, exempt=mp["locked"])
        alts = tank_core.alternates_for_loadout(lo, fpools, mp["prof"], mp["cfg"], mp["setdata"],
                                                eff, locks=mp["locks"], n=s["alternates"])

    note = (f"professions={'+'.join(winner) if winner else 'none'}"
            + (f"; food={food_key}" if s["raid_buffs"] else ""))
    gate, ph = s["gate"], s["phase"]
    label = s.get("label") or (f"PHASE: {ph.upper()}" + ("  (source-gated)" if gate else ""))

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.report(lo, mp["prof"], mp["cfg"], mp["setdata"], phase_label=label,
                   static=eff, static_note=note, enchant_choice=chosen, alternates=alts)
        if ph == "trial" and gate:
            print("  NOTE: Trial-of-Crusader loot is script/chest-driven and not in the static DB,")
            print("        so trial gear ~= Ulduar gear here; the trial gain modeled is epic gems.")
        print()
    return buf.getvalue()
