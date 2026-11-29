"""Direct local secS handler; no HTTP client, server, routing or local-auth bypass.

The fixed secS executable verifies the signed envelope before dispatch. The
canonical operator rechecks current policy, signature, challenge, replay, scope
and assignment under its existing transaction. HTTPS uses that same operator.
"""

import json
import sqlite3
import sys
from pathlib import Path

from devgraph.api.native_read import _unique
from devgraph.auth.delegated_contract import canonical_json
from devgraph.auth.errors import UnauthenticatedError
from devgraph.local_services import instance_id
from devgraph.signed_read_runtime import ReadRuntimeConfiguration, private_json

MAXIMUM = 524288
RESPONSE_MAXIMUM = 1048576


def dispatch(operator, operation, body):
    """Transport-neutral command boundary. It never substitutes owner authority."""
    try:
        if operation == "challenge":
            if set(body) != {"subject_public_key", "installation_id", "action"}:
                raise ValueError("invalid request")
            value = operator.challenge(
                body["subject_public_key"],
                body["installation_id"],
                operator.parse_action(body["action"]),
            )
        elif operation == "execute":
            if set(body) != {"challenge", "signature"}:
                raise ValueError("invalid request")
            value = operator.execute(body["challenge"], body["signature"])
        else:
            raise ValueError("unknown operation")
        return 200, value
    except UnauthenticatedError as error:
        if not getattr(error, "_access_operator_audited", False):
            try:
                operator.record_denial("local_rpc_request_rejected")
            except sqlite3.Error:
                return 503, {"error": "operator_result_unknown"}
        reason = str(error)
        for internal, public, status in (
            ("request_changed", "operator_request_changed", 409),
            ("assignment_changed", "operator_assignment_changed", 409),
            ("write_activation_unavailable", "write_activation_unavailable", 400),
            ("write_activation_upgrade_required", "write_activation_upgrade_required", 400),
            ("mixed_activation_unavailable", "mixed_activation_unavailable", 400),
            ("native_admission_required", "native_admission_required", 400),
            ("activation_unavailable", "activation_unavailable", 400),
            ("activation_upgrade_required", "activation_upgrade_required", 400),
        ):
            if reason == internal:
                return status, {"error": public}
        return 401, {"error": "operator_access_denied"}
    except (ValueError, TypeError, RecursionError):
        try:
            operator.record_denial("invalid_local_rpc_selection")
        except sqlite3.Error:
            return 503, {"error": "operator_result_unknown"}
        return 400, {"error": "invalid_operator_selection"}
    except sqlite3.Error:
        return 503, {"error": "operator_result_unknown"}


def selected(configuration, request):
    expected = {
        "schema",
        "request_id",
        "resource_id",
        "instance_id",
        "receiver",
        "issuer",
        "profile_sha256",
        "operation",
        "body",
    }
    if set(request) != expected or request["schema"] != "secs.local-admin-request.v1":
        raise ValueError("invalid local RPC envelope")
    for key in ("resource_id", "instance_id", "receiver", "issuer", "profile_sha256"):
        if request[key] != configuration[key]:
            raise ValueError("selected receiver changed")
    runtime = ReadRuntimeConfiguration.model_validate(private_json(Path(configuration["runtime"])))
    if runtime.schema_ not in (
        "devgraph.signed-read-runtime.v9",
        "devgraph.signed-read-runtime.v10",
        "devgraph.signed-read-runtime.v11",
    ):
        raise ValueError("owner runtime required")
    review = private_json(runtime.owner_install_review_file, maximum_bytes=262144)
    published = runtime.owner_parent_runtime_file is not None
    if configuration.get("schema") == "secs.local-admin-config.v3" and not published:
        raise ValueError("secondary HTTPS RPC requires published owner runtime")
    profile = (
        private_json(runtime.owner_endpoint_profile_file) if published else review["connection"]
    )
    service_id = (
        instance_id(review["resource_id"], "wallet-api", profile["receiver"])
        if published
        else review["existing_service"]["instance_id"]
    )
    import hashlib

    if (
        review["resource_id"] != configuration["resource_id"]
        or service_id != configuration["instance_id"]
        or profile["receiver"] != configuration["receiver"]
        or profile["issuer"] != configuration["issuer"]
        or hashlib.sha256(canonical_json(profile)).hexdigest() != configuration["profile_sha256"]
    ):
        raise ValueError("installed owner binding changed")
    if configuration.get("schema") == "secs.local-admin-config.v3":
        from devgraph.local_services import validate_service

        service = validate_service(
            private_json(Path.home() / ".zenith/services/v1" / (service_id + ".json"))
        )
        if (
            service["resource_id"] != review["resource_id"]
            or service["interface"] != "wallet-api"
            or service["endpoint"] != profile["receiver"]
            or service["connection"] != profile
        ):
            raise ValueError("registered secondary endpoint changed")


def run():
    if len(sys.argv) != 3:
        raise ValueError("fixed configuration required")
    # runpy keeps the source path as argv[1], configuration as argv[2].
    path = Path(sys.argv[2])
    configuration = private_json(path)
    expected = Path.home() / ".zenith/rpc/v1" / (configuration["instance_id"] + ".json")
    if path != expected:
        raise ValueError("fixed configuration required")
    raw = sys.stdin.buffer.read(MAXIMUM + 1)
    if len(raw) > MAXIMUM:
        raise ValueError("request too large")
    request = json.loads(raw, object_pairs_hook=_unique)
    selected(configuration, request)
    # Separate owner-local admission, using the existing Wallet approval format.
    # Recovery is reachable even when a partial native update blocks app startup.
    # No HTTP route or default member/session capability is extended.
    from devgraph.ops.owner_named_work import intercept
    from devgraph.ops.owner_task_work import intercept as task_intercept

    named = task_intercept(configuration, request) or intercept(configuration, request)
    if named is not None:
        status, body = named
        result = dict(schema="secs.local-admin-response.v1", request_id=request["request_id"],
                      resource_id=request["resource_id"], instance_id=request["instance_id"],
                      receiver=request["receiver"], status=status, body=body)
        encoded = canonical_json(result)
        if len(encoded) > RESPONSE_MAXIMUM:
            raise ValueError("result too large")
        sys.stdout.buffer.write(encoded + b"\n")
        return
    # This factory composes the canonical handler/storage but opens no listener.
    from devgraph.ops.owner_arena_upgrade import recover_local, recovery_inspection
    from devgraph.signed_read_runtime import create_app, owner_operator_policy

    recovered = (
        recovery_inspection(configuration)
        if request["operation"] == "inspect"
        else recover_local(configuration, request)
    )
    if recovered is not None:
        result = dict(
            schema="secs.local-admin-response.v1",
            request_id=request["request_id"],
            resource_id=request["resource_id"],
            instance_id=request["instance_id"],
            receiver=request["receiver"],
            status=200,
            body=recovered,
        )
        encoded = canonical_json(result)
        if len(encoded) > RESPONSE_MAXIMUM:
            raise ValueError("result too large")
        sys.stdout.buffer.write(encoded + b"\n")
        return
    app = create_app()
    try:
        canonical = getattr(app.state, "canonical_service_app", None)
        if request["operation"] == "inspect":
            runtime = ReadRuntimeConfiguration.model_validate(
                private_json(Path(configuration["runtime"]))
            )
            owner_operator_policy(runtime, data_root=configuration["data_root"])
            value = dict(
                transport="local-secs-rpc",
                owner_registered=True,
                credential_administration=True,
                service_configuration=False,
                https_hosted_by_transfer=False,
            )
            try:
                from devgraph.ops.owner_named_work import selected_commands

                value["named_work_review"] = selected_commands(configuration).information()
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, UnauthenticatedError):
                value["named_work_review"] = dict(
                    schema="devgraph.named-work-review-capabilities.v1", available=False
                )
            try:
                from devgraph.ops.owner_task_work import selected_commands as task_commands

                value["task_work_review"] = task_commands(configuration).information()
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, UnauthenticatedError):
                value["task_work_review"] = dict(
                    schema="devgraph.task-work-review-capabilities.v2", available=False
                )
            if canonical is not None:
                from devgraph.api.canonical_service import access_point_binding

                value["service_access_point"] = access_point_binding(
                    app.state.canonical_service_host,
                    origin=configuration["receiver"],
                    authority_receiver=canonical.state.service_authority_receiver,
                )
            status = 200
        else:
            operation, body = request["operation"], request["body"]
            target = app
            if operation in ("service_challenge", "service_execute"):
                if canonical is None or set(body) != {"service_access_point", "request"}:
                    raise ValueError("canonical service unavailable")
                import time

                claims = app.state.canonical_service_host.invoke(
                    "verify_access_point",
                    binding=body["service_access_point"],
                    origin=configuration["receiver"],
                    now=int(time.time()),
                )
                if claims["authority_receiver"] != canonical.state.service_authority_receiver:
                    raise ValueError("canonical receiver changed")
                target = canonical
                operation = {"service_challenge": "challenge", "service_execute": "execute"}[
                    operation
                ]
                body = body["request"]
            from devgraph.ops.owner_arena_upgrade import OwnerArenaOperator, OwnerArenaUpgrade

            runtime = ReadRuntimeConfiguration.model_validate(
                private_json(Path(configuration["runtime"]))
            )
            upgrade = OwnerArenaUpgrade(
                runtime_file=(
                    runtime.holder_grant_provider_runtime_file or Path(configuration["runtime"])
                )
                if target is canonical
                else Path(configuration["runtime"]),
                data_root=configuration["data_root"],
                storage=target.state.service_storage,
            )
            from devgraph.ops.owner_arena_commands import OwnerArenaCommands
            from devgraph.ops.retained_audit import RetainedAuditLog

            commands = OwnerArenaCommands(
                upgrade, RetainedAuditLog(Path(configuration["data_root"]))
            )
            status, value = dispatch(
                OwnerArenaOperator(target.state.access_operator, upgrade, commands), operation, body
            )
    finally:
        app.state.service_storage.close()
        canonical = getattr(app.state, "canonical_service_app", None)
        if canonical is not None:
            canonical.state.service_storage.close()
    result = dict(
        schema="secs.local-admin-response.v1",
        request_id=request["request_id"],
        resource_id=request["resource_id"],
        instance_id=request["instance_id"],
        receiver=request["receiver"],
        status=status,
        body=value,
    )
    encoded = canonical_json(result)
    if len(encoded) > RESPONSE_MAXIMUM:
        raise ValueError("result too large")
    sys.stdout.buffer.write(encoded + b"\n")


if __name__ == "__main__":
    try:
        run()
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        # No request, private policy, exception text or subprocess stderr escapes.
        sys.stdout.write('{"schema":"secs.local-admin-error.v1","error":"result_unknown"}\n')
        raise SystemExit(1) from None
