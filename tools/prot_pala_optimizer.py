#!/usr/bin/env python3
"""Protection Paladin tank gear optimizer for ChromieCraft (WotLK 3.3.5a).

Reads item_template.sql and picks one item per slot to:
  1. meet hit-rating, expertise (dodge soft-cap) and crit-immunity minimums
     (hard constraints; crit-immunity may be reached with defense AND resilience),
  2. balance dodge and parry through the server's real diminishing-returns
     formula (over-stacking one is wasted and is penalised automatically),
  3. maximise effective health (a function of HP and armor) once the
     minimums are satisfied,
  4. OPTIONALLY (--unhittable) reach the block cap: the boss combat table is
     full (miss + dodge + parry + block covers 100% after the level-83 skill
     reduction) so no swing ever lands as a full, unblocked hit.

Set bonuses (2pc/4pc/...) are read from the client ItemSet.dbc + Spell.dbc via
tools/wow_dbc.py; stat-bearing bonuses are applied to the optimization, non-stat
bonuses (ability modifiers) are reported but not scored.

Combat mechanics taken from the server source / client DBCs, not memory:
  - DR caps / formula:  src/server/game/Entities/Unit/StatSystem.cpp (paladin = class idx 1)
  - block (NO DR): Player::UpdateBlockPercentage = 5% + 0.04/def-skill + block rating + auras
  - block value:   Player::GetShieldBlockValue   = (shield BV + Str*0.5 - 10) * pct mods
  - combat table:  Unit::RollMeleeOutcomeAgainst + Unit::MeleeSpellMissChance. A level-83
    boss subtracts 4*(415-400)=0.60% from dodge/parry/block and 0.30% from miss in the
    roll; reaching 100% coverage after that is the "unhittable" / block-cap state.
  - rating coefficients: gtcombatratings_dbc.sql x gtoctclasscombatratingscalar_dbc.sql
    (class = Paladin, level 80): block 16.395/%, dodge/parry 45.2502/%, def 4.9185/skill,
    hit 32.79/%, expertise 8.1975/pt, resilience 94.2712/%.
Talent/racial/enchant modifiers (stamina %, armor %, etc.) are exposed as Profile
knobs; defaults below are set for a Prot Paladin (Blood Elf) with the standard
Prot tank talent build (see --help to override).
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
# Combat mechanics (exact, from server source / DBC)  --  Paladin, level 80
# --------------------------------------------------------------------------
LEVEL = 80
BOSS_LEVEL = 83

# Rating -> stat coefficients (rating points per unit), level 80, Paladin.
# Derived from gtcombatratings_dbc x gtoctclasscombatratingscalar_dbc (class index 1).
DEF_RATING_PER_SKILL   = 4.9185     # defense rating per +1 defense skill
DODGE_RATING_PER_PCT   = 45.2502    # dodge rating per +1% dodge (pre-DR)
PARRY_RATING_PER_PCT   = 45.2502    # parry rating per +1% parry (pre-DR)
BLOCK_RATING_PER_PCT   = 16.3950    # block rating per +1% block chance (NO DR on block)
HIT_RATING_PER_PCT     = 32.79      # hit rating per +1% melee hit
EXP_RATING_PER_POINT   = 8.1975     # expertise rating per +1 expertise
RESIL_RATING_PER_PCT   = 94.2712    # resilience per -1% crit chance taken

# Avoidance diminishing returns (StatSystem.cpp, class index 1 = Paladin; identical
# k/caps to Warrior/DK). Block has NO diminishing returns (UpdateBlockPercentage).
DR_K       = 0.9560
DODGE_CAP  = 88.129021
PARRY_CAP  = 47.003525
MISS_CAP   = 16.00
DEF_AVOID_PER_SKILL = 0.04  # each defense skill point -> +0.04% dodge/parry/miss/block

# Crit immunity: a level-83 boss crits a level-80 player for 5.6%.
CRIT_TO_REMOVE = 5.6
BASE_DEF_SKILL = 400  # 5 * level

# Armor mitigation vs a level-83 attacker:  K = 467.5*lvl - 22167.5
ARMOR_K = 467.5 * BOSS_LEVEL - 22167.5  # = 16635.0

AGI_ARMOR = 2.0
AGI_DODGE_PCT = 0.016696  # %dodge per bonus agility (gtChanceToMeleeCrit, Paladin L80)

# "Unhittable" / block-cap, from the level-83 boss combat-table roll
# (Unit::RollMeleeOutcomeAgainst + Unit::MeleeSpellMissChance). The boss has weapon
# skill 5*83 = 415 vs the player's 400 max defense skill; the roll subtracts
# 4*(415-400) = 60 (=0.60%) from each of dodge/parry/block and 15*0.02 = 0.30% from
# miss. The combat table is full (no unblocked hit possible) when, AFTER those boss
# reductions, miss + dodge + parry + block >= 100% -- i.e. the raw char-sheet sum
# reaches 100 + 0.30 + 3*0.60 = 102.10%.
BOSS_SKILL_DIFF       = 5 * BOSS_LEVEL - BASE_DEF_SKILL   # 415 - 400 = 15
AVOID_SKILL_REDUCTION = 4 * BOSS_SKILL_DIFF / 100.0       # 0.60% off dodge/parry/block each
MISS_SKILL_REDUCTION  = BOSS_SKILL_DIFF * 0.02            # 0.30% off miss
UNHITTABLE_TARGET     = 100.0   # combat-real coverage (after boss reductions) to be unhittable


@dataclass
class Profile:
    """Character-level modifiers. Defaults = Prot Paladin (Blood Elf), standard
    Prot tank talent build (all folded into the multipliers below):
      Divine Strength 3/3     -> str_mult 1.15  (+15% strength)
      Toughness 5/5           -> armor_mult 1.10 (+10% item armor)
      Sacred Duty 2/2         -> +8% stamina  (in stam_mult)
      Combat Expertise 3/3    -> +6% stamina (in stam_mult) and +6 expertise
      Holy Shield (kept up)   -> bonus_block_pct 30.0 (+30% block chance)
      Redoubt 3/3             -> block_value_mult 1.30 (+30% block value)
      Imp. Righteous Fury 3/3 -> -6% damage taken  (in dmg_taken_mult)
      Blessing of Sanctuary   -> -3% damage taken  (in dmg_taken_mult)
      Shield of the Templar   -> -3% damage taken  (in dmg_taken_mult)
    Paladins have no str->parry (DK-only) and no always-up self str/agi buff (no
    Horn of Winter), so bonus_strength/agility default to 0. Ardent Defender (low-HP
    damage reduction) is situational and NOT modelled. --raid-buffs adds Kings etc.

    Base HP/stat values are authoritative: player_class_stats[class=2][lvl=80]
    (BaseHP 6934, Str 151, Agi 90, Sta 143) + player_race_stats[race=10 Blood Elf]
    (Str -3, Agi +2, Sta 0) = Str 148, Agi 92, Sta 143, BaseHP 6934."""
    class_base_hp: float = 6934.0    # player_class_stats BaseHP, Paladin level 80
    base_stamina: float = 143.0      # Blood Elf paladin base stamina (class+race)
    base_strength: float = 148.0     # Blood Elf paladin base strength (class+race)
    base_agility: float = 92.0       # Blood Elf paladin base agility (class+race)
    bonus_strength: float = 0.0      # no always-up self str buff (paladin has no Horn of Winter)
    bonus_agility: float = 0.0
    raid_stat_mult: float = 1.0      # Blessing of Kings etc. (--raid-buffs sets 1.10)
    raid_bonus_strength: float = 0.0 # Strength of Earth Totem / Battle Shout / food (--raid-buffs)
    raid_bonus_stamina: float = 0.0  # PW:Fortitude / food / etc. (--raid-buffs)
    hp_per_stam: float = 10.0
    race_health_mult: float = 1.0    # Blood Elf has no health racial (Tauren-only on Horde)
    # Paladin has no presence; these neutral defaults keep the shared armor/stam math
    # inert. Any always-up armor/stam % aura you have can be folded into armor_mult/stam_mult.
    presence_armor_bonus: float = 0.0    # additive to armor_mult (kept for shared compute())
    presence_stam_mult: float = 1.0      # multiplicative
    dmg_taken_mult: float = 0.94 * 0.97 * 0.97   # Imp.RF -6% * Bless.Sanctuary -3% * Shield of Templar -3%
    # Austere Earthsiege Diamond meta: +2% armor from items (spell 55344,
    # MOD_BASE_RESISTANCE_PCT) plus its +32 stam (counted as a normal gem). The +2%
    # multiplies the body-armor pool with Toughness.
    meta_armor_mult: float = 1.02
    stam_mult: float = 1.08 * 1.06    # Sacred Duty +8% * Combat Expertise +6%
    str_mult: float = 1.15            # Divine Strength +15%
    armor_mult: float = 1.10          # Toughness +10% armor from items
    str_to_parry: float = 0.0         # paladin: strength does NOT feed parry (DK-only)
    bonus_dodge_pct: float = 0.0      # paladin Prot has no flat talent dodge
    bonus_def_skill: float = 0.0      # no always-up raw defense-skill buff (no weapon rune)
    bonus_expertise: float = 6.0      # Combat Expertise 3/3
    bonus_hit_pct: float = 0.0        # Draenei would set +1.0 (Heroic Presence)
    race_name: str = "bloodelf"       # for the summary
    race_exp: float = 0.0             # racial expertise (Human sword/mace, Dwarf mace)
    race_exp_subclasses: frozenset = frozenset()   # item subclasses that grant race_exp
    cott_dodge: float = 0.0           # Chill of the Throne: flat -20% dodge in ICC (set 20)
    base_dodge_pct: float = 3.4943    # paladin class base dodge (GetDodgeFromAgility dodge_base[1])
    base_parry_pct: float = 5.0
    base_miss_pct: float = 5.0
    base_block_pct: float = 5.0       # UpdateBlockPercentage base value
    bonus_block_pct: float = 30.0     # Holy Shield (+30% block chance, kept up while tanking)
    block_value_mult: float = 1.30    # Redoubt 3/3 (+30% block value); pct mod in GetShieldBlockValue


# Set-bonus special keys (everything else merges into raw item totals).
SPECIAL_KEYS = {"health_flat", "dodge_pct", "parry_pct", "armor_pct", "stat_pct"}


# --------------------------------------------------------------------------
# Item model
# --------------------------------------------------------------------------
STAT_MAP = {
    7: "stam", 4: "str", 3: "agi",
    12: "def_rating", 13: "dodge_rating", 14: "parry_rating", 15: "block_rating",
    16: "hit_rating", 31: "hit_rating",
    37: "exp_rating", 35: "resil_rating",
    48: "block_value",           # ITEM_MOD_BLOCK_VALUE (flat block value on a few items)
    44: "arpen",                 # armor penetration rating (threat only)
}
CASTER_STATS = {0, 5, 6, 18, 21, 30, 41, 42, 43, 45, 47}

# Paladin tank slots: 1H weapon (mainhand) + shield (offhand) + Libram (relic).
INVTYPE_SLOT = {
    1: "head", 2: "neck", 3: "shoulder", 16: "back",
    5: "chest", 20: "chest", 9: "wrist", 10: "hands",
    6: "waist", 7: "legs", 8: "feet",
    11: "finger", 12: "trinket",
    13: "mainhand", 21: "mainhand",   # one-hand / main-hand 1H weapon
    14: "offhand",                    # shield
    28: "relic",                      # libram
}
PLATE_SLOTS = {"head", "shoulder", "chest", "wrist", "hands", "waist", "legs", "feet"}
DOUBLE_SLOTS = {"finger", "trinket"}
SLOT_ORDER = ["head", "neck", "shoulder", "back", "chest", "wrist", "hands",
              "waist", "legs", "feet", "finger", "trinket", "mainhand", "offhand", "relic"]
PALA_1H_SUBCLASS = {0, 4, 7}        # 1H axe / 1H mace / 1H sword (item subclass, class=2 weapon)
PALA_CLASS_BIT = 1 << (2 - 1)
STAT_KEYS = ["stam", "armor_base", "armor_bonus", "def_rating", "dodge_rating", "parry_rating",
             "block_rating", "block_value", "hit_rating", "exp_rating", "resil_rating",
             "str", "agi", "weapon_dps", "arpen"]
JUNK_RE = re.compile(r"(?i)\b(test|qa|deprecated|\[ph\]|monster|internal|old)\b|^zz|\(old\)|^OLD")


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


PARSE_CACHE_VERSION = 1   # bump to invalidate the parse cache when parse logic / DBCs change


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
            slot = INVTYPE_SLOT.get(invtype)
            if slot is None:
                continue
            if not (allow == -1 or (allow & PALA_CLASS_BIT)):
                continue
            if reqlvl > max_req_level:
                continue
            if not (min_quality <= quality <= max_quality):
                continue
            ilvl = int(f[COL_ILVL])
            if not (min_ilvl <= ilvl <= max_ilvl):
                continue
            if slot == "mainhand":
                if cls != 2 or sub not in PALA_1H_SUBCLASS:   # 1H axe/mace/sword only (shield tank)
                    continue
            elif slot == "offhand":
                if cls != 4 or sub != 6:    # 6 = Shield
                    continue
            elif slot == "relic":
                if cls != 4 or sub != 7:    # 7 = Libram (paladin); excludes idols/totems/sigils
                    continue
            elif slot in PLATE_SLOTS:
                if cls != 4 or sub != 4:
                    continue
            else:
                if cls != 4:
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
                key = STAT_MAP.get(t)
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
            # weapon DPS (threat) for the 1H weapon
            if cls == 2:
                try:
                    dmin, dmax, delay = float(f[COL_DMG_MIN1]), float(f[COL_DMG_MAX1]), int(f[COL_DELAY])
                    if delay > 0:
                        stats["weapon_dps"] = (dmin + dmax) / 2.0 / (delay / 1000.0)
                except ValueError:
                    pass
            # shield base block value (the `block` column) -> block_value stat
            if slot == "offhand":
                try:
                    bv = int(f[COL_BLOCK])
                    if bv:
                        stats["block_value"] = stats.get("block_value", 0.0) + bv
                except ValueError:
                    pass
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
    Waist items gain a prismatic socket (Eternal Belt Buckle).

    Gemming styles (each maps a socket colour -> gem key):
      stam         all stamina (max EH; the default once at/over the block cap)
      match-dodge/parry/block   stam in blue, the matched avoidance gem in yellow/red
                   (keeps the socket bonus)
      block-all / def-all       the block (or stam+def) gem in EVERY socket, sacrificing
                   the blue stam and the socket bonus, to stack avoidance/coverage as hard
                   as possible -- the route an --unhittable build needs when the cap is tight.
    Meta-socket items are also expanded over the meta choice: the armor meta (Austere,
    +2% armor) and the defense meta (Eternal, +21 def) when available."""
    stam = sel.get("stam")
    # style -> function(socket_color) -> gem key.  blue (else) falls through to stam.
    def matched_fill(yk, rk):
        return lambda sc: yk if (sc & SOCKET_YELLOW) else (rk if (sc & SOCKET_RED) else "stam")
    styles = [
        ("stam",        lambda sc: "stam"),
        ("match-dodge", matched_fill("yellow", "red_dodge")),
        ("match-parry", matched_fill("yellow", "red_parry")),
        ("match-block", matched_fill("yellow_block", "red_block")),
        ("block-all",   lambda sc: "yellow_block"),   # block gem everywhere (drop bonus + blue stam)
        ("def-all",     lambda sc: "yellow"),          # stam+def gem everywhere (coverage + crit immunity)
    ]
    meta_opts = [("meta", True)] + ([("meta_def", False)] if sel.get("meta_def") else [])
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
# Character-stat computation
# --------------------------------------------------------------------------
def _avoid(diminishing, cap, k):
    if diminishing <= 0:
        return 0.0
    return diminishing * cap / (diminishing + cap * k)


def compute(totals, prof, extra=None, meta_active=True, meta_armor_active=True):
    extra = extra or {}
    # stat % multiplier: set-bonus %, plus Blessing of Kings etc. (raid_stat_mult)
    stat_pct = (1.0 + extra.get("stat_pct", 0.0) / 100.0) * prof.raid_stat_mult
    # total stats include the authoritative base (class+race) + self/raid buffs, scaled by % auras.
    stam = ((prof.base_stamina + prof.raid_bonus_stamina + totals.get("stam", 0.0))
            * stat_pct * prof.stam_mult * prof.presence_stam_mult)
    # strength: paladins do NOT convert str to parry (str_to_parry defaults 0), but
    # str DOES feed shield block value (GetShieldBlockValue, below). Include raid str.
    strv = ((prof.base_strength + prof.bonus_strength + prof.raid_bonus_strength + totals.get("str", 0.0))
            * prof.str_mult * stat_pct)
    gear_agi = (totals.get("agi", 0.0) + prof.bonus_agility) * stat_pct   # gear agi -> diminishing dodge
    base_agi = prof.base_agility * stat_pct               # base agi -> non-diminishing dodge
    agi = base_agi + gear_agi
    armor_base = totals.get("armor_base", 0.0)    # body/cloak armor (gets the multiplier)
    armor_bonus = totals.get("armor_bonus", 0.0)  # ring/neck/trinket/set bonus armor (flat)

    def_skill_from_rating = totals.get("def_rating", 0.0) / DEF_RATING_PER_SKILL
    raw_def_bonus = prof.bonus_def_skill
    def_skill = BASE_DEF_SKILL + def_skill_from_rating + raw_def_bonus

    crit_red_def   = max(0.0, def_skill - BASE_DEF_SKILL) * DEF_AVOID_PER_SKILL
    crit_red_resil = totals.get("resil_rating", 0.0) / RESIL_RATING_PER_PCT
    crit_reduction = crit_red_def + crit_red_resil

    hit_pct   = totals.get("hit_rating", 0.0) / HIT_RATING_PER_PCT + prof.bonus_hit_pct
    expertise = (totals.get("exp_rating", 0.0) / EXP_RATING_PER_POINT + prof.bonus_expertise
                 + extra.get("exp_flat", 0.0))   # weapon-conditional racial expertise (from evaluate)

    # defense RATING feeds the diminishing avoidance pool; raw defense skill is
    # non-diminishing (StatSystem.cpp).
    def_dim = def_skill_from_rating * DEF_AVOID_PER_SKILL
    def_nondim = raw_def_bonus * DEF_AVOID_PER_SKILL

    # bonus (gear) agi diminishes; base agi is non-diminishing (StatSystem.cpp)
    dodge_dim = totals.get("dodge_rating", 0.0) / DODGE_RATING_PER_PCT + gear_agi * AGI_DODGE_PCT + def_dim
    dodge_nondim = (prof.base_dodge_pct + base_agi * AGI_DODGE_PCT + prof.bonus_dodge_pct
                    + def_nondim + extra.get("dodge_pct", 0.0))
    eff_dodge = dodge_nondim + _avoid(dodge_dim, DODGE_CAP, DR_K)
    eff_dodge = max(0.0, eff_dodge - prof.cott_dodge)   # Chill of the Throne (-20% dodge in ICC)

    parry_rating = totals.get("parry_rating", 0.0) + prof.str_to_parry * strv
    parry_dim = parry_rating / PARRY_RATING_PER_PCT + def_dim
    parry_nondim = prof.base_parry_pct + def_nondim + extra.get("parry_pct", 0.0)
    eff_parry = parry_nondim + _avoid(parry_dim, PARRY_CAP, DR_K)

    eff_miss = prof.base_miss_pct + def_nondim + _avoid(def_dim, MISS_CAP, DR_K)
    avoidance = eff_dodge + eff_parry + eff_miss

    # Block chance (UpdateBlockPercentage): NO diminishing returns. base 5% + all
    # defense skill (rating-derived AND raw) at 0.04%/skill + Holy Shield (bonus_block_pct)
    # + block rating. extra.get("block_pct") carries any set-bonus +block%.
    block_pct = (prof.base_block_pct
                 + max(0.0, def_skill - BASE_DEF_SKILL) * DEF_AVOID_PER_SKILL
                 + prof.bonus_block_pct
                 + totals.get("block_rating", 0.0) / BLOCK_RATING_PER_PCT
                 + extra.get("block_pct", 0.0))
    # Block VALUE (GetShieldBlockValue): (shield base BV + item +BV + Str*0.5 - 10) * Redoubt.
    block_value = max(0.0, (totals.get("block_value", 0.0) + 0.5 * strv - 10.0) * prof.block_value_mult)

    # "Unhittable" coverage vs a level-83 boss: the roll subtracts the skill bonus from
    # each of dodge/parry/block and a smaller amount from miss (see constants). When the
    # post-reduction sum reaches 100% the combat table is full -> no unblocked hit lands.
    ctc = (max(0.0, eff_miss - MISS_SKILL_REDUCTION)
           + max(0.0, eff_dodge - AVOID_SKILL_REDUCTION)
           + max(0.0, eff_parry - AVOID_SKILL_REDUCTION)
           + max(0.0, block_pct - AVOID_SKILL_REDUCTION))

    # Char-sheet (PRE-DR) values: StatSystem.cpp shows diminishing + non-diminishing
    # WITHOUT the DR formula applied. The combat-real values above are post-DR.
    dodge_predr = dodge_nondim + dodge_dim
    parry_predr = parry_nondim + parry_dim
    miss_predr = prof.base_miss_pct + def_nondim + def_dim

    # health from stamina: first 20 stam = 1 HP each, the rest 10 (so 10*stam-180)
    hp_from_stam = max(0.0, stam * prof.hp_per_stam - 180.0)
    hp = (prof.class_base_hp + hp_from_stam + extra.get("health_flat", 0.0)) * prof.race_health_mult
    # Toughness (+10%) and the Austere meta (+2%) are MOD_BASE_RESISTANCE_PCT -> stack
    # MULTIPLICATIVELY (AddPct on a running multiplier in ApplyStatPctModifier) and
    # only multiply BASE_VALUE (body/cloak/shield armor). Bonus armor and agi armor are
    # added flat afterwards; MOD_RESISTANCE_PCT (armor_pct) is the final TOTAL_PCT.
    base_pct = prof.armor_mult * (1.0 + prof.presence_armor_bonus) * (prof.meta_armor_mult if meta_armor_active else 1.0)
    armor_eff = (armor_base * base_pct + agi * AGI_ARMOR + armor_bonus) * (1.0 + extra.get("armor_pct", 0.0) / 100.0)
    mitigation = armor_eff / (armor_eff + ARMOR_K)
    eh = hp / ((1.0 - mitigation) * prof.dmg_taken_mult)

    # Threat proxy (mostly for the weapon slot, the tank's threat anchor): paladin threat
    # scales with weapon damage and attack power, plus expertise/hit to land and arpen.
    attack_power = 2.0 * strv
    threat = (totals.get("weapon_dps", 0.0) * 14.0 + attack_power
              + 2.0 * (totals.get("exp_rating", 0.0) + totals.get("hit_rating", 0.0))
              + totals.get("arpen", 0.0))

    return dict(hp=hp, armor=armor_eff, mitigation=mitigation, eh=eh,
                def_skill=def_skill, crit_reduction=crit_reduction,
                crit_red_def=crit_red_def, crit_red_resil=crit_red_resil,
                hit_pct=hit_pct, expertise=expertise, threat=threat,
                weapon_dps=totals.get("weapon_dps", 0.0),
                dodge=eff_dodge, parry=eff_parry, miss=eff_miss, avoidance=avoidance,
                block=block_pct, block_gear=block_pct - prof.bonus_block_pct,
                block_hs=prof.bonus_block_pct, block_value=block_value, ctc=ctc,
                dodge_predr=dodge_predr, parry_predr=parry_predr, miss_predr=miss_predr)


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
    return compute(totals, prof, extra, meta_active=meta_active, meta_armor_active=meta_armor_active), desc


def set_piece_counts(loadout):
    counts = {}
    for it in loadout.values():
        if it and it.itemset:
            counts[it.itemset] = counts.get(it.itemset, 0) + 1
    return counts


def score(loadout, prof, cfg, setdata, static=None, item_totals=None):
    c, _ = evaluate(loadout, prof, setdata, static, item_totals=item_totals)
    eh = c["eh"]
    # survival = EH boosted by a combined mitigation proxy: full avoidance (dodge+parry+
    # miss) at avoid_weight + block chance at the lower block_weight (a block only mitigates
    # block_value, not the whole hit, so it is worth a fraction of a full avoid).
    if cfg.objective == "survival":
        denom = 1.0 - (cfg.avoid_weight * c["avoidance"] + cfg.block_weight * c["block"]) / 100.0
        obj = eh / max(denom, 0.05)
    else:
        obj = eh
    # threat is a secondary objective (mainly the weapon): its variation is dominated
    # by weapon DPS, so it steers the weapon choice toward a real tank weapon without
    # overriding EHP on armor slots.
    obj *= (1.0 + cfg.threat_weight * c["threat"] / 8000.0)
    penalty = 1.0
    # Crit-immunity is a HARD constraint (not allowed to be crit). Any crittable
    # loadout is driven far below any uncrittable one; a small gradient (rising as
    # crit reduction approaches the cap) lets the search climb to feasibility.
    if c["crit_reduction"] < CRIT_TO_REMOVE - 1e-9:
        penalty *= 0.001 + 0.03 * (c["crit_reduction"] / CRIT_TO_REMOVE)
    # Hit minimum: HARD floor (tank threat needs hit to land; steep but less
    # catastrophic than being crittable). Over-cap hit is tolerated (unpenalised).
    if c["hit_pct"] < cfg.hit_target:
        short = (cfg.hit_target - c["hit_pct"]) / max(cfg.hit_target, 1e-6)
        penalty *= max(0.2, 0.7 * (1.0 - short))
    # Expertise: SOFT goal (26 = boss dodge soft-cap), not a hard requirement -
    # a mild nudge toward the target that breaks ties among survival-similar builds
    # but never trades away real EH; no reward for exceeding it.
    if c["expertise"] < cfg.expertise_target:
        short = (cfg.expertise_target - c["expertise"]) / max(cfg.expertise_target, 1e-6)
        penalty *= (1.0 - 0.10 * short)
    # Unhittable / block cap: when requested it is a HARD constraint. Below the cap the
    # score is dominated by coverage (a steep power of progress-toward-the-cap), so the
    # search keeps trading EH for avoidance/block until it crosses -- without this the
    # hill-climb stalls a few % short, since any single EH->avoidance swap loses more EH
    # than the gentle gradient returned. EH still ranks builds of equal coverage (it stays
    # a multiplier), so once at the cap (penalty 1.0) EH is maximised among capped builds.
    if cfg.require_unhittable and c["ctc"] < cfg.unhittable_target - 1e-9:
        frac = max(0.0, c["ctc"] / cfg.unhittable_target)     # 0..1 progress toward the target
        penalty *= frac ** 6
    if cfg.require_sets:
        counts = set_piece_counts(loadout)
        for sid, need in cfg.require_sets.items():
            have = counts.get(sid, 0)
            if have < need:
                penalty *= max(0.05, 1.0 - 0.4 * (need - have))
    return obj * max(penalty, 0.001)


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
    vecs = [(it, tuple(it.get(k) for k in STAT_KEYS)) for it in items]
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


def _proxy(it):
    # block_rating is avoidance-grade for a paladin (and the key to the block cap), so it
    # is weighted like dodge/parry; without it block-only items (e.g. Lavanthor's Talisman)
    # score 0 here and get dropped when a slot pool exceeds --pool-cap.
    return (it.get("stam") * 10 + (it.get("armor_base") + it.get("armor_bonus")) * 0.5
            + (it.get("dodge_rating") + it.get("parry_rating") + it.get("block_rating")) * 8
            + it.get("def_rating") * 6 + it.get("resil_rating") * 3 + it.get("block_value") * 0.3
            + (it.get("hit_rating") + it.get("exp_rating")) * 4 + it.get("str") * 2)


def build_pools(items, cfg, setdata, keep_entries=frozenset()):
    # keep_entries (set bonuses + --lock'd items) are never pruned or capped out.
    set_items = ({e for s in setdata.values() for e in s["items"]} if setdata else set()) | set(keep_entries)
    pools = {s: [] for s in SLOT_ORDER}
    for it in items:
        pools[it.slot].append(it)
    # Librams carry no static tank stats unless an equip proc grants survival rating
    # (most just buff Holy Light / Exorcism etc., which a Prot tank never benefits from).
    # Drop the zero-stat ones so the slot is left empty and the report tells you to pick a
    # libram by effect, instead of confidently naming a useless one (e.g. Libram of Radiance).
    pools["relic"] = [it for it in pools["relic"] if _proxy(it) > 0 or it.entry in keep_entries]
    for s in SLOT_ORDER:
        pools[s] = pareto_prune(pools[s], set_items, within_entry_only=(s in DOUBLE_SLOTS))
        if len(pools[s]) > cfg.pool_cap:
            protected = [it for it in pools[s] if it.entry in keep_entries]
            rest = sorted((it for it in pools[s] if it.entry not in keep_entries),
                          key=_proxy, reverse=True)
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


def optimize(pools, prof, cfg, setdata, seed, static=None, locks=None):
    import random
    rng = random.Random(seed) if seed else None
    locks = locks or {}      # slot -> [locked entry, ...]; a locked slot/index is pinned to that item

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

    loadout = {}
    for s in SLOT_ORDER:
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
        for s in SLOT_ORDER:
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
        best_lo, best_sc = None, -1.0
        for r in range(restarts):
            lo, sc = optimize(fpools, prof, cfg, setdata, seed=r, static=static, locks=_MP["locks"])
            if sc > best_sc:
                best_sc, best_lo = sc, lo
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
# Reporting
# --------------------------------------------------------------------------
def report(loadout, prof, cfg, setdata, phase_label=None, static=None, static_note=None,
           enchant_choice=None, alternates=None):
    c, bonuses = evaluate(loadout, prof, setdata, static)
    print("=" * 84)
    title = " Protection Paladin Tank - Optimized Loadout  (ChromieCraft / WotLK 3.3.5a)"
    un_tag = ""
    if cfg.require_unhittable:
        un_tag = "  [UNHITTABLE]" if cfg.unhittable_target >= UNHITTABLE_TARGET - 1e-6 else f"  [COVERAGE>={cfg.unhittable_target:g}%]"
    print(title if not phase_label else f" Prot Paladin Tank BiS - {phase_label}" + un_tag)
    print("=" * 84)
    if static_note:
        print(f" Professions + food: {static_note}")
    if enchant_choice:
        print(" Enchants (optimized per slot):")
        for s in SLOT_ORDER:
            if s in enchant_choice:
                print(f"   {s:<9}{enchant_choice[s]}")
    print(f" {prof.race_name.capitalize()} profile: BaseHP {prof.class_base_hp:.0f}, base stam {prof.base_stamina:.0f}/str {prof.base_strength:.0f}/agi {prof.base_agility:.0f}, "
          f"hp x{prof.race_health_mult:g}")
    _rb = []
    if prof.bonus_hit_pct: _rb.append(f"+{prof.bonus_hit_pct:g}% hit")
    if prof.race_exp:
        _mh = loadout.get("mainhand")
        _rb.append(f"+{prof.race_exp:g} expertise (weapon matches)" if (_mh and _mh.subclass in prof.race_exp_subclasses)
                   else "expertise racial (no matching weapon equipped)")
    if _rb:
        print(f"   Race benefits ({prof.race_name.capitalize()}): {', '.join(_rb)}")
    print(f"   stam x{prof.stam_mult:.3f}, str x{prof.str_mult:.3f}, body-armor x{prof.armor_mult * (1.0 + prof.presence_armor_bonus) * prof.meta_armor_mult:.2f}, "
          f"dmg taken x{prof.dmg_taken_mult:.3f}")
    print(f"   +{prof.bonus_block_pct:g}% block (Holy Shield), block-value x{prof.block_value_mult:g} (Redoubt), "
          f"+{prof.bonus_expertise:g} expertise")
    print(f"{'Slot':<9}{'Item':<32}{'iLvl':>4} {'Stam':>5}{'Armor':>6}{'Def':>4}{'Dge':>4}{'Pry':>4}{'Blk':>4}{'Hit':>4}{'Exp':>4}{'Res':>4}{'Str':>4}")
    print("-" * 84)
    for s in SLOT_ORDER:
        keys = [(s, 0), (s, 1)] if s in DOUBLE_SLOTS else [(s, 0)]
        for key in keys:
            it = loadout.get(key)
            if not it:
                print(f"{s:<9}{'(none)':<32}")
                continue
            g = it.get
            print(f"{s:<9}{it.name[:31]:<32}{it.ilvl:>4} "
                  f"{int(g('stam')):>5}{int(g('armor_base') + g('armor_bonus')):>6}{int(g('def_rating')):>4}"
                  f"{int(g('dodge_rating')):>4}{int(g('parry_rating')):>4}{int(g('block_rating')):>4}"
                  f"{int(g('hit_rating')):>4}{int(g('exp_rating')):>4}{int(g('resil_rating')):>4}{int(g('str')):>4}")
    print("-" * 84)

    def ok(b):
        return "OK " if b else "MISS"
    print("\nCONSTRAINTS")
    print(f"  Hit         {c['hit_pct']:6.2f}%   (min {cfg.hit_target:.2f}%)        [{ok(c['hit_pct'] >= cfg.hit_target)}]")
    print(f"  Expertise   {c['expertise']:6.2f}    (goal {cfg.expertise_target:.0f}, soft)      [{'OK  ' if c['expertise'] >= cfg.expertise_target else 'soft'}]")
    print(f"  Crit immune {c['crit_reduction']:6.2f}%   (need {CRIT_TO_REMOVE:.1f}%: def {c['crit_red_def']:.2f} + resil {c['crit_red_resil']:.2f})  [{ok(c['crit_reduction'] >= CRIT_TO_REMOVE)}]")
    print(f"              defense skill = {c['def_skill']:.0f}  (540 = uncrittable by defense alone)")

    _cott = " (incl. Chill of the Throne -%g%% dodge)" % prof.cott_dodge if prof.cott_dodge else ""
    print(f"\nAVOIDANCE (dodge/parry/miss post-DR; block has no DR; Holy Shield shown separately){_cott}")
    _hs = c['block_hs']
    _btxt = f"{c['block_gear']:6.2f}%" + (f" (+{_hs:.0f}% Holy Shield)" if _hs else " (no Holy Shield)")
    print(f"  Dodge {c['dodge']:6.2f}%   Parry {c['parry']:6.2f}%   Miss {c['miss']:6.2f}%   Block {_btxt}")
    if prof.cott_dodge:
        print(f"  (Chill of the Throne ICC debuff: -{prof.cott_dodge:g}% dodge already subtracted from the Dodge above)")
    print(f"  char sheet (PRE-DR): Dodge {c['dodge_predr']:6.2f}%   Parry {c['parry_predr']:6.2f}%   Miss {c['miss_predr']:6.2f}%")
    print(f"  (parry DR cap {PARRY_CAP:.1f} < dodge cap {DODGE_CAP:.1f}, so optimal dodge > parry by design)")

    # Unhittable / block cap (boss combat table). char-sheet target = 100 + boss reductions.
    char_target = UNHITTABLE_TARGET + MISS_SKILL_REDUCTION + 3 * AVOID_SKILL_REDUCTION
    char_sum = c['miss'] + c['dodge'] + c['parry'] + c['block']
    target = cfg.unhittable_target if cfg.require_unhittable else UNHITTABLE_TARGET
    un = c['ctc'] >= UNHITTABLE_TARGET - 1e-6                 # fully block-capped
    hit_target = c['ctc'] >= target - 1e-6                   # reached the REQUESTED coverage
    tgt_note = "" if target >= UNHITTABLE_TARGET - 1e-6 else f" (requested target {target:.1f}%)"
    print("\nUNHITTABLE / BLOCK CAP (vs level-83 boss combat table)")
    _capnote = "incl. Holy Shield" if c['block_hs'] else "gear only, no Holy Shield"
    print(f"  miss+dodge+parry+block (char, {_capnote}) = {char_sum:6.2f}%   (need {char_target:.2f}% to block-cap)")
    print(f"  combat-table coverage (after boss skill reduction) = {c['ctc']:6.2f}%   "
          f"(100% = unhittable{tgt_note})  [{'UNHITTABLE' if un else ('target met' if hit_target else 'not block-capped')}]")
    if not hit_target:
        print(f"  short by {target - c['ctc']:.2f}% coverage -> ~{(target - c['ctc']) * BLOCK_RATING_PER_PCT:.0f} more block rating (or dodge/parry/def) needed")

    print("\nSURVIVAL")
    print(f"  Health        {c['hp']:>10,.0f}")
    print(f"  Armor         {c['armor']:>10,.0f}   ({c['mitigation']*100:5.2f}% physical mitigation vs lvl {BOSS_LEVEL})")
    print(f"  Block value   {c['block_value']:>10,.0f}   (flat reduction on every blocked hit)")
    print(f"  Effective HP  {c['eh']:>10,.0f}   (HP x armor x dmg-taken)")
    if cfg.objective == "survival":
        denom = 1.0 - (cfg.avoid_weight * c['avoidance'] + cfg.block_weight * c['block']) / 100.0
        surv = c['eh'] / max(denom, 0.05)
        print(f"  Survival score{surv:>10,.0f}   (EH boosted by avoidance@{cfg.avoid_weight:g} + block@{cfg.block_weight:g})")

    if setdata:
        counts = set_piece_counts(loadout)
        worn = {sid: n for sid, n in counts.items() if sid in setdata and n >= 2}
        if worn:
            print("\nSET BONUSES (stat bonuses applied above; [ability]=proc, not scored)")
            for sid, n in sorted(worn.items()):
                for thresh, stats, d in sorted(setdata[sid]["tiers"], key=lambda t: t[0]):
                    tag = " ".join(f"{k}+{int(v)}" for k, v in stats.items()) if stats else "(ability)"
                    mark = "ON " if n >= thresh else f"+{thresh - n}pc"
                    print(f"  [{mark}] set {sid} {thresh}pc: {tag:<28}[{d}]")
        else:
            print("\nSET BONUSES: none active (individual items outscored completing a set;"
                  "\n  tier proc bonuses are not scored - use --require-set SID:N to force one)")

    gemmed = [(s, it) for s in SLOT_ORDER for it in
              ([loadout.get((s, 0)), loadout.get((s, 1))] if s in DOUBLE_SLOTS else [loadout.get((s, 0))])
              if it and it.gem_note]
    if gemmed:
        print("\nGEMS (sockets matched for socket bonus where worthwhile)")
        for s, it in gemmed:
            print(f"  {s:<9}{it.name[:30]:<31} {it.gem_note}")
        worn = [it for it in loadout.values() if it]
        red, blue = sum(it.gem_red for it in worn), sum(it.gem_blue for it in worn)
        if any(it.has_meta for it in worn):
            ok = red >= 1 and blue >= 2
            armor_meta = any(it.meta_armor for it in worn)
            meta_desc = ("Austere Earthsiege Diamond -> +32 stam +2% armor" if armor_meta
                         else "Eternal Earthsiege Diamond -> +21 defense rating")
            print(f"  Meta: {meta_desc.split(' ->')[0]} {'ACTIVE' if ok else 'INACTIVE'} "
                  f"({red} red, {blue} blue gems; needs >=1 red + >=2 blue) ->{meta_desc.split(' ->')[1]}")

    proced = [(s, it) for s in SLOT_ORDER for it in
              ([loadout.get((s, 0)), loadout.get((s, 1))] if s in DOUBLE_SLOTS else [loadout.get((s, 0))])
              if it and it.proc_notes]
    if proced:
        print("\nPROCS / USE EFFECTS (stat procs averaged into stats above; others informational)")
        for s, it in proced:
            print(f"  {s:<9}{it.name[:30]:<31} {', '.join(dict.fromkeys(it.proc_notes))}")

    if not loadout.get(("relic", 0)):
        print("\nLIBRAM: no libram with static tank stats was chosen; pick by effect, e.g. Libram of")
        print("  Obstruction (+block value on Holy Shield/Sacred Shield) or the threat librams.")
    if not feasible(c, cfg):
        print("\n*** WARNING: not all minimums met with the available item pool. ***")

    if alternates:
        print("\nALTERNATES (per-slot ranking with other slots fixed; % of BiS combined survival)")
        print("  - if a not-quite-BiS item drops, anything in this list is a meaningful pickup.")
        for s in SLOT_ORDER:
            keys = [(s, 0), (s, 1)] if s in DOUBLE_SLOTS else [(s, 0)]
            for k in keys:
                rows = alternates.get(k) or []
                if not rows:
                    continue
                top = rows[0][0] or 1.0
                tag = f"{s}[{k[1]}]" if s in DOUBLE_SLOTS else s
                for i, (sc, it) in enumerate(rows):
                    pct = sc / top * 100.0
                    mark = "  BiS " if i == 0 else f"  -{(100 - pct):4.1f}%"
                    print(f"  {tag:<10}{mark}  {it.name[:38]:<39} iL{it.ilvl}")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
@dataclass
class Config:
    hit_target: float
    expertise_target: float
    avoid_weight: float
    objective: str
    pool_cap: int
    threat_weight: float = 0.5
    block_weight: float = 0.25       # block chance's weight in the survival objective (partial mitigation)
    require_unhittable: bool = False  # --unhittable: make a coverage target a hard constraint
    unhittable_target: float = 100.0  # required combat-table coverage % (100 = fully unhittable)
    require_sets: dict = field(default_factory=dict)


def main():
    ap = argparse.ArgumentParser(description="Protection Paladin tank gear optimizer (WotLK 3.3.5a)")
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
    ap.add_argument("--block-weight", type=float, default=0.25,
                    help="how much block chance counts in the survival objective (a block only "
                         "mitigates block value, so it is worth a fraction of a full avoid; default 0.25)")
    ap.add_argument("--unhittable", action="store_true",
                    help="require the block cap: miss+dodge+parry+block must fill the level-83 boss "
                         "combat table (no swing ever lands as a full, unblocked hit). HARD constraint.")
    ap.add_argument("--unhittable-target", type=float, default=None, metavar="PCT",
                    help="require a specific combat-table coverage %% instead of full 100 (implies "
                         "--unhittable); a looser/partial cap. Coverage already includes Holy Shield "
                         "(+30%%), so do NOT subtract it from the target. For the cap WITHOUT Holy "
                         "Shield use --unhittable --bonus-block-pct 0.")
    ap.add_argument("--cott", action="store_true",
                    help="apply Chill of the Throne: the ICC -20%% dodge debuff (default on for ICC content)")
    ap.add_argument("--restarts", type=int, default=40,
                    help="random restarts of the gear search per profession combo; higher = more "
                         "thorough but slower (the search is greedy hill-climbing, so multiple "
                         "restarts escape local optima; raise it if --unhittable falls just short). default 40")
    ap.add_argument("--jobs", type=int, default=min(6, os.cpu_count() or 1),
                    help="worker processes for the profession/food sweep (default 6, capped at CPU count); 1 = serial")
    ap.add_argument("--pool-cap", type=int, default=60)
    ap.add_argument("--no-sets", action="store_true", help="ignore set bonuses (and gems)")
    ap.add_argument("--require-set", action="append", default=[], metavar="SID:N",
                    help="force at least N pieces of set SID (e.g. 816:4); repeatable")
    ap.add_argument("--lock", action="append", default=[], metavar="NAME",
                    help="lock a specific item into its slot by name (repeatable) and itemize the "
                         "rest around it; force-included past phase gating. e.g. --lock 'Aegis of Ulduar'")
    ap.add_argument("--alternates", type=int, default=3, metavar="N",
                    help="show the top-N candidates per slot (BiS + next-best alternates) so a "
                         "drop that's almost-BiS is recognised; 0 to disable (default 3)")
    ap.add_argument("--compare", action="append", nargs=2, default=[], metavar=("A", "B"),
                    help="head-to-head compare two same-slot items in the BiS build context "
                         "(every other slot held at BiS); both force-included past the phase "
                         "gate. Repeatable. e.g. --compare 'Aegis of Ulduar' 'Wall of Terror'")
    ap.add_argument("--no-gems", action="store_true", help="do not gem sockets")
    ap.add_argument("--jc-gems", action="store_true", help="allow Jewelcrafting Dragon's Eye gems (trial+)")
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
    # race base stats (class+race), from player_class_stats[class=2] + player_race_stats.
    # str, agi, sta (BaseHP 6934 is class-only). Blood Elf is the default (Horde parity).
    # str, agi, sta, hit%, expertise, expertise weapon subclasses (4/5=1H/2H mace,
    # 7/8=1H/2H sword). Human sword+mace, Dwarf mace, Draenei +1% hit; Blood Elf none.
    RACES = {"bloodelf": (148.0, 92.0, 143.0, 0.0, 0.0, frozenset()),
             "human": (151.0, 90.0, 143.0, 0.0, 3.0, frozenset({4, 5, 7, 8})),
             "dwarf": (156.0, 86.0, 144.0, 0.0, 3.0, frozenset({4, 5})),
             "draenei": (152.0, 87.0, 143.0, 1.0, 0.0, frozenset())}
    ap.add_argument("--race", choices=list(RACES), default="bloodelf",
                    help="paladin race: base str/agi/sta + racials (Draenei +1%% hit, Human sword/mace "
                         "& Dwarf mace expertise). Default bloodelf.")
    # profile knobs (authoritative base stats default to Blood Elf paladin lvl 80)
    ap.add_argument("--class-base-hp", type=float, default=Profile.class_base_hp)
    ap.add_argument("--base-stamina", type=float, default=None, help="override race base stamina")
    ap.add_argument("--base-strength", type=float, default=None, help="override race base strength")
    ap.add_argument("--base-agility", type=float, default=None, help="override race base agility")
    ap.add_argument("--stam-mult", type=float, default=Profile.stam_mult,
                    help="stamina %% auras (default Sacred Duty 8%% * Combat Expertise 6%%)")
    ap.add_argument("--armor-mult", type=float, default=Profile.armor_mult, help="Toughness etc. (default 1.10)")
    ap.add_argument("--str-mult", type=float, default=Profile.str_mult, help="Divine Strength etc. (default 1.15)")
    ap.add_argument("--dmg-taken-mult", type=float, default=Profile.dmg_taken_mult,
                    help="all-damage-taken multiplier (default ImpRF 6%% * Sanctuary 3%% * Templar 3%% = 0.884)")
    ap.add_argument("--bonus-block-pct", type=float, default=Profile.bonus_block_pct,
                    help="flat +block%% always up (default 30 = Holy Shield; 0 if you don't keep it up)")
    ap.add_argument("--block-value-mult", type=float, default=Profile.block_value_mult,
                    help="block-value multiplier (default 1.30 = Redoubt 3/3)")
    ap.add_argument("--race-health-mult", type=float, default=Profile.race_health_mult)
    ap.add_argument("--bonus-dodge-pct", type=float, default=Profile.bonus_dodge_pct)
    ap.add_argument("--bonus-def-skill", type=float, default=Profile.bonus_def_skill)
    ap.add_argument("--bonus-expertise", type=float, default=Profile.bonus_expertise)
    ap.add_argument("--bonus-hit-pct", type=float, default=None,
                    help="flat +hit%% (default 0; Draenei race implies +1.0)")
    ap.add_argument("--raid-buffs", action="store_true",
                    help="add Blessing of Kings (+10%% stats) + Strength totem/shout + food (matches raid-buffed sheet)")
    args = ap.parse_args()

    rstr, ragi, rsta, rhit, rexp, rexpsub = RACES[args.race]
    base_str = args.base_strength if args.base_strength is not None else rstr
    base_agi = args.base_agility if args.base_agility is not None else ragi
    base_sta = args.base_stamina if args.base_stamina is not None else rsta
    bonus_hit = args.bonus_hit_pct if args.bonus_hit_pct is not None else rhit
    raid_mult = 1.10 if args.raid_buffs else 1.0          # Blessing of Kings
    raid_str = 178.0 if args.raid_buffs else 0.0          # Strength of Earth Totem / Battle Shout
    raid_stam = 0.0                                       # food is now an optimized choice (run() sweeps ENCH.FOODS)
    prof = Profile(class_base_hp=args.class_base_hp, base_stamina=base_sta,
                   base_strength=base_str, base_agility=base_agi,
                   raid_stat_mult=raid_mult, raid_bonus_strength=raid_str, raid_bonus_stamina=raid_stam,
                   stam_mult=args.stam_mult, armor_mult=args.armor_mult, str_mult=args.str_mult,
                   dmg_taken_mult=args.dmg_taken_mult, race_health_mult=args.race_health_mult,
                   bonus_block_pct=args.bonus_block_pct, block_value_mult=args.block_value_mult,
                   bonus_dodge_pct=args.bonus_dodge_pct, bonus_def_skill=args.bonus_def_skill,
                   bonus_expertise=args.bonus_expertise, bonus_hit_pct=bonus_hit,
                   cott_dodge=(20.0 if args.cott else 0.0),
                   race_name=args.race, race_exp=rexp, race_exp_subclasses=rexpsub)
    require_sets = {}
    for spec in args.require_set:
        sid, _, n = spec.partition(":")
        require_sets[int(sid)] = int(n) if n else 2
    # --unhittable-target sets a custom coverage and implies the constraint; --unhittable = 100%.
    require_unhittable = args.unhittable or args.unhittable_target is not None
    unhittable_target = args.unhittable_target if args.unhittable_target is not None else 100.0
    cfg = Config(hit_target=args.hit_pct, expertise_target=args.expertise,
                 avoid_weight=args.avoid_weight, objective=args.objective,
                 pool_cap=args.pool_cap, threat_weight=args.threat_weight,
                 block_weight=args.block_weight, require_unhittable=require_unhittable,
                 unhittable_target=unhittable_target, require_sets=require_sets)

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
            gems_all = _cached_parse(args.sql, "gems_pala", (),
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
        args.sql, "items_pala",
        (args.min_quality, args.max_quality, args.max_req_level, args.min_ilvl, args.max_ilvl),
        lambda: parse_items(args.sql, args.min_quality, args.max_quality, args.max_req_level,
                            args.min_ilvl, args.max_ilvl))
    print(f"  {len(base_items)} paladin-equippable candidate items", file=sys.stderr)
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
            sys.exit(f"--lock: no paladin-equippable item matches '{name}'")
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
                sys.exit(f"--compare: no paladin-equippable item matches '{nm}'")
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
                if (mask >> b) & 1 and b in INVTYPE_SLOT:
                    _recipes.append((INVTYPE_SLOT[b], ename, est, skill))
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
        items = [it for it in base_items
                 if (not gate) or it.entry in locked_entries or it.entry in compare_force
                 or (phase_map.get(it.entry, 99) <= pnum and it.entry not in excl)]
        if args.no_pvp:   # drop resilience (PvP) gear, but never a --lock'd / --compare'd item
            items = [it for it in items if it.get("resil_rating") == 0
                     or it.entry in locked_entries or it.entry in compare_force]
        gem_stam = ENCH.REGULAR_STAM_GEM
        if gems_all and not args.no_gems:
            sel = select_tank_gems(gems_all, allow_cuttable_epics=(pnum >= 3), allow_jc=(args.jc_gems and pnum >= 3))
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
        # --compare: head-to-head pair report(s) using the BiS context just built
        for a, b in compare_pairs:
            res = head_to_head(a, b, lo, _MP["pools"], prof, cfg, setdata or {}, static)
            if not res or not res["a"] or not res["b"]:
                print(f"\n*** COMPARE skipped ('{a.name}' vs '{b.name}'): slot/loadout mismatch ***")
                continue
            sa, ca, ia, _ = res["a"]; sb, cb, ib, _ = res["b"]
            print(f"\n=== COMPARE  (slot: {res['slot']}) ===")
            keys = [("Item level", "ilvl", lambda it, c: it.ilvl),
                    ("Stamina",    "stam", lambda it, c: int(it.get("stam"))),
                    ("Armor",      "armor", lambda it, c: int(it.get("armor_base") + it.get("armor_bonus"))),
                    ("Def rating", "def_rating", lambda it, c: int(it.get("def_rating"))),
                    ("Dodge rating","dodge_rating", lambda it, c: int(it.get("dodge_rating"))),
                    ("Parry rating","parry_rating", lambda it, c: int(it.get("parry_rating"))),
                    ("Hit rating", "hit_rating", lambda it, c: int(it.get("hit_rating"))),
                    ("Exp rating", "exp_rating", lambda it, c: int(it.get("exp_rating"))),
                    ("Strength",   "str", lambda it, c: int(it.get("str"))),
                    ("Agility",    "agi", lambda it, c: int(it.get("agi")))]
            print(f"  {'Stat':<14}{ia.name[:30]:<31}{ib.name[:30]:<31}")
            for label_, _, fn in keys:
                print(f"  {label_:<14}{fn(ia, ca):<31}{fn(ib, cb):<31}")
            print(f"  {'Hit %':<14}{ca['hit_pct']:<31.2f}{cb['hit_pct']:<31.2f}")
            print(f"  {'Expertise':<14}{ca['expertise']:<31.2f}{cb['expertise']:<31.2f}")
            print(f"  {'Crit immune':<14}{ca['crit_reduction']:<31.2f}{cb['crit_reduction']:<31.2f}")
            print(f"  {'Avoidance %':<14}{ca['avoidance']:<31.2f}{cb['avoidance']:<31.2f}")
            print(f"  {'Effective HP':<14}{int(ca['eh']):<31,}{int(cb['eh']):<31,}")
            obj_a = ca['eh'] / (1.0 - cfg.avoid_weight * ca['avoidance'] / 100.0)
            obj_b = cb['eh'] / (1.0 - cfg.avoid_weight * cb['avoidance'] / 100.0)
            print(f"  {'EH/(1-avoid)':<14}{int(obj_a):<31,}{int(obj_b):<31,}")
            print(f"  {'Score (full)':<14}{int(sa):<31,}{int(sb):<31,}")
            winner = "A" if sa > sb else ("B" if sb > sa else "tie")
            gap = abs(sa - sb) / max(sa, sb) * 100
            tag = (f"{ia.name} is better by {gap:.2f}% (score)" if winner == "A"
                   else f"{ib.name} is better by {gap:.2f}% (score)" if winner == "B"
                   else "tie")
            print(f"  Verdict: {tag}")
        if ph == "trial" and gate:
            print("  NOTE: Trial-of-Crusader loot is script/chest-driven and not in the static DB,")
            print("        so trial gear ~= Ulduar gear here; the trial gain modeled is epic gems.")
        print()


if __name__ == "__main__":
    main()
