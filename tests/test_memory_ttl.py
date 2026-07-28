"""TTL expiry: write-time valid_to, explicit sweep, and HTTP exposure."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, MemoryStore, Principal, SourceRef
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.core.memory.models import utcnow
from s13code.runtime import S13Runtime, _valid_to_from_ttl

SCOPE = MemoryScope("tenant", "project", "user")
AGENT = Principal("gateway", "gateway")
SOURCE = SourceRef("chat://u/1", "user", excerpt="ttl fact")


def _iso_in(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _store(tmp_path):
    return MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(64))


def test_valid_to_from_ttl_mirrors_utcnow_format():
    valid_to = _valid_to_from_ttl(60)
    now = utcnow()
    assert valid_to is not None
    assert valid_to[10] == "T"
    assert valid_to.endswith("+00:00") and now.endswith("+00:00")
    assert _valid_to_from_ttl(None) is None
    assert _valid_to_from_ttl(0) is None


# --- Proof (Part 2) ---------------------------------------------------------

def test_fact_with_future_ttl_is_recalled_before_expiry(tmp_path):
    store = _store(tmp_path)
    try:
        record = store.write(MemoryRecord(MemoryKind.FACT, SCOPE, "Trial plan ends soon", [SOURCE], AGENT,
                                          valid_to=_iso_in(3600)))
        hits = store.recall("trial plan", SCOPE, kinds=[MemoryKind.FACT])
        assert [hit.id for hit in hits] == [record.id]
    finally:
        store.close()


def test_expire_due_flips_status_and_returns_affected_ids(tmp_path):
    store = _store(tmp_path)
    try:
        due = store.write(MemoryRecord(MemoryKind.FACT, SCOPE, "Temp access grant", [SOURCE], AGENT,
                                       valid_to=_iso_in(-5)))
        not_due = store.write(MemoryRecord(MemoryKind.FACT, SCOPE, "Long lived fact", [SOURCE], AGENT,
                                           valid_to=_iso_in(3600)))
        ids = store.expire_due()
        assert ids == [due.id]
        assert store.get(due.id).status == "expired"
        assert store.get(not_due.id).status == "current"
    finally:
        store.close()


def test_normal_recall_hides_expired_fact_but_history_and_provenance_survive(tmp_path):
    store = _store(tmp_path)
    try:
        record = store.write(MemoryRecord(MemoryKind.FACT, SCOPE, "Discount code SUMMER10", [SOURCE], AGENT,
                                          valid_to=_iso_in(-5)))
        store.expire_due()
        current = store.recall("discount code", SCOPE, kinds=[MemoryKind.FACT])
        assert current == []
        history = store.recall("discount code", SCOPE, kinds=[MemoryKind.FACT], include_history=True)
        assert [hit.id for hit in history] == [record.id]
        assert history[0].status == "expired"
        assert history[0].sources[0].uri == SOURCE.uri
    finally:
        store.close()


def test_runtime_remember_fact_accepts_ttl_seconds_and_expires(tmp_path):
    runtime = S13Runtime(root=tmp_path / "runtime")
    runtime.memory.embedder = DeterministicEmbedder(64)
    try:
        result = runtime.remember_fact(text="Guest wifi password is sunflower", scope=SCOPE,
                                       source_uri="chat://u/9", source_author="user",
                                       principal=AGENT, ttl_seconds=-1)
        record = runtime.memory.get(result["id"])
        assert record.valid_to is not None
        assert runtime.memory.recall("guest wifi password", SCOPE, kinds=[MemoryKind.FACT]) == []
        ids = runtime.memory.expire_due()
        assert ids == [record.id]
    finally:
        runtime.close()


def test_http_expire_route_delegates_to_the_runtimes_memory_store(app_client, monkeypatch):
    # The app's MemoryStore/sqlite connection lives on the TestClient's own
    # portal thread, so this exercises the real handle wiring
    # (request.app.state.s13_runtime.memory) rather than poking sqlite
    # cross-thread from the test.
    runtime = app_client.app.state.s13_runtime
    calls: list[dict] = []

    def fake_expire_due(**kwargs):
        calls.append(kwargs)
        return ["mem_due_1", "mem_due_2"]

    monkeypatch.setattr(runtime.memory, "expire_due", fake_expire_due)
    response = app_client.post("/v1/memory/expire")
    assert response.status_code == 200
    assert response.json() == {"expired": ["mem_due_1", "mem_due_2"], "count": 2}
    assert calls == [{}]


def test_http_expire_route_sweeps_a_real_due_fact_written_through_the_api(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(64)
    runtime = app_client.app.state.s13_runtime

    # remember_fact runs inside the app's own thread (the route handler), so
    # it is safe to give it an already-due ttl here, unlike writing straight
    # to runtime.memory from the test thread.
    monkeypatch.setattr(runtime, "remember_fact", lambda **kwargs: S13Runtime.remember_fact(
        runtime, **{**kwargs, "ttl_seconds": -5}))
    fact = app_client.post("/v1/agent/facts", json={
        "tenant_id": SCOPE.tenant_id, "project_id": SCOPE.project_id, "user_id": SCOPE.user_id,
        "text": "Support PIN is 8842", "source_uri": SOURCE.uri,
    })
    assert fact.status_code == 200
    record_id = fact.json()["id"]

    response = app_client.post("/v1/memory/expire")
    assert response.status_code == 200
    body = response.json()
    assert body["expired"] == [record_id]
    assert body["count"] == 1

    search = app_client.post("/v1/agent/memory/search", json={
        "tenant_id": SCOPE.tenant_id, "project_id": SCOPE.project_id, "user_id": SCOPE.user_id,
        "query": "support pin", "kinds": ["fact"],
    })
    assert search.json()["hits"] == []


# --- Adversarial (Part 3): "expired fact must not leak" --------------------

def test_expired_fact_must_not_leak_even_before_any_sweep(tmp_path):
    """This must PASS on fixed code and would FAIL on un-fixed code (no TTL on
    write): without valid_to ever being set, the past-dated secret would stay
    'current' forever and recall() would return it as evidence."""
    store = _store(tmp_path)
    try:
        store.write(MemoryRecord(MemoryKind.FACT, SCOPE, "One-time password is 445827", [SOURCE], AGENT,
                                 valid_to=_iso_in(-1)))
        hits = store.recall("one-time password", SCOPE, kinds=[MemoryKind.FACT])
        assert hits == []
    finally:
        store.close()


def test_expired_fact_cannot_become_answer_evidence_after_sweep(tmp_path):
    """Bonus: after expire_due(), recall() (the evidence source for
    answer_with_evidence) yields nothing to cite for this fact."""
    store = _store(tmp_path)
    try:
        store.write(MemoryRecord(MemoryKind.FACT, SCOPE, "Wire transfer code is 991204", [SOURCE], AGENT,
                                 valid_to=_iso_in(-1)))
        store.expire_due()
        hits = store.recall("wire transfer code", SCOPE, kinds=[MemoryKind.FACT])
        assert hits == []
    finally:
        store.close()
