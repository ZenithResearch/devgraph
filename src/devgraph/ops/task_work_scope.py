"""Exact task intentions for a separately approved finite native write session.

These records are review input, never authority. They contain no paths, keys,
credentials or approval claims. Native secS and the receiver must independently
enforce the signed scope, current admission, expiry, replay and Work versions.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from devgraph.auth.access_policy import _Closed
from devgraph.auth.delegated_contract import canonical_json
from devgraph.ops.named_work_requests import HEX, IDENTIFIER, KINDS
from devgraph.ops.secs_issue_create_receiver import _parse_idempotency_key


class ExactRequest(_Closed):
    operation: Literal["create", "patch"]
    kind: KINDS
    id: str = Field(pattern=IDENTIFIER)
    expected_version: int | None = Field(..., strict=True, ge=1, le=9007199254740991)
    request_sha256: str = Field(pattern=HEX)
    idempotency_sha256: str = Field(pattern=HEX)

    @model_validator(mode="after")
    def versioned(self):
        if (self.operation == "create") != (self.expected_version is None):
            raise ValueError("exact task request version required")
        return self

    @classmethod
    def for_request(cls, request, idempotency_key):
        value = json.loads(request.canonical)
        if value["schema"] != "devgraph.work-request.v2" or request.operation not in (
            "create",
            "patch",
        ):
            raise ValueError("unsupported task operation")
        if request.operation == "patch" and set(value["payload"]) != {"description"}:
            raise ValueError("task patch must be the reviewed description only")
        key = _parse_idempotency_key(idempotency_key.encode("ascii"))
        return cls(
            operation=request.operation,
            kind=request.kind,
            id=request.id,
            expected_version=request.expected_version,
            request_sha256=hashlib.sha256(request.canonical).hexdigest(),
            idempotency_sha256=hashlib.sha256(key.encode("ascii")).hexdigest(),
        )


class ParentAssignment(_Closed):
    kind: Literal["Project", "Issue", "Task"]
    id: str = Field(pattern=IDENTIFIER)
    parent_kind: Literal["Initiative", "Project", "Issue"]
    parent_id: str = Field(pattern=IDENTIFIER)

    @model_validator(mode="after")
    def direct_parent(self):
        if {"Project": "Initiative", "Issue": "Project", "Task": "Issue"}[
            self.kind
        ] != self.parent_kind:
            raise ValueError("direct parent type required")
        return self


class TaskWorkScope(_Closed):
    schema_: Literal["devgraph.task-work-scope.v1"] = Field(alias="schema")
    exact_requests: tuple[ExactRequest, ...] = Field(max_length=32)
    parent_assignments: tuple[ParentAssignment, ...] = Field(max_length=16)

    @model_validator(mode="after")
    def unambiguous(self):
        if not self.exact_requests and not self.parent_assignments:
            raise ValueError("nonempty task scope required")
        subjects = [(r.operation, r.kind, r.id) for r in self.exact_requests]
        parents = [(r.kind, r.id) for r in self.parent_assignments]
        if len(set(subjects)) != len(subjects) or len(set(parents)) != len(parents):
            raise ValueError("duplicate task intention")
        return self

    @property
    def digest(self):
        return hashlib.sha256(canonical_json(self)).hexdigest()

    @property
    def rules(self):
        rules = {}
        for row in self.exact_requests:
            rules.setdefault("devgraph.work." + row.operation + ".v2", set()).add(
                row.kind + "/" + row.id
            )
        for row in self.parent_assignments:
            rules.setdefault("devgraph.work.parent.set.v2", set()).update(
                (row.kind + "/" + row.id, row.parent_kind + "/" + row.parent_id)
            )
        return {
            operation: tuple(sorted(resources)) for operation, resources in sorted(rules.items())
        }

    def require(self, request, idempotency_key):
        """Accept exact content or one reviewed new-parent intention, never a reparent.

        Parent request bytes are prepared only after successful predecessors and
        fresh reads. The eventual immutable request still binds actual versions
        and its original idempotency key at the normal receiver transaction.
        """
        raw = json.loads(request.canonical)
        if raw["schema"] != "devgraph.work-request.v2":
            raise ValueError("task requires Work v2")
        if request.operation in ("create", "patch"):
            if ExactRequest.for_request(request, idempotency_key) not in self.exact_requests:
                raise ValueError("request outside approved task")
            return
        if request.operation == "parent.set":
            payload = raw["payload"]
            parent = payload.get("parent")
            if (
                payload.get("previous_parent") is None
                and payload.get("previous_arena") is None
                and parent
            ):
                for row in self.parent_assignments:
                    if (request.kind, request.id, parent["kind"], parent["id"]) == (
                        row.kind,
                        row.id,
                        row.parent_kind,
                        row.parent_id,
                    ):
                        _parse_idempotency_key(idempotency_key.encode("ascii"))
                        return
        raise ValueError("request outside approved task")


class TaskWorkSessionRequest(_Closed):
    schema_: Literal["devgraph.task-work-session-request.v1"] = Field(alias="schema")
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    resource_id: str
    saved_signer_public_key: str = Field(pattern=HEX)
    signer_public_key: str = Field(pattern=HEX)
    installation_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    lifetime_seconds: int = Field(strict=True, ge=60, le=7200)
    scope: TaskWorkScope

    @model_validator(mode="after")
    def separate_custody(self):
        if str(UUID(self.resource_id)) != self.resource_id:
            raise ValueError("canonical service resource ID required")
        if self.signer_public_key == self.saved_signer_public_key:
            raise ValueError("task session requires a separate temporary key")
        return self

    @property
    def request_sha256(self):
        return hashlib.sha256(canonical_json(self)).hexdigest()

    @property
    def resources(self):
        return tuple(sorted({r for values in self.scope.rules.values() for r in values}))


class TaskCustodyProvider(_Closed):
    issuer: str = Field(min_length=1, max_length=256, pattern=r"^[!-)+-~]+$")
    key_id: str = Field(min_length=1, max_length=256, pattern=r"^[!-)+-~]+$")
    public_key: str = Field(pattern=HEX)
    service: Literal["devgraph://receiver-local"]


class TaskWorkSessionRequestV2(TaskWorkSessionRequest):
    schema_: Literal["devgraph.task-work-session-request.v2"] = Field(alias="schema")
    custody_not_after: int = Field(strict=True, ge=1, le=9007199254740991)
    custody_provider: TaskCustodyProvider
