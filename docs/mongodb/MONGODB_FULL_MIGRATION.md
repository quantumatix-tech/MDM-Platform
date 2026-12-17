# MongoDB-to-MongoDB FULL Migration

## Development and functional QA closure

Development and functional QA are complete within the tested MongoDB FULL
scope; this is not an unconditional production-readiness declaration. The
latest successful post-recovery retry is
`44e3b5dddec1443997146a4695e88242`. MongoDB FULL, repeat synchronization,
deletion, BSON, views, metadata, security, restart, pair isolation, recovery
and functional reporting passed live; Task 13 negative tests passed **13/13**.
Dedicated scoped SOURCE/TARGET migration passed, and an insufficient security
privilege check was rejected with zero TARGET modifications. The complete
At the original functional-QA closure, the offline unit suite had **2,511
passing tests across all six engines**; the branch-preparation regression run
below is the newer result.

The latest separately recorded normal FULL run is
`fc2e2389c569443b888616876d92d6a0`: MongoDB 9.0.8 to 9.0.8, six successful
collections, 8 documents read and acknowledged, 8 exact BSON matches, zero
failures or mismatches, and 1.1 seconds. Its runtime manifest records
`migration-platform` **0.5.0**, PyMongo 4.15.4 and Python 3.13.4. This is
acceptance evidence for the MongoDB FULL implementation from the 0.5.0
development build, not a run performed with proposed release 0.6.0.

The latest acceptance evidence also includes corrupted identity rejection,
separate connection-account protection, ACTIVE/UNCERTAIN lock protection,
dependent-role deletion ordering, controlled failure inspection, authorization
rejection, approved recovery, and a successful post-recovery FULL retry. The
real-catalog immutable collation mismatch was rejected by a direct metadata
planner check, without bypassing normal ownership gates. Interrupted identity
registration remains offline-only, and the HTML report has not had a visual
browser review. See the [final Task 15 closure matrix and limitations](MONGODB_E2E_TESTING.md#task-15-final-closure).
Do not infer unconditional production readiness.

For Windows setup, secure PowerShell secrets, a configured YAML example and
the exact first/repeat commands, start with the
[MongoDB FULL quick start](../USER_GUIDE.md#mongodb-to-mongodb-full-quick-start).
This runbook documents MongoDB-specific behavior and limits. MongoDB 4.0+
standalone and replica-set endpoints are supported for this FULL path;
sharded, config-server, load-balanced and special collection topologies are
not. MongoDB CDC is disabled, and non-MongoDB to native MongoDB ownership is
outside this migration scope.

## Supported behavior

Native MongoDB FULL migration copies supported ordinary collections. On a first
run, it discovers SOURCE collections, creates missing TARGET collections and
loads their documents. On repeat runs, it clears every verified managed TARGET
collection before loading the current SOURCE documents. This removes target
documents deleted from SOURCE and replaces changed documents. Empty SOURCE
collections are created and retained.

## Native BSON document path

The source reads each collection through a cursor using PyMongo
`RawBSONDocument`. It transfers the original encoded BSON document as a full
`ReplaceOne` replacement, with the original `_id` in the upsert filter and in
the replacement itself. It does not pass through JSON, infer a relational
column schema, stringify unsupported values, or mutate the source document.
This preserves the raw BSON representation for supported values including
ObjectId, Int32/Int64, double, Decimal128, bool, BSON date, Timestamp, Binary
subtypes and UUID encodings, regex, MinKey/MaxKey, nested documents, arrays,
nulls, empty structures and field order. A source document without `_id` or a
document that cannot be encoded fails explicitly; the migrator does not invent
an identifier or coerce values.

`migration.batch_size` controls the bounded orchestrator write chunks and the
source cursor batch size. Cursor reads remain lazy and the cursor is closed
when exhausted or on error. PyMongo further divides bulk commands according
to server message and write-batch limits. A document over MongoDB's maximum
BSON document size is rejected and reported as a definite write failure.
The loader counts `matched + upserted`, so an unchanged replacement succeeds
even when `modified_count` is zero. Empty collections issue no data write.

PyMongo retries eligible retryable writes once; standalone deployments do not
support retryable writes. Internal driver retry counts are not exposed by this
connector. A failed or uncertain batch remains `PENDING_LOAD`; after the prior
process has stopped, a repeat FULL clears that still-owned collection and
reloads it from SOURCE. Replacement by original `_id` is idempotent under the
required application-write pause. Network outcomes that cannot be established
are reported as uncertain. Partial bulk errors report matched/upserted and
rejected counts without logging document values. The connector does not retry
indefinitely.

The run also removes an obsolete TARGET collection only when its ownership
ledger record and current collection UUID prove that the migration created it.
TARGET-only collections without ownership records are independent: they and
their contents are preserved. An existing same-name TARGET collection without
verified ownership blocks the entire preflight. The migration never adopts it.

FULL preparation classifies all collections and checks collection support,
database identity, UUID evidence, migration lock and target permissions before
clearing managed data or dropping obsolete collections. The framework lock
prevents concurrent migration runs; it does not block application writes or
external DDL. Pause application writes and competing DDL for the duration of
the migration. Clearing uses `deleteMany({})`, which removes documents while
leaving the collection itself in place; obsolete removal uses MongoDB's
collection-level `drop` command after a fresh ownership/UUID check. The command
does not drop the database or ownership collection.

## Indexes, validators, and collection options

FULL preflight discovers all ordinary collection definitions before target
application documents are cleared. It supports ascending/descending, compound,
unique, sparse, partial, TTL, text, hashed, 2d, 2dsphere, and wildcard indexes,
including hidden state, index collation, wildcard projection, text weights and
language settings, TTL duration, partial filters, and supported native index
options. Compound key order and index names are retained. The default `_id_`
index is never recreated; its applicable definition is compared. Text-index
wire metadata (`_fts`/`_ftsx`) is reconstructed from its weights rather than
sent as if it were a user key. Server-generated namespace/version fields are
not passed to `createIndexes`. Unknown index types/options block preflight.

Index definitions are compared by name, ordered keys, and meaningful options.
Equivalent target indexes are preserved. Indexes created by the migration are
recorded in the ownership ledger. A changed or obsolete index is removed only
when its live definition still matches the durable managed definition; an
untracked same-name mismatch or changed managed index blocks. New indexes are
created after document loading. Managed stale/changed indexes are removed
before clearing/loading so obsolete unique constraints cannot reject source
data. Independently created target indexes, including extra names, are left in
place. Metadata intent is journaled and a repeat FULL resumes only when the
live definition matches the recorded intent.

JSON Schema and supported MongoDB query-expression validators, including
nested BSON values, are copied with `validationLevel` and `validationAction`.
Existing collection validators remain configured during loading. If a target
validator could reject source documents, each migration bulk write uses the
explicit `bypassDocumentValidation` option; preflight verifies that privilege.
This bypass applies only to the migration write and is reported. The SOURCE
validator is applied with `collMod` after loading and then compared with the
TARGET definition. A count of SOURCE documents that do not satisfy the source
validator is reported; those documents are copied, not discarded. Validator
intent is journaled for an idempotent rerun. If untracked TARGET validation
rules conflict with SOURCE, the run blocks rather than silently replacing
them.

Supported collection-level options are default collation and
`indexOptionDefaults`; these are supplied when a missing collection is created.
They cannot be reconciled by dropping and recreating an existing collection.
An immutable option mismatch blocks preflight before document clearing. The
validator, validation level, and action are synchronized separately after the
data phase. Other collection options and special collection forms remain
unsupported and are rejected before modification.

Execution order is: read-only identity/catalog/ownership/metadata/permission
preflight; acquire the TARGET ownership lock; create missing collections with
creation-time options; journal and remove only managed stale/changed indexes;
clear verified managed documents; load raw BSON; create missing/replacement
indexes; apply validators; rediscover and validate metadata. Required TARGET
privileges include `createIndex`, `dropIndex` where managed index removal is
planned, `collMod` where validators change, and `bypassDocumentValidation`
where an existing target validator may block load. All are checked before
application data clearing. Pause application writes and competing DDL for the
whole migration.

TTL indexes remain enabled, so MongoDB's background TTL monitor can remove
expired documents during a run. Reports mark collections with TTL indexes and
state that exact document-count preservation/validation may be affected by
expiration. Do not interpret a count difference as a BSON-copy failure without
accounting for TTL activity.

## Native view discovery and FULL synchronization

Same-database MongoDB FULL preflight discovers view definitions through
`listCollections`; views are not treated as document collections and their
query results are never copied as stored documents. It preserves native
`viewOn`, complete BSON aggregation pipelines, stage order, and explicit
collation. Dependency analysis includes the base `viewOn` reference and
collection/view references in `$lookup`, `$graphLookup`, `$unionWith`, nested
pipelines, and `$facet` branches. Missing references, cycles, invalid BSON,
nested `$out`/`$merge`, and incompatible view collations block preflight.

Before target application data changes, preflight resolves the complete source
view dependency graph, namespace conflicts, ownership states, and TARGET
permissions. When SOURCE views exist, the TARGET MongoDB version must be
verifiable and at least as new as SOURCE. New views are created after collection
loading and metadata synchronization, in dependency order. Pipeline and
`viewOn` changes use native `collMod`; collation changes use journaled
drop-and-create because the supported view `collMod` fields do not change view
collation. Obsolete managed views are removed before obsolete managed
collections, in reverse dependency order. Independent TARGET views are
preserved. An independent view depending on a managed object planned for
removal or a managed view planned for update blocks the FULL plan.

View ownership is stored in a separate versioned entry inside the existing
TARGET ownership ledger and bound to its durable SOURCE/TARGET scope. MongoDB
does not expose a collection UUID for views. The ledger records migration
intent and the last verified native definition; current definitions must match
that evidence before migration changes or removes them. Untracked same-name
views are never adopted. If a managed view's live definition differs from the
ledger, preflight blocks because an independent replacement cannot be ruled
out. MongoDB cannot distinguish a physically dropped and recreated view when
the new definition is identical; the ledger and definition evidence cannot
prove physical continuity. Pause competing DDL during FULL. A `PENDING_CREATE`
view that already exists after interruption is treated as ambiguous; if absent,
the creation can be retried.

Post-sync metadata validation compares view name, `viewOn`, ordered pipeline
BSON, and collation. It does not query or compare view results. Reports list
created, updated, unchanged, removed, independently preserved, conflicting,
and failed views without including pipeline values. View failures retain
ownership intent and report partial target state. Views do not contribute to
application-document counts.

## Ownership identity and legacy metadata

The [final identity correction report](TASK5_IDENTITY_CORRECTION_REPORT.md)
records its implementation and then-current offline evidence. Its dated
statement that live verification was pending is historical; subsequent live
identity and FULL acceptance is recorded in the [Task 15 closure matrix](MONGODB_E2E_TESTING.md#task-15-final-closure).

Explicit registration creates `_dmt_migration_identity` in SOURCE and TARGET
and initializes `_dmt_migration_ownership` in TARGET if it is new. The framework
generates random UUID identities automatically and captures each identity
collection's native MongoDB UUID. Both identity records bind the database pair,
ownership scope and ownership collection UUID. The ownership marker retains a
copy of that binding. These collections are excluded from application discovery,
document counts, copying, clearing and removal; views referencing them are blocked.

Normal FULL requires verified ACTIVE registration and keeps SOURCE read-only.
The same mechanism supports standalone and replica-set deployments, process and
machine restarts, and different clients. Host aliases and credentials are not
identity evidence. All SOURCE application collections may be deleted: identity
remains, obsolete managed TARGET collections are removed after UUID checks, and
independent TARGET objects remain. Newly added SOURCE collections are discovered.

### Explicit registration and onboarding

Prepare endpoints, accounts, secrets and YAML manually; do **not** manually
generate UUIDs or create internal collections. Pause competing migrations and
DDL during registration. Use a temporary copy of the YAML with scoped registration
credentials, then switch back to the normal read-only SOURCE account for FULL.
Run from the repository root, setting `$mongoConfig` to that configured YAML:

```powershell
python -m migration_platform --config "$mongoConfig" --mongodb-register-identity
python -m migration_platform --config "$mongoConfig" --mode full --no-live-ui --exit-after-run
```

The first command is explicit authorization to write registration metadata on
both endpoints and exits without running FULL. A repeat verifies the identities,
ledger, lock and managed UUID evidence without overwriting identities. Each
independent pair has its own YAML and internal records; repeat the registration
command with that YAML. A database is bound to one pair in this implementation;
this command does not rebind a registered database to a different peer. No control
database, external registry or manual identity configuration is used.

### Legacy ownership and registration recovery

Registration checks the existing Tasks 5–12 ownership scope and collection UUIDs
before taking the existing conditional lock. It retains the original scope,
creation timestamp, per-object records and operation journals, and adds an
`identity_binding` to the schema marker. Ordinary ownership record schema versions
are unchanged. Legacy transient-process scopes, lost legacy SOURCE continuity,
active/uncertain locks, corrupted records and untracked same-name objects block;
registration is not ownership adoption.

Creation uses native exclusive collection creation. Identity rows start PENDING;
the complete binding is persisted in the ledger and both identity rows before the
ownership lock is released. Standalone servers do not provide an atomic operation
across both databases, so interrupted registration may leave an empty identity
collection, PENDING row, mismatched binding or ACTIVE lock. FULL and repeat
registration block on these states. Preserve all records and logs; an operator
must establish what was acknowledged, verify both collection UUIDs and the
ownership history, and authorize restoration/recovery. There is no force-reset,
automatic lock takeover, identity regeneration or destructive recovery command.
Do not delete metadata to make registration appear fresh.

### Accepted evidence-loss limitation

Missing identity always blocks normal FULL, including on wholly empty endpoints.
Surviving peer or ledger bindings block explicit registration of a replacement.
If **all historical identity and ownership evidence is lost**, replacement cannot
always be distinguished from first-time onboarding. Explicit registration can
onboard an otherwise eligible pair in that case; the operator must establish
provenance and authorize it. This limitation is accepted for internal-only storage.
Exact physical clones retaining all identity records and native collection UUIDs
may also be indistinguishable. There is no claim of guaranteed replacement detection.

## Permissions

Registration requires catalog access on both configured databases and
`createCollection`, `find`, `insert`, `update` for `_dmt_migration_identity` on
both endpoints. TARGET additionally needs `find`, `insert`, `update` on
`_dmt_migration_ownership`, plus `createCollection` when initializing it.
Legacy inspection needs access to existing ownership evidence. Use collection-
scoped actions where supported and database-scoped catalog actions; root is not
required. Existing replica-set connection checks require `replSetGetConfig`.
Registration does not grant roles or change SOURCE configuration automatically.

Normal FULL needs `find` on each identity collection, and the existing catalog
permissions to inspect their UUIDs/indexes. The SOURCE account needs
`listCollections`, `listIndexes` and `find` on the
migrated database and collections. The TARGET account needs catalog access and
`find`, `insert`, and `update` on migrated collections plus the ownership
ledger. It also needs `createCollection` when creating the ledger or a missing
managed collection, `remove` on managed collections cleared for FULL, and
`dropCollection` on verified obsolete managed collections. Metadata changes may
also require `createIndex`, `dropIndex`, `collMod`, and scoped
`bypassDocumentValidation`. View creation requires `createCollection` on the
database and `find` on view dependencies; pipeline updates require `collMod`;
collation replacements and removals require `dropCollection` for the managed
view. Preflight checks the required actions based on the plan and blocks before
application collection changes if access is missing.

Replica-set endpoints additionally require `replSetGetConfig` on the cluster
resource for identity comparison; this is required on SOURCE and TARGET when
each endpoint reports a replica set. A SOURCE hidden index requires the TARGET
`getParameter` action on the cluster resource so preflight can read
`featureCompatibilityVersion`. These are read-only inspection actions; they do
not permit replica-set reconfiguration or parameter changes.

When security synchronization is enabled, SOURCE discovery additionally
requires `viewUser` and `viewRole` on the configured SOURCE database. TARGET
requires `viewUser`/`viewRole` for the target inventory, cross-authentication-
database dependency discovery, and final validation. The plan requires
`createUser`, `createRole`, `grantRole`, `revokeRole` or restriction actions
only where the selected definitions need them. Obsolete-principal deletion
also requires the relevant `dropUser` and/or `dropRole` action. Cross-database
dependency inspection must be complete; permission failures block deletion.
Use a scoped TARGET security account with verified TLS. Do not include the
SOURCE or TARGET migration connection account in the selected principal list.
Security synchronization also reads TARGET `featureCompatibilityVersion` from
the cluster resource when selected SOURCE users use SCRAM-SHA-256. For approved
managed-principal deletion, TARGET needs `viewUser` on the cluster resource
scope and `find` on `admin.system.roles` to prove there are no cross-database
user or custom-role dependencies.
Creating a new selected TARGET user additionally needs cluster-scoped
`getCmdLineOpts` so the connector can verify configured authentication
mechanisms before issuing `createUser`.

### Minimum custom actions by plan

The following MongoDB actions describe the minimum action families checked by
preflight. Scope each action to the named database or collection where MongoDB
and the role model permit it. The plan requests mutation actions only when the
corresponding object change is required; it does not require `root` or
`userAdminAnyDatabase`.

| Account / operation | Required actions |
|---|---|
| SOURCE collection discovery and data read | `listCollections` and `listIndexes` on the configured database; `find` on the identity and selected application collections. View synchronization additionally needs `find` on source views and their dependencies. Replica-set SOURCE additionally needs cluster-scoped `replSetGetConfig`. |
| TARGET ownership and managed data | Catalog discovery actions; `find`, `insert`, and `update` on `_dmt_migration_ownership` and managed collections; `createCollection` when initializing ownership or creating a missing managed collection; `remove` on collections cleared by FULL; `dropCollection` on verified obsolete managed collections. |
| TARGET index/validator/options | `createIndex` for planned index creation/replacement; `dropIndex` for planned index replacement/removal; `collMod` for planned validator updates; `bypassDocumentValidation` only when the plan needs the scoped bypass. Immutable collection options are never changed in place. |
| TARGET views | `createCollection` for view creation; `collMod` for supported pipeline updates; `dropCollection` for approved managed view removal/recreation; `find` on dependencies when creating/updating. |
| Cluster inspection | Cluster-scoped `replSetGetConfig` on each replica-set endpoint. TARGET also needs cluster-scoped `getParameter` when SOURCE has a hidden index or selected users use SCRAM-SHA-256. New selected TARGET users additionally need cluster-scoped `getCmdLineOpts`. |
| SOURCE and TARGET security discovery | `viewUser` and `viewRole` on each configured security database. For approved deletion, TARGET additionally needs cluster-scoped `viewUser` and `find` on `admin.system.roles` for complete deployment-wide dependency inspection. |
| TARGET selected security writes | Conditional `createUser`, `createRole`, `grantRole`, `revokeRole`, and `setAuthenticationRestriction` according to selected definition changes. `dropUser` or `dropRole` is required only when the allowlist authorizes an owned deletion. |

Dedicated database-scoped SOURCE and TARGET migration accounts passed live, and
an insufficient security privilege was rejected before any TARGET
modification. That verifies the tested scoped-account configuration; it does
not constitute an exhaustive live test of every action/scope combination in
the table. Preflight remains authoritative for each actual migration plan.

## Run command

For the deferred developer-run acceptance procedure, including isolated fixture
setup, PowerShell secret prompts, positive/negative cases, restart testing and
safe scratch cleanup, see [MongoDB Manual E2E Testing](MONGODB_E2E_TESTING.md).

For the existing registered healthcare QA pair, use the main
`config/mongodb_local_to_local.yaml` directly. It points to the healthcare
SOURCE/TARGET databases, uses `mongo_admin` for both connections, verified TLS,
and the shared `env` provider with separate secret references. Do not re-register
the existing pair or put passwords in YAML. For a different pair, create and
review a separate config and complete explicit identity registration once.
The exact secure PowerShell prompts and normal FULL command are in the
[MongoDB quick start](../USER_GUIDE.md#install-configure-secrets-and-run).

```powershell
python -m migration_platform --config config/mongodb_local_to_local.yaml --mode full --no-live-ui --exit-after-run
```

Prepare the SOURCE database and its application data manually. Configure
TARGET endpoint access and its migration account; the migration does not issue
a database-drop command or a standalone database-creation operation. MongoDB
materializes a previously absent database when an authorized collection write
creates its first collection during explicit registration. A successful run
writes the normal JSON/HTML migration reports and the run-specific JSONL audit
log.

## Failure and safe rerun

The ownership ledger records operation intent using majority-acknowledged,
journaled writes before clearing a managed
collection or dropping an obsolete one. Loading remains `PENDING_LOAD` until
that collection finishes, then returns to `ACTIVE`. A clear or drop failure is
reported with the operation and collection; the durable record remains pending
or becomes `FAILED`. On a later run, the migration rechecks database scope,
source and target UUIDs, collection type and ownership before retrying. If an
obsolete collection was dropped but ledger finalization was interrupted, its
absent state can be reconciled to `REMOVED` using the durable intent. If a
managed collection is missing, it is recreated only when the prior ownership
record allows it. UUID mismatch, malformed/missing ownership metadata,
uncertain lock state, or an untracked same-name object blocks rather than
guessing.

No whole-migration atomicity or rollback is provided. An abrupt process or
machine termination can leave the durable migration lock active; inspect the
run log, target collections and ownership ledger before an operator-approved
recovery. The platform does not automatically clear an active/uncertain lock,
because doing so could overlap a still-running migration.

### BSON validation and report interpretation

After data, metadata, views and selected security synchronization, the run
compares SOURCE and TARGET ordinary collection inventories and reads each
collection in bounded batches. For each `_id` batch it fetches corresponding
documents from the other endpoint and compares SHA-256 digests of canonical
raw BSON. The report includes counts read, matched, missing, extra and
mismatched, with at most ten one-way identifier digests. It never includes
document values. The configured `migration.batch_size` bounds the comparison
buffer. Indexes, validators, collection options, views, security and ownership
are validated by their respective post-sync metadata/definition/ledger checks.
Independent target-only ordinary collections are required to remain present;
unexpected new target ordinary collections are reported as mismatches.

Pause application writes and competing DDL on both endpoints for the complete
run, including validation. A MongoDB standalone deployment cannot provide a
cross-database snapshot for this comparison; if writes cannot be paused, the
result is not a consistent snapshot guarantee. TTL indexes remain active: a
TTL collection is reported `uncertain` and cannot establish overall success,
even if its observed documents match. Non-TTL content or inventory mismatches
are `failed`; successful exact comparisons are `success`. Any failed,
unsupported or uncertain required phase makes the MongoDB FULL process exit
nonzero. The JSON report contains structured results; HTML presents MongoDB
phases without generic relational-only phase rows; terminal output includes
the status, run ID, duration, report paths and audit-log path.

### Diagnose and rerun

Use the same FULL command after correcting the reported cause:

```powershell
python -m migration_platform --config "$mongoConfig" --mongodb-register-identity
python -m migration_platform --config "$mongoConfig" --mode full --no-live-ui --exit-after-run --exit-after-run
```

First inspect the run-specific JSON/HTML report, JSONL audit log and
`_dmt_migration_ownership` state. Pending collection loads can be retried only
after the previous process is confirmed stopped; FULL rechecks SOURCE/TARGET
identity, the target collection UUID and active lock before it clears a
managed collection and reloads it. Pending index operations are checked against
the journaled intent and live index definitions; views are checked against the
recorded definition; users/roles are checked against recorded ownership and
native metadata. An active or uncertain scope lock is never automatically
taken over. Do not edit or delete ledger entries, adopt a collection, or
manually clear a lock to make a rerun proceed. Resolve the cause and request an
operator review of ambiguous state first. A rerun is not rollback and does not
make the whole migration atomic.

## Current limits and verification status

MongoDB FULL development and functional QA are complete within the tested
scope. The previously recorded complete six-engine unit suite had **2,511
passing tests**. The latest branch-preparation regression run passed **2,518
tests across all six engines**. Live
coverage includes FULL/repeat synchronization, managed deletion, BSON, views,
metadata, security, restart and pair isolation, negative checks, recovery, and
reporting. The latest successful post-recovery FULL run was
`44e3b5dddec1443997146a4695e88242`; its recovery history remained present with
one matching failed-run entry and a RELEASED lock. See the [final acceptance
matrix](MONGODB_E2E_TESTING.md#task-15-final-closure) for evidence boundaries.

Only ordinary collections with supported BSON documents are copied. Raw BSON
transfer avoids client-side value conversion; invalid or unsupported document
encodings block explicitly. Native views synchronize separately. Capped,
time-series, clustered, encrypted, GridFS, sharded collections and unsupported
collection/index options block during preflight. Migration-managed index,
validator and view history is stored in TARGET ownership records. Independent
TARGET metadata is not adopted. TTL validation can be uncertain; views are
validated by definition rather than query-result comparison. Interrupted
identity registration has offline-only coverage. No cross-database snapshot,
CDC, cross-engine migration, or unconditional production-readiness guarantee is
claimed.

### Opt-in users and custom roles

MongoDB-to-MongoDB FULL can synchronize explicitly selected application users
and custom roles from the configured SOURCE database. Add an allowlist under
`migration.mongodb_security`:

```yaml
migration:
  mongodb_security:
    users:
      - user: <exact_SOURCE_user_name>
        password_secret: <TARGET_user_password_secret_name>
    roles:
      - <exact_SOURCE_custom_role_name>
```

Role entries are exact SOURCE custom-role names (strings). User entries are
exact SOURCE names and may include an optional `db` equal to
`source.connection.database`. A user's `password_secret` is used only if the
TARGET user must be created. With the main local profile's `env` provider, a
reference such as `target_user_password_secret` is read from
`$env:SECRET_target_user_password_secret`; do not put credentials in YAML. Keep
`mongo_admin` and migration connection principals out of the
allowlist. Discover candidate business principals read-only first and approve
only the exact names intended for synchronization. The allowlist is also the
approval boundary for deletion of previously managed principals.

The selected user's source roles and custom-role dependencies are discovered
automatically. Only privileges whose resource database is the configured
SOURCE database are in scope, and those exact database references are mapped
to the configured TARGET database. Cluster-wide and cross-database definitions
block the security plan. Built-in roles are reused. SOURCE hashes and
credentials are never requested; newly created TARGET users receive a
password from the configured TARGET secret provider. Existing verified TARGET
user passwords are left alone. Untracked same-name principals are preserved
and reported as conflicts. Existing independent direct grants on managed users
are preserved; only previously ledgered grants are candidates for revocation.

The allowlist is also the deletion approval boundary. Keep the SOURCE principal
name in the allowlist after removing it from SOURCE to authorize deletion of
its verified migration-managed TARGET counterpart. Removing the name from the
allowlist does not authorize deletion. An empty current SOURCE security
inventory is supported when previously approved names remain in the allowlist;
newly discovered SOURCE users and roles are synchronized on later FULL runs
when added to the allowlist. Incomplete discovery, missing permissions,
identity mismatch, or ambiguous ledger evidence blocks the deletion plan
before application data changes.

MongoDB does not expose a native durable UUID for custom roles. Role ownership
uses the scoped ledger's operation history and the exact previously verified
role definition; untracked same-name roles, mismatched definitions, and
interrupted creation outcomes block. MongoDB cannot distinguish an externally
dropped and identically recreated role with the same database, name, and
definition, so that exact replacement is not detectable from native role
metadata. Users are verified by MongoDB `userId` plus a ledger marker.
Interrupted changes remain journaled and ambiguous ownership blocks a retry.
For deletion, the ownership ledger records `PENDING` before each native
`dropUser`/`dropRole`, followed by `APPLIED`, `FAILED` or `UNCERTAIN`. Users are
removed before roles; roles are ordered so dependants are removed before the
roles they inherit. Before each drop the migration rechecks registered endpoint
identity, source absence, ownership, permissions and target dependencies. An
ambiguous interrupted role drop blocks retry because MongoDB has no native
persistent role UUID. Successful deletion is checked by final security
validation and included in terminal output, audit events, JSON and HTML reports.
Administrators, connection accounts, built-in principals, independently
created principals and dependent principals are protected. The migration does
not copy SOURCE password hashes or change an existing managed TARGET password.

During FULL, pause application writes, competing DDL, and administrative
security changes. The migration lock serializes migration runs, but cannot
freeze external application or administrator activity. Native MongoDB drop
commands do not provide a conditional compare-and-delete, so a race with
unpaused external changes remains an operational risk.

### Failed-run recovery inspection and approval

MongoDB recovery is a separate command from FULL and is read-only by default.
It verifies the registered SOURCE/TARGET identity pair and ownership-ledger
UUID, checks that the lock is `UNCERTAIN` for the exact requested failed run,
and inspects collection ownership records and available security evidence. The
inspection emits a digest for the observed state and a JSON/HTML report. It
does not acquire a migration lock or modify application collections, indexes,
validators, views, users, roles, or ownership records.

```powershell
python -m migration_platform --config <mongodb-config.yaml> `
  --mongodb-recovery inspect `
  --mongodb-recovery-run-id <failed-run-id> `
  --no-live-ui
```

`recoverable` means the recorded ownership evidence is sufficient to release
the interrupted scope lock so that the ordinary FULL preflight can run again.
It is not proof that all objects are suitable for overwrite: normal FULL
preflight still validates index/validator definitions, views, security
ownership, database identity, UUIDs, permissions and independent objects before
the first application-data change. `blocked` and `unverifiable` findings must
be resolved through an approved evidence-restoration process; recovery never
adopts or overwrites an object to make a plan pass.

Applying a reviewed plan requires the exact inspection digest, a named
operator, the typed `RECOVER:<failed-run-id>` confirmation, and an explicit
confirmation that the previous migration process has stopped and the change
freeze is active:

```powershell
python -m migration_platform --config <mongodb-config.yaml> `
  --mongodb-recovery apply `
  --mongodb-recovery-run-id <failed-run-id> `
  --mongodb-recovery-plan-digest <digest-from-inspection> `
  --mongodb-recovery-operator <operator-name> `
  --mongodb-recovery-confirmation RECOVER:<failed-run-id> `
  --mongodb-recovery-confirm-previous-stopped `
  --no-live-ui
```

Apply repeats inspection, rejects a changed digest, and uses one atomic
conditional lock-document update from `UNCERTAIN` to `RELEASED`. The lock keeps
its original failed run ID and appends the operator, approval time, plan digest
and transition to recovery history. Competing applies cannot both transition the same lock; a
repeat of the same already-applied recovery is idempotent. Recovery does not
claim transaction rollback of FULL. The regular FULL retry must perform all
normal ownership and object preflight checks again.

Security synchronization now persists hashes of the independent TARGET
principal definitions before the first security write. Only hashes and names
needed to identify exclusions are stored; credentials, role definitions,
customData and ownership tokens are not copied into this recovery snapshot.
Recovery compares the live independent user and role catalog with this durable
baseline. Older security runs that did not persist such a baseline are
unverifiable and cannot be unlocked by this command. Current definitions alone
are not historical proof. A `PENDING` command followed by an `APPLIED` sync
entry is considered only alongside verified live managed identity/definition
evidence; a pending-only ambiguous outcome blocks or is left for normal
operation-specific FULL preflight to reject before application data changes.

The operator confirmation is necessarily an assertion: MongoDB cannot prove
that an external migration process is stopped. Keep the pair under a change
freeze from inspection through the next FULL preflight. Recovery reports are
stored by the standard report builder under `reports/`; audit events are stored
under `logs/`. Reports contain status, checks, blockers, digest and lock
transition evidence, never credentials or ownership tokens.

#### Relational-engine recovery comparison

The SQL connectors provide local transaction and retry behavior, not a shared
whole-migration recovery or provenance framework. MongoDB recovery therefore
reuses the platform's CLI, secret provider, audit logger and report builder,
but retains a MongoDB-specific ownership inspector and conditional lock
transition. MongoDB standalone deployments do not have a multi-document
transaction for the ownership ledger plus all application objects, and the
native collection UUID and security ownership evidence are MongoDB-specific.

| Engine | Existing failure/retry behavior | Transaction and recovery boundary |
|---|---|---|
| MySQL | Operations perform existence checks, object-level error reporting and rerun reconciliation. Connection cleanup rolls back an unfinished transaction. | Data and selected operations commit locally. MySQL DDL may commit implicitly; there is no whole-FULL ownership lock/rollback journal. |
| Microsoft SQL Server | Supported schema and object reconciliation is idempotent; transactional object methods roll back their local work and audit the result. | Transactions are per operation or object sequence, not a migration-wide transaction. There is no MongoDB-style UUID ownership ledger. |
| PostgreSQL | Connector methods commit successful object operations, roll back method failures, and use savepoints where a constraint/view operation is isolated. | Object-level transactions/savepoints do not form a database-wide FULL transaction or a cross-process migration recovery journal. |
| IBM Db2 | Batch loading and FULL clearing commit at batch/object boundaries; local failures roll back the current transaction where supported. | Earlier commits survive later failures; retry follows existing object and batch idempotency. No shared durable MongoDB-style ownership lock exists. |
| Oracle | DML batches and individual object/permission operations commit explicitly; Oracle DDL has implicit commit boundaries. Permission migration has its own durable provenance journal. | Permission provenance is scoped to grants, not a whole-FULL ownership/recovery ledger. DDL and earlier commits cannot be rolled back as one migration. |

No relational connector or transaction semantics are changed by MongoDB
recovery. Their existing rollback boundaries, idempotency and reporting remain
engine-specific.

TARGET user-management commands require verified TLS. The existing local
development example explicitly disables TLS and therefore cannot be used for
user/role synchronization; collection/data migration remains available with
that local setup. SOURCE is inspected read-only. No whole-migration atomicity
is provided; if security synchronization fails after data, the report records
the partial TARGET state and the ownership lock remains uncertain for review.

## Limitation classifications

| Limitation | Classification | Current behavior |
|---|---|---|
| All SOURCE application collections removed | Supported after registration | Internal identity remains; FULL removes only obsolete managed TARGET objects. |
| All historical identity and ownership evidence lost | Accepted internal-storage limitation | FULL blocks missing identity. Explicit onboarding may not distinguish a complete replacement; surviving peer/ledger bindings always block re-registration. |
| Physical clone retaining replica-set and collection UUIDs | MongoDB-native identity limitation | Cannot distinguish clone from original using current server-issued evidence; operator review is required. |
| Legacy untracked TARGET collection or same-name independent object | Intentional ownership safety behavior | Never automatically adopted; conflict blocks before managed collection clearing. |
| Identical external view drop/recreation | MongoDB-native metadata limitation | Views have no native persistent object UUID used here; identical replacement may be indistinguishable. |
| TTL expiration during validation | MongoDB-native behavior | Content result is `uncertain`; it cannot establish successful exact-content validation. |
| Obsolete selected managed TARGET users and roles | Implemented with safety checks | Removed only when complete SOURCE discovery proves absence, the still-configured allowlist approves the name, ledger ownership and identities verify, dependencies and permissions are complete, and no independent principal is affected. |
| Verified TLS for user/role administration | Intentional security requirement | Security synchronization blocks without verified TLS; data-only FULL may use explicit local plaintext configuration. |
| Active or uncertain ownership lock recovery | Intentional safety behavior | No automatic takeover/reset; operator inspection is required. |
| Time-series, capped, clustered, encrypted, GridFS, sharded and other unsupported special collections | Approved scope exclusion | Preflight blocks unsupported collection types/options. |
| CDC and cross-database/cross-engine mapping | Outside this roadmap; cross-engine compatibility decision remains separate | Native MongoDB CDC is disabled; non-MongoDB-to-native-MongoDB ownership mapping is blocked. |
| Cross-database consistent snapshot | MongoDB-native limitation for this workflow | Pause application writes, competing DDL and administrative security changes; no global snapshot is claimed. |
