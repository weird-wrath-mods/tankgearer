# Blood DK Tank Gear Optimizer (WotLK 3.3.5a)

Picks one item per slot from `item_template.sql` to build a Blood DK tank set,
accounting for set bonuses read from the client DBCs.

## Run

    python3 tools/dk_tank_optimizer.py

By default it prints a source-gated BiS set for each progression phase
(pre-ULD, Ulduar, Trial, ICC). Use `--phase <name>` for just one.

Common flags:

    --phase preuld           one phase only (preuld|uld|trial|icc|all; default all)
    --no-phase-gate          ignore sourcing, consider every item at any tier
    --min-quality 4          epics only (2=uncommon, 3=rare, 4=epic)
    --max-ilvl 226           target a progression tier (e.g. Ulduar)
    --hit-pct 8              hit-rating minimum, % (default 8 = special-attack cap)
    --expertise 26           expertise minimum (default 26 = dodge soft-cap)
    --objective eh           rank by pure effective health (default: survival = EH/(1-avoid))
    --race tauren            DK race (any of the 10); sets base stats + racials (see below)
    --cott                   Chill of the Throne: the ICC -20% dodge debuff
    --unhittable             require the avoidance cap (see "Unhittable" below)
    --unhittable-target 70   require a specific coverage % instead of 100 (implies --unhittable)
    --require-set 816:4      force >=4 pieces of set 816, optimizer fills the rest
    --no-sets                ignore set bonuses (and gems)
    --no-gems                do not gem sockets
    --jc-gems                allow Jewelcrafting Dragon's Eye gems (see caveat below)
    --no-belt-buckle         skip the Eternal Belt Buckle prismatic socket
    --no-pvp                 exclude PvP (resilience) gear; it is considered by default

## What it optimizes

1. Hard minimums: hit %, expertise (26), crit-immunity (5.6% from defense above
   400 at 0.04%/skill, plus resilience at 1%/94.27). Defense and/or resilience
   can satisfy crit-immunity, so low-defense tiers may pull in resilience gear.
2. Balance: dodge and parry use the server's real diminishing-returns formula, so
   over-stacking one is wasted and penalized automatically. DK parry caps harder
   than dodge, so optimal dodge > parry.
3. Objective: maximize effective health = HP x (Armor+16635)/16635, optionally
   divided by (1-avoidance) for a combined survival score.

## Set bonuses

ItemSet.dbc + Spell.dbc are extracted from the client (patch-enUS-3.MPQ) via
`tools/wow_dbc.py` and cached in `data/dbc/`. Stat-bearing bonuses (+stamina,
+defense, +parry rating, +resilience, +armor, etc.) are applied to the
optimization and influence which items are chosen. Most tier-set bonuses are
ability procs, not stats; those cannot be scored, so they are reported as
`[ability]` and you decide. Use `--require-set SID:N` to force a tier proc you
value and let the optimizer fill the remaining slots optimally. The SID is shown
in the SET BONUSES section.

To inspect raw set data:  `python3 tools/wow_dbc.py <substring>`

## Gems and sockets

Sockets (socketColor/socketBonus) come from item_template; gem stats and socket
bonuses come from GemProperties.dbc + SpellItemEnchantment.dbc. The gem pool is
built live from the DB and the best usable gem per role is chosen at runtime.

Gem availability is phase-gated on this server. `--gem-phase current` (default)
uses uncommon/rare Northrend cuts + Stormjewels (epic single-stat, e.g. Solid
Stormjewel +30 stam) + meta gems - everything obtainable now. `--gem-phase all`
also allows the cuttable Northrend epics (Majestic Zircon, Dreadstone, Eye of
Zul) for planning a later phase. EH barely differs since +30 stam is the same
either way. `--jc-gems` adds Dragon's Eye (does not enforce the 3-gem limit).

Each socketed item is expanded into gemming variants (all-stamina vs colour-
matched for the socket bonus, with dodge or parry hybrids in red sockets) and
the optimizer picks the best globally. Socket bonuses only apply when every
original socket's colour is matched. Every waist item gets a prismatic socket
from the Eternal Belt Buckle (free to all; not part of the socket-bonus check).

## The Tauren Blood DK profile (defaults)

Defaults model the build you specified. Override any with a flag:

    Tauren Endurance       --race-health-mult 1.05
    Veteran of Third War    +3% stam (in --stam-mult), --bonus-expertise 6
    str talents (+6%,+2%)  --str-mult 1.081
    Toughness               --armor-mult 1.10
    Forceful Deflection    --str-to-parry 0.25
    talent dodge           --bonus-dodge-pct 5
    weapon enchant          +2% stam (in --stam-mult), --bonus-def-skill 25
    base strength           --base-strength 155 (naked, for Forceful Deflection)

Base stats are authoritative, not guessed: read from `player_class_stats[class=6]
[level=80]` (BaseHP 8121, Str 175, Agi 112, Sta 160) + `player_race_stats[race]`,
combined additively as the server does in `ObjectMgr::LoadPlayerInfo`. Health =
(BaseHP + 10*stamina - 180) * race mult, with stamina scaled by `--stam-mult`. Base
agility gives non-diminishing dodge and armor. Override with `--class-base-hp/
--base-stamina/--base-strength/--base-agility`.

## Race (`--race`, default tauren)

DKs can be any of the 10 races. `--race` sets the base str/agi/sta (class base +
`player_race_stats[race]`) and the tank-relevant racials, all fully simulated:

    Tauren     +5% health (Endurance)
    Night Elf  +2% dodge (Quickness)
    Draenei    +1% hit (Heroic Presence)
    Human      +3 expertise with sword/mace      (weapon-conditional)
    Dwarf      +3 expertise with mace             (weapon-conditional)
    Orc        +5 expertise with axe              (weapon-conditional)
    others     no tank-stat racial

Weapon-conditional expertise applies only when the equipped mainhand is a matching
weapon subclass (checked against `Item.subclass`). The report's "Race benefits" line
lists only the racials that actually contribute. In the web UI the default is "Auto",
which runs the whole optimization per race and keeps the highest-scoring one.

## Chill of the Throne (`--cott`)

The ICC zone debuff: a flat -20% dodge. When set, it is subtracted from effective
dodge (and so flows into avoidance and the unhittable coverage) and is called out in
the AVOIDANCE totals. The web UI turns it on by default when ICC content is enabled.

## Unhittable / avoidance cap (`--unhittable`)

A DK has no block, so "unhittable" means avoidance alone fills the level-83 boss
combat table: miss + dodge + parry >= 100% after the boss skill reduction (raw char
sheet >= 101.50% = 100 + 0.30 miss + 2*0.60 dodge/parry). This is essentially
unreachable without block, but `--unhittable` makes it a hard constraint (the search
trades EH for avoidance until it crosses) and the report shows how far short you are.
`--unhittable-target PCT` requires a partial coverage instead of full 100.

Frost Presence is ON by default (`--presence frost`), with values verified from
the client Spell.dbc + `spell_dk.cpp`: casting Frost Presence (48263) auto-casts
61261, together giving +60% armor (MOD_BASE_RESISTANCE_PCT), +8% stamina, and
-8% all damage taken (folded into EH as x1.087). `--presence none`/`blood` off.

## How the armor multiplier works (verified in UpdateArmor / _ApplyItemBonuses)

Frost Presence (+60%) and Toughness (+10%) are both MOD_BASE_RESISTANCE_PCT.
They stack MULTIPLICATIVELY (1.10 * 1.60 = 1.76, via AddPct on a running
multiplier), and only multiply BASE_VALUE armor. Item armor is BASE_VALUE only
when class=ARMOR and subclass is Cloth/Leather/Mail/Plate/Shield. So for a DK:
plate body pieces AND cloaks (cloth) are multiplied x1.76; armor on rings, necks
and trinkets (subclass Misc) is bonus armor (TOTAL_VALUE) and is NOT multiplied.
The tool splits item armor into armor_base (multiplied) and armor_bonus (flat)
accordingly. This is the same base-vs-bonus rule that makes Druid bear armor
exclude trinket/ring armor; DK has no leather-only restriction since it wears
plate. Bonus armor *within* a plate piece (the green Armor number, stored as
ArmorDamageModifier) is also excluded: the server applies (armor - ArmorDamageModifier)
to BASE_VALUE and ArmorDamageModifier to TOTAL_VALUE. E.g. Saronite Plated Legguards
(2880 armor, 826 bonus) = 2054 multiplied + 826 flat; white-armor pieces (modifier 0)
are fully multiplied.

Procs / use effects are valued by uptime (apply_item_spells): an equip passive stat
aura counts fully; an on-use buff counts value x (duration/cooldown); an equip or
chance-on-hit proc counts value x --proc-uptime (default 0.35). Non-stat procs
(absorbs, damage reduction, AP) are listed but not scored. This also makes the DK
sigil slot useful (e.g. Sigil of the Unfaltering Knight's Icy Touch defense proc).

Trial-of-Crusader raid drops (absent from the static DB) are confirmed from the
AtlasLoot addon (10/25, normal/heroic Grand Crusader, and tribute), so trial-phase
BiS now includes the raid. Heroic ICC is already in the DB (difficulty variants).

On-equip item spells (spelltrigger=1) are read too: their stat auras (armor,
defense/dodge/parry/hit/expertise/resilience rating, stamina/str/agi) are added
to the item, with equip-spell armor going to the flat bonus-armor bucket. In
3.3.5a no item grants armor this way (all item armor is in the armor column),
but ~76 mostly pre-WotLK items grant rating via equip spells (e.g. Dreadforge
Retaliator +20 parry) that the stat columns alone would miss.

## Enchants and professions (tools/enchants.py)

Slot enchants (verified from SpellItemEnchantment.dbc) are applied to every set:
head Arcanum +37 stam/+20 def, chest Super Health +275, cloak Titanweave +16 def,
legs Frosthide +55 stam/+22 agi, boots +22 stam, bracer Major Stamina +40 (or LW
Fur Lining +102), gloves Armsman +10 parry (or Engineering Reticulated +885 armor).
The DK weapon rune is Rune of the Stoneskin Gargoyle (+25 def, +2% stam, in the
Profile); it dominates Swordshattering/Spellshattering for a PvE EH/avoid tank.

The shoulder enchant is optimized: PvP +30 stam/+15 resil (its resilience counts
toward crit-immunity) vs exalted-Hodir +20 dodge/+15 def vs scribe Master's +60
dodge/+15 def (Inscription only).

Profession choice is optimized (pick 2; varies by phase). Modeled perks:
Engineering (Reticulated +885 armor + Mind Amplification +45 stam), Blacksmithing
(+2 prismatic sockets), Jewelcrafting (3 Dragon's Eye, trial+), Enchanting (ring
+30 stam x2), Leatherworking (Fur Lining bracer +102), Mining (Toughness +60 stam),
Inscription (scribe shoulder). Force a pair with `--professions Blacksmithing,
Jewelcrafting`; `--no-professions` for enchants only; `--prof-sweep-top N` widens
the search (21 = exhaustive). Profession pairs within ~0.1% EH are ties (within
optimizer noise) - use `--professions` to compare two exactly.

## Phase gating (tools/phase_gate.py)

This is a progression server starting at 3.3.5a content, so BiS is gated by where
an item can actually be sourced in each phase, not by item level alone (a ToC or
ICC 5-man piece can share an item level with a phase-1 heroic drop but is not yet
available). Each item is mapped to its earliest phase from the authoritative DB:

- drops: creature_loot (+reference_loot) -> creature spawn map, resolving per-
  difficulty boss entries to the spawned base (creature_template.difficulty_entry).
- chest drops: gameobject_loot via gameobject_template (chest, Data1=lootId) + spawns.
- script-spawned raid loot: boss "cache" gameobjects (Cache of Living Stone = Kologarn,
  Gunship Armory, Gift of the Observer = Algalon) and summoned bosses (Pit of Saron
  Tyrannus, Halls of Reflection chest, Violet Hold Cyanigosa) have no spawn row, so
  they are sourced from the AtlasLoot addon keyed by instance -> phase.
- PvP gear: resilience-marked items are gated by arena season (S5->preULD .. S8->ICC,
  by set name; honor/Wintergrasp by item level) and considered by default; `--no-pvp`
  drops them. They rarely win (resilience is dead weight for PvE) but can as filler.
- emblem/token vendors: npc_vendor (item col 2, ExtendedCost col 5) + the client
  ItemExtendedCost.dbc (the itemextendedcost_dbc.sql table ships empty). Emblem of
  Heroism..Frost map to phases; tier tokens resolve to the token's own drop phase,
  so tier sets (Valorous Scourgeborne=pre-ULD, Sanctified Scourgelord=ICC) are gated
  correctly.
- crafted: Spell.dbc CREATE_ITEM + SkillLineAbility, gated by item level (mats:
  Titansteel/Saronite ~phase1, Crusader Orb 245 ~trial, Primordial Saronite 264 ~ICC).

Phase sources (per the server's rules): pre-ULD = Northrend heroics + Naxxramas +
Eye of Eternity + Heroism/Valor vendors + profession crafts + JC figurines; ULD
adds Ulduar; Trial adds Trial of the Crusader/Champion; ICC adds Icecrown + 5-mans.
The map is cached in data/dbc/phase_map.pkl. Items with no identified source are
treated as unavailable (excludes quest rewards, holiday-boss gear, and world-BoEs).

Set/tier bonuses are procs (not scored), so the tier is auto-picked only where a
piece is individually best; use `--require-set 898:4` (DK tank T10) to force a
tier bonus - it can give higher EH since the search doesn't coordinate multi-slot
set configs on its own.

Raid loot that is script/chest-driven and absent from the static DB (Ulduar boss
caches, ICC Gunship/Dreamwalker, ToC, EoE/OS chests) is sourced from AtlasLoot by
instance, so every raid tier is covered. Remaining unsourced gear is intentional:
holiday-boss drops (Ahune, Headless Horseman), 5-man rare/blue chests, and unused
placeholder items.

## Mechanics source (exact, not guessed)

- DR caps/formula: `src/.../StatSystem.cpp` (DK k=0.956, dodge cap 88.13, parry 47.00)
- rating coefficients: `gtcombatratings_dbc.sql` x `gtoctclasscombatratingscalar_dbc.sql`
  (DK, level 80): defense 4.9185/skill, dodge & parry 45.2502/%, hit 32.79/%,
  resilience 94.2712/% crit, expertise 8.1975/point
- DBC field offsets verified against `DBCfmt.h` (Spell 234 fields, ItemSet 53)

## Not modeled

- Non-stat proc / use effects (absorbs, flat damage reduction, AP): reported, not
  scored. Stat procs ARE averaged in by uptime (see the gems/enchants/professions
  sections above, which are all modeled).
- Ability-proc set bonuses (reported, not scored).
- Dual-wield tanking (2H weapons only).
- Sigil/relic slot: all sigils are proc items with no static stats; pick by effect.
