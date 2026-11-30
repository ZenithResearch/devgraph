"""Explicit registered-owner admission for the saved local named-Work signer.

Only the protected local secS RPC composes this command. There is no HTTP route,
member enrollment, application mutation or owner-key substitute. Wallet signs
the existing access.decide transcript; status uses fresh access.status consent.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import Field, TypeAdapter

from devgraph.auth.access_approval import WalletAccessChallenge, verify_wallet_approval
from devgraph.auth.access_policy import _Closed, require_subset
from devgraph.auth.arena_access import ArenaOperatorPolicy, OwnerArenaOperatorPolicy
from devgraph.auth.delegated_contract import canonical_json
from devgraph.auth.errors import UnauthenticatedError
from devgraph.auth.monitor_read import AccessDraftV2
from devgraph.auth.native_read import _seconds
from devgraph.auth.owner_native_admission import OwnerNativeAdmission, proposed_policy
from devgraph.auth.standing_access import StandingNativePolicy, StandingOperatorPolicy
from devgraph.ops import owner_install as files
from devgraph.ops import work_grants
from devgraph.ops.named_work_requests import NamedWorkAccessRequest
from devgraph.signed_read_runtime import owner_operator_policy

SCHEMA = "devgraph.access-operator-action.v14"
POLICIES = TypeAdapter(OwnerArenaOperatorPolicy | ArenaOperatorPolicy | StandingOperatorPolicy)


class NamedWorkAdmission(_Closed):
    schema_: Literal["devgraph.access-operator-action.v14"] = Field(alias="schema")
    action: Literal["admit_named_work"]
    action_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    expected_operator_policy_digest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_native_policy_digest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_native_policy_version: int = Field(strict=True, ge=1, le=9007199254740991)
    request: NamedWorkAccessRequest
    not_before: int = Field(strict=True, ge=0, le=9007199254740991)
    not_after: int = Field(strict=True, ge=1, le=9007199254740991)


class NamedWorkStatus(_Closed):
    schema_: Literal["devgraph.access-operator-action.v14"] = Field(alias="schema")
    action: Literal["named_work_status"]
    action_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    original_action_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class NamedWorkReviewNotFound(ValueError):
    pass


def draft_for(action, policy):
    if action.not_after - action.not_before != action.request.lifetime_seconds:
        raise ValueError("exact finite lifetime required")
    resources = {}
    for value in action.request.resources:
        kind, identifier = value.split("/", 1)
        resources.setdefault(kind, []).append(identifier)
    draft = AccessDraftV2.model_validate(
        dict(
            schema="devgraph.access-draft.v2",
            issuer=policy.ceiling.issuer,
            receiver=policy.ceiling.receiver,
            write_audience="devgraph://receiver-local",
            subject_public_key=action.request.signer_public_key,
            not_before=action.not_before,
            not_after=action.not_after,
            lifetime_seconds=action.request.lifetime_seconds,
            read_grants=[],
            write_grants=[
                dict(
                    operation="devgraph.work." + action.request.operation + ".v2",
                    resources=[dict(kind=k, ids=sorted(v)) for k, v in sorted(resources.items())],
                )
            ],
        )
    )
    require_subset(draft, policy.ceiling)
    return draft


class OwnerNamedWorkCommands:
    admission_model = NamedWorkAdmission
    status_model = NamedWorkStatus
    draft_for = staticmethod(draft_for)
    audit_operation = "devgraph.named-work.admit.v1"

    def __init__(self, upgrade, audit, *, clock=None):
        self.upgrade, self.audit = upgrade, audit
        self.clock = clock or (lambda: _seconds(None))

    def binding(self, owner=None):
        return self._binding_for_owner(owner, require_active_role=True)

    def status_binding(self, owner):
        return self.binding(owner)

    def _binding_for_owner(self, owner, *, require_active_role):
        cfg, primary, review = self.upgrade._binding()
        if (
            cfg.owner_native_admission_directory is None
            or cfg.write_native_policy_file is None
            or cfg.owner_parent_runtime_file is not None
        ):
            raise ValueError("primary registered owner admission required")
        raw = owner_operator_policy(cfg, data_root=self.upgrade.data_root)
        policy = POLICIES.validate_python(raw)
        if (
            owner is not None
            and owner != review["owner_public_key"]
            or tuple(policy.operator_public_keys) != (review["owner_public_key"],)
        ):
            raise ValueError("registered owner required")
        if require_active_role and not policy.ceiling.validity.contains(self.clock()):
            raise ValueError("owner role expired")
        base = primary.enrollment_database_file.parent / "named-work-reviews"
        return cfg, policy, review, base

    def native(self):
        value = work_grants._validate_producer(work_grants._native("status"))
        if value.get("state") == "missing":
            raise ValueError("existing native authority required")
        return value, StandingNativePolicy.model_validate(value["policy"])

    def information(self):
        _, policy, review, _ = self.binding()
        state, native = self.native()
        current = self.clock()
        maximum = min(
            3600,
            policy.ceiling.lifetime_seconds,
            state["registry"]["keys"][0]["not_after"] - current,
            (policy.ceiling.not_after or current + 3600) - current,
        )
        return dict(
            schema="devgraph.named-work-review-capabilities.v1",
            action_schema=SCHEMA,
            resource_id=review["resource_id"],
            owner_public_key=review["owner_public_key"],
            operator_policy_digest_sha256=policy.digest,
            native_policy_digest_sha256=native.digest,
            native_policy_version=native.policy_version,
            minimum_seconds=60,
            maximum_seconds=max(0, maximum),
            available=bool(
                maximum >= 60
                and state["key_current"]
                and native.policy_id == "devgraph-local-work"
                and work_grants._receiver_matches(state)
            ),
        )

    @contextmanager
    def locked(self, base):
        files.directory(base)
        fd = os.open(base / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise ValueError("unsafe admission lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def proposed_native_policy(self, native, draft):
        return proposed_policy(native, draft)

    def check(self, owner, action, *, approving):
        cfg, policy, review, base = self.binding(owner)
        if (
            action.action_id != action.request.request_id
            or action.request.resource_id != review["resource_id"]
            or not self.signer_current(action.request)
            or policy.digest != action.expected_operator_policy_digest_sha256
        ):
            raise ValueError("selected signer or owner policy changed")
        current = self.clock()
        if not (action.not_before <= current < action.not_after):
            raise ValueError("admission expired")
        if not approving and current - action.not_before > 120:
            raise ValueError("fresh finite selection required")
        state, native = self.native()
        if (
            not state["key_current"]
            or native.policy_id != "devgraph-local-work"
            or not work_grants._receiver_matches(state)
            or native.digest != action.expected_native_policy_digest_sha256
            or native.policy_version != action.expected_native_policy_version
            or action.not_after > state["registry"]["keys"][0]["not_after"]
        ):
            raise ValueError("native authority changed or expired")
        draft = self.draft_for(action, policy)
        proposed = self.proposed_native_policy(native, draft)
        return cfg, policy, base, native, proposed, draft

    def signer_current(self, request):
        return request.signer_public_key == work_grants._signer()

    def challenge(self, owner, device, raw):
        action = self.admission_model.model_validate(raw)
        _, _, _, base = self.binding(owner)
        existing = (base / action.action_id / "challenge.json").exists()
        cfg, policy, base, native, proposed, _ = self.check(owner, action, approving=existing)
        current = self.clock()
        value = dict(
            schema="castalia.access-request-challenge.v1",
            challenge_id=secrets.token_hex(16),
            nonce=secrets.token_urlsafe(32),
            issuer=policy.ceiling.issuer,
            receiver=policy.ceiling.receiver,
            subject_public_key=owner,
            installation_id=device,
            operation="access.decide",
            issued_at=current,
            expires_at=current + 120,
            details=dict(
                action=action.model_dump(mode="json", by_alias=True),
                policy_revision=policy.revision,
                policy_digest_sha256=policy.digest,
            ),
        )
        WalletAccessChallenge.model_validate(value)
        with self.locked(base):
            if any(
                p.name == "approved.json" and not p.with_name("result.json").exists()
                for p in base.glob("*/approved.json")
            ):
                raise ValueError("recover original admission first")
            directory = base / action.action_id
            if (directory / "challenge.json").exists():
                previous = files.object_file(directory / "challenge.json")
                if (
                    previous["details"] != value["details"]
                    or previous["subject_public_key"] != owner
                    or previous["installation_id"] != device
                ):
                    raise ValueError("original admission changed")
                if (directory / "approved.json").exists() or current < previous["expires_at"]:
                    return previous
                files.replace(
                    directory / "challenge.json",
                    canonical_json(value),
                    files.sha(files.read(directory / "challenge.json")),
                )
            else:
                if sum(1 for _ in base.glob("*/challenge.json")) >= 4096:
                    raise ValueError("review capacity reached")
                files.save(directory / "challenge.json", canonical_json(value))
                files.save(
                    directory / "proposal.json",
                    canonical_json(
                        dict(
                            previous_digest=native.digest,
                            policy_digest=proposed.digest,
                            policy_version=proposed.policy_version,
                        )
                    ),
                )
        return value

    def result(self, action, proposal):
        return dict(
            schema="devgraph.access-operator-result.v2",
            action_id=action.action_id,
            authority_issued=False,
            status="native_admitted",
            request_id=action.request.request_id,
            request_sha256=action.request.request_sha256,
            idempotency_sha256=action.request.idempotency_sha256,
            admission=dict(
                signer_public_key=action.request.signer_public_key,
                operation="devgraph.work." + action.request.operation + ".v2",
                resources=list(action.request.resources),
                not_before=action.not_before,
                not_after=action.not_after,
                policy_id="devgraph-local-work",
                previous_policy_digest_sha256=proposal["previous_digest"],
                policy_digest_sha256=proposal["policy_digest"],
                policy_version=proposal["policy_version"],
                policy_changed=proposal["previous_digest"] != proposal["policy_digest"],
            ),
        )

    def verified(self, challenge, signature, policy, operation):
        parsed = verify_wallet_approval(
            challenge,
            signature,
            issuer=policy.ceiling.issuer,
            receiver=policy.ceiling.receiver,
            current=self.clock(),
            operator_original_recovery=operation == "access.status",
        )
        if (
            parsed.operation != operation
            or challenge["details"]["policy_digest_sha256"] != policy.digest
            or challenge["details"]["policy_revision"] != policy.revision
        ):
            raise ValueError("owner approval changed")

    def execute(self, challenge, signature):
        action = self.admission_model.model_validate(challenge["details"]["action"])
        cfg, policy, base, native, proposed, draft = self.check(
            challenge["subject_public_key"], action, approving=True
        )
        self.verified(challenge, signature, policy, "access.decide")
        with self.locked(base):
            directory = base / action.action_id
            if files.object_file(directory / "challenge.json") != challenge:
                raise ValueError("exact original challenge required")
            if (directory / "result.json").exists():
                return files.object_file(directory / "result.json")
            if (directory / "approved.json").exists():
                raise ValueError("status-only reconciliation required")
            cfg, policy, _, native, proposed, draft = self.check(
                challenge["subject_public_key"], action, approving=True
            )
            self.verified(challenge, signature, policy, "access.decide")
            proposal = files.object_file(directory / "proposal.json")
            if proposal != dict(
                previous_digest=native.digest,
                policy_digest=proposed.digest,
                policy_version=proposed.policy_version,
            ):
                raise ValueError("original native proposal changed")
            # A durable safe audit and exact approval precede every possible native dispatch.
            self.audit.append(
                [
                    dict(
                        operation=self.audit_operation,
                        actor_sha256=hashlib.sha256(
                            challenge["subject_public_key"].encode()
                        ).hexdigest(),
                        request_sha256=action.request.request_sha256,
                        phase="approved",
                    )
                ]
            )
            files.save(
                directory / "approved.json",
                canonical_json(dict(challenge=challenge, signature=signature)),
            )
            admission = OwnerNativeAdmission(
                data_root=self.upgrade.data_root,
                state_directory=cfg.owner_native_admission_directory,
                native_policy_file=cfg.write_native_policy_file,
                admin_binary=Path.home()
                / "Library/Application Support/Zenith/secS/bin/secs-devgraph-work-v1",
            )
            # commit() rechecks the native head under its own single-writer lock,
            # retains partial dispatch, and preserves all old rules/denies/key pins.
            actual = admission.commit(
                native, draft, challenge["subject_public_key"], action.action_id
            )
            if actual.digest != proposed.digest:
                raise ValueError("admission readback changed")
            result = self.result(action, proposal)
            files.save(directory / "result.json", canonical_json(result))
            return result

    def status_challenge(self, owner, device, raw):
        action = self.status_model.model_validate(raw)
        _, policy, _, base = self.status_binding(owner)
        path = base / action.original_action_id / "challenge.json"
        if not path.exists() and not path.is_symlink():
            raise NamedWorkReviewNotFound("named Work review not found")
        original = files.object_file(path)
        if original["subject_public_key"] != owner or original["installation_id"] != device:
            raise ValueError("original owner installation required")
        current = self.clock()
        value = dict(
            original,
            challenge_id=secrets.token_hex(16),
            nonce=secrets.token_urlsafe(32),
            operation="access.status",
            issued_at=current,
            expires_at=current + 120,
            details=dict(
                action=action.model_dump(mode="json", by_alias=True),
                original_action=original["details"]["action"],
                policy_revision=policy.revision,
                policy_digest_sha256=policy.digest,
            ),
        )
        WalletAccessChallenge.model_validate(value, context={"operator_original_recovery": True})
        return value

    def status(self, challenge, signature):
        action = self.status_model.model_validate(challenge["details"]["action"])
        cfg, policy, _, base = self.status_binding(challenge["subject_public_key"])
        self.verified(challenge, signature, policy, "access.status")
        with self.locked(base):
            directory = base / action.original_action_id
            original = files.object_file(directory / "challenge.json")
            if (
                original["subject_public_key"] != challenge["subject_public_key"]
                or original["installation_id"] != challenge["installation_id"]
            ):
                raise ValueError("original owner installation required")
            if challenge["details"]["original_action"] != original["details"]["action"]:
                raise ValueError("original admission changed")
            selected = self.admission_model.model_validate(original["details"]["action"])
            if (directory / "result.json").exists():
                result = files.object_file(directory / "result.json")
            else:
                proposal = files.object_file(directory / "proposal.json")
                if proposal[
                    "previous_digest"
                ] != selected.expected_native_policy_digest_sha256 or proposal[
                    "policy_version"
                ] != selected.expected_native_policy_version + (
                    proposal["previous_digest"] != proposal["policy_digest"]
                ):
                    raise ValueError("original native proposal changed")
                state, native = self.native()
                native_run = cfg.owner_native_admission_directory / selected.action_id
                completed = native_run / "completed.json"
                if (directory / "approved.json").exists() and completed.exists():
                    done = files.object_file(completed)
                    started = files.object_file(native_run / "started.json")
                    approved = files.object_file(directory / "approved.json")
                    draft = self.draft_for(selected, policy)
                    if (
                        done["policy_digest"] != proposal["policy_digest"]
                        or started
                        != dict(
                            actor=original["subject_public_key"],
                            action_id=selected.action_id,
                            assignment_digest=draft.digest,
                            previous_policy_digest=proposal["previous_digest"],
                            proposed_policy_digest=proposal["policy_digest"],
                        )
                        or approved["challenge"] != original
                        or not work_grants._receiver_matches(state)
                    ):
                        raise ValueError("native admission recovery required")
                    verify_wallet_approval(
                        original,
                        approved["signature"],
                        issuer=policy.ceiling.issuer,
                        receiver=policy.ceiling.receiver,
                        current=original["issued_at"],
                    )
                    result = self.result(selected, proposal)
                elif (
                    not (native_run / "started.json").exists()
                    and native.digest == proposal["previous_digest"]
                    and work_grants._receiver_matches(state)
                ):
                    # No native dispatch plus unchanged producer and receiver
                    # proves this action did not change authority. Never retry it.
                    result = dict(
                        schema="devgraph.access-operator-result.v2",
                        action_id=selected.action_id,
                        authority_issued=False,
                        status="not_applied",
                        request_id=selected.request.request_id,
                        request_sha256=selected.request.request_sha256,
                    )
                else:
                    raise ValueError("native admission recovery required")
                files.save(directory / "result.json", canonical_json(result))
            return dict(
                schema="devgraph.access-operator-result.v2",
                action_id=action.action_id,
                original_action_id=action.original_action_id,
                authority_issued=False,
                status="reconciled",
                result=result,
            )


def selected_commands(configuration):
    from devgraph.ops.owner_arena_upgrade import OwnerArenaUpgrade
    from devgraph.ops.retained_audit import RetainedAuditLog

    upgrade = OwnerArenaUpgrade(
        runtime_file=configuration["runtime"], data_root=configuration["data_root"]
    )
    return OwnerNamedWorkCommands(upgrade, RetainedAuditLog(Path(configuration["data_root"])))


def intercept(configuration, request, *, schema=SCHEMA, factory=None,
              status_action="named_work_status"):
    """Version-gated local command; preserve every existing operation unchanged."""
    operation, body = request["operation"], request["body"]
    if operation not in ("challenge", "execute") or not isinstance(body, dict):
        return None
    challenge = body.get("challenge")
    details = challenge.get("details") if isinstance(challenge, dict) else None
    action = (
        body.get("action")
        if operation == "challenge"
        else details.get("action")
        if isinstance(details, dict)
        else None
    )
    if not isinstance(action, dict) or action.get("schema") != schema:
        return None
    try:
        commands = (factory or selected_commands)(configuration)
        if operation == "challenge":
            if set(body) != {"subject_public_key", "installation_id", "action"}:
                raise ValueError("exact local request required")
            method = (
                commands.status_challenge
                if action.get("action") == status_action
                else commands.challenge
            )
            return 200, method(body["subject_public_key"], body["installation_id"], action)
        if set(body) != {"challenge", "signature"}:
            raise ValueError("exact Wallet approval required")
        method = (
            commands.status if action.get("action") == status_action else commands.execute
        )
        return 200, method(body["challenge"], body["signature"])
    except NamedWorkReviewNotFound:
        return (
            (400, {"error": "named_work_review_not_found"})
            if operation == "challenge"
            else (503, {"error": "operator_result_unknown"})
        )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, UnauthenticatedError):
        # An execute failure may follow native dispatch. Never classify it as a
        # definitely-unsent rejection or let the client discard its journal.
        return (
            (400, {"error": "invalid_operator_selection"})
            if operation == "challenge"
            else (503, {"error": "operator_result_unknown"})
        )
