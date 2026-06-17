"""Show WHAT basin-hopping's better preuld build changes vs best-of-40, and the
stat breakdown, to confirm it's a real gear improvement (not a scoring artifact)."""
import pickle, sys
sys.path.insert(0, "tools")
import dk_tank_optimizer as G
import dk_tank_optimizer_exact as E

b = pickle.load(open("web/data/dk_bundle.pkl", "rb"))
setdata = b["setdata"]
prof = E.Profile()
cfg = E.Config(hit_target=8.0, expertise_target=26.0, avoid_weight=0.4,
               objective="survival", pool_cap=60, threat_weight=0.5)
items = [it for it in b["items"] if b["phase_map"].get(it.entry, 99) <= 1]  # preuld
pools = E.build_pools(items, cfg, setdata)

# best-of-40 blind
gsc, glo = -1e18, None
for r in range(40):
    lo, sc = E.optimize(pools, prof, cfg, setdata, seed=r)
    if sc > gsc:
        gsc, glo = sc, lo
# basin best across the seeds that beat it (seed 0..7), keep the best
bsc, blo = -1e18, None
for sd in range(8):
    lo, sc, hist, rch = E.optimize_basin(pools, prof, cfg, setdata, max_climbs=40, perturb_k=3, seed=sd)
    if sc > bsc:
        bsc, blo = sc, lo

print(f"best-of-40 = {gsc:,.1f}    basin = {bsc:,.1f}    Δ = {(bsc-gsc)/gsc*100:+.3f}%\n")

def breakdown(lo, tag):
    c, _ = E.evaluate(lo, prof, cfg.require_sets and setdata or setdata)
    print(f"{tag}: EH={c['eh']:,.0f}  avoid={c['avoidance']:.2f}%  "
          f"crit_red={c['crit_reduction']:.2f}  hit={c['hit_pct']:.2f}  exp={c['expertise']:.1f}  "
          f"threat={c['threat']:,.0f}")
breakdown(glo, "best-of-40")
breakdown(blo, "basin     ")

gn = {k: v.name for k, v in glo.items()}
bn = {k: v.name for k, v in blo.items()}
print("\ndiffering slots (best-of-40  ->  basin):")
for k in sorted(set(gn) | set(bn)):
    if gn.get(k) != bn.get(k):
        print(f"  {k}: {gn.get(k)}   ->   {bn.get(k)}")

# set-piece counts to see if it's a set-bonus move
def sets_of(lo):
    return E.set_piece_counts(lo)
print("\nset-piece counts best-of-40:", {k: v for k, v in sets_of(glo).items() if v >= 2})
print("set-piece counts basin     :", {k: v for k, v in sets_of(blo).items() if v >= 2})
