import hashlib
import json
from pathlib import Path

import pytest

from devgraph.auth.delegated_contract import canonical_json
from devgraph.cli import main
from devgraph.ops import named_work_requests as requests
from devgraph.ops import work_grants
from devgraph.work_requests import WorkRequest


def work(operation="patch", **changes):
    value = dict(
        schema="devgraph.work-request.v2",
        operation=operation,
        kind="Issue",
        id="sample-issue",
        expected_version=7,
        payload=dict(description="Fixture description"),
    )
    value.update(changes)
    return WorkRequest.from_json(canonical_json(value))


def scope(request=None, **changes):
    args = dict(
        public_key="bb" * 32,
        resource_id="11111111-2222-4333-8444-555555555555",
        idempotency_key="fixture-key-0123456789",
        lifetime_seconds=3600,
        request_id="aa" * 16,
    )
    args.update(changes)
    return requests.scope_for(request or work(), **args)


def test_scope_binds_canonical_request_version_and_exact_resources():
    request = work()
    value = scope(request)
    assert value.resources == ("Issue/sample-issue",)
    assert value.expected_version == 7
    assert value.request_sha256 == hashlib.sha256(request.canonical).hexdigest()
    assert value.idempotency_sha256 == hashlib.sha256(b"fixture-key-0123456789").hexdigest()
    assert requests.NamedWorkAccessRequest.model_validate_json(canonical_json(value)) == value
    created = scope(
        work("create", expected_version=None, payload=dict(id="sample-issue", title="Fixture"))
    )
    assert created.expected_version is None
    assert json.loads(canonical_json(created))["expected_version"] is None
    raw = json.loads(request.canonical)
    raw["schema"] = "devgraph.work-request.v1"
    with pytest.raises(ValueError):
        scope(WorkRequest.from_json(canonical_json(raw)))


def test_shared_transfer_fixture_round_trips_without_dropping_fields():
    raw = (Path(__file__).parents[1] / "fixtures/named-work-access-request-v1.json").read_bytes()
    value = requests.NamedWorkAccessRequest.model_validate_json(raw)
    assert canonical_json(value) + b"\n" == raw
    assert value.resources == ("Issue/sample-issue",)
    assert value.work_request_schema == "devgraph.work-request.v2"


def test_parent_scope_covers_only_actual_touched_endpoints():
    request = work(
        "parent.set",
        payload=dict(
            previous_parent=dict(kind="Project", id="old-project", expected_version=3),
            parent=dict(kind="Project", id="new-project", expected_version=9),
        ),
    )
    value = scope(request)
    assert value.resources == tuple(sorted(request.resources))
    assert {r.expected_version for r in value.related} == {3, 9}


@pytest.mark.parametrize(
    "changes",
    [
        dict(lifetime_seconds=59),
        dict(lifetime_seconds=3601),
        dict(public_key="bad"),
        dict(resource_id="not-a-uuid"),
        dict(request_id="bad"),
    ],
)
def test_scope_rejects_unbounded_or_malformed_bindings(changes):
    with pytest.raises(ValueError):
        scope(**changes)


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation", "status"),
        ("operation", "archive"),
        ("kind", "Arena"),
        ("id", "*"),
        ("id", "../other"),
        ("id", "mixed_id"),
        ("expected_version", True),
        ("related", [dict(kind="Task", id="unrelated", expected_version=1)]),
        ("target_url", "https://other.example"),
        ("key_file", "untrusted"),
        ("approval", True),
        ("credential", "untrusted"),
    ],
)
def test_closed_request_rejects_other_authority_and_claims(field, value):
    raw = json.loads(canonical_json(scope()))
    raw[field] = value
    with pytest.raises(ValueError):
        requests.NamedWorkAccessRequest.model_validate(raw)


def test_preparation_only_writes_public_file_and_preserves_inputs(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    request = tmp_path / "work.json"
    request.write_bytes(work().canonical)
    request.chmod(0o600)
    key = tmp_path / "idempotency"
    key.write_text("fixture-key-0123456789\n")
    key.chmod(0o600)
    before = (request.read_bytes(), key.read_bytes())
    monkeypatch.setattr(work_grants, "_signer", lambda: "bb" * 32)
    monkeypatch.setattr(requests, "local_resource", lambda: "11111111-2222-4333-8444-555555555555")
    output = tmp_path / "review.json"
    result = requests.prepare(request_file=request, idempotency_key_file=key, output_file=output)
    assert result["authority_changed"] is False and result["work_submitted"] is False
    assert (request.read_bytes(), key.read_bytes()) == before
    raw = json.loads(output.read_bytes())
    assert not any(k in raw for k in ("key_file", "target_url", "signature", "proof", "credential"))
    assert output.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        requests.prepare(request_file=request, idempotency_key_file=key, output_file=output)
    alias = tmp_path / "alias"
    alias.symlink_to(request)
    with pytest.raises(RuntimeError):
        requests.prepare(
            request_file=alias, idempotency_key_file=key, output_file=tmp_path / "other.json"
        )


def test_cli_new_command_does_not_require_or_claim_ready_authority(monkeypatch, capsys):
    captured = []
    monkeypatch.setattr(
        requests,
        "prepare",
        lambda **kwargs: (
            captured.append(kwargs) or {"authority_changed": False, "work_submitted": False}
        ),
    )
    assert (
        main(
            [
                "auth",
                "work",
                "request",
                "--request-file",
                "/private/work.json",
                "--idempotency-key-file",
                "/private/idempotency",
                "--output-file",
                "/private/review.json",
                "--lifetime-seconds",
                "600",
            ]
        )
        == 0
    )
    assert captured[0]["lifetime_seconds"] == 600
    assert json.loads(capsys.readouterr().out)["authority_changed"] is False


def test_cli_errors_do_not_echo_private_input_or_policy(monkeypatch, capsys):
    def fail(**kwargs):
        raise ValueError("private input that must not be disclosed")

    monkeypatch.setattr(requests, "prepare", fail)
    assert (
        main(
            [
                "auth",
                "work",
                "request",
                "--request-file",
                "/private/work.json",
                "--idempotency-key-file",
                "/private/key",
                "--output-file",
                "/private/review.json",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().err) == {"error": "named_work_review_preparation_failed"}
