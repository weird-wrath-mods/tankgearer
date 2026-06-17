#!/usr/bin/env bash
# Deterministic capture of the optimizer CLI + native web-runner outputs, for
# byte-identical before/after diffing across the tank_core refactor.
# Usage: tools/_capture_golden.sh <output_dir>
set -u
OUT="${1:?usage: _capture_golden.sh <output_dir>}"
cd "$(dirname "$0")/.."
mkdir -p "$OUT"
R="--jobs 6 --restarts 12 --prof-sweep-top 4"

run() {  # run <name> <module> <args...>
  local name="$1"; local mod="$2"; shift 2
  echo "  capturing $name ..." >&2
  timeout 1200 python3 "tools/$mod.py" $R "$@" >"$OUT/$name.txt" 2>/dev/null
}

# --- DK ---
run dk_all            dk_tank_optimizer --phase all
run dk_icc_raid       dk_tank_optimizer --phase icc --cott --raid-buffs
run dk_preuld_threat  dk_tank_optimizer --phase preuld --emit-threat-stats
run dk_ungated_eh     dk_tank_optimizer --no-phase-gate --objective eh
run dk_lock_compare   dk_tank_optimizer --phase uld --lock "Warhelm of the Champion" --compare "Heart of Iron" "Royal Seal of King Llane"
run dk_noprof_nogems  dk_tank_optimizer --no-professions --no-gems

# --- Pala ---
run pala_all          prot_pala_optimizer --phase all
run pala_preuld_bv    prot_pala_optimizer --phase preuld --max-block-value
run pala_icc_unhit    prot_pala_optimizer --phase icc --unhittable --cott
run pala_ungated_eh   prot_pala_optimizer --no-phase-gate --objective eh
run pala_lock_compare prot_pala_optimizer --phase uld --lock "Valorous Redemption Faceguard" --compare "Barricade of Eternity" "Wall of Terror"
run pala_nogems_nobb  prot_pala_optimizer --no-gems --no-belt-buckle

# --- Web path (native runner, serial) ---
echo "  capturing web runner ..." >&2
PYTHONPATH=web/py timeout 600 python3 -c "
from runner import run
open('$OUT/web_pala_preuld.txt','w').write(run('prot_pala_optimizer','web/data/pala_bundle.pkl',['--phase','preuld','--restarts','12']))
open('$OUT/web_pala_icc.txt','w').write(run('prot_pala_optimizer','web/data/pala_bundle.pkl',['--phase','icc','--restarts','12']))
open('$OUT/web_dk_preuld.txt','w').write(run('dk_tank_optimizer','web/data/dk_bundle.pkl',['--phase','preuld','--restarts','12']))
open('$OUT/web_dk_icc.txt','w').write(run('dk_tank_optimizer','web/data/dk_bundle.pkl',['--phase','icc','--restarts','12']))
" 2>/dev/null
echo "done -> $OUT" >&2
