"""One native owner consent for a finite task-key admission, not a bearer write.

The saved CLI signer and every old grant remain unchanged. A separate temporary
native key receives only exact task effects. The private publication authorizes
native secS to issue the matching finite holder credential; it is not a key or
credential itself. No read-session profile is changed.
"""

import ctypes
import hashlib
import os
import sys
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from devgraph.auth.access_policy import _Closed, require_subset
from devgraph.auth.delegated_contract import canonical_json
from devgraph.auth.monitor_read import AccessDraftV2
from devgraph.ops import owner_install as files
from devgraph.ops import owner_named_work as named
from devgraph.ops import work_grants
from devgraph.ops.task_work_scope import TaskWorkSessionRequest, TaskWorkSessionRequestV2
from devgraph.ops.task_work_session import require_live_custody

LEGACY_SCHEMA = "devgraph.access-operator-action.v15"
SCHEMA = "devgraph.access-operator-action.v16"


class TaskWorkAdmission(named.NamedWorkAdmission):
    schema_: Literal[
        "devgraph.access-operator-action.v15", "devgraph.access-operator-action.v16"
    ] = Field(alias="schema")
    action: Literal["admit_task_work_session"]
    request: TaskWorkSessionRequest | TaskWorkSessionRequestV2

    @model_validator(mode="after")
    def matching_request_revision(self):
        if (self.schema_ == SCHEMA) != isinstance(self.request, TaskWorkSessionRequestV2):
            raise ValueError("task request revision changed")
        return self


class TaskWorkStatus(_Closed):
    schema_: Literal[
        "devgraph.access-operator-action.v15", "devgraph.access-operator-action.v16"
    ] = Field(alias="schema")
    action: Literal["task_work_session_status"]
    action_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    original_action_id: str = Field(pattern=r"^[0-9a-f]{32}$")


def draft_for(action, policy):
    if action.not_after - action.not_before != action.request.lifetime_seconds:
        raise ValueError("exact finite task lifetime required")
    grants = []
    for operation, refs in action.request.scope.rules.items():
        resources = {}
        for ref in refs:
            kind, identifier = ref.split("/", 1)
            resources.setdefault(kind, []).append(identifier)
        grants.append(
            dict(
                operation=operation,
                resources=[dict(kind=k, ids=sorted(v)) for k, v in sorted(resources.items())],
            )
        )
    draft = AccessDraftV2.model_validate(
        dict(
            schema="devgraph.access-draft.v2",
            issuer=policy.ceiling.issuer,
            receiver=policy.ceiling.receiver,
            write_audience="devgraph://receiver-local",
            subject_public_key=action.request.saved_signer_public_key,
            not_before=action.not_before,
            not_after=action.not_after,
            # Permission validity is the full task window. This separate field
            # bounds each derived credential, which native secS caps at 60s.
            # Treating it as the task duration wrongly conflates the two limits.
            lifetime_seconds=60,
            read_grants=[],
            write_grants=grants,
        )
    )
    require_subset(draft, policy.ceiling)
    return draft


def _rename_exclusive(source: Path, target: Path) -> None:
    """Publish one complete file, with no replacement or hard-link interval."""
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        status = rename(src, dst, 0x00000004)  # RENAME_EXCL
    elif sys.platform == "linux":
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        status = rename(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError("atomic create-only task publication is unavailable")
    if status != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_synced(file, raw: bytes) -> None:
    file.write(raw)
    file.flush()
    os.fsync(file.fileno())


def _publish_marker(path: Path, raw: bytes) -> None:
    # Write at a private name in the same directory and filesystem.
    fd, staging_name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    staging = Path(staging_name)
    try:
        with os.fdopen(fd, "wb") as file:
            _write_synced(file, raw)
        _rename_exclusive(staging, path)
        _sync_directory(path.parent)
    finally:
        staging.unlink(missing_ok=True)


class OwnerTaskWorkCommands(named.OwnerNamedWorkCommands):
    admission_model = TaskWorkAdmission
    status_model = TaskWorkStatus
    draft_for = staticmethod(draft_for)
    require_custody = staticmethod(require_live_custody)
    audit_operation = "devgraph.task-work-session.admit.v1"

    def binding(self, owner=None):
        cfg, policy, review, base = super().binding(owner)
        return cfg, policy, review, base.parent / "task-work-reviews"

    def status_binding(self, owner):
        cfg, policy, review, base = self._binding_for_owner(owner, require_active_role=False)
        return cfg, policy, review, base.parent / "task-work-reviews"

    def signer_current(self, request):
        return request.saved_signer_public_key == work_grants._signer()

    def proposed_native_policy(self, native, draft):
        actor = (
            "pubkey:sha256:" + hashlib.sha256(bytes.fromhex(draft.subject_public_key)).hexdigest()
        )
        for rule in native.rules:
            if (
                rule.actor_id != actor
                or rule.effect != "deny"
                or rule.status != "active"
                or rule.not_before >= draft.not_after
                or rule.not_after is not None
                and rule.not_after <= draft.not_before
            ):
                continue
            for grant in draft.write_grants:
                if rule.operation != grant.operation:
                    continue
                for resource in grant.resources:
                    for identifier in resource.ids:
                        ref = f"{resource.kind}/{identifier}"
                        if ref == rule.resource or (
                            rule.resource_match == "prefix" and ref.startswith(rule.resource)
                        ):
                            raise ValueError("task permission denied by current native policy")
        return native

    def check(self, owner, action, *, approving):
        # v15 remains available only for exact original-result lookup.
        if action.schema_ != SCHEMA:
            raise ValueError("prepare a new task review with bounded native custody")
        checked = super().check(owner, action, approving=approving)
        if action.not_after > action.request.custody_not_after:
            raise ValueError("prepare a fresh task review before the custody deadline")
        self.require_custody(action.request, self.clock())
        if self.clock() >= action.not_after:
            raise ValueError("task review expired")
        return checked

    def information(self):
        value = super().information()
        _, policy, _, _ = self.binding()
        state, _ = self.native()
        current = self.clock()
        maximum = min(
            7200,
            state["registry"]["keys"][0]["not_after"] - current,
            (policy.ceiling.not_after or current + 7200) - current,
        )
        value.update(
            schema="devgraph.task-work-review-capabilities.v2",
            action_schema=SCHEMA,
            maximum_seconds=max(0, maximum),
            maximum_credential_seconds=60,
        )
        return value

    def result(self, action, proposal):
        return dict(
            schema="devgraph.access-operator-result.v2",
            action_id=action.action_id,
            authority_issued=False,
            status="task_session_admitted",
            request_id=action.request.request_id,
            request_sha256=action.request.request_sha256,
            admission=dict(
                signer_public_key=action.request.saved_signer_public_key,
                session_public_key=action.request.signer_public_key,
                operations=action.request.scope.rules,
                not_before=action.not_before,
                not_after=action.not_after,
                policy_id="devgraph-local-work",
                previous_policy_digest_sha256=proposal["previous_digest"],
                policy_digest_sha256=proposal["policy_digest"],
                policy_version=proposal["policy_version"],
                policy_changed=proposal["previous_digest"] != proposal["policy_digest"],
            ),
        )

    def publish(self, action, result):
        if result.get("status") != "task_session_admitted":
            return
        if self.clock() >= action.not_after:
            return
        cfg, _, _, base = self.binding()
        # The final filename is in the same protected authority directory as
        # current native policy. The caller cannot choose the publication root.
        directory = cfg.write_native_policy_file.parent / "task-session-admissions"
        path = directory / (action.action_id + ".json")
        current = action.schema_ == SCHEMA
        value = dict(
            schema=f"devgraph.task-work-session-admission.v{2 if current else 1}",
            request=action.request.model_dump(mode="json", by_alias=True),
            not_before=action.not_before,
            not_after=action.not_after,
        )
        if current:
            value["native_policy_digest_sha256"] = action.expected_native_policy_digest_sha256
        raw = canonical_json(value)
        with self.locked(base):
            review = base / action.action_id
            if (
                files.object_file(review / "challenge.json")["details"]["action"]
                != action.model_dump(mode="json", by_alias=True)
                or canonical_json(files.object_file(review / "result.json"))
                != canonical_json(result)
                or canonical_json(self.result(action, files.object_file(review / "proposal.json")))
                != canonical_json(result)
            ):
                raise ValueError("task admission evidence changed")
            files.directory(directory)
            info = directory.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("task admission directory must be owner-private")
            _sync_directory(directory.parent)
            if path.exists() or path.is_symlink():
                original = files.read(path, maximum=65536)
                if original == raw:
                    _sync_directory(directory)
                    return
                if current or len(original) >= len(raw) or not raw.startswith(original):
                    raise ValueError("task admission changed")
                # The legacy writer could publish an empty file or a strict
                # prefix. Preserve it under an exclusive name before retrying.
                # A second partial marker is ambiguous and fails closed.
                _rename_exclusive(path, path.with_suffix(".partial"))
                _sync_directory(directory)
            _publish_marker(path, raw)

    def execute(self, challenge, signature):
        action = self.admission_model.model_validate(challenge["details"]["action"])
        owner = challenge["subject_public_key"]
        _, _, _, base = self.binding(owner)
        with self.locked(base):
            _, policy, _, native, _, _ = self.check(owner, action, approving=True)
            self.verified(challenge, signature, policy, "access.decide")
            directory = base / action.action_id
            if files.object_file(directory / "challenge.json") != challenge:
                raise ValueError("exact original challenge required")
            path = directory / "result.json"
            if path.exists() or path.is_symlink() or (directory / "approved.json").exists():
                raise ValueError("status-only reconciliation required")
            proposal = dict(
                previous_digest=native.digest,
                policy_digest=native.digest,
                policy_version=native.policy_version,
            )
            if files.object_file(directory / "proposal.json") != proposal:
                raise ValueError("original native proposal changed")
            self.audit.append(
                [
                    dict(
                        operation=self.audit_operation,
                        actor_sha256=hashlib.sha256(owner.encode()).hexdigest(),
                        request_sha256=action.request.request_sha256,
                        phase="approved",
                    )
                ]
            )
            _publish_marker(
                directory / "approved.json",
                canonical_json(dict(challenge=challenge, signature=signature)),
            )
            self.require_custody(action.request, self.clock())
            if self.clock() >= min(action.not_after, challenge["expires_at"]):
                raise ValueError("task approval expired before commit")
            result = self.result(action, proposal)
            # This durable record is the whole commit. There is no ordinary
            # native policy update or Work mutation to replay on a restart.
            _publish_marker(path, canonical_json(result))
        self.publish(action, result)
        return result

    def status_challenge(self, owner, device, raw):
        challenge = super().status_challenge(owner, device, raw)
        if raw["schema"] != challenge["details"]["original_action"]["schema"]:
            raise ValueError("original task review revision changed")
        return challenge

    def status(self, challenge, signature):
        status = self.status_model.model_validate(challenge["details"]["action"])
        action = self.admission_model.model_validate(challenge["details"]["original_action"])
        if status.schema_ != action.schema_ or status.original_action_id != action.action_id:
            raise ValueError("original task review changed")
        if status.schema_ == LEGACY_SCHEMA:
            result = super().status(challenge, signature)
            self.publish(action, result["result"])
            return result

        _, policy, _, base = self.status_binding(challenge["subject_public_key"])
        self.verified(challenge, signature, policy, "access.status")
        with self.locked(base):
            directory = base / status.original_action_id
            original = files.object_file(directory / "challenge.json")
            if (
                original["subject_public_key"] != challenge["subject_public_key"]
                or original["installation_id"] != challenge["installation_id"]
                or original["details"]["action"] != challenge["details"]["original_action"]
            ):
                raise ValueError("original owner installation and action required")
            path = directory / "result.json"
            if path.exists() or path.is_symlink():
                result = files.object_file(path)
                _sync_directory(directory)
            else:
                result = dict(
                    schema="devgraph.access-operator-result.v2",
                    action_id=action.action_id,
                    authority_issued=False,
                    status="not_applied",
                    request_id=action.request.request_id,
                    request_sha256=action.request.request_sha256,
                )
                _publish_marker(path, canonical_json(result))
        self.publish(action, result)
        return dict(
            schema="devgraph.access-operator-result.v2",
            action_id=status.action_id,
            original_action_id=status.original_action_id,
            authority_issued=False,
            status="reconciled",
            result=result,
        )


def selected_commands(configuration):
    from devgraph.ops.owner_arena_upgrade import OwnerArenaUpgrade
    from devgraph.ops.retained_audit import RetainedAuditLog

    return OwnerTaskWorkCommands(
        OwnerArenaUpgrade(
            runtime_file=configuration["runtime"], data_root=configuration["data_root"]
        ),
        RetainedAuditLog(Path(configuration["data_root"])),
    )


def intercept(configuration, request):
    for schema in (SCHEMA, LEGACY_SCHEMA):
        result = named.intercept(
            configuration,
            request,
            schema=schema,
            factory=selected_commands,
            status_action="task_work_session_status",
        )
        if result is not None:
            return result
    return None
