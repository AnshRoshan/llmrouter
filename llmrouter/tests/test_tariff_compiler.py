"""Standalone actual offline compiler CLI, independent UTC and rate oracle."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "llmrouter" / "scripts" / "compile_fleet_tariffs.py"
BASE = ROOT / "docs" / "fleet-catalog.base.example.json"
CAT = ROOT / "docs" / "fleet-catalog.example.json"
AT = "2026-01-01T00:00:00Z"
RATE_FIELDS = ("input_per_mtok","output_per_mtok","cache_read_per_mtok",
               "cache_write_5m_per_mtok","cache_write_1h_per_mtok")


def digest(b):
    return hashlib.sha256(b).hexdigest()


def canon(value):
    return (json.dumps(value,ensure_ascii=True,sort_keys=True,indent=2,allow_nan=False)+"\n").encode()


def invoke(base=BASE,catalog=CAT,at=AT,emit=None,base_pin=None,cat_pin=None,*extra):
    args=["--base",str(base),"--base-sha256",base_pin or digest(base.read_bytes()),
          "--catalog",str(catalog),"--catalog-sha256",cat_pin or digest(catalog.read_bytes()),"--at",at]
    if emit is not None:
        args.extend(("--emit-fleet",str(emit)))
    return subprocess.run([sys.executable,"-ISB",str(SCRIPT),*args,*extra],
                          capture_output=True,timeout=30)


def report(result):
    if result.returncode:
        raise AssertionError(result.stderr.decode())
    return json.loads(result.stdout)


def by_backend(data):
    return {p["backend_id"]: p for p in data["pairs"]}


def vector(rates):
    return [rates[k] for k in RATE_FIELDS]


class TestTariffCompiler(unittest.TestCase):
    def setUp(self):
        self.base=json.loads(BASE.read_text())
        self.cat=json.loads(CAT.read_text())
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir=Path(self.tmp.name)

    def altered(self,cat=None,base=None):
        paths=[]
        for label,value,original in (("base",base,BASE),("catalog",cat,CAT)):
            if value is None:
                paths.append(original)
                continue
            p=self.dir/f"{label}.json"
            p.write_bytes(value if isinstance(value,bytes) else canon(value))
            paths.append(p)
        return paths

    def rejected(self,*,cat=None,base=None,at=AT,base_pin=None,cat_pin=None):
        b,c=self.altered(cat=cat,base=base)
        target=self.dir/"must-not-exist.json"
        result=invoke(b,c,at,target,base_pin,cat_pin)
        self.assertEqual(result.returncode,2,result.stderr.decode())
        self.assertEqual(result.stdout,b"")
        self.assertFalse(target.exists())
        return result.stderr.decode()

    def test_documented_fixture_byte_pins_are_literal_and_portable(self):
        # These are the published fixture pins, not calculated from checkout
        # bytes at runtime. .gitattributes preserves LF on CRLF checkouts.
        base_pin="5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c"
        catalog_pin="6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33"
        self.assertEqual(digest(BASE.read_bytes()),base_pin)
        self.assertEqual(digest(CAT.read_bytes()),catalog_pin)
        docs=(ROOT/"docs"/"fleet-catalog-compiler.md").read_text()
        self.assertIn("--base-sha256 "+base_pin,docs)
        self.assertIn("--catalog-sha256 "+catalog_pin,docs)
        result=report(invoke(base_pin=base_pin,cat_pin=catalog_pin))
        self.assertEqual((result["base_fleet_sha256"],result["catalog_sha256"]),(base_pin,catalog_pin))

    def test_hand_calculated_rates_diff_and_actual_v2_loader(self):
        from llmrouter.fleet_config import load_fleet
        target=self.dir/"verified.json"
        r=report(invoke(emit=target))
        p=by_backend(r)
        a,b,local=(p[k] for k in ("cloud-region-a","cloud-region-b","local-region-a"))
        self.assertEqual(r["base_fleet_sha256"],digest(BASE.read_bytes()))
        self.assertEqual(r["catalog_sha256"],digest(CAT.read_bytes()))
        self.assertEqual(r["compiled_fleet_sha256"],digest(target.read_bytes()))
        self.assertEqual(target.read_bytes(),canon(r["fleet"]))
        self.assertEqual(r["fleet"]["models"],self.base["models"])
        self.assertEqual(r["fleet"]["backends"],self.base["backends"])
        self.assertEqual({t["backend_id"] for t in r["fleet"]["pair_tariffs"]},
                         {"cloud-region-a","cloud-region-b"})
        for row,old,new,delta in [
            (a,[6,18,.6,7.5,12],[10,2,.25,11,20],[4,-16,-.35,3.5,8]),
            (b,[8,24,.8,10,16],[2,8,4,3,5],[-6,-16,3.2,-7,-11]),
            (local,[.1,.2,.1,.1,.1],[.1,.2,.1,.1,.1],[0,0,0,0,0]),
        ]:
            for field,expected in (("base_effective_rates",old),("compiled_effective_rates",new),
                                   ("delta_usd_per_mtok",delta)):
                for actual,want in zip(vector(row[field]),expected):
                    self.assertAlmostEqual(actual,want)
        self.assertEqual(local["mode"],"retain_v1")
        self.assertIsNone(local["selected"])
        self.assertEqual(a["selected"]["provenance"]["source_ref"],"fixture-a-first")
        self.assertFalse(a["selected"]["source_document_verified"])
        prices,backends=load_fleet(target)
        for backend,cold,warm in (("cloud-region-a",.042,.003),("cloud-region-b",.0122,.0202)):
            card,factor=prices.pair_price("example/cloud-large",backend,backends.spec(backend).cost_factor)
            self.assertEqual(factor,1)
            self.assertAlmostEqual(card.input_cost(4100)+card.output_cost(500),cold)
            self.assertAlmostEqual(card.input_cost(100)+card.cache_read_cost(4000)+card.output_cost(500),warm)
        base_prices,base_backends=load_fleet(BASE)
        self.assertEqual(prices.pair_price("example/local-small","local-region-a",backends.spec("local-region-a").cost_factor),
                         base_prices.pair_price("example/local-small","local-region-a",base_backends.spec("local-region-a").cost_factor))

    def test_effective_utc_boundaries_and_override_expiry(self):
        for at, a_rate, b_rate, b_mode, next_time in (
            ("2026-05-31T23:59:59Z",10,2,"catalog_tariff","2026-06-01T00:00:00Z"),
            ("2026-06-01T00:00:00Z",9,1.5,"operator_override","2026-07-01T00:00:00Z"),
            ("2026-06-30T23:59:59Z",9,1.5,"operator_override","2026-07-01T00:00:00Z"),
            ("2026-07-01T00:00:00Z",9,2,"catalog_tariff","2027-01-01T00:00:00Z"),
        ):
            with self.subTest(at=at):
                r=report(invoke(at=at))
                p=by_backend(r)
                self.assertEqual(p["cloud-region-a"]["compiled_effective_rates"]["input_per_mtok"],a_rate)
                self.assertEqual(p["cloud-region-b"]["compiled_effective_rates"]["input_per_mtok"],b_rate)
                self.assertEqual(p["cloud-region-b"]["mode"],b_mode)
                self.assertEqual(r["catalog_next_boundary_utc"],next_time)
                self.assertEqual(r["as_of_utc"],at)
        for at in ("2025-12-31T23:59:59Z","2027-01-01T00:00:00Z"):
            self.assertIn("no active tariff",self.rejected(at=at))
        for at in ("2026-01-01T00:00:00+00:00","2026-02-30T00:00:00Z","2026-01-01T00:00:60Z",
                   "2026-01-01","2026-01-01T00:00:00.1Z"):
            self.rejected(at=at)

    def test_zero_unknown_and_complete_override_never_merge_buckets(self):
        self.cat["tariffs"][0]["rates"]["input_per_mtok"]=0
        b,c=self.altered(cat=self.cat)
        r=report(invoke(b,c))
        a=by_backend(r)["cloud-region-a"]["compiled_effective_rates"]
        self.assertEqual(a["input_per_mtok"],0)
        self.assertEqual(a["cache_write_5m_per_mtok"],11)
        # Explicit null is not zero, even if that tariff's write lane might be unused.
        self.cat["tariffs"][0]["rates"]["cache_write_1h_per_mtok"]=None
        self.assertIn("unknown rate",self.rejected(cat=self.cat))
        # Complete active operator override may supersede an unknown catalog row.
        self.cat=json.loads(CAT.read_text())
        self.cat["tariffs"][-1]["rates"]["cache_read_per_mtok"]=None
        self.rejected(cat=self.cat,at="2026-05-31T23:59:59Z")
        b,c=self.altered(cat=self.cat)
        r=report(invoke(b,c,at="2026-06-01T00:00:00Z"))
        self.assertEqual(vector(by_backend(r)["cloud-region-b"]["compiled_effective_rates"]),[1.5,7,3,2,4])
        # Unknown active override must not fall through to the known catalog.
        self.cat=json.loads(CAT.read_text())
        self.cat["overrides"][0]["rates"]["output_per_mtok"]=None
        self.assertIn("unknown rate",self.rejected(cat=self.cat,at="2026-06-01T00:00:00Z"))

    def test_malformed_flat_rates_and_tier_shapes_refused_even_inactive(self):
        bad_values=(True,-1,1_000_000_001,"0.2",{"up_to_200k": 10,"above_200k": 20},[1,2])
        for value in bad_values:
            with self.subTest(value=value):
                bad=deepcopy(self.cat)
                bad["tariffs"][1]["rates"]["input_per_mtok"]=value  # inactive row still validated
                self.rejected(cat=bad)
        for field in ("prompt_token_tiers","region_multiplier","storage_per_hour"):
            bad=deepcopy(self.cat);bad["tariffs"][0][field]=1
            self.rejected(cat=bad)
        bad=deepcopy(self.cat);bad["overrides"][0]["rates"].pop("cache_write_1h_per_mtok")
        self.rejected(cat=bad)
        for number in ("1e-1000","1e1000","NaN","Infinity","1000000000.000000001"):
            raw=canon(self.cat).replace(b'"input_per_mtok": 10',f'"input_per_mtok": {number}'.encode(),1)
            self.rejected(cat=raw)

    def test_pair_coverage_overlap_and_provenance(self):
        bad=deepcopy(self.cat);bad["retain_v1_pairs"]=[]
        self.assertIn("explicit retain_v1",self.rejected(cat=bad))
        bad=deepcopy(self.cat);bad["retain_v1_pairs"].append({"model_id":"example/cloud-large","backend_id":"cloud-region-a"})
        self.assertIn("retained pair also",self.rejected(cat=bad))
        bad=deepcopy(self.cat);bad["retain_v1_pairs"].append(deepcopy(bad["retain_v1_pairs"][0]))
        self.rejected(cat=bad)
        bad=deepcopy(self.cat);bad["tariffs"][1]["valid_from"]="2026-05-31T23:59:59Z"
        self.assertIn("overlapping",self.rejected(cat=bad))
        bad=deepcopy(self.cat);bad["overrides"].append(deepcopy(bad["overrides"][0]))
        self.assertIn("overlapping",self.rejected(cat=bad))  # future overlap rejected
        bad=deepcopy(self.cat);bad["tariffs"][0]["backend_id"]="local-region-a"
        self.assertIn("unknown configured exact pair",self.rejected(cat=bad))
        bad=deepcopy(self.cat);bad["tariffs"][0]["valid_until"]=bad["tariffs"][0]["valid_from"]
        self.rejected(cat=bad)
        bad=deepcopy(self.cat);bad["tariffs"][0]["provenance"]["recorded_at_utc"]="2026-01-02T00:00:00Z"
        self.assertIn("recorded after as-of",self.rejected(cat=bad))
        bad=deepcopy(self.cat);bad["tariffs"][0]["provenance"]["source_ref"]="https://fixture.invalid"
        self.rejected(cat=bad)
        bad=deepcopy(self.cat);bad["tariffs"][0]["provenance"]["source_sha256"]="not-a-digest"
        self.rejected(cat=bad)
        declared=deepcopy(self.cat);declared["tariffs"][0]["provenance"]["source_sha256"]="a"*64
        base_path,cat_path=self.altered(cat=declared)
        provenance=by_backend(report(invoke(base_path,cat_path)))["cloud-region-a"]["selected"]
        self.assertEqual(provenance["provenance"]["source_sha256"],"a"*64)
        self.assertFalse(provenance["source_document_verified"])
        bad={"schema":self.cat["schema"],"tariffs":[],"overrides":[],
             "retain_v1_pairs":[{"model_id":m,"backend_id":b["backend_id"]}
                                 for b in self.base["backends"] for m in b["models"]]}
        self.assertIn("original fleet-v1",self.rejected(cat=bad))

    def test_byte_pin_strict_parser_and_new_output_only(self):
        changed=BASE.read_bytes()+b"\n"
        self.assertIn("SHA-256 mismatch",self.rejected(base=changed,base_pin=digest(BASE.read_bytes())))
        self.assertIn("SHA-256 mismatch",self.rejected(cat=CAT.read_bytes()+b"\n",cat_pin=digest(CAT.read_bytes())))
        self.rejected(cat=b'{"schema":"llmrouter-tariff-catalog-v1","sch\\u0065ma":"wrong","tariffs":[],"overrides":[],"retain_v1_pairs":[]}')
        self.rejected(cat=b"\xff")
        self.assertIn("1 MiB",self.rejected(cat=b" "*((1<<20)+1)))
        self.rejected(base=(ROOT/"docs/fleet-config.v2.example.json").read_bytes())
        duplicate_base=BASE.read_bytes().replace(b'"schema": "llmrouter-fleet-v1"',
                                                 b'"schema":"llmrouter-fleet-v1","schem\\u0061":"llmrouter-fleet-v1"')
        self.rejected(base=duplicate_base)
        target=self.dir/"existing.json"
        target.write_bytes(b"existing sentinel")
        bad=invoke(emit=target)
        self.assertEqual(bad.returncode,2);self.assertEqual(bad.stdout,b"")
        self.assertEqual(target.read_bytes(),b"existing sentinel")
        self.assertEqual(list(self.dir.glob(".fleet-compile-*")),[])
        baseline=invoke()
        again=invoke()
        self.assertEqual(baseline.returncode,0)
        self.assertEqual(baseline.stdout,again.stdout)

    def test_valid_input_cannot_emit_an_oversized_runtime_artifact(self):
        # 1,400 explicitly retained model memberships fit in compact pinned
        # v1/catalog bytes, but the deterministic fleet artifact exceeds 1 MiB.
        base=deepcopy(self.base);cat=deepcopy(self.cat)
        template=base["models"][-1]
        for i in range(1400):
            model=f"fixture-local-{i:04d}"
            base["models"].append({**template,"model_id":model})
            base["backends"][-1]["models"].append(model)
            cat["retain_v1_pairs"].append({"model_id":model,"backend_id":"local-region-a"})
        raw=json.dumps(base,separators=(",",":")).encode()
        self.assertLess(len(raw),1<<20)
        self.assertIn("compiled fleet exceeds runtime bounds",self.rejected(cat=cat,base=raw))

    def test_zero_legacy_factor_and_large_derived_rates_are_not_clamped(self):
        base=deepcopy(self.base)
        base["models"][0]["input_per_mtok"]=1e9
        base["models"][0]["cache"]["write_mult_1h"]=1e9
        base["backends"][0]["cost_factor"]=1e9
        base["backends"][2]["cost_factor"]=0
        b,c=self.altered(base=base)
        p=by_backend(report(invoke(b,c)))
        self.assertAlmostEqual(p["cloud-region-a"]["base_effective_rates"]["cache_write_1h_per_mtok"]/1e27,1)
        self.assertEqual(p["cloud-region-a"]["compiled_effective_rates"]["cache_write_1h_per_mtok"],20)
        self.assertEqual(vector(p["local-region-a"]["compiled_effective_rates"]),[0,0,0,0,0])


if __name__=="__main__":
    unittest.main()
