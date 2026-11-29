"""Native secS task proof -> unchanged HTTP receiver; disposable memory only."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from tests.api.test_app_scaffold import build_services
from tests.auth.test_secs_work import b64
from tests.ops.test_named_work_v2_receiver import fixture

from devgraph.api import create_app
from devgraph.auth.delegated_contract import canonical_json as canonical
from devgraph.auth.secs_work_v2 import TASK_RECEIPT_SCHEMA, TASK_RECEIPT_SIGNATURE_DOMAIN
from devgraph.client import DevgraphHttpClient, DevgraphWorkV2Context


def test_native_projection_commits_and_recovers_through_existing_receiver(tmp_path):
    vector = json.loads(
        (Path(__file__).parents[1] / "fixtures/task-work-receiver-v1.json").read_bytes()
    )
    proof = vector["projection"]
    policy = vector["policy"]
    receiver, storage, path, manifest, registry = fixture(tmp_path)
    manifest["policy_binding"] = dict(
        policy_id=policy["policy_id"],
        policy_version=policy["policy_version"],
        policy_digest_sha256=hashlib.sha256(
            b"secs-devgraph-work-policy.v2\0" + canonical(policy)
        ).hexdigest(),
    )
    registry["keys"][0].update(
        key_id=proof["secs_verifier_key_id"],
        public_key_base64url=b64(bytes.fromhex(vector["issuer_public_key"])),
    )
    for directory in (path, path.with_name("devgraph.work.v1")):
        current = json.loads((directory / "receiver.json").read_bytes())
        current["policy_binding"] = manifest["policy_binding"]
        (directory / "receiver.json").write_bytes(canonical(current))
        (directory / "secs-public-key-registry.json").write_bytes(canonical(registry))
    receiver.clock = lambda: vector["now"] + 1
    services = build_services(frozenset())
    services = replace(
        services,
        named_work_v2=receiver,
        storage=storage,
    )
    transport = TestClient(create_app(services))
    client = DevgraphHttpClient(
        transport=transport,
        base_url="http://testserver",
        timeout=10,
    )
    args = dict(
        request_json=canonical(vector["request"]), idempotency_key=vector["idempotency_key"]
    )
    context = DevgraphWorkV2Context(projection_json=canonical(proof))
    result = client.execute_named_work(context, **args)
    recovery = client.reconcile_credential_work(context, **args)
    assert result.work.id == "task-session-fixture"
    assert recovery.state == "committed"
    assert recovery.receipt.receipt_id == result.receipt.receipt_id
    assert len(services.storage.query("Issue")) == 1

    # The synthetic issuer for the retained Rust-generated fixture is public
    # test material. The receipt uses a different signed preimage and route.
    synthetic = Ed25519PrivateKey.from_private_bytes(bytes([0x2B]) * 32)
    assert synthetic.public_key().public_bytes_raw().hex() == vector["issuer_public_key"]
    receipt_proof = dict(
        proof,
        schema=TASK_RECEIPT_SCHEMA,
        schema_version=1,
        replay_scope="credential:operation:receipt",
        expires_at=proof["issued_at"] + 86_400,
    )
    receipt_proof.pop("secs_verifier_signature")
    receipt_proof["secs_verifier_signature"] = b64(
        synthetic.sign(TASK_RECEIPT_SIGNATURE_DOMAIN + canonical(receipt_proof))
    )
    receiver.clock = lambda: proof["issued_at"] + 7_201
    headers = {
        "Idempotency-Key": args["idempotency_key"],
        "X-Devgraph-Work-Authority": b64(canonical(receipt_proof)),
    }
    assert (
        transport.post(
            "/todo-operations/v2", content=args["request_json"], headers=headers
        ).status_code
        == 403
    )
    expired = dict(headers, **{"X-Devgraph-Work-Authority": b64(canonical(proof))})
    assert (
        transport.post(
            "/todo-operations/v2/status", content=args["request_json"], headers=expired
        ).status_code
        == 403
    )
    later = client.reconcile_credential_work(
        DevgraphWorkV2Context(projection_json=canonical(receipt_proof)), **args
    )
    assert later.receipt.receipt_id == result.receipt.receipt_id
    changed = dict(headers, **{"Idempotency-Key": "different-task-receipt-idempotency"})
    assert (
        transport.post(
            "/todo-operations/v2/status", content=args["request_json"], headers=changed
        ).status_code
        == 403
    )
    receiver.clock = lambda: receipt_proof["expires_at"] - 1
    assert (
        transport.post(
            "/todo-operations/v2/status", content=args["request_json"], headers=headers
        ).status_code
        == 200
    )
    receiver.clock = lambda: receipt_proof["expires_at"]
    assert (
        transport.post(
            "/todo-operations/v2/status", content=args["request_json"], headers=headers
        ).status_code
        == 403
    )
    assert len(services.storage.query("EventReceipt")) == 1
