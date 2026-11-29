"""Explicit owner-reviewed task writer with memory-only native session custody.

Private Unix IPC carries business requests, not keys or caller-selected routes.
The public CLI returns only results/opaque task IDs. This does not enable writes
on the existing read-session provider or expose an unattended owner signer.
"""

from __future__ import annotations

import base64
import ctypes
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from devgraph.auth.delegated_contract import canonical_json
from devgraph.auth.secs_work_v2 import TASK_RECEIPT_SCHEMA
from devgraph.client import DevgraphHttpClient, DevgraphWorkV2Context
from devgraph.disposable_sessions import NativeSessionProcess
from devgraph.local_session_provider import checked_file, file_pin
from devgraph.ops import owner_install as files
from devgraph.ops import work_grants
from devgraph.ops.named_work_agent import INSTALL_ROOT, LocalNamedWorkAgentError
from devgraph.ops.named_work_requests import local_resource
from devgraph.ops.secs_issue_create_receiver import (
    _parse_idempotency_key,
    _read_private_bounded_file,
)
from devgraph.ops.task_work_scope import ExactRequest, TaskWorkScope, TaskWorkSessionRequestV2
from devgraph.work_requests import WorkRequest

MAXIMUM = 524288
WIRE = "devgraph.task-work-session-ipc.v1"
HOME = Path(pwd.getpwuid(os.geteuid()).pw_dir)
SECS = INSTALL_ROOT / "secS/bin/secs-devgraph-work-v2"


class TaskSessionError(LocalNamedWorkAgentError):
    pass


def directory(session_id):
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{32}", session_id):
        raise TaskSessionError("invalid_task_session_id")
    return HOME / ".zenith/task-work" / session_id


def parse(raw):
    if len(raw) > MAXIMUM:
        raise TaskSessionError("task_request_too_large")

    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise TaskSessionError("invalid_task_request")
            result[k] = v
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        raise TaskSessionError("invalid_task_request") from None
    if not isinstance(value, dict):
        raise TaskSessionError("invalid_task_request")
    return value


def helper_binding():
    descriptor = files.object_file(
        HOME / "Library/Application Support/ZenithTransfer/SessionReviews/provider.json"
    )
    if descriptor.get("schema") != "zenith.session-provider-registration.v1":
        raise TaskSessionError("installed_session_helper_required")
    profile = files.object_file(checked_file(descriptor["launch"]["profile"]))
    pin = profile.get("session_binary")
    if not isinstance(pin, dict):
        raise TaskSessionError("installed_session_helper_required")
    checked_file(pin)
    return pin


def issuer_pin():
    state = work_grants._validate_producer(work_grants._native("status"))
    if not state["key_current"] or not work_grants._receiver_matches(state):
        raise TaskSessionError("current_native_authority_required")
    key = state["registry"]["keys"][0]
    cfg = files.object_file(INSTALL_ROOT / "secS/authority/credential-presentation-v2.json")
    public = base64.urlsafe_b64decode(key["public_key_base64url"] + "==").hex()
    if cfg.get("schema") != "secs-devgraph-credential-config.v2":
        raise TaskSessionError("generic_native_configuration_required")
    return dict(
        issuer=cfg["issuer"],
        key_id=key["key_id"],
        public_key=public,
        service=state["policy"]["audience"],
    )


def scope_from_plan(plan_file):
    plan = files.object_file(plan_file)
    if (
        set(plan) != {"schema", "requests", "parent_assignments", "lifetime_seconds"}
        or plan["schema"] != "devgraph.task-work-session-plan.v1"
    ):
        raise TaskSessionError("invalid_task_plan")
    if not isinstance(plan["requests"], list) or len(plan["requests"]) > 32:
        raise TaskSessionError("invalid_task_plan")
    exact = []
    for row in plan["requests"]:
        if not isinstance(row, dict) or set(row) != {"request_file", "idempotency_file"}:
            raise TaskSessionError("invalid_task_plan")
        req = WorkRequest.from_json(
            _read_private_bounded_file(
                Path(row["request_file"]), label="task Work request", maximum_bytes=131072
            )
        )
        key = _parse_idempotency_key(
            _read_private_bounded_file(
                Path(row["idempotency_file"]), label="task idempotency", maximum_bytes=256
            )
        )
        exact.append(json.loads(canonical_json(ExactRequest.for_request(req, key))))
    scope = TaskWorkScope.model_validate(
        dict(
            schema="devgraph.task-work-scope.v1",
            exact_requests=exact,
            parent_assignments=plan["parent_assignments"],
        )
    )
    lifetime = plan["lifetime_seconds"]
    if type(lifetime) is not int or not 60 <= lifetime <= 7200:
        raise TaskSessionError("invalid_task_lifetime")
    return scope, lifetime


@contextmanager
def _attempt_lock(root, key):
    key_hash = hashlib.sha256(key.encode("ascii")).hexdigest()
    attempts = root / "attempts"
    files.directory(attempts)
    info = attempts.lstat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise TaskSessionError("unsafe_task_attempt_directory")
    fd = os.open(
        attempts / ("." + key_hash + ".lock"),
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise TaskSessionError("unsafe_task_attempt_lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield attempts / (key_hash + ".json"), key_hash
    finally:
        os.close(fd)


def _original_attempt(root, request, journal, key_hash):
    binding = dict(
        request_sha256=hashlib.sha256(request.canonical).hexdigest(),
        idempotency_sha256=key_hash,
    )
    previous = (
        files.read(journal, maximum=262144) if journal.exists() or journal.is_symlink() else None
    )
    prior = parse(previous) if previous is not None else None
    if prior is not None and (
        prior.get("binding") != binding or prior.get("session_id") != root.name
    ):
        raise TaskSessionError("task_idempotency_conflict")
    return binding, prior, previous


def _record_attempt_outcome(root, request, key, result=None):
    with _attempt_lock(root, key) as (journal, key_hash):
        _, prior, previous = _original_attempt(root, request, journal, key_hash)
        if prior is None:
            raise TaskSessionError("original_task_attempt_required")
        if prior["state"] == "committed":
            return prior["result"]
        update = (
            dict(prior, state="outcome_unknown")
            if result is None
            else dict(prior, state="committed", result=result)
        )
        files.replace(journal, canonical_json(update), files.sha(previous))
        fd = os.open(journal.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return result


def _recover_original_receipt(root, request, key, *, transport=None):
    if not (root / "attempts").exists():
        raise TaskSessionError("original_task_attempt_required")
    with _attempt_lock(root, key) as (journal, key_hash):
        _, prior, _ = _original_attempt(root, request, journal, key_hash)
    if prior is None:
        raise TaskSessionError("original_task_attempt_required")
    if prior["state"] == "committed":
        return prior["result"]
    receipt_authority = prior.get("receipt_authority")
    if (
        not isinstance(receipt_authority, dict)
        or receipt_authority.get("schema") != TASK_RECEIPT_SCHEMA
    ):
        raise TaskSessionError("original_task_receipt_requires_existing_authority")
    active = transport or httpx.Client(trust_env=False, follow_redirects=False)
    try:
        client = DevgraphHttpClient(
            transport=active, base_url="http://127.0.0.1:8080", timeout=10.0
        )
        result = client.reconcile_credential_work(
            DevgraphWorkV2Context(projection_json=canonical_json(receipt_authority)),
            request_json=request.canonical,
            idempotency_key=key,
        ).model_dump(mode="json")
        if result.get("state") != "committed":
            raise TaskSessionError("task_outcome_unknown")
        return _record_attempt_outcome(root, request, key, result)
    except Exception:
        raise TaskSessionError("task_outcome_unknown: check only the original receipt") from None
    finally:
        if transport is None:
            active.close()


class TaskWriter:
    def __init__(self, root, request, native, handle, secs_pin):
        self.root, self.request, self.native, self.handle = root, request, native, handle
        self.secs_pin = secs_pin
        self.installed = False
        self.closed = False
        self.expires_at = None

    def invoke(self, arguments, output):
        binary = checked_file(self.secs_pin)
        result = subprocess.run(
            [str(binary), *arguments], capture_output=True, env={}, cwd="/", timeout=30
        )
        if result.returncode:
            try:
                code = json.loads(result.stderr).get("error")
            except (ValueError, AttributeError):
                code = None
            if code in {
                "task_session_not_admitted",
                "task_session_expired",
                "task_session_admission_changed",
                "task_session_revoked",
                "task_session_upgrade_required",
                "work_permission_denied",
            }:
                raise TaskSessionError(code)
            raise TaskSessionError("task_native_authority_unavailable")
        return files.object_file(output)

    def install(self):
        if self.closed or self.native.child.poll() is not None:
            raise TaskSessionError("task_session_custody_lost")
        if self.installed:
            if int(time.time()) >= self.expires_at:
                raise TaskSessionError("task_session_expired")
            return
        with tempfile.TemporaryDirectory(prefix="devgraph-task-grant-") as temp:
            out = Path(temp).resolve() / "grant.json"
            root = self.invoke(
                [
                    "issue-task-session",
                    "--session-id",
                    self.request.request_id,
                    "--grant-output",
                    str(out),
                ],
                out,
            )
            end = root["claims"]["validity"]["not_after"]
            if not int(time.time()) < end <= self.request.custody_not_after:
                raise TaskSessionError("task_session_expired")
            self.native.call(
                "install_grant",
                session_handle=self.handle,
                grant=root,
                reviewed_expiry=end,
                reviewed_permissions=root["claims"]["permissions"],
            )
            self.expires_at, self.installed = end, True

    def status(self):
        try:
            self.install()
            state = "issued"
        except TaskSessionError as error:
            if str(error) == "task_session_not_admitted":
                state = "awaiting_native_approval"
            else:
                raise
        return dict(
            schema="devgraph.task-work-session-status.v1",
            session_id=self.request.request_id,
            state=state,
            expires_at=self.expires_at,
            private_keys_exported=False,
        )

    def execute(self, value, *, reconcile=False, transport=None):
        if set(value) != {"request", "idempotency_key"} or not isinstance(
            value["idempotency_key"], str
        ):
            raise TaskSessionError("invalid_task_call")
        request = WorkRequest.from_json(canonical_json(value["request"]))
        key = _parse_idempotency_key(value["idempotency_key"].encode("ascii"))
        try:
            self.request.scope.require(request, key)
        except (ValueError, RuntimeError):
            raise TaskSessionError("request_outside_task_scope") from None
        if reconcile:
            return _recover_original_receipt(self.root, request, key, transport=transport)
        with _attempt_lock(self.root, key) as (journal, key_hash):
            binding, prior, _ = _original_attempt(self.root, request, journal, key_hash)
            if prior is not None:
                if prior["state"] == "committed":
                    return prior["result"]
                raise TaskSessionError("original_task_outcome_required")
        call = dict(
            operation="devgraph.work." + request.operation + ".v2",
            resource="devgraph://receiver-local",
            parameters=dict(
                request=json.loads(request.canonical),
                idempotency_sha256=binding["idempotency_sha256"],
            ),
        )
        self.install()
        envelope = self.native.call("present_call", session_handle=self.handle, call=call)
        with tempfile.TemporaryDirectory(prefix="devgraph-task-call-") as temp:
            directory = Path(temp).resolve()
            inp, keyfile, out = (
                directory / "input.json",
                directory / "key.txt",
                directory / "projection.json",
            )
            files.save(inp, canonical_json(envelope))
            files.save(keyfile, (key + "\n").encode("ascii"))
            authority = self.invoke(
                [
                    "authorize-task-session",
                    "--request-file",
                    str(inp),
                    "--idempotency-key-file",
                    str(keyfile),
                    "--signed-projection-output",
                    str(out),
                ],
                out,
            )
        proof = authority.get("projection")
        receipt_proof = authority.get("receipt_authority")
        if (
            set(authority) != {"schema", "projection", "receipt_authority"}
            or authority["schema"] != "secs-devgraph-task-execution-authority.v1"
            or not isinstance(proof, dict)
            or proof.get("session_id") != self.request.request_id
            or not isinstance(receipt_proof, dict)
            or receipt_proof.get("schema") != TASK_RECEIPT_SCHEMA
            or any(
                proof.get(field) != receipt_proof.get(field)
                for field in (
                    "session_id",
                    "actor_id",
                    "operation",
                    "request_digest_sha256",
                    "idempotency_key_digest_sha256",
                )
            )
        ):
            raise TaskSessionError("task_projection_changed")
        current = dict(
            binding=binding,
            state="dispatch_started",
            session_id=self.request.request_id,
            receipt_authority=receipt_proof,
        )
        with _attempt_lock(self.root, key) as (journal, key_hash):
            _, prior, _ = _original_attempt(self.root, request, journal, key_hash)
            if prior is not None:
                if prior["state"] == "committed":
                    return prior["result"]
                raise TaskSessionError("original_task_outcome_required")
            files.save(journal, canonical_json(current))
        active = transport or httpx.Client(trust_env=False, follow_redirects=False)
        try:
            client = DevgraphHttpClient(
                transport=active, base_url="http://127.0.0.1:8080", timeout=10.0
            )
            result = client.execute_named_work(
                DevgraphWorkV2Context(projection_json=canonical_json(proof)),
                request_json=request.canonical,
                idempotency_key=key,
            ).model_dump(mode="json")
        except Exception:
            try:
                recovered = _record_attempt_outcome(self.root, request, key)
                if recovered is not None:
                    return recovered
            except (OSError, ValueError):
                pass  # The durable dispatch_started fence still requires recovery.
            raise TaskSessionError(
                "task_outcome_unknown: use the original request and key "
                "with --task-session and --reconcile"
            ) from None
        finally:
            if transport is None:
                active.close()
        try:
            return _record_attempt_outcome(self.root, request, key, result)
        except (OSError, ValueError):
            raise TaskSessionError(
                "task_outcome_unknown: reconcile the original request and key"
            ) from None

    def close(self):
        self.closed = True
        self.native.close()


def receive(connection, maximum=MAXIMUM):
    raw = bytearray()
    while len(raw) < maximum:
        part = connection.recv(min(65536, maximum - len(raw)))
        if not part:
            break
        raw.extend(part)
        if raw.endswith(b"\n"):
            return parse(raw)
    raise TaskSessionError("invalid_task_frame")


def same_user(connection):
    if sys.platform == "linux":
        _, uid, _ = struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != os.geteuid():
            raise TaskSessionError("task_peer_denied")
        return
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    libc = ctypes.CDLL(None, use_errno=True)
    libc.getpeereid.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_uint),
    ]
    libc.getpeereid.restype = ctypes.c_int
    if (
        libc.getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0
        or uid.value != os.geteuid()
    ):
        raise TaskSessionError("task_peer_denied")


def serve(*, plan_file, review_output):
    scope, lifetime = scope_from_plan(plan_file)
    pin = issuer_pin()
    helper = checked_file(helper_binding())
    secs_pin = file_pin(SECS)
    session_id = secrets.token_hex(16)
    root = directory(session_id)
    files.directory(root)
    profile = root / "custody-profile.json"
    files.save(
        profile,
        canonical_json(
            dict(
                schema="castalia.session-agent-profile.v1",
                provider=pin,
                receiver={
                    **{k: pin[k] for k in ("issuer", "key_id", "public_key")},
                    "receiver": pin["service"],
                    "audience": "devgraph",
                },
                maximum_session_seconds=lifetime + 600,
            )
        ),
    )
    native = NativeSessionProcess(str(helper), profile, task_custody=True)
    writer = None
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    path = root / "rpc.sock"
    try:
        public = native.call("create_session", expires_at=int(time.time()) + lifetime + 600)
        request = TaskWorkSessionRequestV2.model_validate(
            dict(
                schema="devgraph.task-work-session-request.v2",
                request_id=session_id,
                resource_id=local_resource(),
                saved_signer_public_key=work_grants._signer(),
                signer_public_key=public["holder_public_key"],
                installation_id=public["installation_id"],
                custody_not_after=public["maximum_expires_at"],
                custody_provider=pin,
                lifetime_seconds=lifetime,
                scope=json.loads(canonical_json(scope)),
            )
        )
        if native.call(
            "bind_task_review",
            session_handle=public["session_handle"],
            request_sha256=request.request_sha256,
        ) != {"bound": True}:
            raise TaskSessionError("task_session_custody_unavailable")
        writer = TaskWriter(root, request, native, public["session_handle"], secs_pin)
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(4)
        listener.settimeout(1)
        files.save(Path(review_output), canonical_json(request) + b"\n")
        print(
            json.dumps(
                dict(
                    schema="devgraph.task-work-session-ready.v1",
                    session_id=session_id,
                    review_file=str(review_output),
                    state="awaiting_native_approval",
                    authority_changed=False,
                )
            ),
            flush=True,
        )
        deadline = time.monotonic() + lifetime + 600
        while not writer.closed and time.monotonic() < deadline:
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                if writer.expires_at and int(time.time()) >= writer.expires_at:
                    break
                continue
            with connection:
                connection.settimeout(40)
                try:
                    same_user(connection)
                    value = receive(connection)
                    if (
                        set(value) != {"schema", "operation", "arguments"}
                        or value["schema"] != WIRE
                    ):
                        raise TaskSessionError("invalid_task_command")
                    op, args = value["operation"], value["arguments"]
                    if op == "status" and args == {}:
                        result = writer.status()
                    elif op == "close" and args == {}:
                        writer.close()
                        result = dict(closed=True, server_revocation_confirmed=False)
                    elif op in {"execute", "reconcile"}:
                        result = writer.execute(args, reconcile=op == "reconcile")
                    else:
                        raise TaskSessionError("unsupported_task_command")
                    response = dict(ok=True, result=result)
                except TaskSessionError as error:
                    response = dict(ok=False, error=str(error))
                except Exception:
                    response = dict(ok=False, error="task_session_unavailable")
                raw = canonical_json(response) + b"\n"
                if len(raw) > MAXIMUM:
                    raw = canonical_json(dict(ok=False, error="task_result_too_large")) + b"\n"
                try:
                    connection.sendall(raw)
                except OSError:
                    pass  # Original journal remains available; never execute again.
    finally:
        listener.close()
        if writer is not None:
            writer.close()
        else:
            native.close()
        for endpoint in (path, root / "custody.sock"):
            if endpoint.exists() and stat.S_ISSOCK(endpoint.lstat().st_mode):
                endpoint.unlink()


def private_socket(session_id, filename):
    root = directory(session_id)
    if (
        root.resolve(strict=True) != root
        or root.stat().st_uid != os.geteuid()
        or root.stat().st_mode & 0o077
    ):
        raise TaskSessionError("unsafe_task_session")
    path = root / filename
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise TaskSessionError("unsafe_task_socket")
    return path


def call(session_id, operation, arguments):
    path = private_socket(session_id, "rpc.sock")
    dispatching = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(45)
            connection.connect(str(path))
            same_user(connection)
            dispatching = True
            connection.sendall(
                canonical_json(dict(schema=WIRE, operation=operation, arguments=arguments)) + b"\n"
            )
            result = receive(connection)
    except (OSError, TimeoutError):
        reason = (
            "task_outcome_unknown"
            if dispatching and operation == "execute"
            else "task_session_unavailable"
        )
        raise TaskSessionError(reason) from None
    if set(result) != {"ok", "result"} or result["ok"] is not True:
        raise TaskSessionError(result.get("error", "task_session_unavailable"))
    return result["result"]


def _peer_executable(connection):
    same_user(connection)
    if sys.platform == "linux":
        pid, _, _ = struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if pid > 0:
            return Path(f"/proc/{pid}/exe").resolve(strict=True)
    elif sys.platform == "darwin":
        pid = struct.unpack("i", connection.getsockopt(0, 2, 4))[0]  # SOL_LOCAL, LOCAL_PEERPID
        libc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        executable = libc.proc_pidpath
        executable.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        executable.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(4096)
        if pid > 0 and executable(pid, buffer, len(buffer)) > 0:
            return Path(os.fsdecode(buffer.value)).resolve(strict=True)
    raise TaskSessionError("task_custody_peer_unavailable")


def _read_native_custody(request):
    # Connect directly. The orchestration broker cannot assert a deadline for
    # its child or proxy this socket under its own process identity.
    path = private_socket(request.request_id, "custody.sock")
    expected = checked_file(helper_binding()).resolve(strict=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(3)
        connection.connect(str(path))
        if _peer_executable(connection) != expected:
            raise TaskSessionError("task_custody_helper_changed")
        connection.sendall(request.request_sha256.encode("ascii") + b"\n")
        return receive(connection, maximum=2048)


def require_live_custody(request, now):
    """Verify the exact task and immutable window with the pinned native peer."""
    description = _read_native_custody(request)
    current_provider = issuer_pin()
    if request.custody_provider.model_dump(mode="json") != current_provider:
        raise TaskSessionError("task_custody_issuer_changed")
    if not isinstance(description, dict):
        raise TaskSessionError("task_session_custody_changed")
    created = description.get("created_at")
    if (
        type(created) is not int
        or not created <= now < request.custody_not_after
        or request.custody_not_after - created > request.lifetime_seconds + 600
        or description
        != dict(
            schema="castalia.session-custody-description.v1",
            holder_public_key=request.signer_public_key,
            installation_id=request.installation_id,
            created_at=created,
            maximum_expires_at=request.custody_not_after,
            provider=current_provider,
        )
    ):
        raise TaskSessionError("task_session_custody_changed")


def execute(*, session_id, request_file, idempotency_key_file, operation, reconcile=False):
    request = WorkRequest.from_json(
        _read_private_bounded_file(request_file, label="task request", maximum_bytes=131072)
    )
    if request.operation != operation:
        raise TaskSessionError("task_request_operation_mismatch")
    key = _parse_idempotency_key(
        _read_private_bounded_file(
            idempotency_key_file, label="task idempotency", maximum_bytes=256
        )
    )
    if reconcile:
        return _recover_original_receipt(directory(session_id), request, key)
    return call(
        session_id,
        "execute",
        dict(request=json.loads(request.canonical), idempotency_key=key),
    )
