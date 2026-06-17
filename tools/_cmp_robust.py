"""Find the smallest n_starts where the hybrid's WORST-seed floor clears best-of-40 on
EVERY phase (soundness). Quality only (scores are deterministic, so parallel contention
doesn't corrupt them). Timing measured separately for the winner."""
import pickle, sys, statistics, multiprocessing as mp
sys.path.insert(0, "tools")
import dk_tank_optimizer as G
import dk_tank_optimizer_exact as E

_G = {}
def _init(allpools, prof, cfg, setdata):
    _G.update(allpools=allpools, prof=prof, cfg=cfg, setdata=setdata)

def _job(a):
    phase, ns, cp, pk, inten, sd = a
    pools = _G["allpools"][phase]
    lo, sc, cu = E.optimize_hybrid(pools, _G["prof"], _G["cfg"], _G["setdata"],
                                   n_starts=ns, climbs_per=cp, perturb_k=pk, seed=sd, intensify=inten)
    return (phase, ns), sc

if __name__ == "__main__":
    b = pickle.load(open("web/data/dk_bundle.pkl", "rb"))
    setdata = b["setdata"]; prof = E.Profile()
    cfg = E.Config(hit_target=8.0, expertise_target=26.0, avoid_weight=0.4,
                   objective="survival", pool_cap=60, threat_weight=0.5)
    PN = {"preuld": 1, "uld": 2, "trial": 3, "icc": 4}
    allpools, R40 = {}, {}
    for ph, pn in PN.items():
        items = [it for it in b["items"] if b["phase_map"].get(it.entry, 99) <= pn]
        allpools[ph] = E.build_pools(items, cfg, setdata)
        R40[ph] = max(E.optimize(allpools[ph], prof, cfg, setdata, seed=r)[1] for r in range(40))

    NS = [10, 14, 18, 24]
    CP, PK, INT, NSEED = 4, 3, 8, 6
    jobs = [(ph, ns, CP, PK, INT, sd) for ph in PN for ns in NS for sd in range(NSEED)]
    with mp.get_context("fork").Pool(min(mp.cpu_count(), 8), initializer=_init,
                                     initargs=(allpools, prof, cfg, setdata)) as pool:
        out = pool.map(_job, jobs)
    agg = {}
    for key, sc in out:
        agg.setdefault(key, []).append(sc)
    for ph in PN:
        print(f"\n{ph}: R40={R40[ph]:,.0f}")
        for ns in NS:
            fs = agg[(ph, ns)]
            mn, mx = min(fs), max(fs)
            ok = "OK" if mn >= R40[ph] - 1e-6 else "floor<R40"
            print(f"  ns={ns:2d}: floor={mn:,.0f} ({(mn-R40[ph])/R40[ph]*100:+.3f}%) "
                  f"peak={mx:,.0f} ({(mx-R40[ph])/R40[ph]*100:+.3f}%)  {ok}")
