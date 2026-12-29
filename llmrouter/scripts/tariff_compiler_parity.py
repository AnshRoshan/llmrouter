"""Compile three UTC snapshots, then consume exact artifacts in both real SDKs.

No provider calls or mandatory dependency; build the checkout's Node package.
Uses the existing shared synthetic fleet-evaluation cases.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
NODE = ROOT / "npm" / "llmrouter"
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))
from llmrouter.fleet_config import load_fleet  # noqa: E402

BASE = ROOT / "docs" / "fleet-catalog.base.example.json"
CATALOG = ROOT / "docs" / "fleet-catalog.example.json"
COMPILER = ROOT / "llmrouter" / "scripts" / "compile_fleet_tariffs.py"
CASES = ROOT / "llmrouter" / "eval" / "v0" / "cases-fleet-v2.jsonl"
PYCLI = [sys.executable, "-ISB", "-c",
         f"import runpy,sys;sys.path.insert(0,{str(ROOT / 'llmrouter' / 'src')!r});runpy.run_module('llmrouter',run_name='__main__')"]
NODECLI = ["node", str(NODE / "dist" / "cli.js")]
PROBE = """
import { loadFleet } from './dist/index.js';
const {prices,backends}=loadFleet(process.argv[1]);
console.log(JSON.stringify(['cloud-region-a','cloud-region-b'].map(b=>{
  const [card,factor]=prices.pairPrice('example/cloud-large',b,backends.spec(b).costFactor);
  return [factor,(card.inputCost(4100)+card.outputCost(500))*factor,
    (card.inputCost(100)+card.cacheReadCost(4000)+card.outputCost(500))*factor];
})));
"""
# Independent hand calculations. Four existing case inputs: 100/1000/100/1000
# tokens at the actual selected pair; 500 modeled output tokens per call.
ANCHORS = (
    ("2026-05-31T23:59:59Z", .01911, [[1,.042,.003],[1,.0122,.0202]]),
    ("2026-06-01T00:00:00Z", .01801, [[1,.0384,.0034],[1,.00965,.01565]]),
    ("2026-07-01T00:00:00Z", .01901, [[1,.0384,.0034],[1,.0122,.0202]]),
)


def run(argv, cwd=ROOT):
    p = subprocess.run(argv,cwd=cwd,capture_output=True,text=True,timeout=60)
    if p.returncode:
        raise RuntimeError(f"compiler parity subprocess failed (status {p.returncode}): {p.stderr}")
    return json.loads(p.stdout)


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def require(ok, message):
    if not ok:
        raise RuntimeError(f"compiler parity mismatch: {message}")


def main():
    if not (NODE / "dist" / "index.js").is_file():
        raise SystemExit("Build the checkout's Node SDK first: cd npm/llmrouter && npm run build")
    with tempfile.TemporaryDirectory() as temp:
        for i,(at,expected_cost,expected_rates) in enumerate(ANCHORS):
            file=Path(temp)/f"fleet-{i}.json"
            report=run([sys.executable,"-ISB",str(COMPILER),"--base",str(BASE),"--base-sha256",digest(BASE),
                        "--catalog",str(CATALOG),"--catalog-sha256",digest(CATALOG),"--at",at,
                        "--emit-fleet",str(file)])
            require(report["compiled_fleet_sha256"]==digest(file),f"{at} output digest")
            prices,backends=load_fleet(file)
            py=[]
            for backend in ("cloud-region-a","cloud-region-b"):
                card,f=prices.pair_price("example/cloud-large",backend,backends.spec(backend).cost_factor)
                py.append([f,(card.input_cost(4100)+card.output_cost(500))*f,
                           (card.input_cost(100)+card.cache_read_cost(4000)+card.output_cost(500))*f])
            js=run(["node","--input-type=module","-e",PROBE,str(file)],cwd=NODE)
            for expected,left,right in zip(expected_rates,py,js):
                require(all(abs(v-w)<1e-12 and abs(x-w)<1e-12 for v,x,w in zip(left,right,expected)),
                        f"{at} exact pair warm/cold economics")
            # Real configured CLI evaluation: same compiled digest, route mix,
            # cost and sticky outcomes. No latency-performance claim from timing.
            args=["eval","--fleet-config",str(file),"--data",str(CASES),"--fail-on-misroute","--json"]
            results=[]
            for cli in (PYCLI,NODECLI):
                r=run([*cli,*args])
                require(r["fleet_config_sha256"]==digest(file),f"{at} actual CLI scope")
                require(r["routed"]==4 and not r["pair_violations"] and not r["misroutes"],f"{at} route regression")
                require(abs(r["est_cost_usd"]-expected_cost)<1e-12,f"{at} estimated cost")
                results.append({k:v for k,v in r.items() if k not in ("decision_p50_ms","decision_p95_ms")})
            require(results[0]==results[1],f"{at} complete non-timing report")
            print(f"{at}: matching Python/Node real fleet eval, estimated fixture total ${expected_cost:.5f}")
    print("Compiled tariff parity: 3 actual UTC-selected fleet files, 12 matched CLI cases, warm/cold hand anchors")


if __name__=="__main__":
    main()
