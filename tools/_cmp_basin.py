"""Blind random restarts vs basin-hopping (pure-greedy and annealed). Same pools,
cap=60, set bonuses. Reports, per method: spread of final best across seeds, how many
seeds match/beat the blind best-of-40 (R40), and median climbs to reach R40."""
import pickle, sys, time, statistics

sys.path.insert(0, "tools")
import dk_tank_optimizer as G
import dk_tank_optimizer_exact as E

b = pickle.load(open("web/data/dk_bundle.pkl", "rb"))
setdata = b["setdata"]
prof = E.Profile()
cfg = E.Config(hit_target=8.0, expertise_target=26.0, avoid_weight=0.4,
               objective="survival", pool_cap=60, threat_weight=0.5)

PHASES = [("preuld", 1), ("uld", 2), ("trial", 3), ("icc", 4)]
SEEDS = range(6)
TEMPS = [0.0, 0.02]      # 0 = pure greedy basin; >0 = Metropolis acceptance
K = 4

for phase, pn in PHASES:
    items = [it for it in b["items"] if b["phase_map"].get(it.entry, 99) <= pn]
    pools = E.build_pools(items, cfg, setdata)

    t = time.time()
    R40 = max(E.optimize(pools, prof, cfg, setdata, seed=r)[1] for r in range(40))
    t_r40 = time.time() - t
    print(f"\n=== {phase} (cap60, sets) ===  blind best-of-40 = {R40:,.1f}  ({t_r40:.1f}s)")

    for temp in TEMPS:
        finals, reaches, times = [], [], []
        for sd in SEEDS:
            t = time.time()
            lo, sc, hist, rch = E.optimize_basin(pools, prof, cfg, setdata, max_climbs=40,
                                                 perturb_k=K, seed=sd, target=R40, temp_frac=temp)
            times.append(time.time() - t)
            finals.append(sc)
            reaches.append(rch if rch is not None else 99)
        n_ge = sum(1 for f in finals if f >= R40 - 1e-6)
        n_gt = sum(1 for f in finals if f > R40 + 1e-6)
        best = max(finals)
        label = "pure-greedy" if temp == 0.0 else f"annealed T={temp}"
        print(f"  basin {label:14s} k={K}: final∈[{min(finals):,.0f}..{best:,.0f}]  "
              f">=R40 {n_ge}/{len(finals)}  >R40 {n_gt}/{len(finals)}  "
              f"best Δ={(best-R40)/R40*100:+.3f}%  climbs2R40 med={statistics.median(reaches)}  "
              f"avg_t={statistics.mean(times):.1f}s")
