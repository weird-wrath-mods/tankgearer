#!/usr/bin/env python3
"""Extract and parse ItemSet.dbc + Spell.dbc from the WoW 3.3.5a client, and
turn set bonuses into stat deltas the gear optimizer can use.

Uses the StormLib ctypes wrapper from /home/august/projects/wow_model.
DBCs with localized strings live in the enUS locale MPQ chain; the final 12340
versions are full-file replacements in the highest patch that contains them
(Spell.dbc -> patch-enUS-3.MPQ, 234 fields = server SpellEntryfmt).

Field offsets verified against AzerothCore DBCfmt.h:
  Spell.dbc (234 fields): Effect[71..73] BasePoints[80..82] AuraName[95..97]
                          MiscValue[110..112] SpellName[136]
  ItemSet.dbc (53 fields): ID[0] ItemID[18..34] SetSpellID[35..42] Threshold[43..50]
"""

import struct
import sys
from pathlib import Path

WOW_MODEL = "/home/august/projects/wow_model"
DATA_DIR = "/media/bigfaststore/games/chromie/Data/enUS"
CACHE = Path("/home/august/projects/chromiecraft/data/dbc")

# locale archives, highest priority first
DATA_BASE = "/media/bigfaststore/games/chromie/Data"
# highest priority first; localized DBCs live in the enUS chain, others in the base chain
LOCALE_CHAIN = ["patch-enUS-3.MPQ", "patch-enUS-2.MPQ", "patch-enUS.MPQ", "locale-enUS.MPQ"]
BASE_CHAIN = ["patch-3.MPQ", "patch-2.MPQ", "patch.MPQ", "lichking.MPQ", "expansion.MPQ",
              "common-2.MPQ", "common.MPQ"]

# DBC name -> expected field count (verified against DBCfmt.h)
DBC_FIELDS = {"Spell.dbc": 234, "ItemSet.dbc": 53,
              "SpellItemEnchantment.dbc": 38, "GemProperties.dbc": 5,
              "SkillLineAbility.dbc": 14, "ItemExtendedCost.dbc": 16,
              "SpellDuration.dbc": 4}

SPELL_EFFECT_CREATE_ITEM = 24

# ITEM_ENCHANTMENT_TYPE (DBCEnums.h)
ENCH_RESISTANCE = 4
ENCH_STAT = 5

# ItemModType (stat_type / enchant STAT effectArg) -> optimizer stat keys
# (1 = health, e.g. the +275 Health chest enchant; routed to the health_flat "extra")
ITEMMOD_MAP = {1: "health_flat", 7: "stam", 4: "str", 3: "agi", 12: "def_rating",
               13: "dodge_rating", 14: "parry_rating", 16: "hit_rating", 31: "hit_rating",
               37: "exp_rating", 35: "resil_rating"}

# SocketColor (ItemTemplate.h)
SOCKET_META, SOCKET_RED, SOCKET_YELLOW, SOCKET_BLUE = 1, 2, 4, 8

# SPELL_AURA_* (SpellAuraDefines.h)
A_MOD_RESISTANCE = 22
A_MOD_STAT = 29
A_MOD_INCREASE_HEALTH = 34
A_MOD_PARRY_PCT = 47
A_MOD_DODGE_PCT = 49
A_MOD_RESISTANCE_PCT = 101
A_MOD_INCREASE_HEALTH_PCT = 133
A_MOD_TOTAL_STAT_PCT = 137
A_MOD_BASE_RESISTANCE_PCT = 142
A_MOD_SHIELD_BLOCKVALUE = 158   # flat block value (e.g. Libram of Obstruction's proc)
A_MOD_RATING = 189
A_MOD_INCREASE_HEALTH_2 = 250

# Stats enum (MOD_STAT miscValue): str=0 agi=1 stam=2 (int/spirit ignored), -1 = all
STAT_STR, STAT_AGI, STAT_STAM = 0, 1, 2

# CombatRating bits for MOD_RATING miscValue (1 << CR_x)
CR_DEFENSE, CR_DODGE, CR_PARRY, CR_BLOCK, CR_HIT_MELEE = 1, 2, 3, 4, 5
CR_CRIT_TAKEN_MELEE, CR_EXPERTISE = 14, 23
RATING_BIT = {
    CR_DEFENSE: "def_rating", CR_DODGE: "dodge_rating", CR_PARRY: "parry_rating",
    CR_BLOCK: "block_rating", CR_HIT_MELEE: "hit_rating",
    CR_CRIT_TAKEN_MELEE: "resil_rating", CR_EXPERTISE: "exp_rating",
}


def _open_chain():
    sys.path.insert(0, WOW_MODEL)
    import stormlib
    return stormlib


def extract(force=False):
    """Extract the needed DBCs to the cache dir. Returns {name: Path}."""
    CACHE.mkdir(parents=True, exist_ok=True)
    out = {name: CACHE / name for name in DBC_FIELDS}
    if all(p.exists() for p in out.values()) and not force:
        return out

    stormlib = _open_chain()
    search = [f"{DATA_DIR}/{m}" for m in LOCALE_CHAIN] + [f"{DATA_BASE}/{m}" for m in BASE_CHAIN]

    def grab(dbc_name, expect_fields, dest):
        for p in search:
            if not Path(p).exists():
                continue
            ar = stormlib.MPQArchive(p, "r")
            try:
                if ar.has_file(f"DBFilesClient\\{dbc_name}"):
                    data = ar.read_file(f"DBFilesClient\\{dbc_name}")
                    if struct.unpack_from("<I", data, 8)[0] == expect_fields:
                        dest.write_bytes(data)
                        print(f"  {dbc_name}: {len(data)} bytes from {Path(p).name}", file=sys.stderr)
                        return
            finally:
                ar.close()
        raise RuntimeError(f"could not find {dbc_name} with {expect_fields} fields")

    for name, fields in DBC_FIELDS.items():
        if force or not out[name].exists():
            grab(name, fields, out[name])
    return out


def _read_header(data):
    rc, fc, rs, sb = struct.unpack_from("<4I", data, 4)
    rec_start = 20
    str_block = data[rec_start + rc * rs:rec_start + rc * rs + sb]
    return rc, fc, rs, rec_start, str_block


def _cstr(block, off):
    if off <= 0 or off >= len(block):
        return ""
    end = block.find(b"\x00", off)
    return block[off:end].decode("utf-8", "replace")


def parse_itemsets(path):
    """Return {setID: {'items': set(entry), 'bonuses': [(threshold, spellID)]}}."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, _ = _read_header(data)
    sets = {}
    for i in range(rc):
        off = rec_start + i * rs
        fields = struct.unpack_from(f"<{rs // 4}i", data, off)
        sid = fields[0]
        items = {fields[j] for j in range(18, 35) if fields[j]}
        spells = fields[35:43]
        thresh = fields[43:51]
        bonuses = [(thresh[k], spells[k]) for k in range(8) if spells[k]]
        if items and bonuses:
            sets[sid] = {"items": items, "bonuses": bonuses}
    return sets


def parse_spell_durations(path):
    """SpellDuration.dbc -> {durationIndex: baseDurationMs}. fmt 'niii'."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, _ = _read_header(data)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        f = struct.unpack_from(f"<{rs // 4}i", data, off)
        out[f[0]] = f[1]
    return out


def parse_spell_effects(path, needed_ids, durations=None):
    """Return per-spell {'name','effects':[(idx,aura,value,misc)],'proc_flags','duration_ms',
    'triggers':[3]} for needed_ids. ProcFlags@34, DurationIndex@40, EffectTriggerSpell@116-118."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, block = _read_header(data)
    want = set(needed_ids)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        sid = struct.unpack_from("<i", data, off)[0]
        if sid not in want:
            continue
        proc_flags = struct.unpack_from("<i", data, off + 34 * 4)[0]
        dur_idx = struct.unpack_from("<i", data, off + 40 * 4)[0]
        eff = struct.unpack_from("<3i", data, off + 71 * 4)
        base = struct.unpack_from("<3i", data, off + 80 * 4)
        aura = struct.unpack_from("<3i", data, off + 95 * 4)
        misc = struct.unpack_from("<3i", data, off + 110 * 4)
        trig = struct.unpack_from("<3i", data, off + 116 * 4)
        name_off = struct.unpack_from("<i", data, off + 136 * 4)[0]
        effects = [(k, aura[k], base[k] + 1, misc[k]) for k in range(3) if aura[k]]
        out[sid] = {"name": _cstr(block, name_off), "effects": effects,
                    "proc_flags": proc_flags, "triggers": [t for t in trig if t],
                    "duration_ms": (durations or {}).get(dur_idx, 0)}
    return out


def parse_enchantments(path):
    """SpellItemEnchantment.dbc -> {id: {'type':(3,), 'amount':(3,), 'arg':(3,), 'name':str}}."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, block = _read_header(data)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        f = struct.unpack_from(f"<{rs // 4}i", data, off)
        out[f[0]] = {"type": f[2:5], "amount": f[5:8], "arg": f[11:14], "name": _cstr(block, f[14])}
    return out


def parse_skill_of_spell(path):
    """SkillLineAbility.dbc -> {spellId: skillLineId}. fmt 'niiiixxiiiiixx':
    field1=SkillLine, field2=Spell."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, _ = _read_header(data)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        f = struct.unpack_from(f"<{rs // 4}i", data, off)
        out[f[2]] = f[1]
    return out


def parse_created_items(path):
    """Spell.dbc -> {createdItemId: spellId} for spells with a CREATE_ITEM effect
    (Effect[71..73]==24, EffectItemType at 107..109)."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, _ = _read_header(data)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        sid = struct.unpack_from("<i", data, off)[0]
        eff = struct.unpack_from("<3i", data, off + 71 * 4)
        itype = struct.unpack_from("<3i", data, off + 107 * 4)
        for k in range(3):
            if eff[k] == SPELL_EFFECT_CREATE_ITEM and itype[k] > 0:
                out.setdefault(itype[k], sid)
    return out


def parse_item_extended_cost(path):
    """ItemExtendedCost.dbc -> {id: set(reqItemIds)}. fmt 'niiiiiiiiiiiiiix':
    reqItem[5] at fields 4..8 (the empty *_dbc.sql means the server uses this DBC)."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, _ = _read_header(data)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        f = struct.unpack_from(f"<{rs // 4}i", data, off)
        out[f[0]] = {f[j] for j in range(4, 9) if f[j]}
    return out


def parse_gem_properties(path):
    """GemProperties.dbc -> {id: {'enchant': enchantId, 'color': socketColorMask}}."""
    data = path.read_bytes()
    rc, fc, rs, rec_start, _ = _read_header(data)
    out = {}
    for i in range(rc):
        off = rec_start + i * rs
        f = struct.unpack_from(f"<{rs // 4}i", data, off)
        out[f[0]] = {"enchant": f[1], "color": f[4]}
    return out


def enchant_to_stats(ench):
    """Translate a SpellItemEnchantment record into optimizer stat keys.
    STAT effects map via ItemModType; RESISTANCE(physical) -> flat bonus armor."""
    out = {}
    if not ench:
        return out
    for t, amt, arg in zip(ench["type"], ench["amount"], ench["arg"]):
        if t == ENCH_STAT:
            key = ITEMMOD_MAP.get(arg)
            if key:
                out[key] = out.get(key, 0) + amt
        elif t == ENCH_RESISTANCE and arg == 0:   # physical = armor (flat/bonus)
            out["armor_bonus"] = out.get("armor_bonus", 0) + amt
    return out


SPELL_EFFECT_ENCHANT_ITEM = 53   # permanent item enchant

def parse_enchant_recipes(spell_path, skill_of):
    """Scan Spell.dbc for permanent-enchant recipe spells (Effect 53) and return
    [(enchant_id, inventory_type_mask, skill_id, name)]. Spell.dbc 234-field offsets
    (verified): Effect@71-73, EquippedItemInventoryTypeMask@70, EffectMiscValue@110-112,
    Name@136. Filter by skill_id to keep only learnable profession enchants."""
    data = spell_path.read_bytes()
    rc, fc, rs, rec_start, block = _read_header(data)
    out = []
    for i in range(rc):
        off = rec_start + i * rs
        eff = struct.unpack_from("<3i", data, off + 71 * 4)
        if SPELL_EFFECT_ENCHANT_ITEM not in eff:
            continue
        k = eff.index(SPELL_EFFECT_ENCHANT_ITEM)
        enchant_id = struct.unpack_from("<i", data, off + (110 + k) * 4)[0]
        inv_mask = struct.unpack_from("<i", data, off + 70 * 4)[0]
        sid = struct.unpack_from("<i", data, off)[0]
        name_off = struct.unpack_from("<i", data, off + 136 * 4)[0]
        out.append((enchant_id, inv_mask, skill_of.get(sid), _cstr(block, name_off)))
    return out


def _aura_to_stats(aura, value, misc):
    """Translate one aura effect into optimizer stat keys, or None if non-stat."""
    out = {}
    if aura == A_MOD_STAT:
        if misc == STAT_STAM:
            out["stam"] = value
        elif misc == STAT_STR:
            out["str"] = value
        elif misc == STAT_AGI:
            out["agi"] = value
        elif misc == -1:  # all stats
            out["stam"] = value; out["str"] = value; out["agi"] = value
    elif aura in (A_MOD_INCREASE_HEALTH, A_MOD_INCREASE_HEALTH_2):
        out["health_flat"] = value
    elif aura == A_MOD_RESISTANCE and (misc & 1):  # physical = armor (flat TOTAL_VALUE = bonus armor)
        out["armor_bonus"] = value
    elif aura in (A_MOD_RESISTANCE_PCT, A_MOD_BASE_RESISTANCE_PCT) and (misc & 1):
        out["armor_pct"] = value
    elif aura == A_MOD_DODGE_PCT:
        out["dodge_pct"] = value
    elif aura == A_MOD_PARRY_PCT:
        out["parry_pct"] = value
    elif aura in (A_MOD_INCREASE_HEALTH_PCT, A_MOD_TOTAL_STAT_PCT):
        # total-stat % effectively raises stamina-derived HP; treat as stat_pct
        out["stat_pct"] = value
    elif aura == A_MOD_RATING:
        for bit, key in RATING_BIT.items():
            if misc & (1 << bit):
                out[key] = out.get(key, 0) + value
    elif aura == A_MOD_SHIELD_BLOCKVALUE:
        out["block_value"] = value
    if out:
        return out
    return None


def load_set_bonuses(force=False):
    """Return {setID: [(threshold, stats_dict, [raw_descriptions])]} for sets whose
    bonuses carry tank-relevant stats; non-stat bonuses are kept as descriptions."""
    paths = extract(force=force)
    spell_path, itemset_path = paths["Spell.dbc"], paths["ItemSet.dbc"]
    sets = parse_itemsets(itemset_path)
    needed = {sp for s in sets.values() for (_, sp) in s["bonuses"]}
    spells = parse_spell_effects(spell_path, needed)
    result = {}
    for sid, s in sets.items():
        tiers = []
        for thresh, spid in s["bonuses"]:
            sp = spells.get(spid)
            stats, desc = {}, None
            if sp:
                desc = sp["name"]
                for (_, aura, value, misc) in sp["effects"]:
                    tr = _aura_to_stats(aura, value, misc)
                    if tr:
                        for k, v in tr.items():
                            stats[k] = stats.get(k, 0) + v
            tiers.append((thresh, stats, desc))
        result[sid] = {"items": s["items"], "tiers": tiers}
    return result


if __name__ == "__main__":
    # dump set bonuses (optionally filter by a substring of the bonus description)
    data = load_set_bonuses(force="--force" in sys.argv)
    print(f"{len(data)} item sets parsed")
    needle = next((a for a in sys.argv[1:] if not a.startswith("-")), None)
    shown = 0
    for sid, s in sorted(data.items()):
        lines = []
        for thresh, stats, desc in s["tiers"]:
            tag = " ".join(f"{k}+{v}" for k, v in stats.items()) if stats else "(non-stat)"
            lines.append(f"    {thresh}pc: {tag:<40} [{desc}]")
        text = "\n".join(lines)
        if needle and needle.lower() not in text.lower():
            continue
        print(f"set {sid} ({len(s['items'])} items):")
        print(text)
        shown += 1
        if shown >= 40 and not needle:
            print("... (use a needle arg to filter)")
            break
