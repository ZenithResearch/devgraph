import hashlib
import json

import pytest

from devgraph.auth.delegated_contract import canonical_json
from devgraph.ops.task_work_scope import ExactRequest, ParentAssignment, TaskWorkScope
from devgraph.work_requests import WorkRequest


def work(operation="patch", **changes):
    value = dict(
        schema="devgraph.work-request.v2",
        operation=operation,
        kind="Issue",
        id="sample-issue",
        expected_version=7,
        payload=dict(description="Reviewed"),
    )
    value.update(changes)
    return WorkRequest.from_json(canonical_json(value))


KEY = "disposable-idempotency-0123456789"


def scope():
    return TaskWorkScope(
        schema="devgraph.task-work-scope.v1",
        exact_requests=(ExactRequest.for_request(work(), KEY),),
        parent_assignments=(
            ParentAssignment(
                kind="Issue", id="new-issue", parent_kind="Project", parent_id="project-a"
            ),
        ),
    )


def test_exact_request_binds_all_content_version_and_idempotency():
    s = scope()
    s.require(work(), KEY)
    assert s.digest == hashlib.sha256(canonical_json(s)).hexdigest()
    assert TaskWorkScope.model_validate_json(canonical_json(s)) == s
    for request, key in [
        (work(expected_version=8), KEY),
        (work(payload=dict(description="Changed")), KEY),
        (work(id="other-issue"), KEY),
        (work(), KEY + "different"),
    ]:
        with pytest.raises(ValueError):
            s.require(request, key)


def test_parent_intent_allows_fresh_versions_but_only_reviewed_assignment():
    request = work(
        "parent.set",
        id="new-issue",
        expected_version=1,
        payload=dict(
            previous_parent=None, parent=dict(kind="Project", id="project-a", expected_version=21)
        ),
    )
    scope().require(request, KEY)
    scope().require(
        work(
            "parent.set",
            id="new-issue",
            expected_version=2,
            payload=dict(
                previous_parent=None,
                parent=dict(kind="Project", id="project-a", expected_version=22),
            ),
        ),
        KEY,
    )
    for payload in [
        dict(previous_parent=None, parent=None),
        dict(previous_parent=None, parent=dict(kind="Project", id="other", expected_version=1)),
        dict(
            previous_parent=dict(kind="Project", id="other", expected_version=1),
            parent=dict(kind="Project", id="project-a", expected_version=21),
        ),
    ]:
        with pytest.raises(ValueError):
            scope().require(work("parent.set", id="new-issue", payload=payload), KEY)


def test_permission_inventory_contains_every_direct_effect_and_no_wildcards():
    assert scope().rules == {
        "devgraph.work.patch.v2": ("Issue/sample-issue",),
        "devgraph.work.parent.set.v2": ("Issue/new-issue", "Project/project-a"),
    }


@pytest.mark.parametrize(
    "change",
    [
        dict(operation="archive"),
        dict(operation="status"),
        dict(kind="Arena"),
        dict(id="*"),
        dict(id="../escape"),
        dict(expected_version=True),
        dict(approval=True),
    ],
)
def test_exact_scope_is_closed(change):
    raw = json.loads(canonical_json(ExactRequest.for_request(work(), KEY)))
    raw.update(change)
    with pytest.raises(ValueError):
        ExactRequest.model_validate(raw)


def test_empty_duplicate_and_incompatible_parent_scopes_fail():
    with pytest.raises(ValueError):
        TaskWorkScope()
    entry = ExactRequest.for_request(work(), KEY)
    with pytest.raises(ValueError):
        TaskWorkScope(
            schema="devgraph.task-work-scope.v1",
            exact_requests=(entry, entry),
            parent_assignments=(),
        )
    with pytest.raises(ValueError):
        ParentAssignment(kind="Issue", id="child", parent_kind="Task", parent_id="parent")
    with pytest.raises(ValueError):
        ExactRequest.for_request(work("patch", payload=dict(title="Unreviewed rename")), KEY)
