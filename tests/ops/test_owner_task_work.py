import copy
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.ops.test_owner_named_work import setup as _owner_setup
from tests.ops.test_owner_named_work import sign
from tests.ops.test_task_work_scope import scope

from devgraph.auth.delegated_contract import canonical_json
from devgraph.ops import owner_task_work as task
from devgraph.ops.task_work_scope import TaskWorkSessionRequestV2

setup = _owner_setup


def task_commands(s):
    commands = task.OwnerTaskWorkCommands(
        s.commands.upgrade, s.commands.audit, clock=lambda: s.now[0]
    )
    commands.binding = s.commands.binding
    commands.status_binding = s.commands.binding
    commands.native = s.commands.native
    commands.require_custody = lambda request, now: (
        None
    )  # Separate native IPC tests own this boundary.
    request = TaskWorkSessionRequestV2.model_validate(
        dict(
            schema="devgraph.task-work-session-request.v2",
            request_id="23" * 16,
            resource_id=s.action["request"]["resource_id"],
            saved_signer_public_key=s.action["request"]["signer_public_key"],
            signer_public_key=Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex(),
            installation_id="45" * 16,
            lifetime_seconds=3600,
            custody_not_after=s.now[0] + 4200,
            custody_provider={
                "issuer": "fixture",
                "key_id": "fixture-key",
                "public_key": "a1" * 32,
                "service": "devgraph://receiver-local",
            },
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
    assert s.native[0] == before
    assert result["admission"]["policy_changed"] is False
    assert result["admission"]["policy_version"] == before.policy_version
    assert result["admission"]["operations"] == {
        "devgraph.work.patch.v2": ("Issue/sample-issue",),
        "devgraph.work.parent.set.v2": ("Issue/new-issue", "Project/project-a"),
    }
    marker = json.loads(publication.read_text())
    assert marker["schema"] == "devgraph.task-work-session-admission.v2"
    assert marker["request"] == action["request"]
    assert marker["native_policy_digest_sha256"] == before.digest
    assert publication.stat().st_mode & 0o077 == 0
    assert not s.commits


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
    action["request"]["custody_not_after"] = action["not_before"] + seconds + 600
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
    assert canonical_json(policy) == before and not s.commits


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
    assert result["result"]["status"] == "task_session_admitted" and not s.commits
    assert result["result"]["admission"]["not_after"] == action["not_after"]


def task_marker(cfg, action):
    return (
        cfg.write_native_policy_file.parent
        / "task-session-admissions"
        / (action["action_id"] + ".json")
    )


def recover(commands, s, action):
    request = dict(
        schema=action["schema"],
        action="task_work_session_status",
        action_id="67" * 16,
        original_action_id=action["action_id"],
    )
    challenge = commands.status_challenge(s.public, "34" * 16, request)
    return commands.status(challenge, sign(s.key, challenge))["result"]


@pytest.mark.parametrize("stage", ["partial_write", "data_synced", "rename", "directory_sync"])
def test_publication_faults_keep_only_complete_final_markers(setup, monkeypatch, stage):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)
    marker = task_marker(s.cfg, action)
    publish_marker, synced_write, sync_directory = (
        task._publish_marker,
        task._write_synced,
        task._sync_directory,
    )

    def interrupted_write(file, raw):
        if stage == "partial_write":
            file.write(raw[: len(raw) // 2])
            file.flush()
        else:
            synced_write(file, raw)
        raise OSError("interrupted write")

    def interrupted_sync(path):
        if path == marker.parent:
            raise OSError("interrupted directory sync")
        sync_directory(path)

    def interrupted_rename(source, destination):
        assert destination == marker
        assert source.read_bytes()
        raise OSError("interrupted rename")

    def inject_marker_fault(path, raw):
        with monkeypatch.context() as patch:
            if path == marker:
                if stage in ("partial_write", "data_synced"):
                    patch.setattr(task, "_write_synced", interrupted_write)
                elif stage == "rename":
                    patch.setattr(task, "_rename_exclusive", interrupted_rename)
                else:
                    patch.setattr(task, "_sync_directory", interrupted_sync)
            return publish_marker(path, raw)

    with monkeypatch.context() as patch:
        patch.setattr(task, "_publish_marker", inject_marker_fault)
        with pytest.raises(OSError, match="interrupted"):
            commands.execute(challenge, sign(s.key, challenge))
    if stage == "directory_sync":
        assert json.loads(marker.read_bytes())["request"] == action["request"]
    else:
        assert not marker.exists()

    reopened, _ = task_commands(s)
    result = recover(reopened, s, action)
    expected = marker.read_bytes()
    assert json.loads(expected)["request"] == action["request"]
    assert recover(reopened, s, action) == result
    assert marker.read_bytes() == expected
    assert not s.commits


@pytest.mark.parametrize("size", [0, 31])
def test_partial_current_marker_is_rejected_and_preserved(setup, size):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)
    commands.execute(challenge, sign(s.key, challenge))
    marker = task_marker(s.cfg, action)
    partial = marker.read_bytes()[:size]
    marker.write_bytes(partial)
    with pytest.raises(ValueError, match="admission changed"):
        recover(commands, s, action)
    assert marker.read_bytes() == partial
    assert not marker.with_suffix(".partial").exists()
    assert not s.commits


@pytest.mark.parametrize("damage", ["conflict", "symlink", "hardlink", "permissions"])
def test_unsafe_or_conflicting_task_marker_is_preserved(setup, damage):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)
    commands.execute(challenge, sign(s.key, challenge))
    marker = task_marker(s.cfg, action)
    if damage == "conflict":
        conflicting = json.loads(marker.read_bytes())
        conflicting["not_after"] += 1
        marker.write_bytes(canonical_json(conflicting))
    elif damage == "permissions":
        marker.chmod(0o644)
    else:
        other = marker.with_suffix(".retained")
        if damage == "symlink":
            marker.rename(other)
            marker.symlink_to(other)
        else:
            other.hardlink_to(marker)
    before = marker.lstat()
    contents = marker.read_bytes()
    with pytest.raises((OSError, ValueError)):
        recover(commands, s, action)
    assert marker.lstat().st_ino == before.st_ino
    assert marker.read_bytes() == contents
    assert not s.commits


def test_largest_task_status_signs_and_returns_exact_original(setup):
    s = setup
    commands, action = task_commands(s)

    def long_id(index):
        return "item-" + "a" * 121 + f"{index:02}"

    scope = action["request"]["scope"]
    scope["exact_requests"] = [
        dict(
            operation="patch",
            kind="Issue",
            id=long_id(i),
            expected_version=9007199254740991,
            request_sha256="ab" * 32,
            idempotency_sha256=f"{i:064x}",
        )
        for i in range(32)
    ]
    scope["parent_assignments"] = [
        dict(kind="Issue", id=long_id(i), parent_kind="Project", parent_id=long_id(i + 16))
        for i in range(16)
    ]
    initial = commands.challenge(s.public, "34" * 16, action)
    admitted = commands.execute(initial, sign(s.key, initial))
    status = dict(
        schema=task.SCHEMA,
        action="task_work_session_status",
        action_id="77" * 16,
        original_action_id=action["action_id"],
    )
    challenge = commands.status_challenge(s.public, "34" * 16, status)
    assert len(canonical_json(challenge)) > 16384
    assert challenge["details"]["original_action"] == action
    assert canonical_json(
        commands.status(challenge, sign(s.key, challenge))["result"]
    ) == canonical_json(admitted)
    from devgraph.auth.access_approval import WalletAccessChallenge

    with pytest.raises(ValueError):
        WalletAccessChallenge.model_validate(challenge)
    assert not s.commits


def test_delayed_review_with_full_duration_beyond_actual_custody_is_rejected(setup):
    s = setup
    commands, action = task_commands(s)
    s.now[0] += 11 * 60
    action["not_before"] = s.now[0]
    action["not_after"] = action["not_before"] + action["request"]["lifetime_seconds"]
    with pytest.raises(ValueError, match="fresh task review"):
        commands.challenge(s.public, "34" * 16, action)
    assert not task_marker(s.cfg, action).exists()
    assert not s.commits


def test_custody_loss_during_consent_preserves_status_without_admission(setup):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)

    def unavailable(request, now):
        raise RuntimeError("native custody closed")

    commands.require_custody = unavailable
    with pytest.raises(RuntimeError, match="custody closed"):
        commands.execute(challenge, sign(s.key, challenge))
    assert recover(commands, s, action)["status"] == "not_applied"
    assert not task_marker(s.cfg, action).exists()
    assert not s.commits


@pytest.mark.parametrize("partial", [b"", b"{"])
def test_original_v15_status_repairs_legacy_marker_but_new_v15_admission_fails(setup, partial):
    s = setup
    commands, action = task_commands(s)
    fresh = commands.challenge(s.public, "34" * 16, action)
    _, _, _, base = commands.binding()
    directory = base / action["action_id"]

    legacy = copy.deepcopy(action)
    legacy["schema"] = task.LEGACY_SCHEMA
    legacy["request"]["schema"] = "devgraph.task-work-session-request.v1"
    legacy["request"].pop("custody_not_after")
    legacy["request"].pop("custody_provider")
    original = copy.deepcopy(fresh)
    original["details"]["action"] = legacy
    retained = directory / "challenge.json"
    task.files.replace(retained, canonical_json(original), task.files.sha(retained.read_bytes()))
    proposal = task.files.object_file(directory / "proposal.json")
    result = commands.result(task.TaskWorkAdmission.model_validate(legacy), proposal)
    task.files.save(directory / "result.json", canonical_json(result))

    marker = task_marker(s.cfg, legacy)
    task.files.save(marker, partial)
    with pytest.raises(ValueError, match="new task review"):
        commands.challenge(s.public, "34" * 16, legacy)
    assert canonical_json(recover(commands, s, legacy)) == canonical_json(result)
    assert json.loads(marker.read_bytes())["schema"] == "devgraph.task-work-session-admission.v1"
    assert marker.with_suffix(".partial").read_bytes() == partial
    assert not s.commits


def test_original_expired_result_survives_the_end_of_owner_write_validity(setup):
    s = setup
    commands, action = task_commands(s)
    s.now[0] = action["not_after"] - action["request"]["lifetime_seconds"]
    challenge = commands.challenge(s.public, "34" * 16, action)
    recorded = commands.execute(challenge, sign(s.key, challenge))
    s.now[0] = action["not_after"]

    def expired_binding(owner=None):
        assert s.now[0] >= action["not_after"]
        raise ValueError("owner role expired")

    commands.binding = expired_binding
    assert canonical_json(recover(commands, s, action)) == canonical_json(recorded)
    assert not s.commits


def test_receiver_private_leaf_mode_is_required_before_publication(setup):
    s = setup
    commands, action = task_commands(s)
    challenge = commands.challenge(s.public, "34" * 16, action)
    marker = task_marker(s.cfg, action)
    marker.parent.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="owner-private"):
        commands.execute(challenge, sign(s.key, challenge))
    assert not marker.exists()
    marker.parent.chmod(0o700)
    assert recover(commands, s, action)["status"] == "task_session_admitted"
    assert marker.is_file() and not s.commits


def test_exclusive_marker_publishers_never_replace_each_other(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    tmp_path.chmod(0o700)
    path = tmp_path / "admission.json"
    barrier = Barrier(3)

    def publish(value):
        barrier.wait()
        try:
            task._publish_marker(path, value)
            return value
        except FileExistsError:
            return None

    identical = b'{"synthetic":1}'
    other = b'{"synthetic":2}'
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(publish, [identical, identical, other]))
    assert results.count(None) == 2
    assert path.read_bytes() == next(result for result in results if result)
    assert list(tmp_path.iterdir()) == [path]
