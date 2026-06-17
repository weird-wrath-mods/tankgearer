#!/usr/bin/env python3
"""Map each item to the earliest ChromieCraft progression phase it can be sourced
in, for phase-gated BiS. Authoritative source is the server DB (not external drop
lists, which mis-attribute some Naxx items to heroics in 3.3.5).

Sources resolved:
  - creature drops: creature_loot_template (+reference_loot_template), mapped to a
    spawn map via creature spawns, resolving difficulty variants (ICC/raid bosses
    have per-difficulty creature entries; only the base is spawned -> use the base's
    map via creature_template.difficulty_entry_1/2/3).
  - chest drops: gameobject_loot_template via gameobject_template (type=3 chest,
    Data1=lootId) and gameobject spawns (ToC caches, etc.).
  - emblem/token vendors: npc_vendor + itemextendedcost_dbc (emblem -> phase, or a
    tier token -> that token's own drop phase).
  - crafted: Spell.dbc CREATE_ITEM + SkillLineAbility.dbc (professions = phase 1).

Phases (cumulative): 1 pre-ULD, 2 Ulduar, 3 Trial, 4 ICC.
"""

import pickle
import sys
from pathlib import Path

PHASE_NAMES = ["preuld", "uld", "trial", "icc"]
INF = 99

MAP_PHASE = {
    533: 1, 616: 1, 615: 1,                                      # Naxx, Eye of Eternity, Obsidian Sanctum
    574: 1, 575: 1, 576: 1, 578: 1, 595: 1, 599: 1, 600: 1,      # Northrend heroics
    601: 1, 602: 1, 604: 1, 608: 1, 619: 1,
    603: 2,                                                      # Ulduar
    649: 3, 650: 3, 249: 3,                                     # Trial of the Crusader + Champion; Onyxia's Lair (re-released 3.2.2)
    631: 4, 632: 4, 658: 4, 668: 4, 724: 4,                    # ICC + ICC 5-mans; Ruby Sanctum (3.3.5)
}
EMBLEM_PHASE = {40752: 1, 40753: 1, 45624: 2, 47241: 3, 49426: 4}
PROFESSION_SKILLS = {164, 165, 197, 202, 333, 755, 773, 171}

# Curated phases for specialty items that the automatic sourcing can't reach -
# mostly quest rewards (quests aren't sourced) gated by raid content. Verified by
# tracing the gating item's drop phase. Extend as more are found.
SPECIALTY_PHASE = {
    # Eye of Eternity key-quest turn-in necks ("Judgment at the Eye of Eternity"),
    # gated by the Focusing Iris key from Malygos/Sapphiron -> phase 1.
    44659: 1, 44660: 1,                 # 10: Pendant of the Dragonsworn, Drakescale Collar
    44664: 1, 44665: 1,                 # 25: Favor of the Dragon Queen, Nexus War Champion Beads
    # Quel'Delar reforged weapons (Battered Hilt chain). The hilt drops from the ICC
    # 5-man trash (maps 632/658/668) on this server -> phase 4.
    50048: 4, 50049: 4,                 # Might of the Faithful, Ferocity of the Scorned
    # Ashen Verdict reputation rings, tank "Courage" line (ICC rep vendor -> phase 4).
    50375: 4, 50388: 4, 50403: 4, 50404: 4,   # Courage / Greater / Unmatched / Endless
    # Shadowmourne questline (ICC) precursor 2H.
    49888: 4,                           # Shadow's Edge
}

# Quest rewards in SPECIALTY_PHASE that are gated by raid DIFFICULTY (10 vs 25), not merely by
# phase: in the WEB pool they must follow the raid-size toggle (via their size-tagged
# raid_sources), so their flat nonraid phase is dropped there. The CLI phase gate (size-blind)
# still uses SPECIALTY_PHASE, so they stay phase-1 there. Without this a 25-man-only neck leaked
# into a 10-man pool.
RAID_SIZE_GATED_QUEST = {44659, 44660, 44664, 44665}   # Eye of Eternity 10/25 key-quest necks

CACHE = Path("/home/august/projects/chromiecraft/data/dbc/phase_map.pkl")
CACHE_VERSION = 14   # bump when source logic changes, to invalidate the cache

# Trial-of-Crusader raid loot is script/chest-driven and absent from the static DB,
# so confirm those drops from the AtlasLoot addon tables instead.
ATLASLOOT = "/media/bigfaststore/games/chromie/Interface/AddOns/AtlasLoot_WrathoftheLichKing/wrathofthelichking.lua"


def ilvl_phase(ilvl):
    """Phase of a crafted item, proxied by item level (its mats track the tier):
    Titansteel/Saronite plate ~200-213 (phase 1), Runed Orb ~226-238 (Ulduar),
    Crusader Orb ~245 (Trial), Primordial Saronite ~264 (ICC). ToC reagents are
    not in the static DB, so item level is the reliable signal."""
    if ilvl <= 213:
        return 1
    if ilvl <= 238:
        return 2
    if ilvl <= 251:
        return 3
    return 4


def pvp_ilvl_phase(ilvl):
    """Phase of honor/Wintergrasp PvP gear with no arena-season name (e.g. Titan-Forged),
    by item level tied to the PvP season, which unlocks with the raid tier. Unlike crafted
    gear, the honor track's 213/226/232 pieces are the Furious (S6 = Ulduar) Wintergrasp
    upgrade, NOT the phase-1 (S5, ilvl 200) set: on this server the ilvl-200 Titan-Forged
    is pre-ULD but the ilvl-213+ pieces are not. Items with a real drop source keep their
    (lower) drop phase via the min() in build(), so this only governs pure honor gear."""
    if ilvl <= 200:
        return 1            # S5 honor (Titan-Forged ilvl 200)
    if ilvl <= 238:
        return 2            # Furious-era Wintergrasp (213 / 226 / 232)
    if ilvl <= 258:
        return 3            # Relentless-era (245 / 251)
    return 4                # Wrathful (264)


def _nums(line, n):
    out = []
    for part in line[1:].split(",", n):
        if len(out) == n:
            break
        try:
            out.append(int(part))
        except ValueError:
            out.append(None)
    return out


def _iter_tuples(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("("):
                yield line


# --- creature spawn maps, resolving difficulty variants to the spawned base ---
def _creature_resolved_maps(sqldir):
    spawn = {}
    for line in _iter_tuples(f"{sqldir}/creature.sql"):
        v = _nums(line, 5)                       # guid,id1,id2,id3,map
        if len(v) == 5 and v[1] is not None and v[4] is not None:
            spawn.setdefault(v[1], set()).add(v[4])
    variant_base = {}
    for line in _iter_tuples(f"{sqldir}/creature_template.sql"):
        v = _nums(line, 4)                       # entry,difficulty_entry_1..3
        if len(v) == 4 and v[0] is not None:
            for d in v[1:4]:
                if d:
                    variant_base[d] = v[0]

    def maps(c):
        m = set(spawn.get(c, ()))
        b = variant_base.get(c)
        if b:
            m |= spawn.get(b, set())
        return m
    return maps


def _split_fields(line):
    """Quote-aware split of a SQL VALUES tuple into raw field strings. Handles commas
    inside quoted names and both \\' and '' string escapes (this dump uses \\'), so
    columns past a quoted name (the stat block, lootid) stay aligned."""
    inner = line.strip().rstrip(";").rstrip(",").strip()
    if inner.startswith("("):
        inner = inner[1:]
    if inner.endswith(")"):
        inner = inner[:-1]
    out, buf, q, i, n = [], [], False, 0, len(inner)
    while i < n:
        ch = inner[i]
        if q and ch == "\\" and i + 1 < n:          # backslash-escaped char inside string
            buf.append(inner[i + 1]); i += 2; continue
        if ch == "'":
            if q and i + 1 < n and inner[i + 1] == "'":   # doubled-quote escape
                buf.append("'"); i += 2; continue
            q = not q; i += 1; continue
        if ch == "," and not q:
            out.append("".join(buf)); buf = []; i += 1; continue
        buf.append(ch); i += 1
    out.append("".join(buf))
    return out


CREATURE_LOOTID_COL = 35   # creature_template.lootid (AzerothCore column order)


def _creature_lootid_entries(sqldir):
    """creature_template lootid -> {creature entries with that lootid}. creature_loot_
    template.Entry is a LOOTID, not the creature entry; they match for most creatures
    but not all (e.g. ChromieCraft Naxx 25-man trash: lootid 100005/100006 belong to
    entries 29247/29241, whose base 10-man entries are the ones actually spawned)."""
    out = {}
    for line in _iter_tuples(f"{sqldir}/creature_template.sql"):
        f = _split_fields(line)
        if len(f) <= CREATURE_LOOTID_COL:
            continue
        try:
            entry, lootid = int(f[0]), int(f[CREATURE_LOOTID_COL])
        except (ValueError, TypeError):
            continue
        if lootid:
            out.setdefault(lootid, set()).add(entry)
    return out


# --- generic loot resolution: owner -> items, owner -> maps ----------------
def _resolve_refs(sqldir):
    direct, subref = {}, {}
    for line in _iter_tuples(f"{sqldir}/reference_loot_template.sql"):
        v = _nums(line, 3)
        if len(v) < 3 or v[0] is None:
            continue
        entry, item, ref = v
        if item:
            direct.setdefault(entry, set()).add(item)
        if ref:
            subref.setdefault(entry, set()).add(ref)
    resolved = {}

    def resolve(r, seen):
        if r in resolved:
            return resolved[r]
        if r in seen:
            return set()
        seen.add(r)
        items = set(direct.get(r, ()))
        for sr in subref.get(r, ()):
            items |= resolve(sr, seen)
        resolved[r] = items
        return items
    for r in set(direct) | set(subref):
        resolve(r, set())
    return resolved


def _loot_item_maps(loot_file, owner_maps, ref_to_items, item_to_refs):
    """For a loot table whose rows are (ownerEntry, item, ref), return item->maps."""
    item_owners, ref_owners = {}, {}
    for line in _iter_tuples(loot_file):
        v = _nums(line, 3)
        if len(v) < 3 or v[0] is None:
            continue
        owner, item, ref = v
        if item:
            item_owners.setdefault(item, set()).add(owner)
        if ref:
            ref_owners.setdefault(ref, set()).add(owner)
    out = {}
    items = set(item_owners) | {it for r in ref_owners for it in ref_to_items.get(r, ())}
    for item in items:
        ms = set()
        for o in item_owners.get(item, ()):
            ms |= owner_maps(o)
        for r in item_to_refs.get(item, ()):
            for o in ref_owners.get(r, ()):
                ms |= owner_maps(o)
        if ms:
            out[item] = ms
    return out


# --- gameobject (chest) loot: lootId -> maps via templates + spawns ---------
def _gameobject_lootid_maps(sqldir):
    go_spawn = {}                                # GO template entry -> maps
    for line in _iter_tuples(f"{sqldir}/gameobject.sql"):
        v = _nums(line, 3)                       # guid,id,map
        if len(v) == 3 and v[1] is not None and v[2] is not None:
            go_spawn.setdefault(v[1], set()).add(v[2])
    lootid_maps = {}                             # gameobject_loot Entry -> maps
    for line in _iter_tuples(f"{sqldir}/gameobject_template.sql"):
        v = _nums(line, 10)                      # entry,type,...,Data0(8),Data1(9)
        if len(v) < 10 or v[0] is None or v[1] != 3:   # type 3 = chest
            continue
        lootid = v[9]
        if lootid:
            lootid_maps.setdefault(lootid, set()).update(go_spawn.get(v[0], set()))
    return lootid_maps


def _drop_item_maps(sqldir):
    """item id -> set of instance map ids it drops in (creatures + chests)."""
    ref_to_items = _resolve_refs(sqldir)
    item_to_refs = {}
    for r, items in ref_to_items.items():
        for it in items:
            item_to_refs.setdefault(it, set()).add(r)

    cmaps = _creature_resolved_maps(sqldir)
    lootid_entries = _creature_lootid_entries(sqldir)

    def creature_owner_maps(lootid):
        # creature_loot owner is a LOOTID: resolve to the creature entries that use it
        # (and keep the lootid==entry fallback for the common case / no regression).
        ms = set(cmaps(lootid))
        for e in lootid_entries.get(lootid, ()):
            ms |= cmaps(e)
        return ms

    item_maps = _loot_item_maps(f"{sqldir}/creature_loot_template.sql", creature_owner_maps,
                                ref_to_items, item_to_refs)

    lootid_maps = _gameobject_lootid_maps(sqldir)
    go_item_maps = _loot_item_maps(f"{sqldir}/gameobject_loot_template.sql",
                                   lambda lid: lootid_maps.get(lid, set()), ref_to_items, item_to_refs)
    for item, ms in go_item_maps.items():
        item_maps.setdefault(item, set()).update(ms)
    return item_maps


def _drop_phase(sqldir):
    return {item: min((MAP_PHASE[m] for m in ms if m in MAP_PHASE), default=INF)
            for item, ms in _drop_item_maps(sqldir).items()
            if any(m in MAP_PHASE for m in ms)}


def _vendor_reqitems(sqldir, ec_items):
    # ec_items: {extendedCostId: set(reqItemIds)} from ItemExtendedCost.dbc (the
    # itemextendedcost_dbc.sql table is empty - the server uses the client DBC).
    item_reqs = {}
    for line in _iter_tuples(f"{sqldir}/npc_vendor.sql"):
        v = _nums(line, 6)                       # entry,slot,item,maxcount,incrtime,ExtendedCost
        if len(v) < 6 or v[2] is None or v[2] <= 0 or not v[5]:
            continue
        item_reqs.setdefault(v[2], set()).update(ec_items.get(v[5], set()))
    return item_reqs


def _item_ilvls(sqldir):
    # quote-aware: item names can contain commas ("Voldrethar, Dark Blade of Oblivion"),
    # which a naive comma split would misalign -> wrong ItemLevel -> wrong hardmode tag.
    out = {}
    for line in _iter_tuples(f"{sqldir}/item_template.sql"):
        ff = _split_fields(line)
        try:
            out[int(ff[0])] = int(ff[COL_ILVL])
        except (ValueError, IndexError):
            continue
    return out


# Raid loot that is script/chest-spawned: the boss "cache" gameobjects (Cache of
# Living Stone = Kologarn, Gunship Armory = ICC, Alexstrasza's Gift = Eye of
# Eternity, etc.) have no static gameobject spawn row, so they resolve to no map
# and the static DB sourcing leaves their items at phase INF. Source those from the
# AtlasLoot addon, keyed by instance-table prefix. Ordered list, first match wins.
# Anything not matched here (5-mans, PvP, tier/emblem guides, mounts) is left to the
# static DB / vendor logic. Only the earliest (min) phase is kept per item.
ATLAS_RAID_PREFIX_PHASE = [
    ("Naxx80", 1), ("Sartharion", 1), ("Malygos", 1),   # phase 1: Naxx (per-boss tables only,
                                                         #  the Naxx<Class> guides mix in later tiers)
    ("Ulduar", 2),                                       # phase 2: Ulduar
    ("Onyxia", 3), ("TrialoftheCrusader", 3),            # phase 3: Onyxia re-release, ToC raid
    ("TrialoftheChampion", 3), ("ArgentCrusade", 3),     #          ToC 5-man, ToC rep vendor
    ("ICC", 4), ("Halion", 4), ("AshenVerdict", 4),      # phase 4: ICC, Ruby Sanctum, ICC rep vendor
    # Script-summoned 5-man final bosses (and the HoR escape chest) have no spawn row,
    # so unlike normally-spawned 5-man bosses the static DB cannot reach their loot.
    ("HoRLichKing", 4),                                  # Halls of Reflection escape chest
    ("PoSTyrannus", 4),                                  # Pit of Saron - Tyrannus (rides in, summoned)
    ("VioletHoldCyanigosa", 1),                          # Violet Hold - Cyanigosa (summoned at end)
]
# Vault of Archavon is deliberately excluded: its bosses are spawned creatures (not
# script-spawned chests, so already sourced by the static DB), and AtlasLoot's
# Archavon tables rotate by arena season / tier across patches, so a single prefix
# phase would wrongly flatten later-tier PvP sets and tier tokens to phase 1.


# --- per-item raid SOURCE tags (raid, boss, size, mode) for the web pool filter ---
# AtlasLoot table KEYS encode raid+boss+size+heroic; Ulduar hardmode is not a
# separate table, so it is recovered by item level within each boss table (Ulduar
# 10-man normal=219, hardmode>=226; 25-man normal=226/232, hardmode>=239 -- the
# size from the key disambiguates the 226/232 overlap). Verified against the DB.
RAID_OF_PREFIX = [
    ("Naxx80", "Naxxramas"),
    ("Sartharion", "Obsidian Sanctum"),
    ("Malygos", "Eye of Eternity"),
    ("Ulduar", "Ulduar"),
    ("TrialoftheCrusader", "Trial of the Crusader"),
    ("ICC", "Icecrown"),
]
ULDUAR_HM_ILVL = {10: 226, 25: 239}   # >= this, within a size's table, is hardmode


def _classify_atlas_key(key):
    """AtlasLoot table key -> (raid, boss, size, heroic) or None. Skips recipe
    ('Patterns') tables; 5-man tables (TrialoftheChampion, HoR, ...) are not raids
    so they return None and stay non-raid sourced."""
    if "Patterns" in key:
        return None
    for pref, raid in RAID_OF_PREFIX:
        if key.startswith(pref):
            rest = key[len(pref):]
            size = 25 if "25Man" in rest else 10
            heroic = "HEROIC" in rest
            boss = rest
            for tok in ("25Man", "HEROIC", "_A", "_H"):
                boss = boss.replace(tok, "")
            return raid, (boss or pref), size, heroic
    return None


def raid_sources(sqldir):
    """item id -> set of (raid, boss, size, mode) raid drop sources, parsed from the
    AtlasLoot tables. mode in {'normal','heroic','hardmode'}. Ulduar hardmode is by
    item level; ToC/ICC heroic is by the key suffix; Naxx/OS/EoE are normal-only."""
    import re
    p = Path(ATLASLOOT)
    if not p.exists():
        return {}
    ilvls = _item_ilvls(sqldir)
    txt = p.read_text(encoding="utf-8", errors="replace")
    blocks = re.split(r'AtlasLoot_Data\["([^"]+)"\]\s*=\s*\{', txt)
    out = {}
    for i in range(1, len(blocks), 2):
        cls = _classify_atlas_key(blocks[i])
        if cls is None:
            continue
        raid, boss, size, heroic = cls
        body = blocks[i + 1]
        end = body.find("\n\t};")
        if end > 0:
            body = body[:end]
        for m in re.finditer(r"\{\s*\d+\s*,\s*(\d+)\s*,", body):
            iid = int(m.group(1))
            if iid <= 1:
                continue
            if raid == "Ulduar":
                mode = "hardmode" if ilvls.get(iid, 0) >= ULDUAR_HM_ILVL[size] else "normal"
            elif heroic:
                mode = "heroic"
            else:
                mode = "normal"
            out.setdefault(iid, set()).add((raid, boss, size, mode))
    return out


# raid map -> name for the DB creature path. EoE (616) is omitted on purpose: Malygos
# has no creature loot (it drops via the Alexstrasza's Gift chest), so EoE is sourced
# from AtlasLoot. ToC (649) is script-summoned (unspawned), also from AtlasLoot.
RAID_SPAWN_MAP = {533: "Naxxramas", 615: "Obsidian Sanctum", 603: "Ulduar", 631: "Icecrown"}


def _lootid_items(sqldir):
    """creature_loot lootid -> set(item ids), resolving reference_loot_template."""
    ref_to_items = _resolve_refs(sqldir)
    out = {}
    for line in _iter_tuples(f"{sqldir}/creature_loot_template.sql"):
        v = _nums(line, 3)
        if len(v) < 3 or v[0] is None:
            continue
        lid, item, ref = v
        if item:
            out.setdefault(lid, set()).add(item)
        if ref:
            out.setdefault(lid, set()).update(ref_to_items.get(ref, set()))
    return out


def raid_sources_db(sqldir):
    """item -> set of (raid, boss, size, mode) from the server DB: each raid boss's
    10N base is spawned in its raid map; difficulty_entry_1/2/3 give 25N/10H/25H, each
    with its own lootid -> creature_loot. Covers on-creature drops incl. trash/BoE.
    Ulduar hardmode is by item level within each size's table; Naxx/OS have no heroic;
    ICC uses the full 10N/25N/10H/25H chain. (EoE chest + ToC come from AtlasLoot.)"""
    ct = {}                                  # entry -> (d1,d2,d3,name,lootid)
    for line in _iter_tuples(f"{sqldir}/creature_template.sql"):
        ff = _split_fields(line)
        try:
            e = int(ff[0])
        except (ValueError, IndexError):
            continue

        def _int(i):
            try:
                return int(ff[i])
            except (ValueError, IndexError):
                return 0
        ct[e] = (_int(1), _int(2), _int(3),
                 ff[6] if len(ff) > 6 else "", _int(CREATURE_LOOTID_COL))
    spawn = {}
    for line in _iter_tuples(f"{sqldir}/creature.sql"):
        v = _nums(line, 5)
        if len(v) == 5 and v[1] is not None and v[4] is not None:
            spawn.setdefault(v[1], set()).add(v[4])
    lootitems = _lootid_items(sqldir)
    ilvls = _item_ilvls(sqldir)

    out = {}
    for base, (d1, d2, d3, name, lid) in ct.items():
        raid = next((RAID_SPAWN_MAP[m] for m in spawn.get(base, ()) if m in RAID_SPAWN_MAP), None)
        if raid is None:
            continue
        if raid == "Icecrown":              # 10N/25N/10H/25H
            variants = [(base, 10, "normal"), (d1, 25, "normal"),
                        (d2, 10, "heroic"), (d3, 25, "heroic")]
        else:                               # Naxx/OS/Ulduar: 10N/25N only
            variants = [(base, 10, "normal"), (d1, 25, "normal")]
        for entry, size, mode in variants:
            if not entry:
                continue
            elid = ct[entry][4] if entry in ct else entry
            for item in lootitems.get(elid, ()):
                m = mode
                if raid == "Ulduar":
                    m = "hardmode" if ilvls.get(item, 0) >= ULDUAR_HM_ILVL[size] else "normal"
                out.setdefault(item, set()).add((raid, name, size, m))
    return out


def raid_sources_hybrid(sqldir):
    """Union of DB creature drops and AtlasLoot, each authoritative where it has data:
      - DB covers on-creature drops incl. trash/BoE (Naxx/OS/Ulduar/ICC).
      - AtlasLoot fills chest/script loot the DB lacks: EoE (Malygos chest), ToC (script
        -summoned), Ulduar hardmode caches, ICC Gunship/Dreamwalker.
    boss is kept ONLY for Ulduar hardmode (the one per-boss toggle); every other tag
    normalizes boss to '' so DB and AtlasLoot dedupe cleanly. Verified: all Ulduar
    hardmode items are in AtlasLoot with a boss, so AtlasLoot owns hardmode attribution
    (DB Ulduar-hardmode tags are dropped to avoid inconsistent creature-name bosses)."""
    db = raid_sources_db(sqldir)
    al = raid_sources(sqldir)
    out = {}

    def add(it, r, b, s, m):
        out.setdefault(it, set()).add((r, b if (r == "Ulduar" and m == "hardmode") else "", s, m))

    for it, tags in db.items():
        for (r, b, s, m) in tags:
            if r == "Ulduar" and m == "hardmode":
                continue                              # AtlasLoot owns Ulduar hardmode + boss
            add(it, r, b, s, m)
    for it, tags in al.items():
        for (r, b, s, m) in tags:
            add(it, r, b, s, m)
    return out


# The six toggleable raids' instance maps (drop sourcing for these is replaced by the
# difficulty-tagged raid_sources). Everything else (heroics, 5-mans, Onyxia, Ruby
# Sanctum, VoA) stays "non-raid" and is gated only by its phase master toggle.
RAID_DROP_MAPS = {533, 615, 616, 603, 649, 631}   # Naxx, EoE, OS, Ulduar, ToC, ICC
RAID_OF_MAP = {533: "Naxxramas", 616: "Eye of Eternity", 615: "Obsidian Sanctum",
               603: "Ulduar", 649: "Trial of the Crusader", 631: "Icecrown"}
# AtlasLoot prefixes that are NOT one of the six toggleable raids: these are non-raid
# sources (Argent Tournament vendor, 5-mans, Onyxia, Ruby Sanctum, ICC rep) and feed
# nonraid_phase so their gear isn't dropped from the pool.
_SIXRAID_PREFIXES = {"Naxx80", "Sartharion", "Malygos", "Ulduar", "TrialoftheCrusader", "ICC"}
NONRAID_ATLAS_PREFIX_PHASE = [(pref, ph) for pref, ph in ATLAS_RAID_PREFIX_PHASE
                              if pref not in _SIXRAID_PREFIXES]


def pool_sources(sqldir, spell_path, skill_path, ec_path):
    """For the web pool filter, return (raid_sources, nonraid_phase):
      raid_sources[item] = set of (raid, boss, size, mode)  -- difficulty-tagged raid
        drops, with raid tokens propagated through vendors to the tier pieces they buy
        (so tier gear follows the raid/difficulty toggles).
      nonraid_phase[item] = earliest phase reachable WITHOUT the six toggleable raids
        (heroics, 5-mans, crafts, emblem vendors, PvP, specialty, Onyxia, Ruby Sanctum).
    An item is in a custom pool if nonraid_phase is in the enabled phases OR any raid
    source passes the raid toggles -- the two routes are OR'd, so dual-source items and
    emblem-or-token tier pieces both resolve correctly."""
    import wow_dbc
    item_maps = _drop_item_maps(sqldir)
    nonraid = {}
    for item, ms in item_maps.items():
        cand = min((MAP_PHASE[m] for m in ms
                    if m in MAP_PHASE and m not in RAID_DROP_MAPS), default=INF)
        if cand < INF:
            nonraid[item] = cand
    ilvls = _item_ilvls(sqldir)
    for item in _crafted_items(spell_path, skill_path):
        nonraid[item] = min(nonraid.get(item, INF), ilvl_phase(ilvls.get(item, 0)))
    for item, ph in _pvp_phases(sqldir).items():
        nonraid[item] = min(nonraid.get(item, INF), ph)
    for item, ph in SPECIALTY_PHASE.items():
        nonraid[item] = min(nonraid.get(item, INF), ph)
    # non-six-raid AtlasLoot sources (Argent Tournament, 5-mans, Onyxia, Ruby Sanctum,
    # ICC rep) are non-raid for the toggle tree.
    for item, ph in _atlasloot_raid_phases(NONRAID_ATLAS_PREFIX_PHASE).items():
        nonraid[item] = min(nonraid.get(item, INF), ph)

    rs = raid_sources_hybrid(sqldir)
    # Emblems drop in raids so they get raid tags, but they are CURRENCY, not gear: drop
    # their raid sources so vendor propagation doesn't smear a raid onto every emblem-
    # bought piece. Emblems still feed nonraid_phase via EMBLEM_PHASE below.
    for e in EMBLEM_IDS:
        rs.pop(e, None)
    # Six-raid drops the static DB has but AtlasLoot doesn't list (raid trash/BoE):
    # keep them available via a nonraid PHASE fallback (gated by the phase master only),
    # NOT a synthetic raid source -- a coarse raid tag would pollute the raid/difficulty
    # toggles and propagate spuriously to PvP vendor gear.
    for item, ms in item_maps.items():
        if item in rs or item in nonraid:
            continue
        raidmaps = [MAP_PHASE[m] for m in ms if m in RAID_OF_MAP]
        if raidmaps:
            nonraid[item] = min(raidmaps)
    ec_items = wow_dbc.parse_item_extended_cost(ec_path)
    vreqs = _vendor_reqitems(sqldir, ec_items)
    changed = True
    while changed:                       # fixpoint over vendor/token chains
        changed = False
        for item, reqs in vreqs.items():
            add = set()
            for r in reqs:
                add |= rs.get(r, set())
            if add - rs.get(item, set()):
                rs.setdefault(item, set()).update(add)
                changed = True
            cand = INF
            for r in reqs:
                if r in EMBLEM_PHASE:
                    cand = min(cand, EMBLEM_PHASE[r])
                elif r in nonraid:
                    cand = min(cand, nonraid[r])
            if cand < nonraid.get(item, INF):
                nonraid[item] = cand
                changed = True
    # Raid-difficulty-gated quest rewards: in the web pool, let their size-tagged raid_sources
    # gate them (EoE 10 vs 25) instead of a flat phase, so a 25-man neck can't slip into a 10-man
    # pool. Only drop the nonraid phase when raid_sources can actually gate the item.
    for item in RAID_SIZE_GATED_QUEST:
        if item in rs:
            nonraid.pop(item, None)
    return rs, {k: v for k, v in nonraid.items() if v < INF}


def _atlasloot_raid_phases(prefix_phase=None):
    """item id -> earliest phase for raid loot that is script/chest-spawned and so
    absent (or unspawned) in the static DB. Keyed by AtlasLoot instance-table prefix
    (see ATLAS_RAID_PREFIX_PHASE). Covers all 10/25 + normal/heroic variants.
    prefix_phase overrides the prefix list (used to pull only the non-six-raid
    AtlasLoot sources into the web pool's nonraid_phase)."""
    import re
    if prefix_phase is None:
        prefix_phase = ATLAS_RAID_PREFIX_PHASE
    p = Path(ATLASLOOT)
    if not p.exists():
        return {}
    txt = p.read_text(encoding="utf-8", errors="replace")
    blocks = re.split(r'AtlasLoot_Data\["([^"]+)"\]\s*=\s*\{', txt)
    out = {}
    for i in range(1, len(blocks), 2):
        key, body = blocks[i], blocks[i + 1]
        ph = next((p2 for pref, p2 in prefix_phase if key.startswith(pref)), None)
        if ph is None:
            continue
        end = body.find("\n\t};")
        if end > 0:
            body = body[:end]
        for m in re.finditer(r"\{\s*\d+\s*,\s*(\d+)\s*,", body):
            iid = int(m.group(1))
            if iid > 1:
                out[iid] = min(out.get(iid, INF), ph)
    return out


# PvP gear is marked by resilience rating (stat type 35), which never appears on
# PvE items in 3.3.5, so it is a clean PvP flag. Arena armor lags its season's
# weapons by a tier of item level, so the season NAME (not ilvl) is the authoritative
# phase for Gladiator sets; honor / Wintergrasp (Titan-Forged) gear has no season
# name and tracks item level instead. ChromieCraft unlocks arena seasons alongside
# raid tiers: S5 -> phase 1, S6 -> 2, S7 -> 3, S8 -> 4.
PVP_RESIL_STAT = 35
PVP_SEASON_PHASE = {
    "Savage Gladiator": 1, "Hateful Gladiator": 1, "Deadly Gladiator": 1,   # season 5
    "Furious Gladiator": 2,                                                  # season 6
    "Relentless Gladiator": 3,                                               # season 7
    "Wrathful Gladiator": 4,                                                 # season 8
}
COL_NAME, COL_ILVL, COL_STAT_TYPE1 = 4, 15, 27   # item_template column indices


def _pvp_phases(sqldir):
    """item id -> phase for PvP gear (resilience-bearing), gated by arena season name
    where known, else by item level. Lets the optimizer consider PvP pieces as filler
    while keeping them on the right progression tier (the --no-pvp flag drops them)."""
    out = {}
    for line in _iter_tuples(f"{sqldir}/item_template.sql"):
        f = _split_fields(line)
        if len(f) <= COL_STAT_TYPE1 + 19:
            continue
        has_resil = any(f[COL_STAT_TYPE1 + 2 * i] == str(PVP_RESIL_STAT)
                        and f[COL_STAT_TYPE1 + 2 * i + 1] not in ("0", "")
                        for i in range(10))
        if not has_resil:
            continue
        try:
            entry, ilvl, name = int(f[0]), int(f[COL_ILVL]), f[COL_NAME]
        except (ValueError, IndexError):
            continue
        ph = next((p for pref, p in PVP_SEASON_PHASE.items() if name.startswith(pref)),
                  pvp_ilvl_phase(ilvl))
        out[entry] = min(out.get(entry, INF), ph)
    return out


def _crafted_items(spell_path, skill_path):
    import wow_dbc
    created = wow_dbc.parse_created_items(spell_path)
    skill_of = wow_dbc.parse_skill_of_spell(skill_path)
    return {item for item, spell in created.items() if skill_of.get(spell) in PROFESSION_SKILLS}


def build(sqldir, spell_path, skill_path, ec_path, force=False):
    if CACHE.exists() and not force:
        try:
            ver, data = pickle.loads(CACHE.read_bytes())
            if ver == CACHE_VERSION:
                return data
        except Exception:
            pass
    print("  building phase source map (drops/chests/vendors/crafts) ...", file=sys.stderr)
    phase = _drop_phase(sqldir)
    ilvls = _item_ilvls(sqldir)
    for item in _crafted_items(spell_path, skill_path):
        phase[item] = min(phase.get(item, INF), ilvl_phase(ilvls.get(item, 0)))
    # Raid drops that are script/chest-spawned (Ulduar boss caches, ICC Gunship/
    # Dreamwalker, EoE/OS chests, ToC) from AtlasLoot, keyed by instance -> phase.
    # Applied BEFORE vendors because vendor gear can be gated by a token that is
    # itself a raid drop (e.g. Trophy of the Crusade -> tier 9).
    for item, ph in _atlasloot_raid_phases().items():
        phase[item] = min(phase.get(item, INF), ph)
    # PvP gear (resilience-marked): seasons unlock with raid tiers, gated by name/ilvl.
    for item, ph in _pvp_phases(sqldir).items():
        phase[item] = min(phase.get(item, INF), ph)
    for item, ph in SPECIALTY_PHASE.items():
        phase[item] = min(phase.get(item, INF), ph)
    # vendors: emblem -> phase, or a token/item -> its own phase. Iterate to a fixpoint
    # because a vendor item's required token can itself be vendor-sourced (token chains).
    import wow_dbc
    ec_items = wow_dbc.parse_item_extended_cost(ec_path)
    vreqs = _vendor_reqitems(sqldir, ec_items)
    changed = True
    while changed:
        changed = False
        for item, reqs in vreqs.items():
            cand = INF
            for r in reqs:
                if r in EMBLEM_PHASE:
                    cand = min(cand, EMBLEM_PHASE[r])
                elif r in phase:
                    cand = min(cand, phase[r])
            if cand < phase.get(item, INF):
                phase[item] = cand
                changed = True
    CACHE.write_bytes(pickle.dumps((CACHE_VERSION, phase)))
    return phase


# --- prenaxx sub-phase: phase 1 BEFORE Naxxramas is cleared --------------------
# "prenaxx" = everything available in pre-ULD that does NOT come from inside the
# phase-1 raids (Naxxramas / Obsidian Sanctum / Eye of Eternity) or the Emblem of
# Valor vendor. What remains: Northrend heroics, the Emblem of Heroism vendor,
# profession crafts, and PvP (arena/honor) gear.
PRENAXX_HEROIC_MAPS = {574, 575, 576, 578, 595, 599, 600, 601, 602, 604, 608, 619}
NAXX_TIER_MAPS = {533, 615, 616}        # Naxx, Obsidian Sanctum, Eye of Eternity
PRENAXX_EMBLEMS = {40752}               # Emblem of Heroism (the only prenaxx currency)
# All emblem currencies. They must NOT propagate prenaxx-availability except Heroism:
# the static 3.3.5 loot tables drop Emblem of Triumph in heroics and the vendors allow
# down-converting Triumph->Conquest->Valor->Heroism, so without this guard every tier
# token (buyable with Valor+) would wrongly chain back to a heroic and look prenaxx-ok.
EMBLEM_IDS = set(EMBLEM_PHASE) | PRENAXX_EMBLEMS   # 40752 Heroism, 40753 Valor, 45624 Conquest, ...


def prenaxx_excluded(sqldir, spell_path, skill_path, ec_path):
    """Set of item entries that are phase-1 (preuld) but NOT obtainable before
    Naxxramas: their only phase-1 source is Naxx / Obsidian Sanctum / Eye of Eternity
    or the Emblem of Valor vendor. The optimizer drops these when --phase prenaxx.

    An item is kept (prenaxx-ok) if it has ANY pre-Naxx source: a Northrend heroic
    drop, a profession craft, the Emblem of Heroism vendor (or a token chain rooted
    there), or PvP (arena/honor) gear. Items obtainable from both a heroic and Naxx
    stay in (the heroic source is pre-Naxx). Emblem currencies themselves are never
    treated as gear, and only Emblem of Heroism counts as a prenaxx purchase -- so a
    tier piece is prenaxx only when its token is Heroism-bought, not Valor/Naxx-bought."""
    phase = build(sqldir, spell_path, skill_path, ec_path)          # cached item->phase
    item_maps = _drop_item_maps(sqldir)
    prenaxx_ok = {item for item, ms in item_maps.items()
                  if (ms & PRENAXX_HEROIC_MAPS) and item not in EMBLEM_IDS}
    prenaxx_ok |= _crafted_items(spell_path, skill_path)            # profession crafts
    prenaxx_ok |= {it for it, ph in _pvp_phases(sqldir).items() if ph == 1}  # arena/honor
    prenaxx_ok -= EMBLEM_IDS                                        # emblems are currency, not gear
    # vendor items buyable with Emblem of Heroism or a prenaxx (non-emblem) token, to a
    # fixpoint over token chains. Emblem reqs other than Heroism are NOT prenaxx, which
    # stops the Triumph->...->Heroism down-conversion chain from leaking in higher tiers.
    import wow_dbc
    ec_items = wow_dbc.parse_item_extended_cost(ec_path)
    vreqs = _vendor_reqitems(sqldir, ec_items)
    changed = True
    while changed:
        changed = False
        for item, reqs in vreqs.items():
            if item in prenaxx_ok or item in EMBLEM_IDS:
                continue
            if any(r in PRENAXX_EMBLEMS or (r not in EMBLEM_IDS and r in prenaxx_ok) for r in reqs):
                prenaxx_ok.add(item); changed = True
    return {item for item, ph in phase.items() if ph == 1 and item not in prenaxx_ok}


if __name__ == "__main__":
    sqldir = "/home/august/projects/chromiecraft/data/sql/base/db_world"
    sys.path.insert(0, "/home/august/projects/tankgearer/tools")
    import wow_dbc
    paths = wow_dbc.extract()
    ph = build(sqldir, paths["Spell.dbc"], paths["SkillLineAbility.dbc"],
               paths["ItemExtendedCost.dbc"], force="--force" in sys.argv)
    from collections import Counter
    c = Counter(ph.values())
    print("items by earliest phase:", {PHASE_NAMES[k - 1]: c[k] for k in sorted(c) if k <= 4})
