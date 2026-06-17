#!/usr/bin/env python3
"""Blood DK tank gear optimizer for ChromieCraft (WotLK 3.3.5a).

Reads item_template.sql and picks one item per slot to:
  1. meet hit-rating, expertise (dodge soft-cap) and crit-immunity minimums
     (hard constraints; crit-immunity may be reached with defense AND resilience),
  2. balance dodge and parry through the server's real diminishing-returns
     formula (over-stacking one is wasted and is penalised automatically),
  3. maximise effective health (a function of HP and armor) once the
     minimums are satisfied.

Set bonuses (2pc/4pc/...) are read from the client ItemSet.dbc + Spell.dbc via
tools/wow_dbc.py; stat-bearing bonuses are applied to the optimization, non-stat
bonuses (ability modifiers) are reported but not scored.

Combat mechanics taken from the server source / client DBCs, not memory:
  - DR caps / formula:  src/server/game/Entities/Unit/StatSystem.cpp
  - rating coefficients: gtcombatratings_dbc.sql x gtoctclasscombatratingscalar_dbc.sql
    (class = Death Knight, level 80; class scalar = 1.0)
Talent/presence/racial/enchant modifiers (stamina %, armor %, etc.) are exposed
as Profile knobs; defaults below are set for a Tauren Blood DK in Frost Presence
with the build the user specified (see --help to override).

This module holds only DK-specific code; the shared machinery (parsing, scoring,
the optimizer, the per-phase driver) lives in tank_core.
"""

import json as _json
from dataclasses import dataclass, field

import tank_core
from tank_core import *           # noqa: F401,F403  (shared machinery)
from tank_core import (Item, ClassModel, _MP, _avoid, _cached_parse, _delta_totals,
                       _gem_color, _split_tuple, sum_totals, active_set_bonuses,
                       evaluate, feasible, set_piece_counts, DOUBLE_SLOTS,
                       CRIT_TO_REMOVE, SOCKET_META, SOCKET_RED, SOCKET_YELLOW,
                       SOCKET_BLUE, SOCKET_PRISMATIC, SPECIAL_KEYS, CASTER_STATS,
                       SKILL_PROF, JUNK_RE)

# --------------------------------------------------------------------------
# Combat mechanics (exact, from server source / DBC)  --  DK, level 80
# --------------------------------------------------------------------------
LEVEL = 80
BOSS_LEVEL = 83

# Rating -> stat coefficients (rating points per unit), level 80, DK.
DEF_RATING_PER_SKILL   = 4.9185     # defense rating per +1 defense skill
DODGE_RATING_PER_PCT   = 45.2502    # dodge rating per +1% dodge (pre-DR)
PARRY_RATING_PER_PCT   = 45.2502    # parry rating per +1% parry (pre-DR)
HIT_RATING_PER_PCT     = 32.79      # hit rating per +1% melee hit
EXP_RATING_PER_POINT   = 8.1975     # expertise rating per +1 expertise
RESIL_RATING_PER_PCT   = 94.2712    # resilience per -1% crit chance taken

# Avoidance diminishing returns (StatSystem.cpp, class index 5 = DK).
DR_K       = 0.9560
DODGE_CAP  = 88.129021
PARRY_CAP  = 47.003525
MISS_CAP   = 16.00
DEF_AVOID_PER_SKILL = 0.04  # each defense skill point -> +0.04% dodge/parry/miss

BASE_DEF_SKILL = 400  # 5 * level

# Armor mitigation vs a level-83 attacker:  K = 467.5*lvl - 22167.5
ARMOR_K = 467.5 * BOSS_LEVEL - 22167.5  # = 16635.0

AGI_ARMOR = 2.0
AGI_DODGE_PCT = 0.011826  # %dodge per bonus agility (gtChanceToMeleeCrit, DK L80)

# "Unhittable" for a DK: no block, so the boss combat table is filled by avoidance
# alone (miss + dodge + parry). The level-83 boss roll subtracts 4*(415-400)=0.60%
# from each of dodge/parry and 15*0.02=0.30% from miss; the table is full when, after
# those reductions, miss + dodge + parry >= 100%. (Practically unreachable without
# block, but the optimizer can target it and report how short you are.)
BOSS_SKILL_DIFF       = 5 * BOSS_LEVEL - BASE_DEF_SKILL   # 415 - 400 = 15
AVOID_SKILL_REDUCTION = 4 * BOSS_SKILL_DIFF / 100.0       # 0.60% off dodge / parry each
MISS_SKILL_REDUCTION  = BOSS_SKILL_DIFF * 0.02            # 0.30% off miss
UNHITTABLE_TARGET     = 100.0   # combat-real avoidance coverage (after boss reductions)

# DK races (DKs can be any race). Base = player_class_stats[class=6] (Str175/Agi112/Sta160)
# + player_race_stats[race]. Racials: (str, agi, sta, health_mult, dodge%, hit%, expertise,
# expertise weapon subclasses). Weapon subclasses: 0/1 = 1H/2H axe, 4/5 = 1H/2H mace,
# 7/8 = 1H/2H sword. Tauren Endurance +5% hp; Night Elf Quickness +2% dodge; Draenei
# Heroic Presence +1% hit; Human sword/mace, Dwarf mace, Orc axe weapon expertise.
DK_RACES = {
    "human":    (175, 112, 160, 1.00, 0.0, 0.0, 3.0, frozenset({4, 5, 7, 8})),
    "orc":      (178, 109, 161, 1.00, 0.0, 0.0, 5.0, frozenset({0, 1})),
    "dwarf":    (180, 108, 161, 1.00, 0.0, 0.0, 3.0, frozenset({4, 5})),
    "nightelf": (171, 116, 160, 1.00, 2.0, 0.0, 0.0, frozenset()),
    "undead":   (174, 110, 160, 1.00, 0.0, 0.0, 0.0, frozenset()),
    "tauren":   (180, 108, 161, 1.05, 0.0, 0.0, 0.0, frozenset()),
    "gnome":    (170, 114, 160, 1.00, 0.0, 0.0, 0.0, frozenset()),
    "troll":    (176, 114, 160, 1.00, 0.0, 0.0, 0.0, frozenset()),
    "bloodelf": (172, 114, 160, 1.00, 0.0, 0.0, 0.0, frozenset()),
    "draenei":  (176, 109, 160, 1.00, 0.0, 1.0, 0.0, frozenset()),
}


@dataclass
class Profile:
    """Character-level modifiers. Defaults = Tauren Blood DK, Frost Presence,
    with the user-specified build:
      Tauren Endurance      -> race_health_mult 1.05
      Veteran of Third War  -> +3% stam, +6 expertise
      Forceful Deflection   -> str_to_parry 0.25
      str talents (+6%,+2%) -> str_mult 1.0812
      Toughness (armor)     -> armor_mult 1.10
      talent dodge          -> bonus_dodge_pct 5.0
      weapon enchant        -> +2% stam, +25 raw defense skill
    Frost Presence stamina/armor % are NOT included by default (verify and fold
    into stam_mult/armor_mult from your character sheet).

    Base HP/stat values are authoritative: player_class_stats[class=6][lvl=80]
    (BaseHP 8121, Str 175, Agi 112, Sta 160) + player_race_stats[race=6 Tauren]
    (Str +5, Agi -4, Sta +1) = Str 180, Sta 161, Agi 108, BaseHP 8121."""
    class_base_hp: float = 8121.0    # player_class_stats BaseHP, DK level 80
    base_stamina: float = 161.0      # Tauren DK base stamina (class+race)
    base_strength: float = 180.0     # Tauren DK base strength (class+race)
    base_agility: float = 108.0      # Tauren DK base agility (class+race)
    bonus_strength: float = 155.0    # Horn of Winter (DK self-buff, always up) -> +str -> parry
    bonus_agility: float = 155.0     # Horn of Winter (+agi)
    raid_stat_mult: float = 1.0      # Blessing of Kings etc. (--raid-buffs sets 1.10)
    raid_bonus_strength: float = 0.0 # Strength of Earth Totem / Battle Shout / food (--raid-buffs)
    raid_bonus_stamina: float = 0.0  # PW:Fortitude / food / etc. (--raid-buffs)
    hp_per_stam: float = 10.0
    race_health_mult: float = 1.05    # Tauren Endurance
    # Frost Presence (verified from Spell.dbc 48263 + triggered 61261, spell_dk.cpp):
    #   +60% armor from items (MOD_BASE_RESISTANCE_PCT, adds to Toughness's +10%),
    #   +8% stamina (MOD_TOTAL_STAT_PERCENTAGE), -8% all damage taken.
    presence_armor_bonus: float = 0.60   # additive to armor_mult (same aura as Toughness)
    presence_stam_mult: float = 1.08     # multiplicative
    dmg_taken_mult: float = 0.92         # -8% all damage taken -> EH x1.087
    # Austere Earthsiege Diamond meta: +2% armor from items (spell 55344, also
    # MOD_BASE_RESISTANCE_PCT) plus its +32 stam (counted as a normal gem). The +2%
    # multiplies the body-armor pool with Toughness/Frost.
    meta_armor_mult: float = 1.02
    stam_mult: float = 1.03 * 1.02    # Veteran of the Third War 3% * enchant 2%
    str_mult: float = 1.06 * 1.02     # the two strength talents
    armor_mult: float = 1.10          # Toughness +10% armor from items
    str_to_parry: float = 0.25        # Forceful Deflection 2/2
    bonus_dodge_pct: float = 5.0      # flat (non-diminishing) talent dodge
    bonus_def_skill: float = 25.0     # weapon enchant raw defense skill (not rating)
    bonus_expertise: float = 6.0      # Veteran of the Third War
    bonus_hit_pct: float = 0.0
    race_name: str = "tauren"         # for the summary
    race_dodge: float = 0.0           # racial flat dodge (Night Elf Quickness +2%)
    race_exp: float = 0.0             # racial expertise (Human/Dwarf/Orc weapon specialization)
    race_exp_subclasses: frozenset = frozenset()   # item subclasses that grant race_exp
    cott_dodge: float = 0.0           # Chill of the Throne: flat -20% dodge in ICC (set 20)
    base_dodge_pct: float = 3.66      # DK class base dodge
    base_parry_pct: float = 5.0
    base_miss_pct: float = 5.0


# --------------------------------------------------------------------------
# Class constants
# --------------------------------------------------------------------------
STAT_MAP = {
    7: "stam", 4: "str", 3: "agi",
    12: "def_rating", 13: "dodge_rating", 14: "parry_rating",
    16: "hit_rating", 31: "hit_rating",
    37: "exp_rating", 35: "resil_rating",
    44: "arpen",                 # armor penetration rating (threat only)
}

INVTYPE_SLOT = {
    1: "head", 2: "neck", 3: "shoulder", 16: "back",
    5: "chest", 20: "chest", 9: "wrist", 10: "hands",
    6: "waist", 7: "legs", 8: "feet",
    11: "finger", 12: "trinket",
    17: "mainhand", 28: "relic",
}
PLATE_SLOTS = {"head", "shoulder", "chest", "wrist", "hands", "waist", "legs", "feet"}
SLOT_ORDER = ["head", "neck", "shoulder", "back", "chest", "wrist", "hands",
              "waist", "legs", "feet", "finger", "trinket", "mainhand", "relic"]
DK_2H_SUBCLASS = {1, 5, 6, 8}
DK_CLASS_BIT = 1 << (6 - 1)
STAT_KEYS = ["stam", "armor_base", "armor_bonus", "def_rating", "dodge_rating", "parry_rating",
             "hit_rating", "exp_rating", "resil_rating", "str", "agi", "weapon_dps", "arpen"]


# --------------------------------------------------------------------------
# Class-specific callables
# --------------------------------------------------------------------------
def slot_ok(slot, cls, sub):
    if slot == "mainhand":
        return cls == 2 and sub in DK_2H_SUBCLASS
    if slot == "relic":
        return cls == 4 and sub == 10   # 10 = Sigil (DK); excludes librams/idols/totems
    if slot in PLATE_SLOTS:
        return cls == 4 and sub == 4
    return cls == 4


def parse_extra(stats, slot, fields):
    pass   # DK has no shield block value


def matched_fill(yk, rk):
    return lambda sc: yk if (sc & SOCKET_YELLOW) else (rk if (sc & SOCKET_RED) else "stam")


def gem_styles():
    return [("stam", lambda sc: "stam"),
            ("match-dodge", matched_fill("yellow", "red_dodge")),
            ("match-parry", matched_fill("yellow", "red_parry"))]


def meta_opts(sel):
    return [("meta", True)]


def compute(totals, prof, extra=None, meta_active=True, meta_armor_active=True):
    extra = extra or {}
    # stat % multiplier: set-bonus %, plus Blessing of Kings etc. (raid_stat_mult)
    stat_pct = (1.0 + extra.get("stat_pct", 0.0) / 100.0) * prof.raid_stat_mult
    # total stats include the authoritative base (class+race) + self/raid buffs, scaled by % auras.
    stam = ((prof.base_stamina + prof.raid_bonus_stamina + totals.get("stam", 0.0))
            * stat_pct * prof.stam_mult * prof.presence_stam_mult)
    # strength feeds parry via Forceful Deflection (str_to_parry); include Horn of
    # Winter (bonus_strength) and raid str (totem/shout/food).
    strv = ((prof.base_strength + prof.bonus_strength + prof.raid_bonus_strength + totals.get("str", 0.0))
            * prof.str_mult * stat_pct)
    gear_agi = (totals.get("agi", 0.0) + prof.bonus_agility) * stat_pct   # gear+Horn agi -> diminishing dodge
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
                    + prof.race_dodge + def_nondim + extra.get("dodge_pct", 0.0))
    eff_dodge = dodge_nondim + _avoid(dodge_dim, DODGE_CAP, DR_K)
    eff_dodge = max(0.0, eff_dodge - prof.cott_dodge)   # Chill of the Throne (-20% dodge in ICC)

    parry_rating = totals.get("parry_rating", 0.0) + prof.str_to_parry * strv
    parry_dim = parry_rating / PARRY_RATING_PER_PCT + def_dim
    parry_nondim = prof.base_parry_pct + def_nondim + extra.get("parry_pct", 0.0)
    eff_parry = parry_nondim + _avoid(parry_dim, PARRY_CAP, DR_K)

    eff_miss = prof.base_miss_pct + def_nondim + _avoid(def_dim, MISS_CAP, DR_K)
    avoidance = eff_dodge + eff_parry + eff_miss
    # "Unhittable" coverage vs a level-83 boss: avoidance only (DK has no block). The
    # table is full when, after the boss skill reductions, this reaches 100%.
    ctc = (max(0.0, eff_miss - MISS_SKILL_REDUCTION)
           + max(0.0, eff_dodge - AVOID_SKILL_REDUCTION)
           + max(0.0, eff_parry - AVOID_SKILL_REDUCTION))

    # Char-sheet (PRE-DR) values: StatSystem.cpp shows diminishing + non-diminishing
    # WITHOUT the DR formula applied. The combat-real values above are post-DR.
    dodge_predr = dodge_nondim + dodge_dim
    parry_predr = parry_nondim + parry_dim
    miss_predr = prof.base_miss_pct + def_nondim + def_dim

    # health from stamina: first 20 stam = 1 HP each, the rest 10 (so 10*stam-180)
    hp_from_stam = max(0.0, stam * prof.hp_per_stam - 180.0)
    # Tauren Endurance (+5%) applies to BASE health only -- NOT stamina-derived or flat health.
    hp = prof.class_base_hp * prof.race_health_mult + hp_from_stam + extra.get("health_flat", 0.0)
    # Toughness and Frost Presence are both MOD_BASE_RESISTANCE_PCT -> stack
    # MULTIPLICATIVELY (AddPct on a running multiplier in ApplyStatPctModifier) and
    # only multiply BASE_VALUE (body/cloak armor). Bonus armor and agi armor are
    # added flat afterwards; MOD_RESISTANCE_PCT (armor_pct) is the final TOTAL_PCT.
    base_pct = prof.armor_mult * (1.0 + prof.presence_armor_bonus) * (prof.meta_armor_mult if meta_active else 1.0)
    armor_eff = (armor_base * base_pct + agi * AGI_ARMOR + armor_bonus) * (1.0 + extra.get("armor_pct", 0.0) / 100.0)
    mitigation = armor_eff / (armor_eff + ARMOR_K)
    eh = hp / ((1.0 - mitigation) * prof.dmg_taken_mult)

    # Threat proxy (mostly for the weapon slot, the tank's threat anchor): DK threat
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
                dodge=eff_dodge, parry=eff_parry, miss=eff_miss, avoidance=avoidance, ctc=ctc,
                dodge_predr=dodge_predr, parry_predr=parry_predr, miss_predr=miss_predr)


def objective(c, cfg, eh):
    # threat steers the weapon as a secondary factor on EH (folded in here so score() applies no
    # separate threat multiplier).
    threat = 1.0 + cfg.threat_weight * c["threat"] / 8000.0
    base = eh / (1.0 - cfg.avoid_weight * c["avoidance"] / 100.0) if cfg.objective == "survival" else eh
    return base * threat


def _proxy(it):
    return (it.get("stam") * 10 + (it.get("armor_base") + it.get("armor_bonus")) * 0.5
            + (it.get("dodge_rating") + it.get("parry_rating")) * 8
            + it.get("def_rating") * 6 + it.get("resil_rating") * 3
            + (it.get("hit_rating") + it.get("exp_rating")) * 4 + it.get("str") * 2)


def cap_key(cfg):
    return _proxy


def prune_relics(pools, keep_entries):
    pass   # DK sigils carry no static stats but are not pruned here


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------
def emit_threat_stats(loadout, prof, cfg, setdata, static, phase_name):
    """Print a machine-readable THREAT_STATS_JSON line: the optimized BiS set's gear
    stats and avoidance, for the bloodthreat stat-weight tool. Only the gear-derived
    stats are reported (no guessed AP/crit); bloodthreat folds AP through its own
    calibrated strength->AP model and resolves the mainhand from item_template."""
    totals = sum_totals(loadout)                       # gear item stats
    raw, _extra, _desc = active_set_bonuses(loadout, setdata)
    for k, v in raw.items():                            # + active set bonuses
        totals[k] = totals.get(k, 0.0) + v
    if static:
        for k, v in static[0].items():                 # + enchant/profession/food flat stats
            totals[k] = totals.get(k, 0.0) + v
    c = evaluate(loadout, prof, setdata, static)[0]     # post-DR avoidance + final hit/exp
    mh = loadout.get(("mainhand", 0))                   # loadout is keyed by (slot, index)
    relic = loadout.get(("relic", 0))
    racial_exp = prof.bonus_expertise
    if prof.race_exp and mh and mh.subclass in prof.race_exp_subclasses:
        racial_exp += prof.race_exp
    out = {
        "phase": phase_name,
        "dodge": round(c["dodge"], 3), "parry": round(c["parry"], 3),
        "gear_str": round(totals.get("str", 0.0), 2), "gear_agi": round(totals.get("agi", 0.0), 2),
        "hit_rating": round(totals.get("hit_rating", 0.0), 2),
        "exp_rating": round(totals.get("exp_rating", 0.0), 2),
        "crit_rating": round(totals.get("crit_rating", 0.0), 2),
        "haste_rating": round(totals.get("haste_rating", 0.0), 2),
        "arpen": round(totals.get("arpen", 0.0), 2),
        "racial_hit_pct": prof.bonus_hit_pct, "racial_exp_pts": racial_exp,
        "mainhand_entry": (mh.entry if mh else 0),
        "mainhand_subclass": (mh.subclass if mh else 0),
        "relic_entry": (relic.entry if relic else 0),
        "final_hit_pct": round(c["hit_pct"], 3), "final_expertise": round(c["expertise"], 3),
    }
    print("THREAT_STATS_JSON: " + _json.dumps(out))


def post_report(loadout, prof, cfg, setdata, static, phase_name):
    if getattr(cfg, "emit_threat_stats", False):
        emit_threat_stats(loadout, prof, cfg, setdata, static, phase_name)


def report(loadout, prof, cfg, setdata, phase_label=None, static=None, static_note=None,
           enchant_choice=None, alternates=None):
    c, bonuses = evaluate(loadout, prof, setdata, static)
    print("=" * 78)
    title = " Blood DK Tank - Optimized Loadout  (ChromieCraft / WotLK 3.3.5a)"
    print(title if not phase_label else f" Blood DK Tank BiS - {phase_label}")
    print("=" * 78)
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
    if prof.race_health_mult > 1.0: _rb.append(f"+{(prof.race_health_mult - 1) * 100:.0f}% base health")
    if prof.race_dodge: _rb.append(f"+{prof.race_dodge:g}% dodge")
    if prof.bonus_hit_pct: _rb.append(f"+{prof.bonus_hit_pct:g}% hit")
    if prof.race_exp:
        _mh = loadout.get("mainhand")
        _rb.append(f"+{prof.race_exp:g} expertise (weapon matches)" if (_mh and _mh.subclass in prof.race_exp_subclasses)
                   else "expertise racial (no matching weapon equipped)")
    if _rb:
        print(f"   Race benefits ({prof.race_name.capitalize()}): {', '.join(_rb)}")
    pres_on = prof.presence_armor_bonus > 0
    print(f"   stam x{prof.stam_mult:.3f}, str x{prof.str_mult:.3f}, body-armor x{prof.armor_mult * (1.0 + prof.presence_armor_bonus) * prof.meta_armor_mult:.2f}"
          + (f", Frost Presence (+8% stam, -{(1-prof.dmg_taken_mult)*100:.0f}% dmg taken)" if pres_on else " (no presence)"))
    print(f"   +{prof.bonus_dodge_pct:g}% dodge, +{prof.bonus_def_skill:g} def skill, +{prof.bonus_expertise:g} expertise, "
          f"str->parry {prof.str_to_parry:g}")
    print(f"{'Slot':<9}{'Item':<34}{'iLvl':>4} {'Stam':>5}{'Armor':>6}{'Def':>4}{'Dge':>4}{'Pry':>4}{'Hit':>4}{'Exp':>4}{'Res':>4}{'Str':>4}")
    print("-" * 78)
    for s in SLOT_ORDER:
        keys = [(s, 0), (s, 1)] if s in DOUBLE_SLOTS else [(s, 0)]
        for key in keys:
            it = loadout.get(key)
            if not it:
                print(f"{s:<9}{'(none)':<34}")
                continue
            g = it.get
            print(f"{s:<9}{it.name[:33]:<34}{it.ilvl:>4} "
                  f"{int(g('stam')):>5}{int(g('armor_base') + g('armor_bonus')):>6}{int(g('def_rating')):>4}"
                  f"{int(g('dodge_rating')):>4}{int(g('parry_rating')):>4}"
                  f"{int(g('hit_rating')):>4}{int(g('exp_rating')):>4}{int(g('resil_rating')):>4}{int(g('str')):>4}")
    print("-" * 78)

    def ok(b):
        return "OK " if b else "MISS"
    print("\nCONSTRAINTS")
    print(f"  Hit         {c['hit_pct']:6.2f}%   (min {cfg.hit_target:.2f}%)        [{ok(c['hit_pct'] >= cfg.hit_target)}]")
    print(f"  Expertise   {c['expertise']:6.2f}    (goal {cfg.expertise_target:.0f}, soft)      [{'OK  ' if c['expertise'] >= cfg.expertise_target else 'soft'}]")
    print(f"  Crit immune {c['crit_reduction']:6.2f}%   (need {CRIT_TO_REMOVE:.1f}%: def {c['crit_red_def']:.2f} + resil {c['crit_red_resil']:.2f})  [{ok(c['crit_reduction'] >= CRIT_TO_REMOVE)}]")
    print(f"              defense skill = {c['def_skill']:.0f}  (540 = uncrittable by defense alone)")

    cott = " (incl. Chill of the Throne -%g%% dodge)" % prof.cott_dodge if prof.cott_dodge else ""
    print(f"\nAVOIDANCE (true diminishing returns; already balanced by the optimizer){cott}")
    print(f"  Dodge {c['dodge']:6.2f}%   Parry {c['parry']:6.2f}%   Miss {c['miss']:6.2f}%   ->  Total {c['avoidance']:6.2f}%")
    if prof.cott_dodge:
        print(f"  (Chill of the Throne ICC debuff: -{prof.cott_dodge:g}% dodge already subtracted from the Dodge above)")
    print(f"  char sheet (PRE-DR): Dodge {c['dodge_predr']:6.2f}%   Parry {c['parry_predr']:6.2f}%   Miss {c['miss_predr']:6.2f}%")
    print(f"  (DK parry DR cap {PARRY_CAP:.1f} < dodge cap {DODGE_CAP:.1f}, so optimal dodge > parry by design)")

    if cfg.require_unhittable:
        char_target = UNHITTABLE_TARGET + MISS_SKILL_REDUCTION + 2 * AVOID_SKILL_REDUCTION
        char_sum = c['miss'] + c['dodge'] + c['parry']
        target = cfg.unhittable_target
        un = c['ctc'] >= UNHITTABLE_TARGET - 1e-6
        hit_t = c['ctc'] >= target - 1e-6
        tgt_note = "" if target >= UNHITTABLE_TARGET - 1e-6 else f" (requested target {target:.1f}%)"
        print("\nUNHITTABLE (avoidance cap vs level-83 boss combat table; DK has no block)")
        print(f"  miss+dodge+parry (char) = {char_sum:6.2f}%   (need {char_target:.2f}% to fill the table)")
        print(f"  combat-table coverage (after boss skill reduction) = {c['ctc']:6.2f}%   "
              f"(100% = unhittable{tgt_note})  [{'UNHITTABLE' if un else ('target met' if hit_t else 'not capped')}]")
        if not hit_t:
            print(f"  short by {target - c['ctc']:.2f}% coverage -> more dodge/parry/defense needed (no block to fill the gap)")

    print("\nSURVIVAL")
    print(f"  Health        {c['hp']:>10,.0f}")
    print(f"  Armor         {c['armor']:>10,.0f}   ({c['mitigation']*100:5.2f}% physical mitigation vs lvl {BOSS_LEVEL})")
    print(f"  Effective HP  {c['eh']:>10,.0f}   (HP x armor)")
    if cfg.objective == "survival":
        surv = c['eh'] / (1.0 - cfg.avoid_weight * c['avoidance'] / 100.0)
        print(f"  EH / (1-avoid){surv:>10,.0f}   (combined survival score)")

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
            print(f"  Meta: Austere Earthsiege Diamond {'ACTIVE' if ok else 'INACTIVE'} "
                  f"({red} red, {blue} blue gems; needs >=1 red + >=2 blue) -> +32 stam +2% armor")

    proced = [(s, it) for s in SLOT_ORDER for it in
              ([loadout.get((s, 0)), loadout.get((s, 1))] if s in DOUBLE_SLOTS else [loadout.get((s, 0))])
              if it and it.proc_notes]
    if proced:
        print("\nPROCS / USE EFFECTS (stat procs averaged into stats above; others informational)")
        for s, it in proced:
            print(f"  {s:<9}{it.name[:30]:<31} {', '.join(dict.fromkeys(it.proc_notes))}")

    if not loadout.get(("relic", 0)):
        print("\nRELIC/SIGIL: no sigil carries static stats; pick by effect, e.g. Sigil of")
        print("  Deflection (Rune Strike parry) or Sigil of Insolence (dodge on Death Strike).")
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


def compare_table(res, cfg):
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


# --------------------------------------------------------------------------
# Class model + bind
# --------------------------------------------------------------------------
MODEL = ClassModel(
    CLASS_BIT=DK_CLASS_BIT, INVTYPE_SLOT=INVTYPE_SLOT, STAT_MAP=STAT_MAP,
    SLOT_ORDER=SLOT_ORDER, STAT_KEYS=STAT_KEYS, PLATE_SLOTS=PLATE_SLOTS,
    slot_ok=slot_ok, parse_extra=parse_extra, gem_styles=gem_styles, meta_opts=meta_opts,
    compute=compute, objective=objective, proxy=_proxy, cap_key=cap_key,
    prune_relics=prune_relics)
tank_core.bind(MODEL)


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
    require_sets: dict = field(default_factory=dict)
    require_unhittable: bool = False   # --unhittable: avoidance-cap as a hard constraint
    unhittable_target: float = 100.0   # required combat-table coverage % (100 = unhittable)
    emit_threat_stats: bool = False    # --emit-threat-stats: print THREAT_STATS_JSON after the report
    use_hybrid: bool = True            # basin-hopping on the thorough search stage (--no-hybrid disables)


def main():
    ap = build_common_argparser("Blood DK tank gear optimizer (WotLK 3.3.5a)")
    ap.add_argument("--emit-threat-stats", action="store_true",
                    help="after the report, print a THREAT_STATS_JSON line with the BiS set's "
                         "gear stats (str/agi/hit/exp/crit/haste/arpen), dodge+parry, and mainhand "
                         "entry, for consumption by the bloodthreat stat-weight tool")
    ap.add_argument("--race", choices=list(DK_RACES), default="tauren",
                    help="DK race: sets base str/agi/sta + racials (Tauren +5%% health, Night Elf "
                         "+2%% dodge, Draenei +1%% hit, Human/Dwarf/Orc weapon expertise). Default tauren.")
    ap.add_argument("--class-base-hp", type=float, default=Profile.class_base_hp)
    ap.add_argument("--base-stamina", type=float, default=None, help="override race base stamina")
    ap.add_argument("--base-strength", type=float, default=None, help="override race base strength")
    ap.add_argument("--base-agility", type=float, default=None, help="override race base agility")
    ap.add_argument("--stam-mult", type=float, default=Profile.stam_mult)
    ap.add_argument("--armor-mult", type=float, default=Profile.armor_mult)
    ap.add_argument("--str-mult", type=float, default=Profile.str_mult)
    ap.add_argument("--str-to-parry", type=float, default=Profile.str_to_parry)
    ap.add_argument("--race-health-mult", type=float, default=None, help="override race health mult")
    ap.add_argument("--bonus-dodge-pct", type=float, default=Profile.bonus_dodge_pct)
    ap.add_argument("--bonus-def-skill", type=float, default=Profile.bonus_def_skill)
    ap.add_argument("--bonus-expertise", type=float, default=Profile.bonus_expertise)
    ap.add_argument("--presence", choices=["frost", "blood", "none"], default="frost",
                    help="frost (tank): +60%% armor, +8%% stam, -8%% dmg taken; blood/none: off")
    ap.add_argument("--no-horn", action="store_true", help="exclude Horn of Winter (+155 str/agi self-buff)")
    ap.add_argument("--raid-buffs", action="store_true",
                    help="add Blessing of Kings (+10%% stats) + Strength totem/shout + food (matches raid-buffed sheet)")
    ap.add_argument("--unhittable", action="store_true",
                    help="require the avoidance cap: miss+dodge+parry must fill the level-83 boss "
                         "combat table (DK has no block, so this is avoidance-only). HARD constraint.")
    ap.add_argument("--unhittable-target", type=float, default=None, metavar="PCT",
                    help="require a specific combat-table coverage %% instead of full 100 (implies --unhittable)")
    ap.add_argument("--cott", action="store_true",
                    help="apply Chill of the Throne: the ICC -20%% dodge debuff (default on for ICC content)")
    args = ap.parse_args()

    # presence layer (verified from Spell.dbc): only Frost gives tank survival mods
    pres = {"frost": (0.60, 1.08, 0.92)}.get(args.presence, (0.0, 1.0, 1.0))
    horn = 0.0 if args.no_horn else 155.0
    raid_mult = 1.10 if args.raid_buffs else 1.0          # Blessing of Kings
    raid_str = 178.0 if args.raid_buffs else 0.0          # Strength of Earth Totem / Battle Shout
    raid_stam = 0.0                                       # food is now an optimized choice (run() sweeps ENCH.FOODS)
    rstr, ragi, rsta, rhp, rdodge, rhit, rexp, rexpsub = DK_RACES[args.race]
    base_str = args.base_strength if args.base_strength is not None else rstr
    base_agi = args.base_agility if args.base_agility is not None else ragi
    base_sta = args.base_stamina if args.base_stamina is not None else rsta
    race_hp = args.race_health_mult if args.race_health_mult is not None else rhp
    prof = Profile(class_base_hp=args.class_base_hp, base_stamina=base_sta,
                   base_strength=base_str, base_agility=base_agi,
                   bonus_strength=horn, bonus_agility=horn, raid_stat_mult=raid_mult,
                   raid_bonus_strength=raid_str, raid_bonus_stamina=raid_stam,
                   stam_mult=args.stam_mult, armor_mult=args.armor_mult, str_mult=args.str_mult,
                   str_to_parry=args.str_to_parry, race_health_mult=race_hp,
                   bonus_dodge_pct=args.bonus_dodge_pct, bonus_def_skill=args.bonus_def_skill,
                   bonus_expertise=args.bonus_expertise, bonus_hit_pct=rhit, cott_dodge=(20.0 if args.cott else 0.0),
                   race_name=args.race, race_dodge=rdodge, race_exp=rexp, race_exp_subclasses=rexpsub,
                   presence_armor_bonus=pres[0], presence_stam_mult=pres[1], dmg_taken_mult=pres[2])
    require_sets = {}
    for spec in args.require_set:
        sid, _, n = spec.partition(":")
        require_sets[int(sid)] = int(n) if n else 2
    require_unhittable = args.unhittable or args.unhittable_target is not None
    unhittable_target = args.unhittable_target if args.unhittable_target is not None else 100.0
    cfg = Config(hit_target=args.hit_pct, expertise_target=args.expertise,
                 avoid_weight=args.avoid_weight, objective=args.objective,
                 pool_cap=args.pool_cap, threat_weight=args.threat_weight, require_sets=require_sets,
                 require_unhittable=require_unhittable, unhittable_target=unhittable_target,
                 emit_threat_stats=args.emit_threat_stats, use_hybrid=not args.no_hybrid)

    tank_core.run_all(args, prof, cfg, report=report, post_report=post_report,
                      compare_table=compare_table, lock_label="DK",
                      candidate_noun="DK-equippable", gem_cache_tag="gems", item_cache_tag="items")


if __name__ == "__main__":
    main()
