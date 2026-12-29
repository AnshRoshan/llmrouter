"""Mirrored SDK oracle: client names remain data through inference and restart."""
import json

import pytest

from llmrouter import (
    BackendRegistry, BackendSpec, IdentityConfig, PriceCard, PriceRegistry,
    Router, RoutingRequest, WorkloadClass, WorkloadSource,
)
from llmrouter.store import restore_snapshot, take_snapshot

CLIENTS = ("__proto__", "ordinary-client", "constructor")
COUNT = 51
MODEL, BACKEND = "fixture-model", "fixture-backend"
IDENTITIES = (IdentityConfig(), IdentityConfig("canonical-v2", "fixture-client-keys"))


def make_router(identity):
    return Router(
        PriceRegistry({MODEL: PriceCard(MODEL, 1, 1)}),
        BackendRegistry([BackendSpec(BACKEND, models=(MODEL,))]),
        identity=identity,
    )


def request(identity, client, i):
    return RoutingRequest.from_payload({
        "client_id": client,
        "messages": [
            {"role": "system", "content": f"synthetic application {i}"},
            {"role": "user", "content": f"synthetic question {client} {i}"},
            {"role": "assistant", "content": "synthetic answer"},
            {"role": "user", "content": "synthetic follow-up"},
        ],
        "constraints": {"allowed_pairs": [{"model_id": MODEL, "backend_id": BACKEND}]},
    }, identity=identity)


def check_route(d):
    assert (d.model_id, d.backend_id, d.workload) == (MODEL, BACKEND, WorkloadClass.CHAT)
    assert [(c.model_id, c.backend_id) for c in d.candidates] == [(MODEL, BACKEND)]


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda i: i.scheme)
def test_all_inferred_client_keys_survive_json_restart(identity):
    r, expected = make_router(identity), {}
    for client_index, client in enumerate(CLIENTS):
        ids = set()
        for i in range(COUNT):
            req = request(identity, client, i)
            d = r.decide(req)
            check_route(d)
            assert d.workload_source is (WorkloadSource.STRUCTURAL if client_index == 0
                                         else WorkloadSource.FINGERPRINT)
            r.note_decision(req, d)
            ids.add(req.prompt_fingerprint())
        assert len(ids) == COUNT
        expected[client] = sorted(ids)

    fpr = r.resolver.fingerprints
    counts = dict.fromkeys(CLIENTS, COUNT)
    assert len(fpr) == COUNT
    assert r.stats()["decisions"] == COUNT * len(CLIENTS)
    assert fpr.cardinality_by_client() == counts
    assert fpr.volatile_clients() == CLIENTS
    assert fpr.volatile_clients(COUNT) == ()

    # Use the actual storage representation, with a JSON serialization and
    # a new router, rather than seeding synthetic fingerprint IDs.
    snap = json.loads(json.dumps(take_snapshot(r)))
    assert snap["fingerprints"]["seen_by_client"] == expected
    restored = make_router(identity)
    restore_snapshot(restored, snap)
    again = restored.resolver.fingerprints
    assert len(again) == COUNT
    assert again.cardinality_by_client() == counts
    assert again.volatile_clients() == CLIENTS
    assert again.volatile_clients(COUNT) == ()
    assert take_snapshot(restored)["fingerprints"] == snap["fingerprints"]

    for client in CLIENTS:
        d = restored.decide(request(identity, client, 0))
        check_route(d)
        assert d.workload_source is WorkloadSource.FINGERPRINT
    assert again.cardinality_by_client() == counts
    added = restored.decide(request(identity, CLIENTS[0], COUNT))
    check_route(added)
    assert added.workload_source is WorkloadSource.STRUCTURAL
    counts[CLIENTS[0]] += 1
    assert again.cardinality_by_client() == counts
    assert again.volatile_clients(COUNT) == (CLIENTS[0],)
