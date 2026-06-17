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

This module holds only paladin-specific code; the shared machinery (parsing,
scoring, the optimizer, the per-phase driver) lives in tank_core.
"""

from dataclasses import dataclass, field

import tank_core
from tank_core import *           # noqa: F401,F403  (shared machinery)
from tank_core import (Item, ClassModel, _MP, _avoid, _cached_parse, _delta_totals,
                       _gem_color, _split_tuple, sum_totals, active_set_bonuses,
                       evaluate, feasible, set_piece_counts, DOUBLE_SLOTS,
                       CRIT_TO_REMOVE, SOCKET_META, SOCKET_RED, SOCKET_YELLOW,
                       SOCKET_BLUE, SOCKET_PRISMATIC, SPECIAL_KEYS, CASTER_STATS,
                       SKILL_PROF, JUNK_RE, COL_BLOCK)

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
    seal_glyph_exp: float = 10.0      # Glyph of Seal of Corruption/Vengeance: +10 expertise while
                                      # that seal is up (the Prot threat seal). On by default; --no-seal-glyph to disable.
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


# --------------------------------------------------------------------------
# Class constants
# --------------------------------------------------------------------------
STAT_MAP = {
    7: "stam", 4: "str", 3: "agi",
    12: "def_rating", 13: "dodge_rating", 14: "parry_rating", 15: "block_rating",
    16: "hit_rating", 31: "hit_rating",
    37: "exp_rating", 35: "resil_rating",
    48: "block_value",           # ITEM_MOD_BLOCK_VALUE (flat block value on a few items)
    44: "arpen",                 # armor penetration rating (threat only)
}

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
SLOT_ORDER = ["head", "neck", "shoulder", "back", "chest", "wrist", "hands",
              "waist", "legs", "feet", "finger", "trinket", "mainhand", "offhand", "relic"]
PALA_1H_SUBCLASS = {0, 4, 7}        # 1H axe / 1H mace / 1H sword (item subclass, class=2 weapon)
PALA_CLASS_BIT = 1 << (2 - 1)
STAT_KEYS = ["stam", "armor_base", "armor_bonus", "def_rating", "dodge_rating", "parry_rating",
             "block_rating", "block_value", "hit_rating", "exp_rating", "resil_rating",
             "str", "agi", "weapon_dps", "arpen"]


# --------------------------------------------------------------------------
# Class-specific callables
# --------------------------------------------------------------------------
def slot_ok(slot, cls, sub):
    if slot == "mainhand":
        return cls == 2 and sub in PALA_1H_SUBCLASS   # 1H axe/mace/sword only (shield tank)
    if slot == "offhand":
        return cls == 4 and sub == 6    # 6 = Shield
    if slot == "relic":
        return cls == 4 and sub == 7    # 7 = Libram (paladin); excludes idols/totems/sigils
    if slot in PLATE_SLOTS:
        return cls == 4 and sub == 4
    return cls == 4


def parse_extra(stats, slot, fields):
    # shield base block value (the `block` column) -> block_value stat
    if slot == "offhand":
        try:
            bv = int(fields[COL_BLOCK])
            if bv:
                stats["block_value"] = stats.get("block_value", 0.0) + bv
        except ValueError:
            pass


def gem_styles():
    # style -> function(socket_color) -> gem key.  blue (else) falls through to stam.
    def matched_fill(yk, rk):
        return lambda sc: yk if (sc & SOCKET_YELLOW) else (rk if (sc & SOCKET_RED) else "stam")
    return [
        ("stam",        lambda sc: "stam"),
        ("match-dodge", matched_fill("yellow", "red_dodge")),
        ("match-parry", matched_fill("yellow", "red_parry")),
        ("match-block", matched_fill("yellow_block", "red_block")),
        ("block-all",   lambda sc: "yellow_block"),   # block gem everywhere (drop bonus + blue stam)
        ("def-all",     lambda sc: "yellow"),          # stam+def gem everywhere (coverage + crit immunity)
    ]


def meta_opts(sel):
    return [("meta", True)] + ([("meta_def", False)] if sel.get("meta_def") else [])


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
                 + prof.seal_glyph_exp            # Glyph of Seal of Corruption (+10 expertise)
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
    # a race health racial (+5% etc.) applies to BASE health only -- not stamina-derived or flat
    # health. (Paladin races have no such racial, so race_health_mult is 1.0; kept for consistency.)
    hp = prof.class_base_hp * prof.race_health_mult + hp_from_stam + extra.get("health_flat", 0.0)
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


def objective(c, cfg, eh):
    # The EH-based objective for the normal modes; --max-block-value is handled directly in
    # score() (block value is the strict primary there). threat steers the weapon as a secondary
    # factor on EH -- never on a hard primary, so it can't trade the primary away.
    threat = 1.0 + cfg.threat_weight * c["threat"] / 8000.0
    # survival = EH boosted by a combined mitigation proxy: full avoidance (dodge+parry+miss) at
    # avoid_weight + block chance at the lower block_weight (a block only mitigates block_value,
    # not the whole hit, so it is worth a fraction of a full avoid); then threat-steered.
    if cfg.objective == "survival":
        denom = 1.0 - (cfg.avoid_weight * c["avoidance"] + cfg.block_weight * c["block"]) / 100.0
        return (eh / max(denom, 0.05)) * threat
    return eh * threat


def _proxy(it):
    # block_rating is avoidance-grade for a paladin (and the key to the block cap), so it
    # is weighted like dodge/parry; without it block-only items (e.g. Lavanthor's Talisman)
    # score 0 here and get dropped when a slot pool exceeds --pool-cap.
    return (it.get("stam") * 10 + (it.get("armor_base") + it.get("armor_bonus")) * 0.5
            + (it.get("dodge_rating") + it.get("parry_rating") + it.get("block_rating")) * 8
            + it.get("def_rating") * 6 + it.get("resil_rating") * 3 + it.get("block_value") * 0.3
            + (it.get("hit_rating") + it.get("exp_rating")) * 4 + it.get("str") * 2)


def cap_key(cfg):
    # In --max-block-value mode the off-phase BV admission grows the shield/trinket pools, so
    # rank the pool_cap trim by block value (then block rating, then the usual proxy as a
    # tiebreak) - otherwise high-BV items get dropped for raw stam/armor before the search sees them.
    return ((lambda it: it.get("block_value") * 100 + it.get("block_rating") * 50 + _proxy(it))
            if cfg.max_block_value else _proxy)


def prune_relics(pools, keep_entries):
    # Librams carry no static tank stats unless an equip proc grants survival rating
    # (most just buff Holy Light / Exorcism etc., which a Prot tank never benefits from).
    # Drop the zero-stat ones so the slot is left empty and the report tells you to pick a
    # libram by effect, instead of confidently naming a useless one (e.g. Libram of Radiance).
    pools["relic"] = [it for it in pools["relic"] if _proxy(it) > 0 or it.entry in keep_entries]


def post_report(loadout, prof, cfg, setdata, static, phase_name):
    pass   # paladin has no machine-readable post-report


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
    if cfg.max_block_value:
        un_tag += "  [MAX BLOCK VALUE]"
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
    _exp_note = f"+{prof.bonus_expertise:g} expertise"
    if prof.seal_glyph_exp:
        _exp_note += f" +{prof.seal_glyph_exp:g} (Glyph of Seal of Corruption)"
    print(f"   +{prof.bonus_block_pct:g}% block (Holy Shield), block-value x{prof.block_value_mult:g} (Redoubt), "
          f"{_exp_note}")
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
    CLASS_BIT=PALA_CLASS_BIT, INVTYPE_SLOT=INVTYPE_SLOT, STAT_MAP=STAT_MAP,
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
    block_weight: float = 0.25       # block chance's weight in the survival objective (partial mitigation)
    require_unhittable: bool = False  # --unhittable: make a coverage target a hard constraint
    unhittable_target: float = 100.0  # required combat-table coverage % (100 = fully unhittable)
    require_sets: dict = field(default_factory=dict)
    max_block_value: bool = False     # --max-block-value: maximise GetShieldBlockValue (unhittable first)
    use_hybrid: bool = True           # basin-hopping on the thorough search stage (--no-hybrid disables)


def main():
    ap = build_common_argparser("Protection Paladin tank gear optimizer (WotLK 3.3.5a)")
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
    ap.add_argument("--max-block-value", action="store_true",
                    help="optimize for maximal block value (GetShieldBlockValue) instead of EH/survival. "
                         "Any unhittable goal (--unhittable / --unhittable-target) is satisfied FIRST, "
                         "then block value is maximised. Also admits any item carrying block value past the "
                         "phase gate (not just Northrend/Wrath gear) so older high-BV pieces are considered; "
                         "this off-phase admission is scoped to BV items only to keep the search tractable.")
    ap.add_argument("--cott", action="store_true",
                    help="apply Chill of the Throne: the ICC -20%% dodge debuff (default on for ICC content)")
    ap.add_argument("--raid-buffs", action="store_true",
                    help="add Blessing of Kings (+10%% stats) + Strength totem/shout + food (matches raid-buffed sheet)")
    # race base stats (class+race), from player_class_stats[class=2] + player_race_stats.
    # str, agi, sta (BaseHP 6934 is class-only). Blood Elf is the default (Horde parity).
    # str, agi, sta, hit%, expertise, expertise weapon subclasses (4/5=1H/2H mace,
    # 7/8=1H/2H sword). Human sword+mace, Dwarf mace, Draenei +1% hit; Blood Elf none.
    RACES = {"bloodelf": (148.0, 92.0, 143.0, 0.0, 0.0, frozenset()),
             "human": (151.0, 90.0, 143.0, 0.0, 3.0, frozenset({4, 5, 7, 8})),
             "dwarf": (156.0, 86.0, 144.0, 0.0, 3.0, frozenset({4, 5})),
             "draenei": (152.0, 87.0, 143.0, 1.0, 0.0, frozenset())}
    ap.add_argument("--race", choices=list(RACES), default="draenei",
                    help="paladin race: base str/agi/sta + racials (Draenei +1%% hit, Human sword/mace "
                         "& Dwarf mace expertise). Default draenei (Heroic Presence +1%% hit).")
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
    ap.add_argument("--no-seal-glyph", action="store_true",
                    help="do NOT assume Glyph of Seal of Corruption/Vengeance (+10 expertise while that "
                         "seal is up). It is assumed ON by default (the Prot threat seal); this disables it.")
    ap.add_argument("--bonus-hit-pct", type=float, default=None,
                    help="flat +hit%% (default 0; Draenei race implies +1.0)")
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
                   seal_glyph_exp=(0.0 if args.no_seal_glyph else Profile.seal_glyph_exp),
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
                 unhittable_target=unhittable_target, require_sets=require_sets,
                 max_block_value=args.max_block_value, use_hybrid=not args.no_hybrid)

    tank_core.run_all(args, prof, cfg, report=report, post_report=post_report,
                      compare_table=compare_table, lock_label="paladin",
                      candidate_noun="paladin-equippable", gem_cache_tag="gems_pala",
                      item_cache_tag="items_pala")


if __name__ == "__main__":
    main()
