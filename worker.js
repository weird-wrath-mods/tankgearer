// Pyodide worker: one independent CPython-on-WASM interpreter. Boots the runtime,
// mounts the verified optimizer .py files + pre-extracted bundles, then serves
// three RPC ops for the in-phase parallel funnel:
//   setup    -> build this worker's per-phase context, return the funnel plan
//   eval     -> score a subset of profession combos (the parallelised work)
//   finalize -> re-run the winner and render the report text
// Running N of these from the page spreads one phase's combo sweep across cores.

importScripts("https://cdn.jsdelivr.net/pyodide/v0.27.2/full/pyodide.js");

const PY_FILES = ["tank_core.py", "enchants.py", "dk_tank_optimizer.py", "prot_pala_optimizer.py", "runner.py"];
const BUNDLES = ["data/dk_bundle.pkl", "data/pala_bundle.pkl"];

// Cache-busting: index.html spawns us as worker.js?v=<build-hash>; carry that v onto every
// py/bundle fetch so a new deploy invalidates them all automatically. (The Pyodide CDN URL is
// already version-pinned in its path.)
const V = new URLSearchParams(self.location.search).get("v") || "";
const bust = (u) => V ? u + (u.includes("?") ? "&" : "?") + "v=" + encodeURIComponent(V) : u;

let pyodide = null;
let runner = null;
let ready = null;

async function boot() {
  postMessage({ type: "status", msg: "loading Python runtime (~6 MB, cached after first load) ..." });
  pyodide = await loadPyodide();
  pyodide.FS.mkdir("/work");
  pyodide.FS.mkdir("/work/data");
  postMessage({ type: "status", msg: "fetching optimizer code ..." });
  for (const name of PY_FILES) {
    pyodide.FS.writeFile("/work/" + name, await (await fetch(bust("py/" + name))).text());
  }
  postMessage({ type: "status", msg: "fetching item data (~2 MB) ..." });
  for (const rel of BUNDLES) {
    pyodide.FS.writeFile("/work/" + rel, new Uint8Array(await (await fetch(bust(rel))).arrayBuffer()));
  }
  pyodide.runPython(`import sys, os; sys.path.insert(0, "/work"); os.chdir("/work"); import runner`);
  runner = pyodide.globals.get("runner");
  postMessage({ type: "ready" });
}

ready = boot();

self.onmessage = async (e) => {
  const m = e.data;
  try {
    await ready;
    if (m.op === "taxonomy") {
      postMessage({ type: "taxonomyDone", id: m.id, tax: runner.get_taxonomy(m.mod, m.bundle).toString() });
    } else if (m.op === "setup") {
      const plan = runner.setup_phase(m.mod, m.bundle, pyodide.toPy(m.argv));
      postMessage({ type: "setupDone", id: m.id, plan: plan.toString() });
    } else if (m.op === "setupPool") {
      const plan = runner.setup_pool(m.mod, m.bundle, pyodide.toPy(m.argv), m.spec);
      postMessage({ type: "setupDone", id: m.id, plan: plan.toString() });
    } else if (m.op === "eval") {
      const tick = (lbl) => self.postMessage({ type: "tick", id: m.id, stage: m.stage, label: lbl == null ? "" : lbl.toString() });
      const scores = runner.eval_combos(m.combos, m.foodKey, m.restarts, tick);
      postMessage({ type: "evalDone", id: m.id, scores: scores.toString() });
    } else if (m.op === "finalize") {
      const text = runner.finalize(m.winner, m.foodKey);
      postMessage({ type: "finalizeDone", id: m.id, text: text.toString() });
    }
  } catch (err) {
    postMessage({ type: "error", id: m.id, text: String(err && err.message ? err.message : err) });
  }
};
