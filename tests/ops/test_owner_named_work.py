import base64
import copy
import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.ops.test_named_work_requests import scope

from devgraph.auth.access_approval import DOMAIN
from devgraph.auth.delegated_contract import canonical_json
from devgraph.auth.errors import UnauthenticatedError
from devgraph.auth.owner_native_admission import proposed_policy
from devgraph.auth.standing_access import StandingNativePolicy, StandingOperatorPolicy
from devgraph.ops import owner_named_work as owner


def sign(key, challenge):
    return (
        base64.urlsafe_b64encode(key.sign(DOMAIN + canonical_json(challenge))).rstrip(b"=").decode()
    )


@pytest.fixture
def setup(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    now = [2000000000]
    policy = StandingOperatorPolicy.model_validate(
        dict(
            schema="devgraph.access-operator-policy.v4",
            revision=2,
            presets=[],
            operator_public_keys=[public],
            ceiling=dict(
                schema="devgraph.access-draft.v5",
                issuer="fixture",
                receiver="https://example.test",
                write_audience="devgraph://receiver-local",
                validity=dict(
                    schema="castalia.grant-validity.v1",
                    mode="dated",
                    not_before=now[0] - 100,
                    not_after=now[0] + 10000,
                ),
                lifetime_seconds=3600,
                read_grants=[],
                write_grants=[
                    dict(
                        operation="devgraph.work." + operation + ".v2",
                        resources=[dict(kind=kind) for kind in ("Issue", "Project")],
                    )
                    for operation in ("patch", "create", "parent.set")
                ],
            ),
        )
    )
    native = [
        StandingNativePolicy.model_validate(
            dict(
                schema="secs-devgraph-work-policy.v2",
                schema_version=2,
                audience="devgraph://receiver-local",
                policy_id="devgraph-local-work",
                policy_version=9,
                rules=[
                    dict(
                        actor_id="pubkey:sha256:" + "00" * 32,
                        effect="deny",
                        status="active",
                        operation="devgraph.work.patch.v2",
                        resource="Issue/other-issue",
                        resource_match="exact",
                        validity=dict(
                            schema="castalia.grant-validity.v1",
                            mode="dated",
                            not_before=now[0] - 100,
                            not_after=now[0] + 10000,
                        ),
                    )
                ],
            )
        )
    ]
    cfg = SimpleNamespace(
        owner_native_admission_directory=tmp_path / "native",
        write_native_policy_file=tmp_path / "native-policy.json",
    )
    audit = []
    base = tmp_path / "reviews"
    review = dict(resource_id=scope().resource_id, owner_public_key=public)
    commands = owner.OwnerNamedWorkCommands(
        SimpleNamespace(data_root=tmp_path),
        SimpleNamespace(append=audit.extend),
        clock=lambda: now[0],
    )

    def binding(candidate=None):
        if candidate is not None and candidate != public:
            raise ValueError("registered owner required")
        return cfg, policy, review, base

    commands.binding = binding
    commands.native = lambda: (
        {"key_current": True, "registry": {"keys": [{"not_after": now[0] + 10000}]}},
        native[0],
    )
    monkeypatch.setattr(owner.work_grants, "_signer", lambda: scope().signer_public_key)
    monkeypatch.setattr(owner.work_grants, "_receiver_matches", lambda state: True)
    commits = []
    failure = [None]

    class Admission:
        def __init__(self, **kwargs):
            assert kwargs["state_directory"] == cfg.owner_native_admission_directory

        def commit(self, before, draft, actor, action_id):
            commits.append(action_id)
            run = cfg.owner_native_admission_directory / action_id
            owner.files.save(
                run / "started.json",
                canonical_json(
                    dict(
                        actor=actor,
                        action_id=action_id,
                        assignment_digest=draft.digest,
                        previous_policy_digest=before.digest,
                        proposed_policy_digest=proposed_policy(before, draft).digest,
                    )
                ),
            )
            if failure[0] == "before":
                raise OSError("fixture interruption")
            native[0] = proposed_policy(before, draft)
            if failure[0] == "partial":
                raise OSError("fixture partial dispatch")
            owner.files.save(
                run / "completed.json", canonical_json(dict(policy_digest=native[0].digest))
            )
            return native[0]

    monkeypatch.setattr(owner, "OwnerNativeAdmission", Admission)
    request = scope()
    action = dict(
        schema=owner.SCHEMA,
        action="admit_named_work",
        action_id=request.request_id,
        expected_operator_policy_digest_sha256=policy.digest,
        expected_native_policy_digest_sha256=native[0].digest,
        expected_native_policy_version=9,
        request=json.loads(canonical_json(request)),
        not_before=now[0],
        not_after=now[0] + 3600,
    )
    return SimpleNamespace(
        commands=commands,
        key=key,
        public=public,
        action=action,
        now=now,
        native=native,
        commits=commits,
        base=base,
        cfg=cfg,
        failure=failure,
        audit=audit,
        policy=policy,
    )


def test_unsigned_review_is_inert_then_exact_owner_approval_adds_only_scope(setup):
    s = setup
    before = s.native[0]
    ch = s.commands.challenge(s.public, "34" * 16, s.action)
    assert not s.commits and s.native[0] == before
    result = s.commands.execute(ch, sign(s.key, ch))
    assert result["status"] == "native_admitted" and result["authority_issued"] is False
    assert s.native[0].rules[: len(before.rules)] == before.rules
    added = s.native[0].rules[len(before.rules) :]
    assert len(added) == 1 and added[0].operation == "devgraph.work.patch.v2"
    assert added[0].resource == "Issue/sample-issue" and added[0].resource_match == "exact"
    assert added[0].validity.not_after == s.action["not_after"]
    assert len(s.commits) == 1 and s.audit
    with pytest.raises(ValueError):
        s.commands.execute(ch, sign(s.key, ch))
    assert len(s.commits) == 1


@pytest.mark.parametrize(
    "change",
    [
        "owner",
        "signer",
        "signature",
        "policy",
        "native",
        "scope",
        "expiry",
        "resource",
        "action_id",
    ],
)
def test_changed_bindings_cannot_admit(setup, monkeypatch, change):
    s = setup
    ch = s.commands.challenge(s.public, "34" * 16, s.action)
    signature = sign(s.key, ch)
    if change == "owner":
        ch["subject_public_key"] = "ef" * 32
    elif change == "signer":
        monkeypatch.setattr(owner.work_grants, "_signer", lambda: "ff" * 32)
    elif change == "signature":
        signature = "A" * 86
    elif change == "policy":
        ch["details"]["action"]["expected_operator_policy_digest_sha256"] = "00" * 32
    elif change == "native":
        ch["details"]["action"]["expected_native_policy_digest_sha256"] = "00" * 32
    elif change == "scope":
        ch["details"]["action"]["request"]["id"] = "another-issue"
    elif change == "expiry":
        s.now[0] += 121
    elif change == "resource":
        ch["details"]["action"]["request"]["resource_id"] = "99999999-2222-4333-8444-555555555555"
    elif change == "action_id":
        ch["details"]["action"]["action_id"] = "cc" * 16
    with pytest.raises((ValueError, UnauthenticatedError)):
        s.commands.execute(ch, signature)
    assert not s.commits


def status(s):
    raw = dict(
        schema=owner.SCHEMA,
        action="named_work_status",
        action_id="ef" * 16,
        original_action_id=s.action["action_id"],
    )
    ch = s.commands.status_challenge(s.public, "34" * 16, raw)
    return s.commands.status(ch, sign(s.key, ch))


def test_status_is_fresh_signed_read_only_and_cannot_extend_expiry(setup):
    s = setup
    ch = s.commands.challenge(s.public, "34" * 16, s.action)
    result = s.commands.execute(ch, sign(s.key, ch))
    before = s.native[0]
    s.now[0] += 3601
    recovered = status(s)
    assert (
        recovered["result"] == result and recovered["result"]["admission"]["not_after"] < s.now[0]
    )
    assert s.native[0] == before and len(s.commits) == 1


def test_partial_dispatch_remains_unknown_and_never_retries(setup):
    s = setup
    s.failure[0] = "partial"
    ch = s.commands.challenge(s.public, "34" * 16, s.action)
    with pytest.raises(OSError):
        s.commands.execute(ch, sign(s.key, ch))
    with pytest.raises(ValueError):
        status(s)
    with pytest.raises(ValueError):
        s.commands.execute(ch, sign(s.key, ch))
    assert len(s.commits) == 1
    assert (s.base / s.action["action_id"] / "approved.json").exists()
    assert not (s.base / s.action["action_id"] / "result.json").exists()


def test_lost_result_recovers_completed_native_dispatch_without_replay(setup, monkeypatch):
    s = setup
    save = owner.files.save

    def interrupted(path, data, **kwargs):
        if path.name == "result.json":
            raise OSError("fixture reply lost")
        return save(path, data, **kwargs)

    ch = s.commands.challenge(s.public, "34" * 16, s.action)
    monkeypatch.setattr(owner.files, "save", interrupted)
    with pytest.raises(OSError):
        s.commands.execute(ch, sign(s.key, ch))
    monkeypatch.setattr(owner.files, "save", save)
    assert status(s)["result"]["status"] == "native_admitted"
    assert len(s.commits) == 1


def test_unsigned_status_closes_without_grant_and_empty_lookup_is_typed(setup):
    s = setup
    raw = dict(
        schema=owner.SCHEMA,
        action="named_work_status",
        action_id="ef" * 16,
        original_action_id=s.action["action_id"],
    )
    with pytest.raises(owner.NamedWorkReviewNotFound):
        s.commands.status_challenge(s.public, "34" * 16, raw)
    s.commands.challenge(s.public, "34" * 16, s.action)
    assert status(s)["result"]["status"] == "not_applied"
    assert not s.commits


def test_typed_missing_review_uses_the_existing_closed_rpc_status_set(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(owner, "selected_commands", lambda configuration: s.commands)
    raw = dict(
        schema=owner.SCHEMA,
        action="named_work_status",
        action_id="ef" * 16,
        original_action_id=s.action["action_id"],
    )
    response = owner.intercept(
        {},
        dict(
            operation="challenge",
            body=dict(subject_public_key=s.public, installation_id="34" * 16, action=raw),
        ),
    )
    assert response == (400, {"error": "named_work_review_not_found"})
    assert not s.commits


def test_existing_deny_survives_and_prevents_admission(setup):
    s = setup
    raw = json.loads(canonical_json(s.native[0]))
    deny = copy.deepcopy(raw["rules"][0])
    import hashlib

    deny.update(
        actor_id="pubkey:sha256:"
        + hashlib.sha256(bytes.fromhex(scope().signer_public_key)).hexdigest(),
        resource="Issue/sample-issue",
    )
    raw["rules"].append(deny)
    s.native[0] = StandingNativePolicy.model_validate(raw)
    s.action["expected_native_policy_digest_sha256"] = s.native[0].digest
    with pytest.raises(UnauthenticatedError):
        s.commands.challenge(s.public, "34" * 16, s.action)
    assert not s.commits


@pytest.mark.parametrize("change", ["native_head", "owner_head", "receiver", "proposal"])
def test_untampered_signature_cannot_cross_a_changed_authority_boundary(setup, monkeypatch, change):
    s = setup
    ch = s.commands.challenge(s.public, "34" * 16, s.action)
    signature = sign(s.key, ch)
    if change == "native_head":
        s.native[0] = s.native[0].model_copy(update={"policy_version": 10})
    elif change == "owner_head":
        binding = s.commands.binding

        def changed(owner=None):
            cfg, policy, review, base = binding(owner)
            return cfg, policy.model_copy(update={"revision": policy.revision + 1}), review, base

        s.commands.binding = changed
    elif change == "receiver":
        monkeypatch.setattr(owner.work_grants, "_receiver_matches", lambda state: False)
    else:
        path = s.base / s.action["action_id"] / "proposal.json"
        before = owner.files.read(path)
        proposal = json.loads(before)
        proposal["policy_digest"] = "00" * 32
        owner.files.replace(path, canonical_json(proposal), owner.files.sha(before))
    with pytest.raises(ValueError):
        s.commands.execute(ch, signature)
    assert not s.commits


def test_interceptor_does_not_extend_http_or_existing_actions(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(owner, "selected_commands", lambda config: s.commands)
    body = dict(subject_public_key=s.public, installation_id="34" * 16, action=s.action)
    assert owner.intercept({}, dict(operation="service_challenge", body=body)) is None
    assert (
        owner.intercept(
            {},
            dict(
                operation="challenge",
                body=dict(
                    body, action={"schema": "devgraph.access-operator-action.v1", "action": "inbox"}
                ),
            ),
        )
        is None
    )
    code, ch = owner.intercept({}, dict(operation="challenge", body=body))
    assert code == 200
    s.failure[0] = "partial"
    code, result = owner.intercept(
        {}, dict(operation="execute", body=dict(challenge=ch, signature=sign(s.key, ch)))
    )
    assert code == 503 and result == {"error": "operator_result_unknown"}


def test_request_schema_cannot_be_silently_changed_to_legacy_authority(setup):
    s = setup
    raw = copy.deepcopy(s.action)
    raw["request"]["work_request_schema"] = "devgraph.work-request.v1"
    with pytest.raises(ValueError):
        s.commands.challenge(s.public, "34" * 16, raw)
    assert not s.commits


def test_read_only_capability_respects_ceiling_and_verifier_time(setup):
    s = setup
    s.now[0] += 9980
    info = s.commands.information()
    assert info["maximum_seconds"] == 20 and info["available"] is False
    assert not s.commits


def test_recovery_rejects_changed_original_and_tampered_native_completion(setup, monkeypatch):
    s = setup
    save = owner.files.save
    ch = s.commands.challenge(s.public, "34" * 16, s.action)

    def interrupted(path, data, **kwargs):
        if path.name == "result.json":
            raise OSError("fixture lost reply")
        return save(path, data, **kwargs)

    monkeypatch.setattr(owner.files, "save", interrupted)
    with pytest.raises(OSError):
        s.commands.execute(ch, sign(s.key, ch))
    monkeypatch.setattr(owner.files, "save", save)
    raw = dict(
        schema=owner.SCHEMA,
        action="named_work_status",
        action_id="ef" * 16,
        original_action_id=s.action["action_id"],
    )
    check = s.commands.status_challenge(s.public, "34" * 16, raw)
    check["details"]["original_action"]["not_after"] += 1
    with pytest.raises(ValueError):
        s.commands.status(check, sign(s.key, check))
    path = s.cfg.owner_native_admission_directory / s.action["action_id"] / "started.json"
    before = owner.files.read(path)
    changed = json.loads(before)
    changed["assignment_digest"] = "00" * 32
    owner.files.replace(path, canonical_json(changed), owner.files.sha(before))
    with pytest.raises(ValueError):
        status(s)
    assert len(s.commits) == 1


def test_real_registered_owner_binding_and_revocation_are_required(tmp_path, monkeypatch):
    from tests.ops.test_owner_arena_upgrade import configured

    s, key, cfg, upgrade, _ = configured(tmp_path, monkeypatch)
    commands = owner.OwnerNamedWorkCommands(
        upgrade, SimpleNamespace(append=lambda rows: None), clock=lambda: 1003
    )
    public = key.public_key().public_bytes_raw().hex()
    # Setup's owner is real and active; do not weaken it just to reach a fake
    # native environment. Add only the explicit native-admission fields.
    candidate = cfg.model_copy(
        update={
            "owner_native_admission_directory": s.base / "native-admission",
            "write_native_policy_file": s.base / "native-policy.json",
        }
    )
    original_binding = upgrade._binding

    def binding():
        _, primary, review = original_binding()
        return candidate, primary, review

    monkeypatch.setattr(upgrade, "_binding", binding)
    selected = commands.binding(public)
    assert selected[2]["owner_public_key"] == public
    with pytest.raises(ValueError):
        commands.binding("ef" * 32)
    upgrade.data_root = tmp_path / "another-graph"
    with pytest.raises(ValueError, match="graph binding"):
        commands.binding(public)
