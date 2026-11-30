"""Prepare a public scope for native Transfer review; never grants or sends Work.

Only the fixed Wallet companion inspects the existing saved key. This module
never opens it, accepts a target URL, or changes the selected signer or policy.
"""

from __future__ import annotations

import hashlib
import secrets
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from devgraph.auth.access_policy import _Closed
from devgraph.auth.delegated_contract import canonical_json
from devgraph.local_services import validate_service
from devgraph.ops import owner_install as files
from devgraph.ops.secs_issue_create_receiver import (
    _parse_idempotency_key,
    _read_private_bounded_file,
)
from devgraph.work_requests import WorkRequest

# The installed named native-policy decoder admits lowercase kebab IDs only.
# Reject other legal application IDs rather than silently changing that decoder.
IDENTIFIER = r"^[a-z0-9][a-z0-9-]{0,127}$"
HEX = r"^[0-9a-f]{64}$"
KINDS = Literal["Proposal", "Initiative", "Project", "Issue", "Task"]


class NamedWorkRelated(_Closed):
    kind: KINDS
    id: str = Field(pattern=IDENTIFIER)
    expected_version: int = Field(strict=True, ge=1, le=9007199254740991)


class NamedWorkAccessRequest(_Closed):
    schema_: Literal["devgraph.named-work-access-request.v1"] = Field(alias="schema")
    work_request_schema: Literal["devgraph.work-request.v2"]
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    resource_id: str
    signer_public_key: str = Field(pattern=HEX)
    operation: Literal["create", "patch", "parent.set"]
    kind: KINDS
    id: str = Field(pattern=IDENTIFIER)
    expected_version: int | None = Field(..., strict=True, ge=1, le=9007199254740991)
    related: tuple[NamedWorkRelated, ...] = Field(max_length=2)
    request_sha256: str = Field(pattern=HEX)
    idempotency_sha256: str = Field(pattern=HEX)
    lifetime_seconds: int = Field(strict=True, ge=60, le=3600)

    @model_validator(mode="after")
    def exact(self):
        if str(UUID(self.resource_id)) != self.resource_id:
            raise ValueError("canonical resource ID required")
        if (self.operation == "create") != (self.expected_version is None):
            raise ValueError("exact subject version required")
        if self.operation == "parent.set":
            parent = {"Project": "Initiative", "Issue": "Project", "Task": "Issue"}.get(self.kind)
            if parent is None or not self.related or any(r.kind != parent for r in self.related):
                raise ValueError("exact direct parents required")
        elif self.related:
            raise ValueError("unrelated resources are not grant scope")
        if len(set(self.resources)) != len(self.resources):
            raise ValueError("duplicate resource")
        return self

    @property
    def resources(self):
        return tuple(
            sorted([self.kind + "/" + self.id] + [r.kind + "/" + r.id for r in self.related])
        )


def scope_for(request, *, public_key, resource_id, idempotency_key, lifetime_seconds, request_id):
    value = __import__("json").loads(request.canonical)
    if value["schema"] != "devgraph.work-request.v2":
        raise ValueError("current named signer reviews require an explicit v2 Work request")
    related = []
    if request.operation == "parent.set":
        if value["payload"].get("previous_arena") is not None:
            raise ValueError("Arena membership needs a separate supported review")
        for field in ("previous_parent", "parent"):
            ref = value["payload"].get(field)
            if ref is not None and ref not in related:
                related.append(ref)
    result = NamedWorkAccessRequest.model_validate(
        dict(
            schema="devgraph.named-work-access-request.v1",
            work_request_schema=value["schema"],
            request_id=request_id,
            resource_id=resource_id,
            signer_public_key=public_key,
            operation=request.operation,
            kind=request.kind,
            id=request.id,
            expected_version=request.expected_version,
            related=related,
            request_sha256=hashlib.sha256(request.canonical).hexdigest(),
            idempotency_sha256=hashlib.sha256(idempotency_key.encode("ascii")).hexdigest(),
            lifetime_seconds=lifetime_seconds,
        )
    )
    if result.resources != tuple(sorted(request.resources)):
        raise ValueError("scope must cover exactly the Work parser's touched resources")
    return result


def local_resource(home=None):
    root = (Path.home() if home is None else home) / ".zenith/services/v1"
    selected = set()
    # Never create or repair discovery records as part of requesting authority.
    for path in sorted(root.glob("*.json")):
        value = validate_service(files.object_file(path, maximum=65536))
        if value["interface"] == "private-api" and value["endpoint"] == "http://127.0.0.1:8080":
            selected.add(value["resource_id"])
    if len(selected) != 1:
        raise ValueError("one registered local Devgraph is required")
    return selected.pop()


def prepare(*, request_file, idempotency_key_file, output_file, lifetime_seconds=600):
    from devgraph.ops.work_grants import _signer

    request = WorkRequest.from_json(
        _read_private_bounded_file(
            request_file,
            label="Work request",
            maximum_bytes=131072,
        )
    )
    if request.operation not in ("create", "patch", "parent.set"):
        raise ValueError("unsupported named access review operation")
    key = _parse_idempotency_key(
        _read_private_bounded_file(
            idempotency_key_file,
            label="idempotency key",
            maximum_bytes=256,
        )
    )
    scope = scope_for(
        request,
        public_key=_signer(),
        resource_id=local_resource(),
        idempotency_key=key,
        lifetime_seconds=lifetime_seconds,
        request_id=secrets.token_hex(16),
    )
    if (
        not output_file.is_absolute()
        or output_file.parent.resolve(strict=True) != output_file.parent
    ):
        raise ValueError("absolute private output path required")
    info = output_file.parent.stat()
    import os

    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("owner-private output directory required")
    files.save(output_file, canonical_json(scope))
    return dict(
        schema="devgraph.named-work-review-prepared.v1",
        request_id=scope.request_id,
        operation=scope.operation,
        resources=list(scope.resources),
        expected_version=scope.expected_version,
        lifetime_seconds=scope.lifetime_seconds,
        authority_changed=False,
        work_submitted=False,
        next_step="Import the review file with Transfer's Review CLI write request action",
    )
