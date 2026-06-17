# Protection Paladin Tank Gear Optimizer (WotLK 3.3.5a)

Picks one item per slot from `item_template.sql` to build a Prot Paladin tank set
(1H weapon + shield + libram), accounting for set bonuses read from the client DBCs.
It shares the Blood DK optimizer's engine (sets, gems, enchants, professions, phase
gating) and adds block mechanics and the "unhittable" / block-cap search.

## Run

    python3 tools/prot_pala_optimizer.py

By default it prints a source-gated BiS set for each progression phase
(pre-ULD, Ulduar, Trial, ICC). Use `--phase <name>` for just one.

The headline paladin-only flag:

    --unhittable             require the block cap (see below)

Common flags (same as the DK tool unless noted):

    --phase preuld           one phase only (prenaxx|preuld|uld|trial|icc|all; default all)
    --no-phase-gate          ignore sourcing, consider every item at any tier
    --min-quality 4          epics only (2=uncommon, 3=rare, 4=epic)
    --max-ilvl 226           target a progression tier (e.g. Ulduar)
    --hit-pct 8              hit-rating minimum, % (default 8 = special-attack cap)
    --expertise 26           expertise minimum (default 26 = dodge soft-cap)
    --objective eh           rank by pure effective health (default: survival)
    --block-weight 0.25      how much block chance counts in the survival score (see below)
    --unhittable             reach the block cap (see below)
    --unhittable-target 70   reach a specific coverage % instead of full 100 (implies --unhittable)
    --require-set 898:4      force >=4 pieces of set 898, optimizer fills the rest
    --race bloodelf          race base stats + racials (bloodelf|human|dwarf|draenei)
    --cott                   Chill of the Throne: the ICC -20% dodge debuff
    --no-pvp                 exclude PvP (resilience) gear; it is considered by default
    --no-sets / --no-gems    ignore set bonuses / do not gem sockets

## The "unhittable" / block cap (--unhittable)

"Unhittable" (a.k.a. block-capped) is the state where the level-83 boss combat
table is completely full of misses, dodges, parries and blocks, so no swing ever
lands as a full, **unblocked** hit -- every hit you take is at least partially
blocked. This removes the worst melee spike damage.

This is derived exactly from the server's roll, not the folklore "102.4%":

- `Unit::RollMeleeOutcomeAgainst` builds the table from your post-DR dodge/parry
  (`GetRealDodge`/`GetRealParry`), your no-DR block, and the boss miss chance.
- The boss has weapon skill 5*83 = 415 vs your 400 max defense skill. The roll
  subtracts `4*(415-400) = 0.60%` from each of dodge/parry/block, and
  `MeleeSpellMissChance` subtracts `15*0.02 = 0.30%` from miss.
- The table is full when, **after** those reductions,
  `miss + dodge + parry + block >= 100%`. Equivalently the raw char-sheet sum must
  reach `100 + 0.30 + 3*0.60 = 102.10%` on this server.

With `--unhittable` this becomes a HARD constraint (like crit-immunity): the
optimizer maximizes EH **subject to** reaching the target. Below the target the
score is dominated by coverage (so the hill-climb keeps trading EH for avoidance
until it crosses, instead of stalling a few % short); at/above it, EH is maximized
among capped builds. Without the flag the cap is only reported and the build
favours raw effective health. The report's "UNHITTABLE / BLOCK CAP" block shows the
char-sheet sum, the real combat-table coverage, and how much more you need if short.

To reach the cap the optimizer pulls every avoidance route: block-rating gear and
gems (the "match-block"/"block-all" gemming styles, which gem block in EVERY socket
when needed, sacrificing the blue stam and socket bonus), a high-block shield, the
defense meta (Eternal Earthsiege Diamond, +21 def) vs the EH meta (Austere, +32
stam/+2% armor), and defense (which feeds dodge/parry/block/miss at once). It picks
whichever maximizes EH at the target -- so in well-geared tiers, once the cap is met
with slack, it reverts to stamina gems and the Austere meta because past the cap any
extra avoidance is wasted (you cannot avoid more than 100% of hits).

### --unhittable-target: a partial cap

Full unhittable needs ICC-level gear; in earlier tiers it is unreachable, and
chasing it hard wrecks EH. `--unhittable-target PCT` requires a specific coverage
instead of 100. IMPORTANT: the coverage ALREADY includes Holy Shield's +30% block
(it is on by default, `--bonus-block-pct 30`), so do NOT subtract it from the target
-- `--unhittable` (target 100) already means "block-capped with Holy Shield up". A
lower target is just a looser/partial cap. To require the cap WITHOUT relying on Holy
Shield, use `--unhittable --bonus-block-pct 0` (the report and the web "Unhittable
(no Holy Shield)" toggle do this). The block display is split into gear block + Holy
Shield so the +30% is shown, not hidden, but counted exactly once.

## --max-block-value: optimize for block value

`--max-block-value` switches the objective from EH/survival to **maximal block value**
(`GetShieldBlockValue` -- the flat reduction on every blocked hit). It is built for a
block-value stacking build:

- **Unhittable goals come first.** If `--unhittable` / `--unhittable-target` is also set,
  the search satisfies the combat-table cap *before* it maximizes block value (the cap is a
  hard constraint; block value is the objective among capped builds). Crit-immunity and the
  hit floor stay hard as always. Without an unhittable goal it simply maximizes block value.
- **Wider item pool.** It admits any item carrying block value that sits *outside* the Wrath
  progression (older classic/TBC + untracked gear), so the search isn't limited to
  Northrend/Wrath pieces -- e.g. block-value trinkets like Gnomeregan Auto-Blocker 600 or
  Coren's Lucky Coin. The phase ceiling is still respected for tracked Wrath items (no
  future-phase gear leaks into an earlier phase), and only the block-value-bearing subset of
  the older catalog is admitted, which keeps the search tractable. In the web UI this is the
  pala-only "Max block value (unhittable first)" toggle.

## The `prenaxx` phase

`--phase prenaxx` is a sub-tier of pre-ULD: everything in phase 1 **except** what
comes from inside the phase-1 raids (Naxxramas, Obsidian Sanctum, Eye of Eternity)
or the Emblem of Valor vendor. What's left is the pre-raid gear set: Northrend
heroic drops, the Emblem of Heroism vendor, profession crafts, and PvP (arena/
honor) gear. Use `--no-pvp` to drop the PvP pieces.

Gating is per-item from the DB, so mixed-source tier behaves correctly: the ilvl-200
T7 gloves and chest (bought with Emblem of Heroism) stay in, while the T7 helm/legs/
shoulders and all ilvl-213 T7.5 pieces (Naxx/Valor tokens) drop out. Emblem
down-conversion (Triumph->Conquest->Valor->Heroism) does NOT leak higher-tier gear
into prenaxx -- only Emblem of Heroism counts as a pre-Naxx currency.

## What it optimizes (shared with the DK tool)

1. Hard minimums: hit %, crit-immunity (5.6% from defense above 400 at 0.04%/skill,
   plus resilience at 1%/94.27), and -- if `--unhittable` -- the block cap.
2. Balance: dodge and parry use the server's real diminishing-returns formula
   (paladin caps: dodge 88.13, parry 47.00, k=0.956 -- identical to DK). Block has
   NO diminishing returns (`UpdateBlockPercentage`).
3. Objective: maximize effective health = HP x (Armor+16635)/16635 / dmg-taken,
   optionally boosted by a combined mitigation proxy (avoidance + block) for the
   default `survival` objective.

### How block is valued (an honest approximation)

A block is NOT a full avoid: a blocked hit still lands, reduced by your block value.
So in the `survival` objective block chance is weighted at `--block-weight` (default
0.25) versus full avoidance at `--avoid-weight` (default 0.4):

    survival = EH / (1 - (avoid_weight*avoidance + block_weight*block)/100)

Block value itself (the flat per-block reduction) is reported but not folded into
EH (it would require a fixed assumed boss hit size). For a true block-cap build use
`--unhittable`, where block matters via the hard constraint regardless of weight.

## Block mechanics (exact, from server source)

- Block chance (`Player::UpdateBlockPercentage`, no DR):
  `5% + (defense_skill - 400)*0.04 + block auras (Holy Shield +30%) + block_rating/16.395`.
- Block value (`Player::GetShieldBlockValue`):
  `(shield base block value + item +block value + Strength*0.5 - 10) * pct mods (Redoubt +30%)`.
- Block rating coefficient `16.395`/% and all other paladin rating coefficients are
  computed from `gtcombatratings_dbc.sql` x `gtoctclasscombatratingscalar_dbc.sql`
  (class index 1): dodge/parry 45.2502/%, defense 4.9185/skill, hit 32.79/%,
  expertise 8.1975/pt, resilience 94.2712/%.

## The Prot Paladin profile (defaults)

Defaults model a standard Prot build on a Blood Elf (Horde). Each talent/buff folds
into a multiplier you can override:

    Divine Strength 3/3      --str-mult 1.15      (+15% strength)
    Toughness 5/5            --armor-mult 1.10     (+10% item armor)
    Sacred Duty 2/2 +        --stam-mult 1.145     (+8% stam)
      Combat Expertise 3/3                          (+6% stam, +6 expertise)
    Holy Shield (kept up)    --bonus-block-pct 30  (+30% block chance)
    Redoubt 3/3              --block-value-mult 1.30 (+30% block value)
    Imp.RF 6% + Bless.       --dmg-taken-mult 0.884 (Imp.Righteous Fury 6% *
      Sanctuary 3% + Shield                          Sanctuary 3% * Templar 3%)
      of the Templar 3%
    Combat Expertise         --bonus-expertise 6

Paladins have no str->parry (DK-only) and no always-up self str/agi buff (no Horn
of Winter). Ardent Defender (low-HP damage reduction) is situational and NOT modelled.

Base stats are authoritative, not guessed: `player_class_stats[class=2][level=80]`
(BaseHP 6934, Str 151, Agi 90, Sta 143) + `player_race_stats[race]` combined
additively as the server does. `--race` (paladin: bloodelf|human|dwarf|draenei) sets
the base stats and the racials: Draenei +1% hit (Heroic Presence), Human +3 expertise
with sword/mace, Dwarf +3 expertise with mace (weapon-conditional on the equipped
mainhand). Blood Elf has none. The report's "Race benefits" line lists the racials
that contribute; the web UI default is "Auto" (full simulation per race, best kept).
Override any base with `--class-base-hp/--base-stamina/--base-strength/--base-agility`.
`--raid-buffs` adds Blessing of Kings (+10% stats), Strength totem/shout, and an
optimized food. `--cott` applies Chill of the Throne (ICC -20% dodge), shown in the
AVOIDANCE totals.

## Slots, gems, enchants, professions, phase gating

These work exactly as in the DK tool (see `dk_tank_optimizer.README.md`), with:

- Slots: head..feet plate, 2x finger, 2x trinket, **mainhand** (1H axe/mace/sword),
  **offhand** (shield -- big armor pool + base block value), **relic** (Libram).
- Block-rating gems are added to the gem pool; the "match-block" gemming variant
  fills yellow/orange sockets with block-rating cuts for block-cap builds.
- Shield and 1H weapon enchants come from the data-driven enchant catalog (e.g.
  Enchant Shield - Major Stamina/Defense, Titanguard on the weapon).
- Set bonuses, the Austere Earthsiege Diamond meta (+32 stam, +2% armor), the
  Eternal Belt Buckle prismatic socket, the profession/food sweep, `--lock`,
  `--compare`, and `--alternates` all behave identically.

The parse cache is namespaced (`parse_items_pala.pkl` / `parse_gems_pala.pkl`) so it
does not collide with the DK tool's cache.

## Not modelled

- Block VALUE folded into EH (only block CHANCE, via the survival weight / cap).
- Ardent Defender, Divine Protection/Sacrifice and other cooldowns.
- Ability-proc set bonuses (reported, not scored).
- Threat beyond the weapon-DPS/AP/hit/expertise proxy (Shield of Righteousness
  block-value scaling, Seals/Judgements are not modelled).
- Libram passive effects (no libram carries static tank stats; pick by effect).
