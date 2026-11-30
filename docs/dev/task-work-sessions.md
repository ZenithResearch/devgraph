# Finite task write sessions

The current source uses task request v2 and protected owner RPC v16 for new
admissions. The task admission has its own protected marker and does not modify
the saved signer's ordinary Work policy. secS checks the pinned native policy
and explicit denies at issuance and for each call. Any native policy revision
ends eligibility under that marker. The broker binds the exact request digest inside its pinned native helper.
The owner RPC connects directly to the helper's read-only custody socket and
verifies the kernel-reported peer executable against its locally registered
binary pin before reading custody. It checks the task digest, holder key,
installation and immutable custody deadline before preparing and committing. If the full reviewed interval no longer fits,
create a fresh CLI task review. The task file cannot extend the helper's deadline.

The broker socket and authority directory are OS-account-local trust boundaries.
A process with unrestricted write access to the account's protected files can
undermine this deployment model. The review file alone carries no authority.

Retained task-v1 / RPC-v15 originals can be looked up through their matching
status contract. Earlier markers can be inspected and repaired using their
committed evidence. Issuance now requires a v2 marker with verified custody.
Before dispatch the CLI retains a separately signed, receipt-only proof for
the exact request and idempotency key. The proof is valid for up to 24 hours
under the current verifier and policy pins. After custody closes,
`--task-session SESSION_ID --reconcile` uses only that proof. Legacy attempts
without one require the independently authorized credential-v2 status path.

Status: additive local candidate; source tests do not establish installed
authority. Existing read-session/MCP credentials remain read-only. This explicit
CLI mode is separate from per-request `--credential-v2` Terminal consent.

One native Transfer approval admits a closed task for 60–7,200 seconds. A fresh
memory-only key in the digest-pinned native helper receives a
`secs.holder-grant.v2` from secS. Its child credentials and per-call proofs last
at most 60 seconds and cannot delegate. Current native policy, denies, issuer
and expiry are checked on every projection. The unchanged Work v2 receiver
still validates request bytes, versions, effects, policy pins and idempotency.
The existing saved CLI principal remains the attributed actor; the temporary
key's delegation is explicitly included in the owner's review.

Task permission validity is separate from per-call credential lifetime. The
internal access draft retains the full reviewed task validity interval but sets
its credential TTL to 60 seconds, within the ordinary owner ceiling. Task
capabilities cap the permission window at two hours and also respect the owner's
role validity and current issuer expiry. No standing owner/member limit changes.

## Closed wire contracts

- Private plan `devgraph.task-work-session-plan.v1`: `schema`, `requests`,
  `parent_assignments`, `lifetime_seconds`. Each request supplies only
  `request_file`, `idempotency_file`; the private files are normalized into hashes.
- Scope `devgraph.task-work-scope.v1`: required `schema`, `exact_requests`,
  `parent_assignments`. An exact entry has `operation` (`create`/`patch`), `kind`,
  `id`, nullable required `expected_version`, `request_sha256`,
  `idempotency_sha256`. Patches change description only. Maximum 32 exact
  requests and 16 parent intentions; empty scopes are rejected.
- Parent intentions: `kind`, `id`, `parent_kind`, `parent_id`. Only direct
  Project→Initiative, Issue→Project and Task→Issue assignments are accepted.
  Fresh versions are allowed for that exact pair; replacing a previous parent
  or removing an Arena is not. No wildcard, lifecycle, archive, delete, admin,
  further grant or renewal is inferred.
- Public review `devgraph.task-work-session-request.v2`: required `schema`,
  `request_id`, `resource_id`, `saved_signer_public_key`, `signer_public_key`
  (temporary), `installation_id`, `lifetime_seconds`, `scope`,
  `custody_not_after` and the exact `custody_provider` pin. It is neither a
  credential nor key material. Strict Python/Swift/native fixtures bind the
  complete serialization; unknown, duplicate or omitted fields fail closed.
- Protected RPC `devgraph.access-operator-action.v16` admits
  `admit_task_work_session` / `task_work_session_status`. Existing owner proof,
  120-second challenge and signed original-action status recovery are retained.
- Only a committed owner admission publishes private
  `devgraph.task-work-session-admission.v2`: `schema`, complete `request`,
  `not_before`, `not_after`, `native_policy_digest_sha256`. Native issuance reads its fixed authority location,
  never a caller-selected marker. Publication loss recovers the original result.

The native `issue-task-session` / `authorize-task-session` commands retain
private-output and issuer ownership checks. Reissuance cannot slide the fixed
end or change the scope revision. One complete child permission must cover the
call's operation and all affected objects; independent rules cannot be pooled.
Neither the standard Work v2 projection nor read credential formats change.

The reviewed source pins for this contract are recorded in
[`task-work-source-set.json`](task-work-source-set.json).

## CLI and recovery

Keep the foreground broker alive; it does not persist its temporary private key:

```sh
devgraph auth work session serve --plan-file /private/task-plan.json \
  --output-file /private/task-review.json
```

Import the review in Transfer, review the full finite scope, and approve there.
Use the returned opaque session ID explicitly:

```sh
devgraph auth work session status --session-id SESSION_ID
devgraph work patch --request-file /private/original.json \
  --idempotency-key-file /private/original.idempotency --task-session SESSION_ID
devgraph auth work session close --session-id SESSION_ID
```

The broker uses owner-private Unix IPC and same-UID peer checks, not HTTP or
code-authenticated XPC. Calls accept bounded Work bodies/keys, never a selected
route, executable or signing-key path. Same-UID compromise is outside this
isolation boundary. Public output contains no raw credential.

A durable dispatch fence binds each exact request/key hash. After a lost reply
or post-dispatch disk failure, use the same originals with `--task-session
SESSION_ID --reconcile`: status only, never another mutation. Custody loss can
be recovered by explicitly choosing existing generic v2 original-principal
status lookup with real Terminal consent; there is no automatic signer fallback.
Closing destroys local custody, not confirmed server revocation. Fixed expiry
and current owner policy continue to bound authority.

## Qualification and activation

Routine checks use disposable identities and memory graphs. The native proof
fixture exercises the existing Python HTTP receiver's commit and original-result
status. An opt-in actual-helper test uses a new disposable issuer/key, never the
user's Wallet. Report installed artifact qualification and real human approval
separately. This additive CLI/operator path needs no graph service restart,
ontology change, data migration, Wallet replacement or signing-key reset.
