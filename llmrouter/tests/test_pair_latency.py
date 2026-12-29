"""Trusted latency opt-in through the actual detached Python SDK entrypoint."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import unittest

from llmrouter import (
    BackendRegistry, BackendSpec, Constraints, Message, PriceCard,
    PriceRegistry, Router, RoutingRequest, SessionPolicy, WorkloadClass, WorkloadSource,
)
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.latency_snapshot import resolve_pair_latencies

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "pair-latency-v1.json").read_text())
IDENTITY = IdentityConfig("canonical-v2", "fixture-latency")
MODEL_IDS = ("a-model", "b-model", "c-model")
PAIRS = tuple((m,"shared") for m in MODEL_IDS[:2])
SOURCE = "latency_source=trusted_attempt_p50"


def router_shared():
    prices = {m: PriceCard(m, 1, 1, quality_prior={"chat": .8}, p50_latency_ms=lat)
              for m, lat in zip(MODEL_IDS, (100, 800, 10))}
    return Router(PriceRegistry(prices), BackendRegistry([BackendSpec("shared", models=MODEL_IDS)]),
                  identity=IDENTITY)


def request(pairs=PAIRS, *, cap=None, long=False):
    messages = ((Message("system", "x" * 8000),) if long else ()) + (Message("user", "xxxx"),)
    return RoutingRequest(messages, workload=WorkloadClass.CHAT, identity=IDENTITY,
                          session_id="aff2:"+"d"*64, expected_turns=5, expected_gap_s=30,
                          constraints=Constraints(allowed_pairs=pairs,max_cost_usd=cap))


def decide(router, req, signals, now=100, session=None, context=None):
    return router.engine.decide_detached_with_latency(
        req, session, FIXTURE["context"] if context is None else context, signals, now=now)


def signal_rows(*pairs):
    s = deepcopy(FIXTURE["signals"])
    s["rows"] = [{"model_id":m,"backend_id":b,"sample_count":10,"p50_ms":p}
                 for m,b,p in pairs]
    return s


def by_model(d):
    return {c.model_id:c for c in d.candidates}


class TestPairLatencySnapshot(unittest.TestCase):
    def test_shared_hand_fixture_and_exact_baseline_fallback(self):
        r=router_shared()
        req=request()
        before=replace(r.backends.health("shared"))
        self.assertEqual(r.engine.decide_detached_with_latency(req,None,FIXTURE["context"],now=100).to_payload(),
                         r.engine.decide_detached(req,None,now=100).to_payload())
        reversed_rows={**FIXTURE["signals"],"rows":list(reversed(FIXTURE["signals"]["rows"]))}
        self.assertEqual(decide(r,req,reversed_rows).to_payload(),decide(r,req,FIXTURE["signals"]).to_payload())
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["id"]):
                signals=None if case.get("absent") else {**deepcopy(FIXTURE["signals"]),**deepcopy(case.get("patch",{}))}
                copy=deepcopy(signals)
                if case.get("reject"):
                    with self.assertRaisesRegex(ValueError, "invalid trusted latency"):
                        decide(r,req,signals,case["now"])
                    continue
                old=r.engine.decide_detached(req,None,now=case["now"])
                new=decide(r,req,signals,case["now"])
                self.assertEqual(new.model_id,case["selected"])
                self.assertEqual(new.backend_id,"shared")
                for m,c in by_model(new).items():
                    self.assertEqual(c.latency_ms,case["latency"][m])
                    self.assertAlmostEqual(c.score,case["score"][m],places=12)
                    self.assertEqual(SOURCE in c.reasons,case["applied"])
                    base=by_model(old)[m]
                    self.assertEqual((c.quality,c.cost_usd,c.affinity,c.switch_cost_usd),
                                     (base.quality,base.cost_usd,base.affinity,base.switch_cost_usd))
                if not case["applied"]:
                    self.assertEqual(new.to_payload(),old.to_payload())
                self.assertEqual(signals,copy)
        self.assertEqual(r.backends.peek_health("shared"),before)
        self.assertEqual(r.stats()["decisions"],0)
        self.assertEqual(len(r.sessions),0)
        self.assertIsNone(r.last_decision)

    def test_replace_entire_latency_and_exact_pair_not_local_registry(self):
        r=router_shared()
        health=r.backends.health("shared")
        health.ewma_latency_ms=1000
        health.in_flight=25
        before=replace(health)
        req=request()
        old=r.engine.decide_detached(req,None,now=100)
        self.assertEqual([c.latency_ms for c in old.candidates],[1125,1125])
        new=decide(r,req,FIXTURE["signals"])
        self.assertEqual(new.model_id,"b-model")
        self.assertEqual(by_model(new)["a-model"].latency_ms,1500)
        self.assertEqual(by_model(new)["b-model"].latency_ms,100)
        self.assertEqual(health,before)
        # No scope/frame/source reference leaked in public candidate explanations.
        data=json.dumps(new.to_payload())
        for k in ("scope_ref","frame_ref","source_ref","source_epoch","cohort_ref"):
            self.assertNotIn(FIXTURE["context"][k],data)

    def test_invalid_context_and_snapshot_refused_before_scorer(self):
        r=router_shared()
        req=request()
        def forbidden(*args,**kwargs):
            raise AssertionError("unexpected scoring")
        r.engine._decide=forbidden
        for context in ({**FIXTURE["context"],"session_key":"sid:aff2:"+"f"*64},
                        {**FIXTURE["context"],"max_age_ms":False},
                        {**FIXTURE["context"],"min_samples":0},
                        {**FIXTURE["context"],"max_window_ms":60001},
                        {**FIXTURE["context"],"scope_ref":"raw-tenant"},
                        {**FIXTURE["context"],"extra":"fixture"}, []):
            with self.assertRaises(ValueError):
                decide(r,req,FIXTURE["signals"],context=context)
        for now in (-1,float("nan"),float("inf"),1<<53):
            with self.assertRaises(ValueError):
                decide(r,req,FIXTURE["signals"],now=now)
        for invalid in ({**FIXTURE["signals"],"rows":FIXTURE["signals"]["rows"]*9},
                        {**FIXTURE["signals"],"metric":"other"},
                        {**FIXTURE["signals"],"rows":[{**FIXTURE["signals"]["rows"][0],"p50_ms":float("nan")}]},
                        {**FIXTURE["signals"],"rows":[{**FIXTURE["signals"]["rows"][0],"p50_ms":3600001}]}):
            with self.assertRaises(ValueError):
                decide(r,req,invalid)

    def test_no_signal_can_expand_pool_or_create_health(self):
        r=router_shared()
        req=request((PAIRS[1],))
        with self.assertRaises(ValueError):  # A is configured but unauthorized for this request.
            decide(r,req,FIXTURE["signals"])
        valid=signal_rows(("b-model","shared",0))
        self.assertEqual(decide(r,req,valid).model_id,"b-model")
        for pairs in (None,(),(("not-configured","shared"),)):
            with self.assertRaises((ValueError,RuntimeError)):
                decide(r,request(pairs),None)
        r.backends._health.pop("shared")
        with self.assertRaises(RuntimeError):
            decide(r,req,valid)
        self.assertIsNone(r.backends.peek_health("shared"))

    def test_full_coverage_cap_preserves_whole_eligible_pool(self):
        pairs=tuple(("model",f"b{i}") for i in range(17))
        r=Router(PriceRegistry({"model":PriceCard("model",1,1,quality_prior={"chat":.8})}),
                 BackendRegistry([BackendSpec(b,models=(m,)) for m,b in pairs]),identity=IDENTITY)
        req=request(pairs)
        old=r.engine.decide_detached(req,None,now=100)
        partial=signal_rows(*[(m,b,1) for m,b in pairs[1:]])  # includes pair beyond bounded map
        self.assertEqual(decide(r,req,partial).to_payload(),old.to_payload())
        self.assertEqual(len(old.candidates),17)
        with self.assertRaisesRegex(ValueError,"invalid trusted latency"):
            decide(r,req,signal_rows(*[(m,b,1) for m,b in pairs]))

    def test_backend_gates_and_no_double_counting_on_different_backends(self):
        a,b=("model","a"),("model","b")
        r=Router(PriceRegistry({"model":PriceCard("model",1,1,quality_prior={"chat":.8})}),
                 BackendRegistry([BackendSpec("a",models=("model",),max_concurrency=2,cold_start_risk=.5),
                                  BackendSpec("b",models=("model",))]),identity=IDENTITY)
        req=request((a,b))
        s=signal_rows(("model","a",250),("model","b",500))
        h=r.backends.health("a")
        h.in_flight=1
        h.ewma_latency_ms=1000
        self.assertEqual(decide(r,req,s).backend_id,"a")
        self.assertEqual(decide(r,req,s).candidates[0].latency_ms,250)
        for flight,opened,probes,limited in ((2,0,0,0),(0,101,0,0),(0,100,1,0),(0,0,0,101)):
            h.in_flight,h.open_until,h.half_open_probes,h.rate_limited_until=flight,opened,probes,limited
            before=replace(h)
            d=decide(r,req,s)
            self.assertEqual(d.backend_id,"b")
            self.assertEqual([c.backend_id for c in d.candidates],["b"])
            self.assertEqual(h,before)
        h.in_flight,h.open_until,h.half_open_probes,h.rate_limited_until=0,100,0,0
        before=replace(h)
        self.assertEqual(decide(r,req,s).backend_id,"a")
        self.assertEqual(h,before)
        r.backends._health.pop("a")
        self.assertEqual(decide(r,req,s).backend_id,"b")
        self.assertIsNone(r.backends.peek_health("a"))

    def test_measured_path_stays_read_only_and_cross_model_lock_still_applies(self):
        r=router_shared()
        req=request(long=True)
        session=SessionPolicy(req.sticky_key(),WorkloadClass.CHAT,WorkloadSource.EXPLICIT_TAG,.9,
                              "a-model","shared",90,last_seen=99,expires_at=120,turns_seen=1,
                              switched_at=95,prefix_tokens=2000,invalidators_hash=req.invalidators_fingerprint())
        before=replace(session)
        health=replace(r.backends.health("shared"))
        def forbidden(*args,**kwargs):
            raise AssertionError("unexpected mutable/classifier path")
        r.resolver.resolve=forbidden
        r.backends.health=forbidden
        for name in ("get","put","observe"):
            setattr(r.resolver.fingerprints,name,forbidden)
        for name in ("get","touch","put","peek"):
            setattr(r.sessions,name,forbidden)
        choice=decide(r,req,FIXTURE["signals"],session=session)
        self.assertEqual(choice.candidates[0].model_id,"b-model")
        self.assertEqual(choice.model_id,"a-model")
        self.assertEqual(session,before)
        self.assertEqual(r.backends.peek_health("shared"),health)
        self.assertEqual(len(r.resolver.fingerprints),0)
        self.assertEqual(len(r.sessions),0)
        self.assertIsNone(r.last_decision)

    def test_unicode_scalar_pair_id_bound_matches_shared_fixture(self):
        for case in FIXTURE["pair_id_bounds"]:
            with self.subTest(case=case["id"]):
                identifier=case["character"]*case["count"]
                pair=(identifier,identifier)
                r=Router(PriceRegistry({identifier:PriceCard(identifier,1,1,quality_prior={"chat":.8})}),
                         BackendRegistry([BackendSpec(identifier,models=(identifier,))]),identity=IDENTITY)
                s=signal_rows((identifier,identifier,123))
                if case["accepted"]:
                    d=decide(r,request((pair,)),s)
                    self.assertEqual((d.model_id,d.backend_id,d.candidates[0].latency_ms),
                                     (identifier,identifier,123))
                else:
                    with self.assertRaises(ValueError):
                        request((pair,))
                    # Even if called directly with a pretend invalid allowlist,
                    # the snapshot's own bound must reject this row.
                    with self.assertRaisesRegex(ValueError,"invalid trusted latency"):
                        resolve_pair_latencies(FIXTURE["context"],s,frozenset((pair,)),
                                               FIXTURE["context"]["session_key"],100)

    def test_exact_pair_keys_do_not_collide(self):
        pairs=(("m@x","b"),("m","x@b"))
        r=Router(PriceRegistry({m:PriceCard(m,1,1,quality_prior={"chat":.8}) for m,b in pairs}),
                 BackendRegistry([BackendSpec(b,models=(m,)) for m,b in pairs]),identity=IDENTITY)
        d=decide(r,request(pairs),signal_rows(("m@x","b",1500),("m","x@b",100)))
        self.assertEqual((d.model_id,d.backend_id),("m","x@b"))
        self.assertEqual({(c.model_id,c.backend_id):c.latency_ms for c in d.candidates},
                         {("m@x","b"):1500,("m","x@b"):100})

    def test_sticky_selection_and_budget_fallback_unchanged(self):
        r=Router(PriceRegistry({"model":PriceCard("model",1,1,quality_prior={"chat":.8})}),
                 BackendRegistry([BackendSpec("a",models=("model",),cost_factor=1),
                                  BackendSpec("b",models=("model",),cost_factor=2)]),identity=IDENTITY)
        pairs=(("model","a"),("model","b"))
        req=request(pairs,long=True)
        s=signal_rows(("model","a",1500),("model","b",100))
        session=SessionPolicy(req.sticky_key(),WorkloadClass.CHAT,WorkloadSource.EXPLICIT_TAG,.9,
                              "model","a",90,last_seen=99,expires_at=120,turns_seen=1,
                              prefix_tokens=2000,invalidators_hash=req.invalidators_fingerprint())
        before=replace(session)
        baseline=r.engine.decide_detached(req,session,now=100)
        result=decide(r,req,s,session=session)
        self.assertEqual(result.candidates[0].backend_id,"b")
        self.assertEqual(result.backend_id,"a")  # existing healthy same-model stickiness wins.
        self.assertEqual(session,before)
        self.assertEqual(baseline.backend_id,"a")
        self.assertEqual(decide(r,request(pairs,cap=0),s).backend_id,"a")
        # B measured faster but is excluded by a cap A can meet.
        capped=decide(r,request(pairs,cap=.0006),s)
        self.assertEqual([c.backend_id for c in capped.candidates],["a"])
        self.assertEqual(r.stats()["decisions"],0)
        self.assertEqual(len(r.sessions),0)


if __name__ == "__main__":
    unittest.main()
