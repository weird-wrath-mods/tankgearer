#!/usr/bin/env python3
"""Tank enchants and profession choice for the DK optimizer. Enchant values are
verified from SpellItemEnchantment.dbc (enchant id in comments). Profession choice
is an optimization: you pick 2, each granting a survival perk. Most perks reduce to
a flat stat delta over the no-profession baseline, so they can be ranked by their
effect on the survival score.

Weapon rune is handled in the Profile (Rune of the Stoneskin Gargoyle: +25 def,
+2% stam) - it dominates Swordshattering (+parry) / Spellshattering (magic) for a
PvE EH/avoidance tank, so it is fixed there.
"""
PROFESSIONS = ["Blacksmithing", "Jewelcrafting", "Enchanting", "Engineering",
               "Leatherworking", "Mining", "Inscription"]

DRAGONSEYE_STAM = 51   # Solid Dragon's Eye (JC); regular epic stam gem = 30
REGULAR_STAM_GEM = 30
BS_SOCKETS = 2         # Blacksmithing adds a prismatic socket to gloves and bracers

# Raid-buff food (Well Fed). One food only - the optimizer picks the best for the
# build/objective and the report names it. Verified from Spell.dbc (spells 573xx):
# every top WotLK food grants +40 Stamina PLUS a +40 secondary stat, so they differ
# only in the secondary. These are the tank-relevant choices.
FOODS = {
    "Dragonfin Filet (+40 str, +40 sta)":        {"stam": 40, "str": 40},         # 57367
    "Blackened Dragonfin (+40 agi, +40 sta)":    {"stam": 40, "agi": 40},         # agi -> dodge + armor
    "Spiced Wyrm Burger (+40 hit, +40 sta)":     {"stam": 40, "hit_rating": 40},  # 57329
    "Rhinolicious Wormsteak (+40 exp, +40 sta)": {"stam": 40, "exp_rating": 40},  # 57356
}


# ---- data-driven per-slot enchant catalog (recipes from Spell.dbc) -----------------
# Which profession a recipe enchant *requires to use*. General scroll/leg-armor/vendor
# enchants are usable by anyone (req None); self-only ones gate on the profession.
_SKILL_PROF = {333: "Enchanting", 165: "Leatherworking", 202: "Engineering", 773: "Inscription"}
_EXTRA_KEYS = {"health_flat", "dodge_pct", "parry_pct", "armor_pct", "stat_pct"}

# Vendor glyph enchants (head Arcanum, shoulder PvP/Hodir): not profession recipes, so
# they don't come from the recipe scan, but any tank can get them -> general (req None).
VENDOR_ENCH = {
    "head":     [("Arcanum of the Stalwart Protector", {"stam": 37, "def_rating": 20}, None)],
    "shoulder": [("Greater Inscription of the Pinnacle (Hodir)", {"dodge_rating": 20, "def_rating": 15}, None),
                 ("Inscription of the Pinnacle (PvP)", {"stam": 30, "resil_rating": 15}, None)],
}


def _enchant_req(slot, skill):
    """Profession required to USE a recipe enchant, or None if general."""
    if skill == 333:        # Enchanting: ring enchants are self-only; scrolls are general
        return "Enchanting" if slot == "finger" else None
    if skill == 165:        # Leatherworking: leg armor is BoE (general); Fur Lining is self-only
        return None if slot == "legs" else "Leatherworking"
    return _SKILL_PROF.get(skill)   # Engineering / Inscription = self-only


def _split(stats):
    return ({k: v for k, v in stats.items() if k not in _EXTRA_KEYS},
            {k: v for k, v in stats.items() if k in _EXTRA_KEYS})


def build_catalog(recipes):
    """recipes: list of (slot, name, stats, skill_id). Returns
    {slot: [(name, stats, extra, req_prof)]} = recipe enchants + vendor glyphs."""
    cat = {}
    for slot, name, stats, skill in recipes:
        s, e = _split(stats)
        cat.setdefault(slot, []).append((name, s, e, _enchant_req(slot, skill)))
    for slot, opts in VENDOR_ENCH.items():
        for name, stats, req in opts:
            s, e = _split(stats)
            cat.setdefault(slot, []).append((name, s, e, req))
    return cat


_PARETO_KEYS = ["stam", "str", "agi", "def_rating", "dodge_rating", "parry_rating",
                "hit_rating", "exp_rating", "resil_rating", "armor_bonus", "health_flat"]


def _pareto(opts):
    """opts: [(name, stats, extra)] -> drop options dominated on every tank stat."""
    def vec(o):
        d = dict(o[1]); d.update(o[2])
        return tuple(d.get(k, 0) for k in _PARETO_KEYS)
    keep = []
    for a in opts:
        va = vec(a)
        if any(b is not a and all(x <= y for x, y in zip(va, vec(b)))
               and any(x < y for x, y in zip(va, vec(b))) for b in opts):
            continue
        keep.append(a)
    return keep


def slot_options(catalog, professions):
    """Per-slot enchant choices available to this profession set, Pareto-pruned.
    {slot: [(name, stats, extra)]}."""
    profs = set(professions)
    out = {}
    for slot, opts in catalog.items():
        avail, seen = [], set()
        for (n, s, e, req) in opts:
            if req is not None and req not in profs:
                continue
            sig = (tuple(sorted(s.items())), tuple(sorted(e.items())))   # dedupe identical enchants
            if sig in seen:
                continue
            seen.add(sig)
            avail.append((n, s, e))
        if avail:
            out[slot] = _pareto(avail)
    return out


def profession_flat(professions, best_stam_gem=REGULAR_STAM_GEM):
    """Non-slot-enchant profession bonuses (extra sockets/gems), as (stats, extra).
    Slot enchants (gloves/bracer/shoulder/etc.) are handled by the per-slot catalog."""
    profs = set(professions)
    stats = {}
    if "Mining" in profs:
        stats["stam"] = stats.get("stam", 0) + 60                       # Toughness
    if "Blacksmithing" in profs:
        stats["stam"] = stats.get("stam", 0) + BS_SOCKETS * best_stam_gem  # +2 prismatic sockets
    if "Jewelcrafting" in profs:
        stats["stam"] = stats.get("stam", 0) + 3 * (DRAGONSEYE_STAM - best_stam_gem)  # 3 Dragon's Eye
    return stats, {}


# Slot enchants + profession perks are derived from the recipe catalog (build_catalog /
# slot_options) and optimized per slot by the optimizer's optimize_enchants; the old
# build_static / candidate_setups (one hardcoded enchant per slot) are no longer used.
