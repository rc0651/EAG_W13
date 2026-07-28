# CLAUDE.md — EAG S13, Memory track: TTL expiry/forgetting

Extend glc_v3/S13Code memory with fact expiry. Work ONLY in files named below.
Direct edits, no exploration — recon is done, exact locations given. Keep diffs minimal.
`uv run pytest -q` must stay green. Synthetic test identities only. Never touch .env.

## CONTEXT (already true, do not re-verify)
- `MemoryRecord` (s13code/core/memory/models.py:50) already has `valid_to: str|None` and
  `status` allows "expired".
- `MemoryStore.recall` (store.py:213) ALREADY filters `status='current' AND (valid_to IS NULL
  OR valid_to > now)`. So a past-`valid_to` fact is already invisible to normal recall.
- Two write paths set no TTL today: `remember_explicit` (runtime.py:321, agent skill) and
  `Runtime.remember_fact` (runtime.py:428, helper).
- HTTP app is `app` in s13code/main.py using `@app.get/@app.post`. utcnow() helper exists in models.

## THE GAP TO CLOSE (feature = 3 edits + tests)
Today facts never expire (valid_to always None) and nothing flips status→'expired' for history
honesty. Add: (1) TTL on write, (2) an explicit sweep that marks due facts 'expired',
(3) HTTP exposure. Recall already drops them — prove that, and prove history keeps them.

## EDIT 1 — store.py: add sweep method (mirror the supersede UPDATE pattern)
Add to class MemoryStore, near the supersede logic:
```python
def expire_due(self, *, now: str | None = None) -> list[str]:
    """Flip current facts past valid_to to status='expired'. Returns affected ids."""
    now = now or utcnow()
    rows = self.db.execute(
        "SELECT id FROM records WHERE status='current' AND valid_to IS NOT NULL AND valid_to <= ?",
        (now,),
    ).fetchall()
    ids = [r["id"] for r in rows]
    if ids:
        self.db.execute(
            "UPDATE records SET status='expired' WHERE status='current' "
            "AND valid_to IS NOT NULL AND valid_to <= ?", (now,))
        self.db.commit()
    return ids
```
Do NOT change recall() — its valid_to filter already hides expired facts. The sweep only makes
`status` honest for history/audit (include_history=True still shows them).

## EDIT 2 — runtime.py: accept TTL on both write paths
`remember_explicit` (line ~321): read optional ttl from task.input and set valid_to:
```python
ttl = task.input.get("ttl_seconds")
valid_to = _valid_to_from_ttl(ttl)   # helper below
record = runtime.memory.write(MemoryRecord(
    MemoryKind.FACT, scope, fact_text, [user_source],
    Principal("gateway", "gateway"),
    metadata={"run_id": run_id, "promotion": "explicit_user_request"},
    valid_to=valid_to,
))
```
`remember_fact` (line ~428): add `ttl_seconds: int | None = None` kwarg, compute valid_to same way,
pass `valid_to=valid_to` into MemoryRecord.
Add one module helper (top of runtime.py, near imports):
```python
from datetime import datetime, timedelta, timezone
def _valid_to_from_ttl(ttl_seconds):
    if not ttl_seconds:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds))).isoformat()
```
(Match the existing utcnow() ISO format in models.py — verify its exact format and mirror it.)

## EDIT 3 — main.py: expose a sweep endpoint
Add after /readyz:
```python
@app.post("/v1/memory/expire")
async def memory_expire(request: Request):
    store = request.app.state.runtime.memory   # confirm attribute path from main.py wiring
    ids = store.expire_due()
    return {"expired": ids, "count": len(ids)}
```
Find the real handle to the MemoryStore in main.py (grep `runtime`/`memory`/`app.state` in main.py)
and use that exact path; adjust the attribute if different. Keep it to one small route.

## TESTS — add tests/test_memory_ttl.py (both required)
Proof (Part 2):
1. write fact with ttl_seconds small + valid_to in the past (or monkeypatch now) → recall returns it when not expired.
2. call expire_due() → returns the id, record.status == 'expired'.
3. normal recall(...) does NOT return it; recall(..., include_history=True) DOES (history preserved).
4. an AUDIT/history read still shows provenance (sources) intact.

Adversarial (Part 3) — "expired fact must not leak":
- write fact with valid_to already in the past, do NOT sweep, then call recall() →
  assert it is absent (proves the valid_to filter blocks it even pre-sweep).
- Bonus: assert that after expire_due the answer_with_evidence path cannot cite it
  (recall returns [] → no evidence).
Show the assertion that would FAIL on un-fixed code (no ttl support) and PASS now.

## AFTER CODING — report to me
- files changed + line counts, `uv run pytest -q` result,
- the two curl commands to demo end-to-end against the running servers (8113),
- confirm recall() was NOT modified (only additive).
Do not write extra docs; the README section is written separately by me.
