#!/usr/bin/env python3
"""Shared machinery for the WoW tank gear optimizers (ChromieCraft / WotLK 3.3.5a).

This module holds everything common to the Prot Paladin and Blood DK optimizers:
SQL parsing, gem expansion, set bonuses, the scoring/feasibility framework, the
greedy hill-climb optimizer, the parallel profession/food sweep, reporting helpers,
and the per-phase driver `run_all`. Everything class-specific is reached through a
single bound model object `M` (a ClassModel), so this module imports NOTHING
class-specific. Each class module does `from tank_core import *`, defines its
class-specific pieces, builds a ClassModel, and calls `tank_core.bind(model)` at
import time (before any work; fork() inherits it like _MP).
"""

import argparse
import itertools
import multiprocessing as mp
import os
import re
import sys
from dataclasses import dataclass, field

import enchants as ENCH


# --------------------------------------------------------------------------
# Bound class model
# --------------------------------------------------------------------------
M = None


def bind(model):
    global M
    M = model


@dataclass
class ClassModel:
    """Holds the divergent constants + callables each class module supplies.

    Constants:
      CLASS_BIT, INVTYPE_SLOT, STAT_MAP, SLOT_ORDER, STAT_KEYS, PLATE_SLOTS
    Callables (see the class modules for exact semantics):
      slot_ok(slot, cls, sub) -> bool
      parse_extra(stats, slot, fields) -> None     (mutate stats in place)
      gem_styles() -> [(label, fill_fn), ...]
      meta_opts(sel) -> [(metakey, is_armor_meta), ...]
      compute(totals, prof, extra=None, meta_active=True, meta_armor_active=True)
      objective(c, cfg, eh) -> float
      proxy(it) -> float
      cap_key(cfg) -> callable(it) -> float
      prune_relics(pools, keep_entries) -> None    (mutate pools["relic"] in place)
    """
    CLASS_BIT: int
    INVTYPE_SLOT: dict
    STAT_MAP: dict
    SLOT_ORDER: list
    STAT_KEYS: list
    PLATE_SLOTS: set
    slot_ok: object
    parse_extra: object
    gem_styles: object
    meta_opts: object
    compute: object
    objective: object
    proxy: object
    cap_key: object
    prune_relics: object


# --------------------------------------------------------------------------
# Generic constants
# --------------------------------------------------------------------------
# Crit immunity: a level-83 boss crits a level-80 player for 5.6%.
CRIT_TO_REMOVE = 5.6

# Set-bonus special keys (everything else merges into raw item totals).
SPECIAL_KEYS = {"health_flat", "dodge_pct", "parry_pct", "armor_pct", "stat_pct"}

CASTER_STATS = {0, 5, 6, 18, 21, 30, 41, 42, 43, 45, 47}
DOUBLE_SLOTS = {"finger", "trinket"}
JUNK_RE = re.compile(r"(?i)\b(test|qa|deprecated|\[ph\]|monster|internal|old)\b|^zz|\(old\)|^OLD")


# --------------------------------------------------------------------------
# Item model (superset = paladin: has meta_def + meta_armor)
# --------------------------------------------------------------------------
@dataclass
class Item:
    entry: int
    name: str
    slot: str
    ilvl: int
    quality: int
    itemset: int
    subclass: int = 0          # item subclass (weapon type), for weapon-conditional racials
    stats: dict = field(default_factory=dict)
    spells: list = field(default_factory=list)         # (spellId, trigger, cooldownMs) for all item spells
    proc_notes: list = field(default_factory=list)     # human-readable proc/use effects
    sockets: list = field(default_factory=list)        # socket colors (incl synthetic prismatic)
    socket_bonus_id: int = 0
    socket_bonus_stats: dict = field(default_factory=dict)
    gem_note: str = ""
    gem_red: int = 0          # non-meta gems counting as red (color & 2), for meta requirement
    gem_blue: int = 0         # non-meta gems counting as blue (color & 8)
    has_meta: bool = False
    meta_stam: float = 0.0    # stamina from the meta gem (voided if the meta is inactive)
    meta_def: float = 0.0     # def rating from the meta gem (voided if the meta is inactive)
    meta_armor: bool = False  # the worn meta is the armor meta (Austere +2% armor) vs the def meta (Eternal)
    req_skill: int = 0        # RequiredSkill (e.g. 755=Jewelcrafting) - item needs that profession to equip

    def get(self, k):
        return self.stats.get(k, 0.0)


# --------------------------------------------------------------------------
# SQL parsing  (column indices from CREATE TABLE order)
# --------------------------------------------------------------------------
COL_ENTRY, COL_CLASS, COL_SUBCLASS, COL_NAME = 0, 1, 2, 4
COL_QUALITY, COL_INVTYPE, COL_ALLOWCLASS = 6, 12, 13
COL_REQ_SKILL = 17   # RequiredSkill: a profession-locked item needs that skill to equip
# RequiredSkill id -> profession name (only the ones our profession sweep knows).
SKILL_PROF = {755: "Jewelcrafting", 202: "Engineering", 197: "Tailoring",
              165: "Leatherworking", 164: "Blacksmithing", 333: "Enchanting",
              186: "Mining", 773: "Inscription", 171: "Alchemy"}
COL_ILVL, COL_REQLVL = 15, 16
COL_STAT_TYPE1 = 27
COL_DMG_MIN1, COL_DMG_MAX1, COL_DELAY = 49, 50, 62   # weapon damage for DPS (threat)
COL_ARMOR = 55
COL_BLOCK = 111           # shield base block value (the `block` column)
COL_ARMOR_DMG_MOD = 127   # ArmorDamageModifier = "bonus armor" (NOT multiplied by Toughness)
COL_SPELLID_1 = 65       # spellid_N at 65+7*(N-1), spelltrigger_N at 66+7*(N-1)
COL_ITEMSET = 112
COL_SOCKETCOLOR_1 = 118  # socketColor_N at 118+2*(N-1)
COL_SOCKETBONUS = 124
COL_GEMPROPERTIES = 125
ITEM_SPELLTRIGGER_ON_EQUIP = 1
SOCKET_META, SOCKET_RED, SOCKET_YELLOW, SOCKET_BLUE = 1, 2, 4, 8
SOCKET_PRISMATIC = 14    # synthetic: belt-buckle socket, matches any color


def _split_tuple(line):
    s = line.strip()
    if s.endswith(","):
        s = s[:-1]
    if s.endswith(";"):
        s = s[:-1]
    if s.startswith("("):
        s = s[1:]
    if s.endswith(")"):
        s = s[:-1]
    fields, cur, inq, i, n = [], [], False, 0, len(s)
    while i < n:
        c = s[i]
        if inq:
            if c == "\\" and i + 1 < n:
                cur.append(s[i + 1]); i += 2; continue
            if c == "'":
                inq = False; i += 1; continue
            cur.append(c); i += 1
        else:
            if c == "'":
                inq = True; i += 1
            elif c == ",":
                fields.append("".join(cur)); cur = []; i += 1
            else:
                cur.append(c); i += 1
    fields.append("".join(cur))
    return fields


PARSE_CACHE_VERSION = 2   # bump to invalidate the parse cache when parse logic / DBCs change


def _cached_parse(sql, tag, key_extra, fn):
    """Cache an expensive parse of item_template.sql (parse_items / parse_gems) to
    data/dbc/parse_<tag>.pkl, keyed on the SQL file's mtime+size + version + key_extra.
    Invalidates automatically when the DB file changes. Returns fn() on a miss."""
    import pickle
    try:
        key = (PARSE_CACHE_VERSION, int(os.path.getmtime(sql)), os.path.getsize(sql)) + tuple(key_extra)
        cache_dir = os.path.normpath(os.path.join(os.path.dirname(sql), "..", "..", "..", "dbc"))
        path = os.path.join(cache_dir, f"parse_{tag}.pkl")
    except OSError:
        return fn()
    try:
        with open(path, "rb") as f:
            ck, data = pickle.load(f)
        if ck == key:
            return data
    except Exception:
        pass
    data = fn()
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(path, "wb") as f:
            pickle.dump((key, data), f)
    except Exception:
        pass
    return data


def parse_items(path, min_quality, max_quality, max_req_level, min_ilvl=0, max_ilvl=10000):
    items = []
    # The file is item_template only; every line starting with "(" is a value
    # tuple (CREATE TABLE lines are indented), so parse them all. Do NOT gate on
    # "INSERT ... VALUES" state: the dump has many INSERT statements and tracking
    # state across them is error-prone (it silently skipped alternating blocks).
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.startswith("("):
                continue
            f = _split_tuple(line)
            if len(f) <= COL_GEMPROPERTIES:
                continue
            try:
                cls = int(f[COL_CLASS]); sub = int(f[COL_SUBCLASS])
                invtype = int(f[COL_INVTYPE]); quality = int(f[COL_QUALITY])
                allow = int(f[COL_ALLOWCLASS]); reqlvl = int(f[COL_REQLVL])
            except ValueError:
                continue
            slot = M.INVTYPE_SLOT.get(invtype)
            if slot is None:
                continue
            if not (allow == -1 or (allow & M.CLASS_BIT)):
                continue
            if reqlvl > max_req_level:
                continue
            if not (min_quality <= quality <= max_quality):
                continue
            ilvl = int(f[COL_ILVL])
            if not (min_ilvl <= ilvl <= max_ilvl):
                continue
            if not M.slot_ok(slot, cls, sub):
                continue
            name = f[COL_NAME]
            if not name or JUNK_RE.search(name):
                continue
            stats = {}
            caster = False
            for nidx in range(10):
                t = int(f[COL_STAT_TYPE1 + 2 * nidx])
                v = int(f[COL_STAT_TYPE1 + 2 * nidx + 1])
                if t == 0 or v == 0:
                    continue
                if t in CASTER_STATS:
                    caster = True
                    break
                key = M.STAT_MAP.get(t)
                if key:
                    stats[key] = stats.get(key, 0.0) + v
            if caster:
                continue
            armor = int(f[COL_ARMOR])
            if armor:
                # ArmorDamageModifier is the item's "bonus armor" (shown green in the
                # tooltip). The server applies (armor - ArmorDamageModifier) to BASE_VALUE
                # and ArmorDamageModifier to TOTAL_VALUE, so only the base benefits from
                # the Toughness/meta armor multiplier; bonus armor is added flat.
                try:
                    adm = int(float(f[COL_ARMOR_DMG_MOD]))
                except ValueError:
                    adm = 0
                # base armor is multiplied only for body/cloak/shield armor-class items;
                # rings/necks/trinkets/weapons are entirely bonus armor (TOTAL_VALUE).
                if cls == 4 and sub in (1, 2, 3, 4, 6):  # cloth/leather/mail/plate/shield
                    base = max(0, armor - adm)
                    if base:
                        stats["armor_base"] = stats.get("armor_base", 0.0) + base
                    if adm:
                        stats["armor_bonus"] = stats.get("armor_bonus", 0.0) + adm
                else:
                    stats["armor_bonus"] = stats.get("armor_bonus", 0.0) + armor
            # weapon DPS (threat) for the equipped weapon
            if cls == 2:
                try:
                    dmin, dmax, delay = float(f[COL_DMG_MIN1]), float(f[COL_DMG_MAX1]), int(f[COL_DELAY])
                    if delay > 0:
                        stats["weapon_dps"] = (dmin + dmax) / 2.0 / (delay / 1000.0)
                except ValueError:
                    pass
            # class-specific extra parsing (paladin: shield block value)
            M.parse_extra(stats, slot, f)
            # all item spells (on-use/equip/proc) with their trigger and cooldown
            spells = []
            for n in range(5):
                sid = int(f[COL_SPELLID_1 + 7 * n])
                trig = int(f[COL_SPELLID_1 + 7 * n + 1])
                cd = int(f[COL_SPELLID_1 + 7 * n + 4])   # spellcooldown_N
                if sid:
                    spells.append((sid, trig, cd))
            if not stats and not spells:
                continue
            sockets = [int(f[COL_SOCKETCOLOR_1 + 2 * n]) for n in range(3)]
            sockets = [c for c in sockets if c]
            items.append(Item(entry=int(f[COL_ENTRY]), name=name, slot=slot, ilvl=ilvl,
                              quality=quality, itemset=int(f[COL_ITEMSET]), subclass=sub, stats=stats,
                              spells=spells, sockets=sockets,
                              socket_bonus_id=int(f[COL_SOCKETBONUS]),
                              req_skill=int(f[COL_REQ_SKILL])))
    return items


ITEM_TRIGGER_ON_USE, ITEM_TRIGGER_ON_EQUIP, ITEM_TRIGGER_CHANCE_ON_HIT = 0, 1, 2


def apply_item_spells(items, spell_path, proc_uptime=0.35):
    """Fold item spell effects (on-use / equip / proc) into each item's stats:
      - equip passive stat aura (no proc flags): full value
      - on-use stat buff: value x (buff duration / cooldown)  [average uptime]
      - proc stat aura (equip/chance-on-hit with proc flags): value x proc_uptime
    Survival-irrelevant or non-stat procs (absorbs, damage reduction) are recorded
    as notes only. Returns count of items that gained stats."""
    import wow_dbc
    paths = wow_dbc.extract()
    durations = wow_dbc.parse_spell_durations(paths["SpellDuration.dbc"])
    ids = {sid for it in items for (sid, _, _) in it.spells}
    sp = wow_dbc.parse_spell_effects(spell_path, ids, durations)
    trig_ids = {t for s in sp.values() for t in s["triggers"]} - set(sp)
    sp.update(wow_dbc.parse_spell_effects(spell_path, trig_ids, durations))

    def aura_stats(spell):
        out = {}
        for (_, aura, value, misc) in spell["effects"]:
            tr = wow_dbc._aura_to_stats(aura, value, misc)
            if tr:
                for k, v in tr.items():
                    out[k] = out.get(k, 0.0) + v
        return out

    n = 0
    for it in items:
        gained = False
        for (sid, trigger, cd) in it.spells:
            spell = sp.get(sid)
            if not spell:
                continue
            stats = aura_stats(spell)
            dur, pf = spell["duration_ms"], spell["proc_flags"]
            if not stats and spell["triggers"]:        # effect triggers a buff spell
                ts = sp.get(spell["triggers"][0])
                if ts:
                    stats = aura_stats(ts)
                    dur = ts["duration_ms"] or dur
                    pf = pf or ts["proc_flags"]
            if not stats:
                if spell["effects"] or spell["triggers"]:
                    it.proc_notes.append(spell["name"] or f"spell {sid}")  # non-stat proc -> flag only
                continue
            if trigger == ITEM_TRIGGER_ON_USE:
                up = (dur / cd) if (cd > 0 and dur > 0) else 0.0
            elif trigger == ITEM_TRIGGER_ON_EQUIP:
                up = proc_uptime if pf else 1.0
            else:                                      # chance on hit
                up = proc_uptime
            up = min(1.0, up)
            if up <= 0:
                continue
            for k, v in stats.items():
                if k in SPECIAL_KEYS:
                    continue
                it.stats[k] = it.stats.get(k, 0.0) + v * up
            tag = "" if up >= 1.0 else f"~{int(up * 100)}%"
            it.proc_notes.append(f"{spell['name'] or sid}{(' ' + tag) if tag else ''}")
            gained = True
        if gained:
            n += 1
    return n


# --------------------------------------------------------------------------
# Gems and sockets
# --------------------------------------------------------------------------
def resolve_socket_bonuses(items, enchants):
    """Fill item.socket_bonus_stats from the socketBonus enchant id."""
    import wow_dbc
    for it in items:
        if it.socket_bonus_id:
            st = wow_dbc.enchant_to_stats(enchants.get(it.socket_bonus_id))
            it.socket_bonus_stats = {k: v for k, v in st.items()}


def parse_gems(sql_path, gemprops, enchants):
    """Scan item_template for usable gems (class 3); excludes only disabled
    '(Unused)' gems. Returns dicts {name,color,ilvl,quality,jc,stats}; phase/JC
    filtering happens in select_tank_gems."""
    import wow_dbc
    gems = []
    with open(sql_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.startswith("("):
                continue
            f = _split_tuple(line)
            if len(f) <= COL_GEMPROPERTIES:
                continue
            try:
                if int(f[COL_CLASS]) != 3:
                    continue
                quality = int(f[COL_QUALITY])
                gpid = int(f[COL_GEMPROPERTIES])
                reqskill = int(f[17])
            except ValueError:
                continue
            if not gpid:
                continue
            name = f[COL_NAME]
            if "Unused" in name:
                continue
            prop = gemprops.get(gpid)
            if not prop:
                continue
            st = wow_dbc.enchant_to_stats(enchants.get(prop["enchant"]))
            if not any(k in st for k in ("stam", "def_rating", "dodge_rating", "parry_rating",
                                         "block_rating", "resil_rating")):
                continue
            gems.append({"name": name, "color": prop["color"], "ilvl": int(f[COL_ILVL]),
                         "quality": quality, "jc": reqskill == 755, "stats": st})
    return gems


def select_tank_gems(gems, allow_cuttable_epics=False, allow_jc=False):
    """Pick the best usable gem for each tank role. Epic cuttable Northrend gems
    (q4, not Stormjewel) are allowed only when allow_cuttable_epics (trial+);
    Jewelcrafting Dragon's Eye gems only when allow_jc."""
    pool = []
    for g in gems:
        if g.get("jc") and not allow_jc:
            continue
        if g["quality"] >= 4 and "Stormjewel" not in g["name"] and not allow_cuttable_epics and not g.get("jc"):
            continue
        pool.append(g)
    gems = pool

    def pick(color_mask, secondary, meta=False, prefer_name=None):
        cands = [g for g in gems if (g["color"] == SOCKET_META) == meta and (g["color"] & color_mask)]
        if not cands:
            return None
        # prefer a specific gem by name (e.g. the tank meta), else max stam/secondary
        return max(cands, key=lambda g: (prefer_name is not None and prefer_name in g["name"],
                                         g["stats"].get("stam", 0),
                                         g["stats"].get(secondary, 0) if secondary else 0, g["ilvl"]))
    sel = {
        "stam":     pick(SOCKET_BLUE, None),                  # pure stamina (blue) - Solid Stormjewel etc.
        "prismatic": pick(SOCKET_RED | SOCKET_YELLOW | SOCKET_BLUE, None),  # any non-meta, max stam
        "yellow":   pick(SOCKET_YELLOW, "def_rating"),        # stam + defense (green, contains blue)
        "yellow_block": pick(SOCKET_YELLOW, "block_rating"),  # stam + block (yellow) - for block-cap builds
        "red_dodge": pick(SOCKET_RED, "dodge_rating"),        # stam + dodge (purple, contains blue)
        "red_parry": pick(SOCKET_RED, "parry_rating"),        # stam + parry (purple, contains blue)
        "red_block": pick(SOCKET_RED, "block_rating"),        # stam + block (orange, red+yellow)
        # tank metas the optimizer chooses between (see expand_gem_variants):
        #  - armor meta: Austere Earthsiege Diamond (+32 stam, +2% armor via Profile.meta_armor_mult)
        #  - defense meta: Eternal Earthsiege Diamond (+21 defense rating -> dodge/parry/block/miss
        #    + crit immunity), better for chasing the block cap / when defense is tight.
        # The "2 Blue" requirement is always met (every non-meta tank gem is blue or blue-hybrid).
        "meta":     pick(SOCKET_META, "stam", meta=True, prefer_name="Austere Earthsiege"),
        "meta_def": pick(SOCKET_META, "def_rating", meta=True, prefer_name="Eternal Earthsiege"),
    }
    return sel


def _gem_color(g):
    return g["color"] if g else 0


def expand_gem_variants(items, sel, belt_buckle=True):
    """Replace each socketed item with gemming variants the optimizer chooses between.
    Waist items gain a prismatic socket (Eternal Belt Buckle). The gemming styles and
    meta options are supplied per-class via M.gem_styles() / M.meta_opts(sel)."""
    stam = sel.get("stam")
    styles = M.gem_styles()
    meta_opts = M.meta_opts(sel)
    out = []
    for it in items:
        sockets = list(it.sockets)
        if belt_buckle and it.slot == "waist":
            sockets = sockets + [SOCKET_PRISMATIC]
        if not sockets or not stam:
            out.append(it)
            continue
        has_meta_socket = any(sc == SOCKET_META for sc in sockets)
        variants = {}
        for metakey, is_armor_meta in (meta_opts if has_meta_socket else [("meta", True)]):
            for label, fill in styles:
                chosen = []
                for sc in sockets:
                    if sc == SOCKET_META:
                        chosen.append(sel.get(metakey) or sel.get("meta") or stam)
                    elif sc == SOCKET_PRISMATIC:
                        # prismatic follows the avoidance styles, else best pure stam
                        key = fill(SOCKET_YELLOW) if label in ("block-all", "def-all") else None
                        chosen.append((sel.get(key) if key else None) or sel.get("prismatic") or stam)
                    else:
                        chosen.append(sel.get(fill(sc)) or stam)
                # socket bonus active iff every ORIGINAL socket is matched by gem colour
                matched = all((_gem_color(g) & sc) for g, sc in zip(chosen, it.sockets))
                # gem colour counts (for meta requirement) and the meta gem's stamina
                gem_red = sum(1 for g in chosen if g and g["color"] != SOCKET_META and (g["color"] & SOCKET_RED))
                gem_blue = sum(1 for g in chosen if g and g["color"] != SOCKET_META and (g["color"] & SOCKET_BLUE))
                has_meta = any(g and g["color"] == SOCKET_META for g in chosen)
                meta_stam = sum(g["stats"].get("stam", 0) for g in chosen if g and g["color"] == SOCKET_META)
                meta_def = sum(g["stats"].get("def_rating", 0) for g in chosen if g and g["color"] == SOCKET_META)
                add = {}
                for g in chosen:
                    for k, v in (g["stats"] if g else {}).items():
                        add[k] = add.get(k, 0.0) + v
                if matched:
                    for k, v in it.socket_bonus_stats.items():
                        add[k] = add.get(k, 0.0) + v
                sig = (is_armor_meta,) + tuple(sorted(add.items()))
                if sig in variants:
                    continue
                new_stats = dict(it.stats)
                for k, v in add.items():
                    new_stats[k] = new_stats.get(k, 0.0) + v
                colors = {SOCKET_META: "M", SOCKET_RED: "R", SOCKET_YELLOW: "Y", SOCKET_BLUE: "B", SOCKET_PRISMATIC: "P"}
                note = "+".join(f"{colors.get(sc, '?')}:{(g['name'].split()[0] if g else '-')}" for sc, g in zip(sockets, chosen))
                note += f" {'(bonus)' if matched else '(no bonus)'}"
                variants[sig] = Item(entry=it.entry, name=it.name, slot=it.slot, ilvl=it.ilvl,
                                     quality=it.quality, itemset=it.itemset, subclass=it.subclass, stats=new_stats,
                                     sockets=it.sockets, socket_bonus_id=it.socket_bonus_id,
                                     socket_bonus_stats=it.socket_bonus_stats, gem_note=note,
                                     proc_notes=it.proc_notes, gem_red=gem_red, gem_blue=gem_blue,
                                     has_meta=has_meta, meta_stam=meta_stam, meta_def=meta_def,
                                     meta_armor=(is_armor_meta and has_meta), req_skill=it.req_skill)
        out.extend(variants.values())
    return out


# --------------------------------------------------------------------------
# Set bonuses
# --------------------------------------------------------------------------
def active_set_bonuses(loadout, setdata):
    """Return (raw_stats, extra, descriptions) for set bonuses currently active."""
    if not setdata:
        return {}, {}, []
    counts = {}
    for it in loadout.values():
        if it and it.itemset:
            counts[it.itemset] = counts.get(it.itemset, 0) + 1
    raw, extra, desc = {}, {}, []
    for sid, n in counts.items():
        s = setdata.get(sid)
        if not s:
            continue
        for thresh, stats, d in s["tiers"]:
            if n >= thresh:
                for k, v in stats.items():
                    if k in SPECIAL_KEYS:
                        extra[k] = extra.get(k, 0.0) + v
                    else:
                        raw[k] = raw.get(k, 0.0) + v
                label = (" ".join(f"{k}+{int(v)}" for k, v in stats.items())) or "(ability)"
                desc.append(f"{n}/{thresh}pc set {sid}: {label}  [{d}]")
    return raw, extra, desc


# --------------------------------------------------------------------------
# Character-stat computation helpers
# --------------------------------------------------------------------------
def _avoid(diminishing, cap, k):
    if diminishing <= 0:
        return 0.0
    return diminishing * cap / (diminishing + cap * k)


def sum_totals(loadout):
    totals = {}
    for it in loadout.values():
        for k, v in it.stats.items():
            totals[k] = totals.get(k, 0.0) + v
    return totals


def _delta_totals(base, remove, add):
    """Item-stat totals for a candidate swap: copy `base`, subtract the removed items'
    stats and add the new ones. Avoids re-summing all 16 items per candidate (the
    dominant cost). `base` must equal sum_totals(current loadout)."""
    tt = dict(base)
    for it in remove:
        for k, v in it.stats.items():
            tt[k] = tt.get(k, 0.0) - v
    for it in add:
        for k, v in it.stats.items():
            tt[k] = tt.get(k, 0.0) + v
    return tt


def evaluate(loadout, prof, setdata, static=None, item_totals=None):
    # item_totals: precomputed sum of equipped items' stats (incremental scoring in
    # optimize() maintains it across single-slot swaps to avoid re-summing 16 items
    # per candidate). Copied here so set-bonus/static/meta mutations don't touch it.
    totals = dict(item_totals) if item_totals is not None else sum_totals(loadout)
    raw, extra, desc = active_set_bonuses(loadout, setdata)
    for k, v in raw.items():
        totals[k] = totals.get(k, 0.0) + v
    if static:
        for k, v in static[0].items():        # enchant/profession flat stats
            totals[k] = totals.get(k, 0.0) + v
        extra = dict(extra)
        for k, v in static[1].items():         # flat extras (health_flat, ...)
            extra[k] = extra.get(k, 0.0) + v
    # The meta gem requires >=2 Blue and >=1 Red gems; a gem counts for every colour it
    # contains (purple = red+blue). If the gemming doesn't satisfy it the meta is inactive:
    # drop its +32 stam (armor meta) and, for the armor meta, its +2% armor.
    # weapon-conditional racial expertise (Human sword/mace, Dwarf mace): only when the
    # equipped mainhand is a matching weapon subclass.
    if prof.race_exp and prof.race_exp_subclasses:
        mh = loadout.get("mainhand")
        if mh and mh.subclass in prof.race_exp_subclasses:
            extra = dict(extra)
            extra["exp_flat"] = extra.get("exp_flat", 0.0) + prof.race_exp
    items = [it for it in loadout.values() if it]
    has_meta = any(it.has_meta for it in items)
    meta_active = has_meta and sum(it.gem_blue for it in items) >= 2 and sum(it.gem_red for it in items) >= 1
    # the +2% armor applies only when the ARMOR meta (Austere) is worn and active.
    meta_armor_active = meta_active and any(it.meta_armor for it in items)
    if has_meta and not meta_active:   # inactive meta grants nothing: void its stam + def
        totals["stam"] = totals.get("stam", 0.0) - sum(it.meta_stam for it in items)
        totals["def_rating"] = totals.get("def_rating", 0.0) - sum(it.meta_def for it in items)
    return M.compute(totals, prof, extra, meta_active=meta_active, meta_armor_active=meta_armor_active), desc


def set_piece_counts(loadout):
    counts = {}
    for it in loadout.values():
        if it and it.itemset:
            counts[it.itemset] = counts.get(it.itemset, 0) + 1
    return counts


def score(loadout, prof, cfg, setdata, static=None, item_totals=None):
    c, _ = evaluate(loadout, prof, setdata, static, item_totals=item_totals)
    eh = c["eh"]
    # M.objective folds in threat steering itself (a secondary factor on EH, never on a hard
    # primary). Penalties are split into HARD (crit-immunity, unhittable, required sets -- they
    # gate the whole score) and SOFT (hit floor, expertise goal -- nudges that must never trade
    # away a hard primary like block value).
    obj = M.objective(c, cfg, eh)
    hard = 1.0
    soft = 1.0
    # Crit-immunity is a HARD constraint (not allowed to be crit). Any crittable loadout is
    # driven far below any uncrittable one; a small gradient (rising as crit reduction approaches
    # the cap) lets the search climb to feasibility.
    if c["crit_reduction"] < CRIT_TO_REMOVE - 1e-9:
        hard *= 0.001 + 0.03 * (c["crit_reduction"] / CRIT_TO_REMOVE)
    # Hit minimum: a floor (tank threat needs hit to land). SOFT here so it never trades away a
    # hard primary; it still strongly prefers meeting hit among otherwise-equal builds.
    if c["hit_pct"] < cfg.hit_target:
        short = (cfg.hit_target - c["hit_pct"]) / max(cfg.hit_target, 1e-6)
        soft *= max(0.2, 0.7 * (1.0 - short))
    # Expertise: SOFT goal (26 = boss dodge soft-cap), a mild nudge that breaks ties but never
    # trades away the primary; no reward for exceeding it.
    if c["expertise"] < cfg.expertise_target:
        short = (cfg.expertise_target - c["expertise"]) / max(cfg.expertise_target, 1e-6)
        soft *= (1.0 - 0.10 * short)
    # Unhittable / block cap: when requested it is a HARD constraint. Below the cap the score is
    # dominated by coverage (a steep power of progress-toward-the-cap).
    if cfg.require_unhittable and c["ctc"] < cfg.unhittable_target - 1e-9:
        frac = max(0.0, c["ctc"] / cfg.unhittable_target)     # 0..1 progress toward the target
        hard *= frac ** 6
    if cfg.require_sets:
        counts = set_piece_counts(loadout)
        for sid, need in cfg.require_sets.items():
            have = counts.get(sid, 0)
            if have < need:
                hard *= max(0.05, 1.0 - 0.4 * (need - have))
    if getattr(cfg, "max_block_value", False):
        # --max-block-value: block value is the STRICT primary, gated ONLY by the hard
        # constraints. EH (threat-steered) and the soft goals refine the secondary only, so they
        # can never trade block value away -- the bug that picked Ablative Chitin Girdle (low
        # block value, high hit/str) over Waistguard of the Tutor (high block value).
        sec = eh * (1.0 + cfg.threat_weight * c["threat"] / 8000.0)
        return max(hard, 0.001) * (c["block_value"] * 1e9 + sec * soft)
    return obj * max(hard * soft, 0.001)


def feasible(c, cfg):
    # hit + crit-immunity are hard minimums; expertise is a soft goal (not required);
    # unhittable is a hard minimum only when requested.
    return (c["hit_pct"] >= cfg.hit_target - 1e-6
            and c["crit_reduction"] >= CRIT_TO_REMOVE - 1e-6
            and (not cfg.require_unhittable or c["ctc"] >= cfg.unhittable_target - 1e-6))


# --------------------------------------------------------------------------
# Candidate pruning + optimisation
# --------------------------------------------------------------------------
def pareto_prune(items, keep_set_items, within_entry_only=False):
    """Drop items dominated on every raw stat by another - but never drop a set
    piece (it may unlock a bonus pure stats cannot express). For double slots
    (finger/trinket) pass within_entry_only=True: an item must not be pruned by a
    DIFFERENT item, because you equip two and may want both (and each item's
    own gem variants must keep their pure-stam option)."""
    vecs = [(it, tuple(it.get(k) for k in M.STAT_KEYS)) for it in items]
    keep = []
    for it, v in vecs:
        if it.entry in keep_set_items:
            keep.append(it)
            continue
        dominated = False
        for it2, v2 in vecs:
            if it2 is it:
                continue
            if within_entry_only and it2.entry != it.entry:
                continue
            if all(a <= b for a, b in zip(v, v2)) and any(a < b for a, b in zip(v, v2)):
                dominated = True
                break
        if not dominated:
            keep.append(it)
    return keep


def build_pools(items, cfg, setdata, keep_entries=frozenset()):
    # keep_entries (set bonuses + --lock'd items) are never pruned or capped out.
    set_items = ({e for s in setdata.values() for e in s["items"]} if setdata else set()) | set(keep_entries)
    pools = {s: [] for s in M.SLOT_ORDER}
    for it in items:
        pools[it.slot].append(it)
    # class-specific relic pruning (paladin drops zero-stat librams)
    M.prune_relics(pools, keep_entries)
    cap_key = M.cap_key(cfg)
    for s in M.SLOT_ORDER:
        pools[s] = pareto_prune(pools[s], set_items, within_entry_only=(s in DOUBLE_SLOTS))
        if len(pools[s]) > cfg.pool_cap:
            protected = [it for it in pools[s] if it.entry in keep_entries]
            rest = sorted((it for it in pools[s] if it.entry not in keep_entries),
                          key=cap_key, reverse=True)
            pools[s] = protected + rest[:max(0, cfg.pool_cap - len(protected))]
    return pools


def filter_pools(pools, professions, exempt=frozenset()):
    """Drop items that require a profession the build hasn't taken (e.g. the JC
    Figurine trinkets need Jewelcrafting to equip). Items with an unknown skill id,
    or whose entry is in `exempt` (--lock'd items), are left in. Returns new per-slot
    lists; the input pools are untouched."""
    profset = set(professions)
    out = {}
    for s, pool in pools.items():
        out[s] = [it for it in pool if it.entry in exempt or not it.req_skill
                  or SKILL_PROF.get(it.req_skill, None) is None
                  or SKILL_PROF[it.req_skill] in profset]
    return out


def optimize(pools, prof, cfg, setdata, seed, static=None, locks=None, start=None):
    import random
    rng = random.Random(seed) if seed else None
    locks = locks or {}      # slot -> [locked entry, ...]; a locked slot/index is pinned to that item
    _proxy = M.proxy

    def cands(s, idx):
        """Candidate items for (slot, index): restricted to the locked entry's gem
        variants where this slot/index is locked, else the full slot pool."""
        pool = pools[s]
        locked = locks.get(s, [])
        if not locked:
            return pool
        if s in DOUBLE_SLOTS:
            if idx < len(locked):               # this index pinned to a specific locked entry
                return [it for it in pool if it.entry == locked[idx]]
            return pool                          # the other ring/trinket is free
        return [it for it in pool if it.entry == locked[0]]

    if start is not None:
        # basin-hopping: re-climb from a supplied (perturbed) loadout instead of a fresh
        # proxy/random construction. The hill-climb below is identical either way.
        loadout = dict(start)
    else:
        loadout = {}
        for s in M.SLOT_ORDER:
            if s in DOUBLE_SLOTS:
                ca, cb = cands(s, 0), cands(s, 1)
                if not ca and not cb:
                    continue
                first = max(ca, key=_proxy) if ca else max(cb, key=_proxy)
                second = next((p for p in sorted(cb, key=_proxy, reverse=True) if p.entry != first.entry),
                              first if not ca else (max(cb, key=_proxy) if cb else first))
                loadout[(s, 0)], loadout[(s, 1)] = first, second
            else:
                pool = cands(s, 0)
                if not pool:
                    continue
                loadout[(s, 0)] = rng.choice(pool) if rng else max(pool, key=_proxy)

    # cur_tot tracks sum_totals(loadout); a swap only adjusts it by (new - old) item
    # stats (see _delta_totals), so score() skips re-summing 16 items per candidate.
    # Re-summed fresh on every accepted swap to keep it free of floating-point drift.
    cur_tot = sum_totals(loadout)
    cur = score(loadout, prof, cfg, setdata, static, item_totals=cur_tot)
    improved = True
    while improved:
        improved = False
        for s in M.SLOT_ORDER:
            if s in DOUBLE_SLOTS:
                if s not in locks:                       # common case: unordered pairs (i<j)
                    pool = pools[s]; n = len(pool)
                    pairs = ((pool[i], pool[j]) for i in range(n) for j in range(i + 1, n))
                else:                                    # locked: one/both indices pinned
                    ca, cb = cands(s, 0), cands(s, 1)
                    if not ca and not cb:
                        continue
                    pairs = ((x, y) for x in ca for y in cb)
                cur0, cur1 = loadout[(s, 0)], loadout[(s, 1)]
                best = None
                for x, y in pairs:
                    if x.entry == y.entry:
                        continue
                    tt = _delta_totals(cur_tot, (cur0, cur1), (x, y))
                    trial = dict(loadout)
                    trial[(s, 0)], trial[(s, 1)] = x, y
                    sc = score(trial, prof, cfg, setdata, static, item_totals=tt)
                    if best is None or sc > best[0]:
                        best = (sc, trial)
                if best and best[0] > cur + 1e-9:
                    cur, loadout = best[0], best[1]
                    cur_tot = sum_totals(loadout)
                    improved = True
            else:
                pool = cands(s, 0)
                if not pool:
                    continue
                for cand in pool:
                    old = loadout[(s, 0)]
                    if cand is old:
                        continue
                    tt = _delta_totals(cur_tot, (old,), (cand,))
                    trial = dict(loadout); trial[(s, 0)] = cand
                    sc = score(trial, prof, cfg, setdata, static, item_totals=tt)
                    if sc > cur + 1e-9:
                        cur, loadout = sc, trial
                        cur_tot = sum_totals(loadout)
                        improved = True
    return loadout, cur


def optimize_basin(pools, prof, cfg, setdata, static=None, locks=None,
                   max_climbs=40, perturb_k=3, seed=0, temp_frac=0.0,
                   init_seed=0, init_lo=None):
    """Basin-hopping / ILS: one greedy climb, then repeatedly perturb the CURRENT accepted
    loadout by PERTURB_K random slot reassignments and re-climb. Each climb starts NEAR a
    good basin, so it crosses the multi-slot EH<->avoidance valleys single-slot greedy can't
    -- far more sample-efficient than blind random restarts. temp_frac>0 adds a Metropolis
    rule that accepts a worse re-climb with prob exp(rel/temp_frac) (rel = relative drop),
    letting the walk wander OUT of a basin (temp_frac=0 = pure greedy). Returns
    (best_lo, best_sc, climbs_used)."""
    import math
    import random
    rng = random.Random(seed)
    locks = locks or {}
    singles = [s for s in M.SLOT_ORDER if s not in DOUBLE_SLOTS and pools.get(s) and s not in locks]
    doubles = [s for s in DOUBLE_SLOTS if pools.get(s) and s not in locks]
    groups = singles + doubles

    cur_lo, cur_sc = optimize(pools, prof, cfg, setdata, seed=init_seed, static=static,
                              locks=locks, start=init_lo)
    best_lo, best_sc = cur_lo, cur_sc
    climbs = 1
    while climbs < max_climbs and groups:
        start = dict(cur_lo)
        for s in rng.sample(groups, min(perturb_k, len(groups))):
            if s in DOUBLE_SLOTS:
                pool = pools[s]
                if len(pool) >= 2:
                    a, b = rng.sample(pool, 2)
                    tries = 0
                    while a.entry == b.entry and len(pool) > 2 and tries < 8:
                        a, b = rng.sample(pool, 2); tries += 1
                    start[(s, 0)], start[(s, 1)] = a, b
            else:
                start[(s, 0)] = rng.choice(pools[s])
        lo, sc = optimize(pools, prof, cfg, setdata, seed=0, static=static, locks=locks, start=start)
        climbs += 1
        # acceptance: always take an improvement; with temperature, sometimes take a worse
        # re-climb (relative drop), so the walk can leave the current basin.
        if sc >= cur_sc - 1e-9:
            cur_lo, cur_sc = lo, sc
        elif temp_frac > 0.0:
            rel = (sc - cur_sc) / max(cur_sc, 1e-9)        # negative
            if rng.random() < math.exp(rel / temp_frac):
                cur_lo, cur_sc = lo, sc
        if sc > best_sc + 1e-9:
            best_sc, best_lo = sc, lo
    return best_lo, best_sc, climbs


def optimize_hybrid(pools, prof, cfg, setdata, static=None, locks=None,
                    n_starts=4, climbs_per=8, perturb_k=4, seed=0, temp_frac=0.0,
                    intensify=0):
    """Random-restart DIVERSITY + basin-hopping VALLEY-CROSSING, then INTENSIFY from the
    global best. Start 0 is the deterministic proxy-greedy construction (init_seed=0) -- i.e.
    exactly best-of-N's seed-0 -- so the hybrid is >= it by construction (on easy late phases
    that anchor IS the optimum; basin-hopping only holds or improves it). Starts 1+ are random
    for basin diversity on the hard early/mid phases. Returns (loadout, score, climbs_used)."""
    import random
    rng = random.Random(seed)
    best_lo, best_sc, climbs = None, -1e18, 0
    for i in range(n_starts):
        isd = 0 if i == 0 else rng.randint(1, 2 ** 31 - 1)
        psd = 1 if i == 0 else isd                  # perturbation rng (nonzero, deterministic)
        lo, sc, used = optimize_basin(pools, prof, cfg, setdata, static=static, locks=locks,
                                      max_climbs=climbs_per, perturb_k=perturb_k,
                                      seed=psd, init_seed=isd, temp_frac=temp_frac)
        climbs += used
        if sc > best_sc:
            best_sc, best_lo = sc, lo
    if intensify > 0 and best_lo is not None:
        # basin-hop from the global best: re-climb perturbations of the WINNING loadout for
        # `intensify` more climbs (the init re-climb of best_lo is free -- already known).
        lo, sc, used = optimize_basin(pools, prof, cfg, setdata, static=static, locks=locks,
                                      max_climbs=intensify + 1, perturb_k=perturb_k,
                                      seed=rng.randint(1, 2 ** 31 - 1), temp_frac=temp_frac,
                                      init_lo=best_lo)
        climbs += used - 1
        if sc > best_sc:
            best_sc, best_lo = sc, lo
    return best_lo, best_sc, climbs


# --------------------------------------------------------------------------
# Parallel profession/food sweep
#
# The profession sweep (rank ~42 combos, re-optimize the top few, sweep foods) is a
# set of independent best_loadout() calls. They parallelise across processes (the GIL
# rules out threads for this CPU-bound pure-Python work). On Linux the workers fork
# after the pools/DBC data are built, so they inherit it copy-on-write via _MP - no
# per-task pickling of the big data, only the small (combo, static, restarts) tuples.
# --------------------------------------------------------------------------
_MP = {}   # read-only shared context for workers; populated by run() before forking


def _eval_setup(task):
    """Worker: jointly optimize GEAR and per-slot ENCHANTS for one (combo, food_stats,
    restarts), using the shared _MP context. The enchant choice (incl. shoulder) is part
    of the optimization here so the profession/gear/food ranking reflects the true,
    enchant-optimized score. Returns (score, loadout, eff_static, enchant_choice)."""
    combo, food_stats, restarts = task
    fpools = filter_pools(_MP["pools"], combo, exempt=_MP["locked"])
    slot_opts = ENCH.slot_options(_MP["catalog"], combo) if _MP["catalog"] else {}
    pf0 = ENCH.profession_flat(combo, _MP["gem_stam"])
    pf = (dict(pf0[0]), dict(pf0[1]))
    for k, v in food_stats.items():                  # food is a flat bonus, like a profession perk
        pf[0][k] = pf[0].get(k, 0.0) + v
    prof, cfg, setdata = _MP["prof"], _MP["cfg"], _MP["setdata"]

    def gear(static):
        # greedy best-of-N baseline -- the FLOOR (the hybrid result is never taken below it).
        best_lo, best_sc = None, -1.0
        for r in range(restarts):
            lo, sc = optimize(fpools, prof, cfg, setdata, seed=r, static=static, locks=_MP["locks"])
            if sc > best_sc:
                best_sc, best_lo = sc, lo
        # Thorough stage (high restarts = re-optimizing the winning combo / food sweep):
        # basin-hop FROM the greedy best, crossing the multi-slot valleys single-slot greedy
        # can't (e.g. swapping to a higher-block belt only pays once a paired slot also moves;
        # best-of-N gets the other slots right but the wrong belt, a blind basin-hop the belt
        # right but worse slots -- starting the hop AT the greedy best gets both). Keeping the
        # greedy best as the floor makes this never worse than best-of-N. The cheap RANK stage
        # (low restarts) skips it; the winner still gets the full pass.
        if getattr(cfg, "use_hybrid", True) and restarts >= 20 and best_lo is not None:
            blo, bsc, _ = optimize_basin(fpools, prof, cfg, setdata, static=static, locks=_MP["locks"],
                                         max_climbs=max(24, restarts), perturb_k=3, init_lo=best_lo, seed=1)
            if bsc > best_sc:
                best_sc, best_lo = bsc, blo
        return best_lo, best_sc

    # bootstrap gear with profession+food only, then iterate enchant<->gear to convergence.
    lo, _ = gear(pf)
    eff, chosen, _ = optimize_enchants(lo, prof, cfg, setdata, pf, slot_opts)
    lo, _ = gear(eff)
    eff, chosen, sc = optimize_enchants(lo, prof, cfg, setdata, pf, slot_opts)
    return sc, lo, eff, chosen


def _pmap(tasks, jobs):
    """Map _eval_setup over tasks, in `jobs` worker processes (fork) or serially.
    Order-preserving, so results are identical to the serial path."""
    if jobs <= 1 or len(tasks) <= 1:
        return [_eval_setup(t) for t in tasks]
    with mp.get_context("fork").Pool(min(jobs, len(tasks))) as pool:
        return pool.map(_eval_setup, tasks)


def alternates_for_loadout(loadout, pools, prof, cfg, setdata, eff_static, locks=None, n=3):
    """For each equipped slot/index, rank pool candidates by the full score (using
    incremental totals - cheap) holding all OTHER slots fixed at the BiS loadout. The
    top entry is normally the BiS pick itself, so the rest are the next-best swaps.
    Returns {(slot, idx): [(score, Item), ...]}, top-n per key."""
    locks = locks or {}
    base_tot = sum_totals(loadout)
    out = {}
    for key, current in loadout.items():
        s, idx = key
        pool = pools.get(s) or []
        if not pool:
            continue
        locked = locks.get(s, [])
        if locked:
            if s in DOUBLE_SLOTS:
                if idx < len(locked):
                    pool = [it for it in pool if it.entry == locked[idx]]
            else:
                pool = [it for it in pool if it.entry == locked[0]]
        # avoid the other ring/trinket's entry (unique-equip)
        skip_entry = None
        if s in DOUBLE_SLOTS:
            other = loadout.get((s, 1 - idx))
            if other:
                skip_entry = other.entry
        # score every candidate via incremental totals
        best_by_entry = {}
        for cand in pool:
            if skip_entry is not None and cand.entry == skip_entry:
                continue
            tt = _delta_totals(base_tot, (current,), (cand,))
            trial = dict(loadout); trial[key] = cand
            sc = score(trial, prof, cfg, setdata, eff_static, item_totals=tt)
            # dedupe gem variants of the same entry - keep the best-scoring one
            prev = best_by_entry.get(cand.entry)
            if not prev or sc > prev[0]:
                best_by_entry[cand.entry] = (sc, cand)
        out[key] = sorted(best_by_entry.values(), key=lambda r: r[0], reverse=True)[:n]
    return out


def head_to_head(item_a, item_b, loadout, pools, prof, cfg, setdata, eff_static):
    """Score two same-slot items in the BiS build context (every other slot held at
    `loadout`'s pick). For each item, the best-scoring gem variant available in
    pools[slot] is used, and for double slots we try both indices and keep whichever
    placement scores higher. Returns {'slot', 'a': (score, c, item, key), 'b': same}."""
    if item_a.slot != item_b.slot:
        return None
    slot = item_a.slot
    pool = pools.get(slot) or []
    keys = [(slot, 0), (slot, 1)] if slot in DOUBLE_SLOTS else [(slot, 0)]
    base_tot = sum_totals(loadout)

    def best_for(entry):
        best = None
        for cand in pool:
            if cand.entry != entry:
                continue
            for key in keys:
                cur = loadout.get(key)
                if not cur:
                    continue
                if slot in DOUBLE_SLOTS:
                    other = loadout.get((slot, 1 - key[1]))
                    if other and cand.entry == other.entry:
                        continue                       # unique-equip
                tt = _delta_totals(base_tot, (cur,), (cand,))
                trial = dict(loadout); trial[key] = cand
                sc = score(trial, prof, cfg, setdata, eff_static, item_totals=tt)
                c, _ = evaluate(trial, prof, setdata, eff_static, item_totals=tt)
                if best is None or sc > best[0]:
                    best = (sc, c, cand, key)
        return best
    return {"slot": slot, "a": best_for(item_a.entry), "b": best_for(item_b.entry)}


def optimize_enchants(loadout, prof, cfg, setdata, prof_flat, slot_opts):
    """Pick the best enchant per slot for a FIXED loadout, by coordinate ascent on the
    full score (so it sees the hit floor / expertise goal / crit immunity). prof_flat =
    (stats, extra) of non-slot profession bonuses; slot_opts = {slot: [(name, stats, extra)]}.
    Returns (eff_static, chosen{slot: name}, score). The chosen enchants ride in the
    returned static, so the loadout's item totals are unchanged (computed once)."""
    item_tot = sum_totals(loadout)
    slots = [s for s in slot_opts if slot_opts[s]]
    chosen = {s: 0 for s in slots}

    def eff():
        st, ex = dict(prof_flat[0]), dict(prof_flat[1])
        for s in slots:
            _, sd, ed = slot_opts[s][chosen[s]]
            for k, v in sd.items():
                st[k] = st.get(k, 0.0) + v
            for k, v in ed.items():
                ex[k] = ex.get(k, 0.0) + v
        return st, ex

    cur = score(loadout, prof, cfg, setdata, eff(), item_totals=item_tot)
    improved = True
    while improved:
        improved = False
        for s in slots:
            base, best_idx, best_sc = chosen[s], chosen[s], cur
            for idx in range(len(slot_opts[s])):
                if idx == base:
                    continue
                chosen[s] = idx
                sc = score(loadout, prof, cfg, setdata, eff(), item_totals=item_tot)
                if sc > best_sc + 1e-9:
                    best_sc, best_idx = sc, idx
            chosen[s] = best_idx
            if best_sc > cur + 1e-9:
                cur, improved = best_sc, True
    return eff(), {s: slot_opts[s][chosen[s]][0] for s in slots}, cur


# --------------------------------------------------------------------------
# Common argparser + per-phase driver
# --------------------------------------------------------------------------
def build_common_argparser(description):
    """An ArgumentParser preloaded with the args common to both class main()s.
    Class modules add their class-specific args on top."""
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--sql", default="/home/august/projects/chromiecraft/data/sql/base/db_world/item_template.sql")
    ap.add_argument("--min-quality", type=int, default=3)
    ap.add_argument("--max-quality", type=int, default=5)
    ap.add_argument("--max-req-level", type=int, default=80)
    ap.add_argument("--min-ilvl", type=int, default=0)
    ap.add_argument("--max-ilvl", type=int, default=10000)
    ap.add_argument("--hit-pct", type=float, default=8.0)
    ap.add_argument("--expertise", type=float, default=26.0)
    ap.add_argument("--objective", choices=["eh", "survival"], default="survival",
                    help="survival (default) = EH primary with a moderate avoidance weight so "
                         "defense/dodge/parry/str still count; eh = pure effective health only")
    ap.add_argument("--avoid-weight", type=float, default=0.4,
                    help="how much avoidance counts vs EHP (0=pure EH, 1=full EH/(1-avoid)); "
                         "0.4 keeps EH primary while valuing def/dodge/parry/str")
    ap.add_argument("--threat-weight", type=float, default=0.5,
                    help="how much threat (weapon DPS / str / expertise / hit / arpen) counts; "
                         "mainly steers the weapon choice toward a real tank weapon")
    ap.add_argument("--restarts", type=int, default=40,
                    help="search thoroughness: random restarts / basin-hopping budget of the gear "
                         "search per profession combo; higher = more thorough but slower. The thorough "
                         "stage uses basin-hopping when this is >=20 (see --no-hybrid). default 40")
    ap.add_argument("--no-hybrid", action="store_true",
                    help="disable basin-hopping on the thorough search stage (plain best-of-N "
                         "greedy restarts only). Basin-hopping is on by default and crosses the "
                         "multi-slot valleys greedy restarts get stuck in.")
    ap.add_argument("--jobs", type=int, default=min(6, os.cpu_count() or 1),
                    help="worker processes for the profession/food sweep (default 6, capped at CPU count); 1 = serial")
    ap.add_argument("--pool-cap", type=int, default=60)
    ap.add_argument("--no-sets", action="store_true", help="ignore set bonuses (and gems)")
    ap.add_argument("--require-set", action="append", default=[], metavar="SID:N",
                    help="force at least N pieces of set SID (e.g. 816:4); repeatable")
    ap.add_argument("--lock", action="append", default=[], metavar="NAME",
                    help="lock a specific item into its slot by name (repeatable) and itemize the "
                         "rest around it; force-included past phase gating.")
    ap.add_argument("--alternates", type=int, default=3, metavar="N",
                    help="show the top-N candidates per slot (BiS + next-best alternates) so a "
                         "drop that's almost-BiS is recognised; 0 to disable (default 3)")
    ap.add_argument("--compare", action="append", nargs=2, default=[], metavar=("A", "B"),
                    help="head-to-head compare two same-slot items in the BiS build context "
                         "(every other slot held at BiS); both force-included past the phase "
                         "gate. Repeatable.")
    ap.add_argument("--no-gems", action="store_true", help="do not gem sockets")
    ap.add_argument("--proc-uptime", type=float, default=0.35,
                    help="assumed average uptime for equip/chance procs that grant survival stats")
    ap.add_argument("--no-belt-buckle", action="store_true", help="no Eternal Belt Buckle prismatic socket")
    ap.add_argument("--no-pvp", action="store_true",
                    help="exclude PvP gear (resilience items: arena/Wintergrasp). Included by default.")
    ap.add_argument("--phase", choices=["prenaxx", "preuld", "uld", "trial", "icc", "all"], default="all",
                    help="gate BiS to a progression phase by item source; 'all' prints each phase. "
                         "prenaxx = pre-ULD minus Naxx/Obsidian Sanctum/Eye of Eternity and the Emblem "
                         "of Valor vendor (heroics + Heroism vendor + crafts + PvP only)")
    ap.add_argument("--no-phase-gate", action="store_true",
                    help="ignore phase sourcing (consider every item, any tier)")
    ap.add_argument("--professions", default=None, metavar="A,B",
                    help="force a profession pair (e.g. Blacksmithing,Jewelcrafting); default optimizes it")
    ap.add_argument("--no-professions", action="store_true", help="enchants only, no profession perks")
    ap.add_argument("--prof-sweep-top", type=int, default=8,
                    help="re-optimize this many top profession combos for accuracy (default 8; 21=exhaustive)")
    return ap


def run_all(args, prof, cfg, report=None, post_report=None, compare_table=None,
            lock_label="item", candidate_noun="equippable", gem_cache_tag="gems",
            item_cache_tag="items"):
    """The shared per-phase driver: load DBC data, parse + gem-expand items,
    resolve --lock/--compare, then for each phase build pools, run the
    profession/food sweep, and report. `report`, `post_report`, and `compare_table`
    are class-module callables. lock_label/candidate_noun are nouns used in messages;
    gem_cache_tag/item_cache_tag are the parse-cache tags (so the two classes use
    separate caches)."""
    setdata = None
    paths = enchants = gemprops = gems_all = phase_map = None
    prenaxx_excl = set()    # entries to drop when --phase prenaxx (phase-1 naxx/valor-only gear)
    if not args.no_sets:
        try:
            sys.path.insert(0, "/home/august/projects/tankgearer/tools")
            import wow_dbc, phase_gate
            print("Loading DBC data (sets, enchants, gems, phase sources) ...", file=sys.stderr)
            paths = wow_dbc.extract()
            setdata = wow_dbc.load_set_bonuses()
            enchants = wow_dbc.parse_enchantments(paths["SpellItemEnchantment.dbc"])
            gemprops = wow_dbc.parse_gem_properties(paths["GemProperties.dbc"])
            gems_all = _cached_parse(args.sql, gem_cache_tag, (),
                                     lambda: parse_gems(args.sql, gemprops, enchants))
            if not args.no_phase_gate:
                sqldir = args.sql.rsplit("/", 1)[0]
                phase_map = phase_gate.build(sqldir, paths["Spell.dbc"], paths["SkillLineAbility.dbc"],
                                             paths["ItemExtendedCost.dbc"])
                if args.phase in ("prenaxx", "all"):
                    prenaxx_excl = phase_gate.prenaxx_excluded(
                        sqldir, paths["Spell.dbc"], paths["SkillLineAbility.dbc"], paths["ItemExtendedCost.dbc"])
            print(f"  {len(setdata)} sets, {len(gems_all)} gems, phase map for {len(phase_map or [])} items", file=sys.stderr)
        except Exception as e:
            print(f"  DBCs unavailable ({e}); continuing without sets/gems/phases", file=sys.stderr)

    print(f"Parsing {args.sql} ...", file=sys.stderr)
    base_items = _cached_parse(
        args.sql, item_cache_tag,
        (args.min_quality, args.max_quality, args.max_req_level, args.min_ilvl, args.max_ilvl),
        lambda: parse_items(args.sql, args.min_quality, args.max_quality, args.max_req_level,
                            args.min_ilvl, args.max_ilvl))
    print(f"  {len(base_items)} {candidate_noun} candidate items", file=sys.stderr)
    if paths:
        apply_item_spells(base_items, paths["Spell.dbc"], proc_uptime=args.proc_uptime)
        resolve_socket_bonuses(base_items, enchants)

    # --lock: resolve each name to one item, pin it to its slot, force-include past phase gating.
    locks_by_slot = {}        # slot -> [entry, ...]
    locked_entries = set()
    locked_names = []
    lock_profs = set()        # professions a locked item requires (e.g. JC for a Figurine) -> forced in
    for name in args.lock:
        matches = {it.entry: it for it in base_items if name.lower() in it.name.lower()}
        if not matches:
            sys.exit(f"--lock: no {lock_label}-equippable item matches '{name}'")
        if len(matches) > 1:
            listing = "\n  ".join(sorted(it.name for it in matches.values())[:12])
            sys.exit(f"--lock '{name}' is ambiguous ({len(matches)} items):\n  {listing}\n"
                     f"  ... narrow the name to match exactly one.")
        it = next(iter(matches.values()))
        cap = 2 if it.slot in DOUBLE_SLOTS else 1
        if len(locks_by_slot.get(it.slot, [])) >= cap:
            sys.exit(f"--lock: too many items locked for slot '{it.slot}' (max {cap})")
        locks_by_slot.setdefault(it.slot, []).append(it.entry)
        locked_entries.add(it.entry)
        prof_req = SKILL_PROF.get(it.req_skill)
        if prof_req:                       # locking a profession-locked item forces that profession
            lock_profs.add(prof_req)
        locked_names.append(f"{it.name} [{it.slot}]" + (f" (needs {prof_req})" if prof_req else ""))
    if len(lock_profs) > 2:
        sys.exit(f"--lock: locked items require {len(lock_profs)} professions ({', '.join(sorted(lock_profs))}); "
                 f"only 2 can be carried.")
    if lock_profs and args.no_professions:
        sys.exit(f"--lock of a profession-locked item ({', '.join(sorted(lock_profs))}) conflicts with --no-professions.")

    # --compare: resolve A/B for each pair, same slot, force-include past phase gating
    compare_pairs = []
    compare_force = set()
    for a_name, b_name in args.compare:
        pair = []
        for nm in (a_name, b_name):
            matches = {it.entry: it for it in base_items if nm.lower() in it.name.lower()}
            if not matches:
                sys.exit(f"--compare: no {lock_label}-equippable item matches '{nm}'")
            if len(matches) > 1:
                listing = "\n  ".join(sorted(it.name for it in matches.values())[:12])
                sys.exit(f"--compare '{nm}' is ambiguous ({len(matches)} items):\n  {listing}\n"
                         f"  ... narrow the name to match exactly one.")
            pair.append(next(iter(matches.values())))
        a, b = pair
        if a.slot != b.slot:
            sys.exit(f"--compare: '{a.name}' (slot {a.slot}) and '{b.name}' (slot {b.slot}) "
                     f"are different slots; must compare same-slot items.")
        compare_pairs.append((a, b))
        compare_force.add(a.entry); compare_force.add(b.entry)

    gate = phase_map is not None and not args.no_phase_gate
    if not gate:
        phases = ["(ungated)"]
    else:
        phases = ["prenaxx", "preuld", "uld", "trial", "icc"] if args.phase == "all" else [args.phase]

    forced_profs = tuple(args.professions.split(",")) if args.professions else None

    # Per-slot enchant catalog, derived from the profession recipes (Enchanting 333,
    # Leatherworking 165, Engineering 202, Inscription 773) + vendor glyphs. The
    # optimizer chooses the best enchant per slot (see optimize_enchants).
    ench_catalog = {}
    if paths:
        _skill_of = wow_dbc.parse_skill_of_spell(paths["SkillLineAbility.dbc"])
        _recipes = []
        for eid, mask, skill, ename in wow_dbc.parse_enchant_recipes(paths["Spell.dbc"], _skill_of):
            if skill not in (333, 165, 202, 773):
                continue
            est = wow_dbc.enchant_to_stats(enchants.get(eid))
            if not est:
                continue
            for b in range(32):
                if (mask >> b) & 1 and b in M.INVTYPE_SLOT:
                    _recipes.append((M.INVTYPE_SLOT[b], ename, est, skill))
        ench_catalog = ENCH.build_catalog(_recipes)

    # raid-buff food is an optimized choice (one Well Fed buff); without --raid-buffs
    # there is no food. The food's stats are folded into the loadout's static stats.
    foods = dict(ENCH.FOODS) if args.raid_buffs else {"no food": {}}
    default_food = next(iter(foods))

    def run(phase_name):
        # prenaxx is a sub-tier of phase 1: gate to phase<=1 AND drop Naxx/OS/EoE/Valor-only gear.
        is_prenaxx = phase_name == "prenaxx"
        excl = prenaxx_excl if is_prenaxx else set()
        if not gate:
            pnum = 99
        elif is_prenaxx:
            pnum = 1
        else:
            pnum = phase_gate.PHASE_NAMES.index(phase_name) + 1
        # --lock'd items are force-included regardless of phase (you already own them).
        # --max-block-value also admits block-value items that sit OUTSIDE the Wrath
        # progression map (older classic/TBC + untracked gear) so the BV search isn't limited
        # to Northrend/Wrath pieces. This preserves the phase ceiling for tracked Wrath items
        # (no pulling future-phase gear into an earlier phase) and stays tractable by admitting
        # only the block-value-bearing subset of that older catalog.
        bv_mode = getattr(cfg, "max_block_value", False)
        items = [it for it in base_items
                 if (not gate) or it.entry in locked_entries or it.entry in compare_force
                 or (bv_mode and it.get("block_value") > 0
                     and it.entry not in phase_map and it.entry not in excl)
                 or (phase_map.get(it.entry, 99) <= pnum and it.entry not in excl)]
        if args.no_pvp:   # drop resilience (PvP) gear, but never a --lock'd / --compare'd item
            items = [it for it in items if it.get("resil_rating") == 0
                     or it.entry in locked_entries or it.entry in compare_force]
        gem_stam = ENCH.REGULAR_STAM_GEM
        if gems_all and not args.no_gems:
            # Jewelcrafting's 3 Dragon's Eye gems are modelled as a profession perk in
            # ENCH.profession_flat (3 x the gem delta, only when JC is in the combo, 3-gem limit
            # enforced) -- so per-socket JC gems are intentionally NOT admitted here (that path
            # had no 3-cap and double-counted the perk).
            sel = select_tank_gems(gems_all, allow_cuttable_epics=(pnum >= 3))
            if sel.get("stam"):
                gem_stam = sel["stam"]["stats"].get("stam", ENCH.REGULAR_STAM_GEM)
            items = expand_gem_variants(items, sel, belt_buckle=not args.no_belt_buckle)
        pools = build_pools(items, cfg, setdata or {}, keep_entries=locked_entries | compare_force)
        # shared read-only context for worker processes (forked at _pmap time); must be
        # set before any _pmap() call this phase. catalog + gem_stam drive enchant choice.
        _MP.update(pools=pools, prof=prof, cfg=cfg, setdata=setdata or {}, locks=locks_by_slot,
                   locked=locked_entries, catalog=ench_catalog, gem_stam=gem_stam)

        def note_for(combo, fname):
            n = f"professions={'+'.join(combo) if combo else 'none'}"
            return n + (f"; food={fname}" if args.raid_buffs else "")

        # Candidate profession combos. Shoulder and all slot enchants are optimized per
        # combo INSIDE _eval_setup (joint gear+enchant), so they are no longer separate
        # sweep dimensions - this makes the profession/gear/food ranking reflect the true
        # enchant-optimized score. --professions and --lock pin professions but the rest
        # of the pair is still optimized (e.g. --professions Engineering fills the best 2nd).
        if args.no_professions:
            combos = [()]
        else:
            required = set(forced_profs or ()) | lock_profs
            if len(required) > 2:
                sys.exit(f"can't carry more than 2 professions; required: {', '.join(sorted(required))}")
            combos = [c for c in itertools.combinations(ENCH.PROFESSIONS, 2) if required.issubset(set(c))]
            if not combos:
                sys.exit(f"no 2-profession combo satisfies the required professions: {', '.join(sorted(required))}")
        # Rank all combos (default food), re-optimize the top few harder, then sweep foods
        # on the winning combo. Each task jointly optimizes gear + enchants. All -> _pmap.
        rank_restarts = max(3, args.restarts // 8)
        sweep_restarts = max(8, args.restarts // 3)
        df = foods[default_food]
        rank_res = _pmap([(c, df, rank_restarts) for c in combos], args.jobs)
        order = sorted(range(len(combos)), key=lambda i: rank_res[i][0], reverse=True)
        top = [combos[i] for i in order[:args.prof_sweep_top]]
        reopt_res = _pmap([(c, df, sweep_restarts) for c in top], args.jobs)
        winner = top[max(range(len(top)), key=lambda i: reopt_res[i][0])]
        fkeys = list(foods)
        food_res = _pmap([(winner, foods[fk], args.restarts) for fk in fkeys], args.jobs)
        fi = max(range(len(fkeys)), key=lambda i: food_res[i][0])
        _, lo, eff, chosen = food_res[fi]
        # per-slot next-best alternates on the winning combo's filtered pool
        alts = {}
        if args.alternates > 0:
            fpools = filter_pools(pools, winner, exempt=locked_entries)
            alts = alternates_for_loadout(lo, fpools, prof, cfg, setdata or {}, eff,
                                          locks=locks_by_slot, n=args.alternates)
        return lo, eff, note_for(winner, fkeys[fi]), chosen, alts

    if locked_names:
        print(f"Locked items (itemizing around these): {', '.join(locked_names)}", file=sys.stderr)
    for ph in phases:
        label = f"PHASE: {ph.upper()}" + ("  (source-gated)" if gate else "")
        lo, static, note, enchant_choice, alts = run(ph)
        report(lo, prof, cfg, setdata or {}, phase_label=label, static=static, static_note=note,
               enchant_choice=enchant_choice, alternates=alts)
        if post_report:
            post_report(lo, prof, cfg, setdata or {}, static, ph)
        # --compare: head-to-head pair report(s) using the BiS context just built
        for a, b in compare_pairs:
            res = head_to_head(a, b, lo, _MP["pools"], prof, cfg, setdata or {}, static)
            if not res or not res["a"] or not res["b"]:
                print(f"\n*** COMPARE skipped ('{a.name}' vs '{b.name}'): slot/loadout mismatch ***")
                continue
            compare_table(res, cfg)
        if ph == "trial" and gate:
            print("  NOTE: Trial-of-Crusader loot is script/chest-driven and not in the static DB,")
            print("        so trial gear ~= Ulduar gear here; the trial gain modeled is epic gems.")
        print()
