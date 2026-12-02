import json, time
from pathlib import Path
import pytest
from sqlalchemy import text
from app.engine import Engine, MAX_WORKER_ATTEMPTS
from app.metrics import Trace, grounding


@pytest.fixture
def engine(tmp_path):
    e = Engine("sqlite:///" + str(tmp_path / "durable.db"))
    e.migrate()
    return e


def test_checkpoint_recovery_and_policy_snapshot(engine, monkeypatch):
    raw = json.loads(Path("data/suite.json").read_text())
    d = engine.register("recovery", raw)
    queued = engine.enqueue(d["id"], "fixture-baseline")
    calls = []

    def interrupt(case, target):
        calls.append(case.id)
        if len(calls) == 2:
            raise KeyboardInterrupt()
        return case.fixture, None

    monkeypatch.setattr("app.adapters.invoke", interrupt)
    with pytest.raises(KeyboardInterrupt):
        engine.work_one(queued["id"])
    partial = engine.run(queued["id"])
    assert partial["status"] == "interrupted" and partial["completed_cases"] == 1
    with engine.db.begin() as c:
        c.execute(
            text("UPDATE gate_policies SET policy=:p WHERE id=1"),
            {"p": json.dumps({"recall_at_5": 0})},
        )
    monkeypatch.setattr(
        "app.adapters.invoke", lambda case, target: (case.fixture, None)
    )
    result = engine.work_one(queued["id"])
    assert result["gate"]["passed"] and result["policy_snapshot"]["recall_at_5"] == 0.8
    with engine.db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM run_cases")).scalar() == len(raw)
        assert c.execute(text("SELECT count(*) FROM model_outputs")).scalar() == len(
            raw
        )
    assert engine.work_one(queued["id"]) is None


def test_lease_reclaim_fences_old_worker(engine):
    d = engine.register("lease", json.loads(Path("data/suite.json").read_text()))
    queued = engine.enqueue(d["id"], "fixture-baseline")
    old = engine.claim(queued["id"])
    assert old
    assert engine.claim(queued["id"]) is None
    with engine.db.begin() as c:
        c.execute(
            text("UPDATE run_jobs SET lease_until=0 WHERE run_id=:id"),
            {"id": queued["id"]},
        )
    # Expiry fences the worker immediately, even before another worker claims.
    with engine.db.begin() as c:
        with pytest.raises(RuntimeError, match="lease lost"):
            engine.checkpoint(c, queued["id"], old[1], {}, 0)
    new = engine.claim(queued["id"])
    assert new and new[1] != old[1]
    with engine.db.begin() as c:
        with pytest.raises(RuntimeError, match="lease lost"):
            engine.checkpoint(c, queued["id"], old[1], {}, 0)


@pytest.mark.parametrize("abandoned", [False, True])
def test_worker_attempt_budget_preserves_partial_results(
    engine, monkeypatch, abandoned
):
    raw = json.loads(Path("data/suite.json").read_text())
    dataset = engine.register("attempts", raw)
    run_id = engine.enqueue(dataset["id"], "fixture-baseline")["id"]

    def interrupt(case, target):
        if case.id != raw[0]["id"]:
            raise KeyboardInterrupt()
        return case.fixture, None

    monkeypatch.setattr("app.adapters.invoke", interrupt)
    for _ in range(MAX_WORKER_ATTEMPTS - int(abandoned)):
        with pytest.raises(KeyboardInterrupt):
            engine.work_one(run_id)
    if abandoned:
        assert engine.claim(run_id)
        with engine.db.begin() as c:
            c.execute(
                text("UPDATE run_jobs SET lease_until=0 WHERE run_id=:id"),
                {"id": run_id},
            )
    assert engine.work_one(run_id) is None
    run = engine.run(run_id)
    assert run["status"] == "failed"
    assert run["failure"] == "worker_attempts_exhausted"
    assert run["completed_cases"] == 1
    assert "gate" not in run


def test_claim_support_rejects_negation_and_numbers():
    def trace(answer):
        return Trace(
            answer=answer,
            structured={},
            retrieved=[{"id": "a", "text": "The service stores 10 records"}],
            citations=["a"],
        )

    assert grounding(trace("The service stores 10 records"))["supported_fraction"] == 1
    assert (
        grounding(trace("The service does not store 10 records"))["supported_fraction"]
        == 0
    )
    assert grounding(trace("The service stores 100 records"))["supported_fraction"] == 0


def test_adapter_error_fails_run_under_relaxed_policy(engine, monkeypatch):
    raw = json.loads(Path("data/suite.json").read_text())
    dataset = engine.register("adapter-errors", raw)
    baseline = engine.execute(dataset["id"], "fixture-baseline")
    monkeypatch.setattr(engine, "policy", lambda: {"task_completion": 0})

    def fail_second_case(case, target):
        if case.id == raw[1]["id"]:
            raise RuntimeError("sensitive upstream response")
        return case.fixture, None

    monkeypatch.setattr("app.adapters.invoke", fail_second_case)
    result = engine.execute(dataset["id"], "fixture-baseline")
    stored = engine.run(result["id"])
    assert stored["status"] == "failed"
    assert stored["completed_cases"] == len(raw)
    assert stored["gate"]["checks"]["task_completion"]["passed"]
    assert not stored["gate"]["checks"]["execution_integrity"]["passed"]
    assert not stored["gate"]["passed"]
    assert stored["cases"][1]["trace"]["exception"] == "RuntimeError"
    assert "sensitive upstream response" not in json.dumps(stored)
    with pytest.raises(ValueError, match="Both runs must be completed"):
        engine.compare(baseline["id"], result["id"])


def test_incomplete_fixture_cannot_pass_relaxed_policy(engine, monkeypatch):
    raw = json.loads(Path("data/suite.json").read_text())
    dataset = engine.register("incomplete", raw)
    monkeypatch.setattr(engine, "policy", lambda: {"task_completion": 0})
    result = engine.execute(dataset["id"], "fixture-regressed")
    assert result["status"] == "completed"
    assert not result["gate"]["passed"]
