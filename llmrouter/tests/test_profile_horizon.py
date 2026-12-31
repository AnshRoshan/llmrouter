"""Configured agent horizons govern decisions without overriding request hints."""
import unittest

from llmrouter import (
    AgentProfile, BackendRegistry, BackendSpec, CacheSemantics, Constraints,
    Message, PriceCard, PriceRegistry, Router, RoutingRequest, WorkloadClass,
    WorkloadResolver, WorkloadSource,
)

PROFILE = "synthetic-long-session"


def router(horizon, *, pacing=False):
    cache = CacheSemantics(read_mult=.1, write_mult_5m=1.25, min_cacheable_tokens=1024)
    # Migration fixture has the same prefix economics as test_session_turns.
    # Budget fixture uses the quality/cost crossover of comparable candidates.
    prices = PriceRegistry({
        "current": PriceCard("current", 300 if pacing else 3, 1, cache,
                             quality_prior={"chat": .99 if pacing else .1}),
        "target": PriceCard("target", 1, 1, cache, quality_prior={"chat": .7 if pacing else .99}),
    })
    return Router(prices=prices, backends=BackendRegistry([
        BackendSpec("current-api", models=("current",)),
        BackendSpec("target-api", models=("target",)),
    ]), resolver=WorkloadResolver(profiles={
        PROFILE: AgentProfile(PROFILE, WorkloadClass.CHAT, expected_turns=horizon),
    }))


def request(allowed=(), *, turns=None, profile=PROFILE, budget=None):
    return RoutingRequest(
        (Message("system", "s" * 8000), Message("user", "hi")),
        agent_profile=profile, session_id="profile-session",
        expected_turns=turns, expected_gap_s=5,
        constraints=Constraints(allowed_models=frozenset(allowed),
                                budget_remaining_usd=budget),
    )


def record_three(r, *, profile=PROFILE):
    first = request(("current",), profile=profile)
    for _ in range(3):
        r.note_decision(first, r.decide(first))
    return r.sessions.peek(first.sticky_key())


class ProfileHorizon(unittest.TestCase):
    def test_horizon_changes_actual_guarded_migration_at_same_recorded_turn(self):
        for horizon, override, expected in (
            (9, None, "target"), (9, 8, "current"), (9, 0, "current"),
            (None, None, "current"), (0, None, "current"), (9.0, None, "target"),
        ):
            with self.subTest(horizon=horizon, override=override):
                r = router(horizon)
                session = record_three(r)
                d = r.decide(request(turns=override))
                self.assertEqual(d.workload_source, WorkloadSource.AGENT_PROFILE)
                self.assertEqual(d.candidates[0].model_id, "target")
                self.assertEqual((d.model_id, d.backend_id), (expected, f"{expected}-api"))
                self.assertEqual(d.switched, expected == "target")
                self.assertEqual(session.turns_seen, 3)
                hint_reasons = [x for x in d.reasons if "expected turns from agent profile" in x]
                self.assertEqual(hint_reasons, [f"expected turns from agent profile: {int(horizon)}"]
                                 if horizon is not None and override is None else [])

    def test_profile_does_not_apply_when_unselected_or_unknown(self):
        for profile in (None, "unknown"):
            with self.subTest(profile=profile):
                r = router(9)
                record_three(r, profile=profile)
                d = r.decide(request(profile=profile))
                self.assertEqual(d.model_id, "current")
                self.assertFalse(any("expected turns from agent profile" in x for x in d.reasons))

    def test_invalid_configured_hint_preserves_prior_and_explains_fallback(self):
        for bad in (False, True, -1, 1.5, float("nan"), float("inf"), 1 << 53, "9"):
            with self.subTest(bad=bad):
                r = router(bad)
                record_three(r)
                d = r.decide(request())
                self.assertEqual(d.model_id, "current")
                self.assertTrue(any("invalid agent profile expected turns" in x for x in d.reasons))
                self.assertEqual(r.sessions.peek(request().sticky_key()).turns_seen, 3)
                # An explicit request hint wins; malformed unused configuration
                # cannot introduce a second validation path.
                explicit = r.decide(request(turns=9))
                self.assertEqual(explicit.model_id, "target")
                self.assertFalse(any("invalid agent profile expected turns" in x for x in explicit.reasons))

    def test_budget_pacing_and_explanation_use_profile_total(self):
        # Use fresh sessions so no sticky migration masks the ranked winner.
        # A budget of $0.6 covers 1 expensive turn but not 9. Candidate prices
        # are synthetic modeled dollars, not real provider charges.
        short = router(1, pacing=True).decide(request(budget=.6))
        long = router(9, pacing=True).decide(request(budget=.6))
        explicit = router(9, pacing=True).decide(request(turns=1, budget=.6))
        self.assertEqual((short.model_id, long.model_id, explicit.model_id),
                         ("current", "target", "current"))
        self.assertTrue(any("expected turns from agent profile: 9" in x for x in long.reasons))
        self.assertTrue(any("budget pacing" in x for c in long.candidates if c.model_id == "current" for x in c.reasons))
        self.assertFalse(any("expected turns from agent profile" in x for x in explicit.reasons))
        modeled = long.to_payload()
        modeled["reasons"] = [x for x in modeled["reasons"]
                              if not x.startswith("expected turns from agent profile")]
        self.assertEqual(modeled, router(9, pacing=True).decide(
            request(turns=9, budget=.6)).to_payload())
        self.assertEqual(next(c.cost_usd for c in long.candidates if c.model_id == "current"),
                         .09209)
