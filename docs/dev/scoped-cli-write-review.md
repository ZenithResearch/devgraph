# Scoped CLI write review

This explicit local path admits an existing saved CLI signer to one Work v2
operation on exact objects for a finite interval. It does not submit Work,
enable MCP writes, enroll a new member, replace the signer or renew existing
authority. Native Transfer approval remains a separate human action.

## Prepare and review

With matched candidate CLI, Transfer and protected secS RPC sources installed:

```sh
devgraph auth work request \
  --request-file /absolute/private/work-v2.json \
  --idempotency-key-file /absolute/private/idempotency.txt \
  --output-file /absolute/private/access-review.json \
  --lifetime-seconds 600
```

Use existing private request/key files; do not generate another key to retry an
uncertain mutation. The output directory must already be owner-private. Output
is create-only and contains public scope metadata, never signing-key bytes or
the idempotency value. File preparation grants no authority and sends no Work.

In Transfer → Resources, choose **Review CLI write request**, import that file,
and review the exact signer, operation, objects, proposed versions, request
hashes, policy bindings and fixed expiry in the native Wallet. Transfer accepts
no imported target URL, executable, key path, credential or approval claim. It
selects the already registered local graph and its primary protected RPC route.
No operator HTTP or canonical member-endpoint fallback is used.

The existing saved signer is independently inspected by its fixed Wallet
companion. The receiver also rechecks active registered ownership, graph/data
root binding, owner ceiling, policy digest/version, native verifier expiry,
unchanged v1/v2 receiver pins and matching denies. The existing native-admission
transaction appends only the required rules; it preserves unrelated rules and
the verifier key. The source and companion versions still require qualification
before updating a running machine.

## Scope and version contract

`devgraph.named-work-access-request.v1` is a closed JSON object:

| Field | Required value |
| --- | --- |
| `schema` | `devgraph.named-work-access-request.v1` |
| `work_request_schema` | `devgraph.work-request.v2` |
| `request_id` | Stable lowercase hex, 32 characters |
| `resource_id` | Canonical registered local UUID |
| `signer_public_key` | Existing saved signer's lowercase hex public key |
| `operation` | `create`, `patch` or `parent.set` |
| `kind`, `id` | Exact canonical Work subject; lowercase kebab ID supported by the native decoder |
| `expected_version` | Positive safe integer, or explicit null for creation |
| `related` | Zero to two direct-parent references with kind, ID and expected version |
| `request_sha256` | SHA256 of canonical request JSON bytes, without the Work digest domain |
| `idempotency_sha256` | SHA256 of the normalized ASCII key, without its file newline |
| `lifetime_seconds` | 60–3600 seconds; default 600, also bounded by the installed ceiling and verifier |

No wildcard, Arena membership, workflow, status, lifecycle, dependency or
delegation operation is admitted by this slice. A request parser's touched
resources must equal the review's exact resource inventory. Hierarchy paths or
other predicates are never discarded to turn restricted scope into a native
prefix grant. Existing v1 mutation files are not silently converted to v2;
prepare a separate v2 draft and review its semantics and idempotency before use.

The native rule admits the operation on those objects until expiry. Hashes and
expected versions identify the proposed Work request; they are **not** additional
native payload restrictions or proof of one-time execution. The Work verifier
checks actual mutation versions and idempotency when a later write is submitted.

## Approval, persistence and recovery

Only protected owner-local `challenge` and `execute` operations accept
`devgraph.access-operator-action.v14`: `admit_named_work` and
`named_work_status`. Existing operator v1–v13, member and session paths retain
their contracts. The native Wallet's existing `access.decide` and
`access.status` signature transcripts remain unchanged.

The admission action ID equals the imported request ID. Its original challenge,
fixed dates, policy heads, proposal and signed approval are retained in private
`named-work-reviews` files beside the selected enrollment database. A single
writer lock and durable approval precede native dispatch. The existing native
admission journal retains partial producer/receiver updates.

Transfer separately retains public intent/result metadata in
`ZenithTransfer/NamedWorkReviews` and uses its existing `OperatorActions` journal
for original-action recovery. It cannot replace even an unsigned original
without explicit cancellation, and it rechecks that original before signing and
dispatch. Wallet data and existing connections are not migrated by this feature.

A lost response requires fresh human approval for **status only**. Recovery
checks the original scope and, when needed, the exact durable native completion.
It never repeats admission, changes dates or renews authority. A partial native
dispatch remains unknown. Only an unchanged producer/receiver with no native
dispatch proves `not_applied`; only the typed missing-review response permits
starting a fresh admission. Importing the same completed file recovers its
original result rather than creating another grant.

## Deployment boundary

Source installation alone changes no authority. Old helpers reject v14 safely;
they must not fall back to HTTP. Updating the helper's immutable source closure
and digest pins is a separate reviewed local installation, with an exact backup
of the existing RPC profile. It need not restart the API or Neo4j. It must
preserve the runtime path, graph/data root, identity, endpoints, owner proof,
native policy and receiver key registries. Do not edit an installed source
snapshot in place or switch a shared development checkout.

Fixture qualification covers scope parsing, exact current-owner approval,
unchanged rules/denies, stale bindings, finite expiry, single dispatch and
status-only recovery. Transfer tests exercise the real native Wallet C ABI with
disposable accounts. These checks do not establish a live owner's approval,
installed producer compatibility or a successful graph mutation.

The shared `named-work-access-request-v1.json` fixture is byte-identical in
Devgraph's test fixtures and Transfer's native test bundle. Its SHA256 is
`f310494aba84656c78a4da88eb289bf3df51f4c5779b85654153df17154c8b9a`.
Both readers verify a complete canonical round trip, including the explicit
Work request schema. A successful fixture decode does not install authority.
