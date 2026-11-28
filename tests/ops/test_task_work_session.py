import json
import time
from types import SimpleNamespace

import pytest
from tests.ops.test_task_work_scope import KEY, work

from devgraph.auth.delegated_contract import canonical_json
from devgraph.ops import task_work_session as task
from devgraph.ops.task_work_scope import TaskWorkSessionRequest


@pytest.fixture
def writer(tmp_path, monkeypatch):
    from pathlib import Path

    request = TaskWorkSessionRequest.model_validate_json(
        (Path(__file__).parents[1] / "fixtures/task-work-session-request-v1.json").read_bytes()
    )
    tmp_path.chmod(0o700)
    events = []
    native = SimpleNamespace(
        child=SimpleNamespace(poll=lambda: None),
        call=lambda *args, **kw: events.append((args, kw)) or {"fixture": True},
        close=lambda: events.append("closed"),
    )
    w = task.TaskWriter(tmp_path, request, native, "fixture-handle", {})
    w.installed = True
    w.expires_at = int(time.time()) + 3600
    w.invoke = lambda args, out: {"session_id": request.request_id}
    executions = []
    reconciliations = []
    mode = ["success"]

    def result(value):
        return SimpleNamespace(model_dump=lambda **kw: value)

    class Client:
        def __init__(self, **kw):
            assert kw["base_url"] == "http://127.0.0.1:8080"

        def execute_named_work(self, *args, **kw):
            executions.append(kw)
            if mode[0] == "lost":
                raise TimeoutError("fixture lost response")
            return result(
                {
                    "receipt": {"receipt_id": "fixture-receipt"},
                    "work": {"id": "sample-issue", "version": 8},
                }
            )

        def reconcile_credential_work(self, *args, **kw):
            reconciliations.append(kw)
            return result({"state": mode[0], "receipt": {"receipt_id": "fixture-receipt"}})

    monkeypatch.setattr(task, "DevgraphHttpClient", Client)
    return SimpleNamespace(
        writer=w,
        events=events,
        executions=executions,
        reconciliations=reconciliations,
        mode=mode,
        args=dict(request=json.loads(work().canonical), idempotency_key=KEY),
    )


def test_scope_denial_precedes_custody_and_http(writer):
    s = writer
    s.args["request"]["payload"]["description"] = "Changed"
    with pytest.raises(task.TaskSessionError, match="outside_task"):
        s.writer.execute(s.args, transport=object())
    assert not s.events and not s.executions


def test_commit_journal_returns_original_result_without_second_dispatch(writer):
    s = writer
    first = s.writer.execute(s.args, transport=object())
    second = s.writer.execute(s.args, transport=object())
    assert first == second and len(s.executions) == 1
    saved = list((s.writer.root / "attempts").glob("*.json"))
    assert len(saved) == 1
    assert saved[0].stat().st_mode & 0o077 == 0
    assert KEY not in saved[0].read_text()
    assert json.loads(saved[0].read_text())["state"] == "committed"


def test_unknown_result_only_reconciles_original_never_executes_again(writer):
    s = writer
    s.mode[0] = "lost"
    with pytest.raises(task.TaskSessionError, match="outcome_unknown"):
        s.writer.execute(s.args, transport=object())
    with pytest.raises(task.TaskSessionError, match="original_task_outcome_required"):
        s.writer.execute(s.args, transport=object())
    s.mode[0] = "unknown"
    with pytest.raises(task.TaskSessionError, match="outcome_unknown"):
        s.writer.execute(s.args, reconcile=True, transport=object())
    assert len(s.executions) == 1 and len(s.reconciliations) == 1
    s.mode[0] = "committed"
    assert s.writer.execute(s.args, reconcile=True, transport=object())["state"] == "committed"
    assert len(s.executions) == 1 and len(s.reconciliations) == 2
    assert s.executions[0]["request_json"] == s.reconciliations[0]["request_json"]
    assert s.executions[0]["idempotency_key"] == s.reconciliations[0]["idempotency_key"]


def test_expiry_and_lost_custody_do_not_create_a_new_key(writer):
    s = writer
    s.writer.expires_at = int(time.time()) - 1
    with pytest.raises(task.TaskSessionError, match="expired"):
        s.writer.status()
    s.writer.expires_at = int(time.time()) + 60
    s.writer.native.child.poll = lambda: 1
    with pytest.raises(task.TaskSessionError, match="custody_lost"):
        s.writer.status()
    assert not s.events and not s.executions


def test_scope_plan_prepares_only_metadata_and_preserves_original_files(tmp_path):
    tmp_path.chmod(0o700)
    req = tmp_path / "request.json"
    key = tmp_path / "key"
    plan = tmp_path / "plan.json"
    req.write_bytes(work().canonical)
    key.write_text(KEY + "\n")
    plan.write_bytes(
        canonical_json(
            dict(
                schema="devgraph.task-work-session-plan.v1",
                requests=[dict(request_file=str(req), idempotency_file=str(key))],
                parent_assignments=[],
                lifetime_seconds=3600,
            )
        )
    )
    for p in (req, key, plan):
        p.chmod(0o600)
    before = req.read_bytes(), key.read_bytes()
    scope, lifetime = task.scope_from_plan(plan)
    assert scope.rules == {"devgraph.work.patch.v2": ("Issue/sample-issue",)} and lifetime == 3600
    assert before == (req.read_bytes(), key.read_bytes())
    data = json.loads(plan.read_text())
    data["approval"] = True
    plan.write_text(json.dumps(data))
    with pytest.raises(task.TaskSessionError):
        task.scope_from_plan(plan)


def test_wire_rejects_duplicate_fields_and_foreign_paths():
    with pytest.raises(task.TaskSessionError):
        task.parse(b'{"operation":"execute","operation":"status"}')
    with pytest.raises(task.TaskSessionError):
        task.directory("../foreign")


def test_post_dispatch_disk_failure_keeps_recovery_fence(writer, monkeypatch):
    s = writer
    replace = task.files.replace

    def fail_commit(path, raw, previous):
        if json.loads(raw).get("state") == "committed":
            raise OSError("fixture disk full after receiver committed")
        return replace(path, raw, previous)

    monkeypatch.setattr(task.files, "replace", fail_commit)
    with pytest.raises(task.TaskSessionError, match="outcome_unknown"):
        s.writer.execute(s.args, transport=object())
    monkeypatch.setattr(task.files, "replace", replace)
    with pytest.raises(task.TaskSessionError, match="original_task_outcome_required"):
        s.writer.execute(s.args, transport=object())
    s.mode[0] = "committed"
    assert s.writer.execute(s.args, reconcile=True, transport=object())["state"] == "committed"
    assert len(s.executions) == len(s.reconciliations) == 1
