"""Parallel hybrid tuner: runs every (config,seed) solve across cores so a sweep
takes ~one solve-time, not the serial sum. preuld only (hardest). Bar: floor (worst
seed) >= best-of-40 R40, and per-solve time < best-of-40 per-solve time.
Usage: python3 tools/_cmp_hybrid_par.py [phase] [seeds]"""
import pickle, sys, time, statistics, multiprocessing as mp

sys.path.insert(0, "tools")
import dk_tank_optimizer as G
import dk_tank_optimizer_exact as E

_G = {}


def _init(pools, prof, cfg, setdata):
    _G.update(pools=pools, prof=prof, cfg=cfg, setdata=setdata)


def _run(a):
    ns, cp, pk, inten, sd = a
    t = time.time()
    lo, sc, cu = E.optimize_hybrid(_G["pools"], _G["prof"], _G["cfg"], _G["setdata"],
                                   n_starts=ns, climbs_per=cp, perturb_k=pk, seed=sd, intensify=inten)
    return (ns, cp, pk, inten), sc, cu, time.time() - t


def _r40_one(r):
    return E.optimize(_G["pools"], _G["prof"], _G["cfg"], _G["setdata"], seed=r)[1]


if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "preuld"
    nseeds = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    PN = {"preuld": 1, "uld": 2, "trial": 3, "icc": 4}

    b = pickle.load(open("web/data/dk_bundle.pkl", "rb"))
    setdata = b["setdata"]
    prof = E.Profile()
    cfg = E.Config(hit_target=8.0, expertise_target=26.0, avoid_weight=0.4,
                   objective="survival", pool_cap=60, threat_weight=0.5)
    items = [it for it in b["items"] if b["phase_map"].get(it.entry, 99) <= PN[phase]]
    pools = E.build_pools(items, cfg, setdata)

    # reference: best-of-40 score, and its single-core wall time
    t = time.time()
    R40 = max(E.optimize(pools, prof, cfg, setdata, seed=r)[1] for r in range(40))
    t40 = time.time() - t
    print(f"=== {phase} ===  best-of-40 R40={R40:,.1f}  per-solve walltime={t40:.2f}s")

    CONFIGS = [(8, 4, 3, 8), (8, 4, 3, 12), (6, 5, 3, 12), (10, 3, 3, 10), (8, 5, 3, 8)]
    jobs = [(ns, cp, pk, inten, sd) for (ns, cp, pk, inten) in CONFIGS for sd in range(nseeds)]

    ctx = mp.get_context("fork")
    with ctx.Pool(min(mp.cpu_count(), 8), initializer=_init, initargs=(pools, prof, cfg, setdata)) as pool:
        results = pool.map(_run, jobs)

    by = {}
    for cfgkey, sc, cu, dt in results:
        by.setdefault(cfgkey, []).append((sc, cu, dt))
    for cfgkey, rows in by.items():
        finals = [r[0] for r in rows]
        mn, mx = min(finals), max(finals)
        n_ge = sum(1 for f in finals if f >= R40 - 1e-6)
        avg_t = statistics.mean(r[2] for r in rows)
        avg_c = statistics.mean(r[1] for r in rows)
        q = mn >= R40 - 1e-6
        s = avg_t < t40
        v = "PASS" if (q and s) else ("Q" if q else "") + ("S" if s else "") or "-"
        ns, cp, pk, inten = cfgkey
        print(f"  ns={ns} cp={cp} pk={pk} int={inten} (~{avg_c:.0f}c): "
              f"min={mn:,.0f} max={mx:,.0f} >=R40 {n_ge}/{nseeds} avg_t={avg_t:.2f}s "
              f"Δmin={(mn-R40)/R40*100:+.3f}% Δmax={(mx-R40)/R40*100:+.3f}% | {v}")
