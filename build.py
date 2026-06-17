#!/usr/bin/env python3
"""Single build entry for the web app. Run natively (needs the SQL + DBCs):

    python3 web/build.py

Does two things so the web app is always in sync with the canonical optimizers
in ../tools (the single source of truth):

  1. Copies the optimizer sources (dk_tank_optimizer.py, prot_pala_optimizer.py,
     enchants.py) from tools/ -> web/py/ verbatim. These web/py copies are BUILD
     ARTIFACTS -- do not edit them by hand; edit tools/ and rebuild. (runner.py is
     the only hand-written web-specific Python and is left untouched.)
  2. Pre-extracts the item/gem/set/phase data each optimizer needs and pickles it
     to web/data/*.pkl, so the browser does zero disk I/O (no 16 MB SQL, no 47 MB
     Spell.dbc): it just unpickles and runs the verified code.

The two tools share an identical loader block, so one build function covers both.
"""
import os
import pickle
import shutil
import sys

TOOLS = "/home/august/projects/tankgearer/tools"
SQL = "/home/august/projects/chromiecraft/data/sql/base/db_world/item_template.sql"
HERE = os.path.dirname(os.path.abspath(__file__))
PYDIR = os.path.join(HERE, "py")
DATA = os.path.join(HERE, "data")

# optimizer sources copied verbatim from tools/ (single source of truth)
SOURCES = ["dk_tank_optimizer.py", "prot_pala_optimizer.py", "tank_core.py", "enchants.py"]

sys.path.insert(0, TOOLS)

# widest item pool the UI can ask for: uncommon..artifact, any ilvl, req<=80
MIN_QUALITY, MAX_QUALITY, MAX_REQ = 2, 5, 80
PROC_UPTIME = 0.35  # the optimizer default; baked into the bundle (UI doesn't expose it)
ENCH_SKILLS = (333, 165, 202, 773)  # Enchanting, Leatherworking, Engineering, Inscription


# which raids belong to each progression phase (for the UI toggle tree). prenaxx is a
# sub-tier of phase 1 with no raids of its own; phase 1 raids attach to preuld.
RAIDS_BY_PHASE = {
    "preuld": ["Naxxramas", "Obsidian Sanctum", "Eye of Eternity"],
    "uld": ["Ulduar"],
    "trial": ["Trial of the Crusader"],
    "icc": ["Icecrown"],
}


def _build_taxonomy(raid_sources):
    """raid -> {sizes:[...], modes:[...], hardmode_bosses:[...]} for the UI tree."""
    tax = {}
    for tags in raid_sources.values():
        for (raid, boss, size, mode) in tags:
            d = tax.setdefault(raid, {"sizes": set(), "modes": set(), "hardmode_bosses": set()})
            d["sizes"].add(size)
            d["modes"].add(mode)
            if mode == "hardmode" and boss:
                d["hardmode_bosses"].add(boss)
    return {r: {"sizes": sorted(d["sizes"]), "modes": sorted(d["modes"]),
                "hardmode_bosses": sorted(d["hardmode_bosses"])} for r, d in tax.items()}


def copy_sources():
    os.makedirs(PYDIR, exist_ok=True)
    for name in SOURCES:
        src = os.path.join(TOOLS, name)
        shutil.copyfile(src, os.path.join(PYDIR, name))
        print(f"copied {name}  (tools/ -> web/py/)", file=sys.stderr)


def build_for(mod_name, out_name):
    mod = __import__(mod_name)
    import wow_dbc
    import phase_gate
    import enchants as ENCH

    print(f"[{mod_name}] loading DBC data ...", file=sys.stderr)
    paths = wow_dbc.extract()
    setdata = wow_dbc.load_set_bonuses()
    enchants = wow_dbc.parse_enchantments(paths["SpellItemEnchantment.dbc"])
    gemprops = wow_dbc.parse_gem_properties(paths["GemProperties.dbc"])
    gems_all = mod.parse_gems(SQL, gemprops, enchants)

    sqldir = SQL.rsplit("/", 1)[0]
    phase_map = phase_gate.build(sqldir, paths["Spell.dbc"], paths["SkillLineAbility.dbc"],
                                 paths["ItemExtendedCost.dbc"])
    prenaxx_excl = phase_gate.prenaxx_excluded(
        sqldir, paths["Spell.dbc"], paths["SkillLineAbility.dbc"], paths["ItemExtendedCost.dbc"])
    # per-source raid/difficulty tags + non-raid phase for the web pool filter
    raid_sources, nonraid_phase = phase_gate.pool_sources(
        sqldir, paths["Spell.dbc"], paths["SkillLineAbility.dbc"], paths["ItemExtendedCost.dbc"])
    raid_taxonomy = _build_taxonomy(raid_sources)

    print(f"[{mod_name}] parsing items ...", file=sys.stderr)
    base_items = mod.parse_items(SQL, MIN_QUALITY, MAX_QUALITY, MAX_REQ, 0, 10000)
    mod.apply_item_spells(base_items, paths["Spell.dbc"], proc_uptime=PROC_UPTIME)
    mod.resolve_socket_bonuses(base_items, enchants)

    # per-slot enchant catalog (replicates main()'s inline block exactly)
    skill_of = wow_dbc.parse_skill_of_spell(paths["SkillLineAbility.dbc"])
    recipes = []
    for eid, mask, skill, ename in wow_dbc.parse_enchant_recipes(paths["Spell.dbc"], skill_of):
        if skill not in ENCH_SKILLS:
            continue
        est = wow_dbc.enchant_to_stats(enchants.get(eid))
        if not est:
            continue
        for b in range(32):
            if (mask >> b) & 1 and b in mod.INVTYPE_SLOT:
                recipes.append((mod.INVTYPE_SLOT[b], ename, est, skill))
    ench_catalog = ENCH.build_catalog(recipes)

    bundle = dict(
        items=base_items, setdata=setdata, enchants=enchants, gemprops=gemprops,
        gems_all=gems_all, phase_map=phase_map, prenaxx_excl=prenaxx_excl,
        ench_catalog=ench_catalog, PHASE_NAMES=phase_gate.PHASE_NAMES,
        proc_uptime=PROC_UPTIME,
        raid_sources=raid_sources, nonraid_phase=nonraid_phase,
        raid_taxonomy=raid_taxonomy, raids_by_phase=RAIDS_BY_PHASE,
    )
    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, out_name)
    with open(path, "wb") as f:
        pickle.dump(bundle, f, protocol=4)
    size = os.path.getsize(path)
    print(f"[{mod_name}] wrote {path}  ({size/1024:.0f} KB): "
          f"{len(base_items)} items, {len(setdata)} sets, {len(gems_all)} gems, "
          f"{len(phase_map)} phase-mapped", file=sys.stderr)


def write_version():
    """Write web/version.json with a content hash of every asset the worker fetches (the copied
    py/ sources + the data/ bundles + worker.js). index.html reads this and spawns workers as
    worker.js?v=<hash>, which is carried onto every py/bundle fetch -- so each deploy that changes
    any of these files automatically busts the browser cache, and nothing changes if nothing did."""
    import glob
    import hashlib
    import json
    files = sorted(glob.glob(os.path.join(PYDIR, "*.py"))
                   + glob.glob(os.path.join(DATA, "*.pkl"))
                   + [os.path.join(HERE, "worker.js")])
    h = hashlib.sha256()
    for fp in files:
        with open(fp, "rb") as f:
            h.update(f.read())
    v = h.hexdigest()[:12]
    with open(os.path.join(HERE, "version.json"), "w") as f:
        json.dump({"v": v}, f)
    print(f"wrote version.json (v={v})", file=sys.stderr)


if __name__ == "__main__":
    copy_sources()
    build_for("dk_tank_optimizer", "dk_bundle.pkl")
    build_for("prot_pala_optimizer", "pala_bundle.pkl")
    write_version()
    print("build complete", file=sys.stderr)
