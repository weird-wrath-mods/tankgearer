"""Tune the hybrid (random-restart x basin) until it dominates blind best-of-40 in
BOTH quality (every seed >= R40) and speed (wall time < best-of-40). Usage:
  python3 tools/_cmp_hybrid.py [phases] [seeds]
phases = comma list (default preuld,uld); seeds = count (default 8)."""
import pickle, sys, time, statistics

sys.path.insert(0, "tools")
import dk_tank_optimizer as G
import dk_tank_optimizer_exact as E

b = pickle.load(open("web/data/dk_bundle.pkl", "rb"))
setdata = b["setdata"]
prof = E.Profile()
cfg = E.Config(hit_target=8.0, expertise_target=26.0, avoid_weight=0.4,
               objective="survival", pool_cap=60, threat_weight=0.5)

PN = {"preuld": 1, "uld": 2, "trial": 3, "icc": 4}
phases = (sys.argv[1].split(",") if len(sys.argv) > 1 else ["preuld", "uld"])
nseeds = int(sys.argv[2]) if len(sys.argv) > 2 else 8

# (n_starts, climbs_per, perturb_k, intensify) -> climbs ~ n_starts*climbs_per + intensify
CONFIGS = [(10, 4, 4, 10), (12, 4, 4, 12), (10, 5, 4, 10), (8, 5, 3, 15), (12, 3, 4, 15)]

for phase in phases:
    items = [it for it in b["items"] if b["phase_map"].get(it.entry, 99) <= PN[phase]]
    pools = E.build_pools(items, cfg, setdata)

    # blind best-of-40: reference quality R40 and reference wall time
    t = time.time()
    R40 = max(E.optimize(pools, prof, cfg, setdata, seed=r)[1] for r in range(40))
    t40 = time.time() - t
    print(f"\n=== {phase} ===  best-of-40 R40={R40:,.1f}  walltime={t40:.2f}s  (per-seed budget)")

    for (ns, cp, pk, inten) in CONFIGS:
        finals, climbs, times = [], [], []
        for sd in range(nseeds):
            t = time.time()
            lo, sc, cu = E.optimize_hybrid(pools, prof, cfg, setdata, n_starts=ns, climbs_per=cp,
                                           perturb_k=pk, seed=sd, intensify=inten)
            times.append(time.time() - t)
            finals.append(sc)
            climbs.append(cu)
        mn, mx = min(finals), max(finals)
        n_ge = sum(1 for f in finals if f >= R40 - 1e-6)
        avg_t = statistics.mean(times)
        q_pass = mn >= R40 - 1e-6
        s_pass = avg_t < t40
        verdict = "PASS" if (q_pass and s_pass) else ("Q" if q_pass else "") + ("S" if s_pass else "")
        print(f"  ns={ns} cp={cp} pk={pk} int={inten}: "
              f"min={mn:,.0f} max={mx:,.0f} >=R40 {n_ge}/{nseeds}  "
              f"avg_climbs={statistics.mean(climbs):.0f} avg_t={avg_t:.2f}s "
              f"| Δmin={(mn-R40)/R40*100:+.3f}% Δmax={(mx-R40)/R40*100:+.3f}% | {verdict}")
