"""One native owner consent for a finite task-key admission, not a bearer write.

The saved CLI signer and every old grant remain unchanged. A separate temporary
native key receives only exact task effects. The private publication authorizes
native secS to issue the matching finite holder credential; it is not a key or
credential itself. No read-session profile is changed.
"""

from pathlib import Path
from typing import Literal

from pydantic import Field

from devgraph.auth.access_policy import _Closed, require_subset
from devgraph.auth.delegated_contract import canonical_json
from devgraph.auth.monitor_read import AccessDraftV2
from devgraph.ops import owner_install as files
from devgraph.ops import owner_named_work as named
from devgraph.ops import work_grants
from devgraph.ops.task_work_scope import TaskWorkSessionRequest

SCHEMA = "devgraph.access-operator-action.v15"


class TaskWorkAdmission(named.NamedWorkAdmission):
    schema_: Literal["devgraph.access-operator-action.v15"] = Field(alias="schema")
    action: Literal["admit_task_work_session"]
    request: TaskWorkSessionRequest


class TaskWorkStatus(_Closed):
    schema_: Literal["devgraph.access-operator-action.v15"] = Field(alias="schema")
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


class OwnerTaskWorkCommands(named.OwnerNamedWorkCommands):
    admission_model = TaskWorkAdmission
    status_model = TaskWorkStatus
    draft_for = staticmethod(draft_for)
    audit_operation = "devgraph.task-work-session.admit.v1"

    def binding(self, owner=None):
        cfg, policy, review, base = super().binding(owner)
        return cfg, policy, review, base.parent / "task-work-reviews"

    def signer_current(self, request):
        return request.saved_signer_public_key == work_grants._signer()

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
            schema="devgraph.task-work-review-capabilities.v1",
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
        cfg, _, _, _ = self.binding()
        # Same protected authority directory as current native policy. No caller
        # can select another publication root or replace an existing admission.
        directory = cfg.write_native_policy_file.parent / "task-session-admissions"
        files.directory(directory)
        path = directory / (action.action_id + ".json")
        value = dict(
            schema="devgraph.task-work-session-admission.v1",
            request=action.request.model_dump(mode="json", by_alias=True),
            not_before=action.not_before,
            not_after=action.not_after,
        )
        if path.exists() or path.is_symlink():
            if files.object_file(path) != value:
                raise ValueError("task admission changed")
        else:
            files.save(path, canonical_json(value))

    def execute(self, challenge, signature):
        result = super().execute(challenge, signature)
        self.publish(self.admission_model.model_validate(challenge["details"]["action"]), result)
        return result

    def status(self, challenge, signature):
        result = super().status(challenge, signature)
        action = self.admission_model.model_validate(challenge["details"]["original_action"])
        self.publish(action, result["result"])
        return result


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
    return named.intercept(
        configuration,
        request,
        schema=SCHEMA,
        factory=selected_commands,
        status_action="task_work_session_status",
    )
