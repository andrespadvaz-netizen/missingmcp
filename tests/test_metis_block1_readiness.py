"""Synthetic owner seam, not multi-tenant acceptance. No network or real users."""
from missingmcp.metis.queue import Queue, RequestError
import pytest


def test_synthetic_owner_receipt_boundary_and_restart(tmp_path):
    path = str(tmp_path / "block1.sqlite")
    secret = "block1-synthetic-fixture"
    q = Queue(path, secret)
    req = {"request": "Contexto: METIS\nSintético", "idempotency_key": "synthetic-key-00001"}
    a = q.create("synthetic-A", req)
    b = q.create("synthetic-B", req)
    assert a["execution_id"] != b["execution_id"]
    assert q.create("synthetic-A", req)["execution_id"] == a["execution_id"]
    for owner, row in (("synthetic-A", b), ("synthetic-B", a)):
        with pytest.raises(RequestError, match="execution_not_found"):
            q.get(owner, row["execution_id"])
    first = q.next()
    assert q.claim(first)
    q.finish(first, {"status": "FAILED", "requires_review": True, "cost_known": False,
                     "cost_usd": None, "error": "synthetic_uncertain"})
    # Existing fail-closed shared pause is intentionally NOT changed. It is
    # evidence of a gap for tenant-scoped governance, not a multiuser PASS.
    assert q.next() is None
    assert q.get("synthetic-B", b["execution_id"])["context_paused"]
    q.db.close()
    q = Queue(path, secret)
    try:
        assert q.get("synthetic-A", a["execution_id"])["status"] == "FAILED"
        assert q.get("synthetic-B", b["execution_id"])["status"] == "QUEUED"
    finally:
        q.db.close()
