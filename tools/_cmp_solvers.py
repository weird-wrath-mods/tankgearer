"""Head-to-head: greedy (best-of-N restarts) vs exact branch-and-bound, on the
SAME pools, so the only variable is the solver. Pools are built from the web
bundle (no SQL/DBC needed). Usage: python3 tools/_cmp_solvers.py [phase] [pool_cap] [restarts] [budget_s]"""
import pickle, sys, time

sys.path.insert(0, "tools")
import dk_tank_optimizer as G          # original: needed to unpickle the Item class
import dk_tank_optimizer_exact as E    # the experimental copy (greedy + optimize_exact)

phase = sys.argv[1] if len(sys.argv) > 1 else "icc"
pool_cap = int(sys.argv[2]) if len(sys.argv) > 2 else 60
restarts = int(sys.argv[3]) if len(sys.argv) > 3 else 40
budget = float(sys.argv[4]) if len(sys.argv) > 4 else 120.0

b = pickle.load(open("web/data/dk_bundle.pkl", "rb"))
items, setdata, phase_map, PN = b["items"], b["setdata"], b["phase_map"], b["PHASE_NAMES"]
pnum = (PN.index(phase) + 1) if phase in PN else 99
items = [it for it in items if phase_map.get(it.entry, 99) <= pnum]

prof = E.Profile()  # all-default Tauren DK
cfg = E.Config(hit_target=8.0, expertise_target=26.0, avoid_weight=0.4,
               objective="survival", pool_cap=pool_cap, threat_weight=0.5)
pools = E.build_pools(items, cfg, setdata)
sizes = {s: len(pools[s]) for s in E.SLOT_ORDER}
print(f"phase={phase} pnum={pnum} pool_cap={pool_cap} items={len(items)}")
print("pool sizes:", sizes)

# --- greedy best-of-N (what the tool does today) ---
t = time.time()
gsc, glo = -1e18, None
for r in range(restarts):
    lo, sc = E.optimize(pools, prof, cfg, setdata, seed=r)
    if sc > gsc:
        gsc, glo = sc, lo
tg = time.time() - t

# --- exact B&B ---
st = {}
t = time.time()
elo, esc = E.optimize_exact(pools, prof, cfg, setdata, time_budget=budget, _stats=st)
te = time.time() - t

print(f"\ngreedy(best-of-{restarts}):  score={gsc:,.1f}   {tg:.2f}s")
print(f"exact B&B:           score={esc:,.1f}   {te:.2f}s   nodes={st.get('nodes'):,}"
      f"   proven_optimal={st.get('proven')}")
gain = (esc - gsc) / gsc * 100 if gsc > 0 else 0.0
verdict = ("greedy already optimal" if abs(esc - gsc) < 1e-6
           else f"exact BEATS greedy by {gain:.3f}%" if esc > gsc
           else f"exact WORSE by {-gain:.3f}% (bug or not proven)")
print(f"verdict: {verdict}")

# show where the two builds differ
def names(lo):
    return {k: v.name for k, v in sorted(lo.items())}
gn, en = names(glo), names(elo)
diff = [(k, gn.get(k), en.get(k)) for k in sorted(set(gn) | set(en)) if gn.get(k) != en.get(k)]
if diff:
    print("\ndiffering slots (greedy -> exact):")
    for k, a, c in diff:
        print(f"  {k}: {a}  ->  {c}")
