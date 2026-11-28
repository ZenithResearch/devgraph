import copy
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.ops.test_owner_named_work import setup as _owner_setup
from tests.ops.test_owner_named_work import sign
from tests.ops.test_task_work_scope import scope

from devgraph.auth.delegated_contract import canonical_json
from devgraph.ops import owner_task_work as task
from devgraph.ops.task_work_scope import TaskWorkSessionRequest

setup = _owner_setup


def task_commands(s):
    commands = task.OwnerTaskWorkCommands(
        s.commands.upgrade, s.commands.audit, clock=lambda: s.now[0]
    )
    commands.binding = s.commands.binding
    commands.native = s.commands.native
    request = TaskWorkSessionRequest.model_validate(
        dict(
            schema="devgraph.task-work-session-request.v1",
            request_id="23" * 16,
            resource_id=s.action["request"]["resource_id"],
            saved_signer_public_key=s.action["request"]["signer_public_key"],
            signer_public_key=Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex(),
            installation_id="45" * 16,
            lifetime_seconds=3600,
            scope=json.loads(canonical_json(scope())),
        )
    )
    action = dict(
        s.action,
        schema=task.SCHEMA,
        action="admit_task_work_session",
        action_id=request.request_id,
        request=json.loads(canonical_json(request)),
    )
    return commands, action


def test_one_human_consent_admits_all_and_only_task_effects(setup):
    s = setup
    commands, action = task_commands(s)
    before = s.native[0]
    challenge = commands.challenge(s.public, "34" * 16, action)
    publication = (
        s.cfg.write_native_policy_file.parent
        / "task-session-admissions"
        / (action["action_id"] + ".json")
    )
    assert not s.commits and not publication.exists()
    result = commands.execute(challenge, sign(s.key, challenge))
    assert result["status"] == "task_session_admitted"
    assert result["authority_issued"] is False
    added = s.native[0].rules[len(before.rules) :]
    assert {(r.operation, r.resource) for r in added} == {
        ("devgraph.work.patch.v2", "Issue/sample-issue"),
        ("devgraph.work.parent.set.v2", "Issue/new-issue"),
        ("devgraph.work.parent.set.v2", "Project/project-a"),
    }
    assert s.native[0].rules[: len(before.rules)] == before.rules
    assert all(
        r.resource_match == "exact" and r.validity.not_after == action["not_after"] for r in added
    )
    assert json.loads(publication.read_text())["request"] == action["request"]
    assert publication.stat().st_mode & 0o077 == 0
    assert len(s.commits) == 1


def test_scope_change_or_unapproved_execution_cannot_publish(setup):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)
    changed = copy.deepcopy(challenge)
    changed["details"]["action"]["request"]["scope"]["exact_requests"][0]["id"] = "other"
    with pytest.raises((ValueError, RuntimeError)):
        commands.execute(changed, sign(s.key, changed))
    assert not s.commits


@pytest.mark.parametrize("seconds", [3600, 7200])
def test_task_window_is_separate_from_per_credential_ceiling(setup, seconds):
    s = setup
    commands, action = task_commands(s)
    cfg, policy, review, base = commands.binding()
    raw = json.loads(canonical_json(policy))
    raw["ceiling"]["lifetime_seconds"] = 900
    policy = type(policy).model_validate(raw)
    binding = commands.binding
    commands.binding = lambda owner=None: (binding(owner)[0], policy, review, base)
    before = canonical_json(policy)
    action["request"]["lifetime_seconds"] = seconds
    action["not_after"] = action["not_before"] + seconds
    action["expected_operator_policy_digest_sha256"] = policy.digest
    capability = commands.information()
    assert capability["maximum_seconds"] == 7200
    assert capability["maximum_credential_seconds"] == 60
    draft = task.draft_for(task.TaskWorkAdmission.model_validate(action), policy)
    assert draft.lifetime_seconds == 60 and draft.not_after - draft.not_before == seconds
    with pytest.raises(ValueError, match="registered owner"):
        commands.challenge("99" * 32, "34" * 16, action)
    outside = copy.deepcopy(action)
    outside["request"]["scope"]["exact_requests"][0]["kind"] = "Task"
    with pytest.raises(ValueError):
        commands.challenge(s.public, "34" * 16, outside)
    challenge = commands.challenge(s.public, "34" * 16, action)
    assert not s.commits
    result = commands.execute(challenge, sign(s.key, challenge))
    assert result["admission"]["not_after"] - result["admission"]["not_before"] == seconds
    assert canonical_json(policy) == before and len(s.commits) == 1


def test_lost_publication_recovers_original_without_second_admission(setup, monkeypatch):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)
    publish = commands.publish
    monkeypatch.setattr(
        commands, "publish", lambda *args: (_ for _ in ()).throw(OSError("fixture lost result"))
    )
    with pytest.raises(OSError):
        commands.execute(challenge, sign(s.key, challenge))
    monkeypatch.setattr(commands, "publish", publish)
    raw = dict(
        schema=task.SCHEMA,
        action="task_work_session_status",
        action_id="67" * 16,
        original_action_id=action["action_id"],
    )
    status = commands.status_challenge(s.public, "34" * 16, raw)
    result = commands.status(status, sign(s.key, status))
    assert result["result"]["status"] == "task_session_admitted" and len(s.commits) == 1
    assert result["result"]["admission"]["not_after"] == action["not_after"]
