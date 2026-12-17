# MongoDB FULL Migration Manual E2E Guide

**Status: FUNCTIONAL ACCEPTANCE COMPLETE WITH DOCUMENTED EXCEPTIONS.** The
Task 1–15 closure record is at the end of this guide. The setup and scenario
steps remain a reusable procedure for separately approved isolated QA runs;
they do not authorize changes to production, the healthcare QA pair, or
historical recovery evidence. Existing TARGET objects without verified
ownership remain intentionally blocked.

## 1. Acceptance scope and safeguards

This guide tests MongoDB-to-MongoDB FULL only. It does not test CDC or
cross-engine migration. Use a disposable standalone pair first; repeat on a
replica set if available. Both source and target must be MongoDB 4.0 or newer,
with target version no older than source for view/security cases. Prepare
databases manually. Choose a unique suffix such as `qa_20261206_a17c` and use
database names with prefix `dmt_qa_`. Keep SOURCE application writes and DDL
paused throughout each migration and content validation. During security sync,
also pause administrative security changes for the entire FULL run.

The commands below that alter databases are instructions for the later manual
run only. Check the configured host, port, and database names before each
write. Keep `_dmt_migration_identity` on both endpoints throughout all tests and
recovery checks. Do not remove or edit `_dmt_migration_ownership` by
hand. Cleanup, only after evidence has been saved, is limited to the two
explicit scratch databases created for this run.

## 2. Prerequisites

- Python environment with the project installed (`pip install -e ".[dev]"`).
- On Windows, install MongoDB Community Server using the official
  [MSI installation guide](https://www.mongodb.com/docs/manual/administration/install-community-windows/).
  Install `mongosh` separately. Start only the dedicated scratch service; do
  not use an existing production or shared service for these fixtures.
- `mongosh` and MongoDB Server 4.0+ on disposable standalone or replica-set
  endpoints; the TARGET migration account must have the plan-specific
  collection, ledger and migration privileges reported by preflight.
- Two fresh databases, for example `dmt_qa_src_a17c` and `dmt_qa_tgt_a17c`.
  They must not be the same database. A manually created target-only collection
  may be added to confirm independent-object preservation.
- For the data-only tests, a dedicated local scratch MongoDB may explicitly
  use TLS disabled. User/role tests require a server certificate and CA bundle,
  verified TLS on TARGET, and least-privilege accounts with the actions reported
  by preflight. Do not disable certificate/hostname verification.
- Run `python -m migration_platform --help` and confirm `--mode full`,
  `--no-live-ui` and `--exit-after-run` are available.

For a TLS-enabled disposable `mongod`, configure that test instance with
`net.tls.mode: requireTLS`, `net.tls.certificateKeyFile` pointing to its
server certificate/private key PEM, and `net.tls.CAFile` pointing to the CA
certificate. The SAN must match the configured host. Restart only the
dedicated test service. Verify using `mongosh "mongodb://<host>:<port>/admin"
--tls --tlsCAFile <ca.pem> --username <admin>`; supply the password through
mongosh's interactive prompt. Do not put credentials in a URI or shell history.

## 3. Secure PowerShell secrets and temporary config

Copy `config/mongodb_local_to_local.yaml` to a temporary file outside version
control. In PowerShell from the repository root:

```powershell
$mongoConfig = Join-Path $env:TEMP 'mongodb_qa_a17c.yaml'
Copy-Item config/mongodb_local_to_local.yaml $mongoConfig
notepad $mongoConfig
```

Set both endpoint databases to the unique names above, configure the
appropriate `auth_source`, and use `ssl: true` plus `ssl_ca_cert` for the
security test. Keep the source/target `password_secret` names unchanged or
update the environment names below to match the config. Do not paste passwords
into YAML. This is the expected shape (replace host, names and CA file):

```yaml
source:
  engine: mongodb
  connection:
    host: localhost
    port: 27017
    database: dmt_qa_src_a17c
    username: <source_migration_user>
    password_secret: MONGODB_SOURCE_PASSWORD
    auth_source: admin
    ssl: true
    ssl_ca_cert: C:/test-pki/ca.pem
    connection_timeout: 10
    connection_max_retries: 3
    connection_retry_delay: 1
target:
  engine: mongodb
  connection:
    host: localhost
    port: 27018
    database: dmt_qa_tgt_a17c
    username: <target_migration_user>
    password_secret: MONGODB_TARGET_PASSWORD
    auth_source: admin
    ssl: true
    ssl_ca_cert: C:/test-pki/ca.pem
    connection_timeout: 10
    connection_max_retries: 3
    connection_retry_delay: 1
migration:
  mode: full
  batch_size: 100
  stop_on_error: true
secrets:
  provider: env
validation:
  mode: count
alerting:
  notifier: none
```

Do not use angle-bracket placeholder credentials literally; choose a valid
dedicated account name. If TLS is intentionally not part of the data-only
case, set `ssl: false` explicitly for the dedicated local scratch server; the
security-sync case must use verified TLS.

Prompt without echo and expose each value only to the current PowerShell
process (PyMongo receives the required plaintext in-process):

```powershell
function Set-SecretEnvironmentVariable([string]$Name, [string]$Prompt) {
    $secure = Read-Host $Prompt -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        [Environment]::SetEnvironmentVariable(
            $Name,
            [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer),
            'Process'
        )
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        $secure.Dispose()
    }
}

Set-SecretEnvironmentVariable 'SECRET_MONGODB_SOURCE_PASSWORD' 'SOURCE password'
Set-SecretEnvironmentVariable 'SECRET_MONGODB_TARGET_PASSWORD' 'TARGET migration password'
Set-SecretEnvironmentVariable 'SECRET_MONGODB_TARGET_QA_USER_PASSWORD' 'New TARGET QA user password'
```

Add the selected application user to the temporary config only for the
security test:

```yaml
migration:
  mongodb_security:
    users:
      - user: dmt_qa_reader
        password_secret: MONGODB_TARGET_QA_USER_PASSWORD
    roles:
      - role: dmt_qa_reader_role
```

The user and role names must exist in the configured SOURCE database. A new
TARGET user receives the target-specific secret; existing managed TARGET
passwords are not compared or changed. Remove process secrets at the end with
`Remove-Item Env:SECRET_MONGODB_SOURCE_PASSWORD`, and likewise for the other
two names.

## 4. Seed isolated SOURCE fixtures

Connect as an authorized setup user to the scratch SOURCE database. This
creates application sample data, metadata, views and an optional TTL case.
Identity metadata will be created automatically by explicit registration. Use a new suffix/database for every acceptance
attempt rather than resetting ownership history.

```javascript
use dmt_qa_src_a17c

db.createCollection("patients", {
  validator: { $jsonSchema: {
    bsonType: "object",
    required: ["_id", "email"],
    properties: {
      _id: {}, email: { bsonType: "string" }, age: { bsonType: ["int", "long"] }
    }
  } },
  validationLevel: "moderate",
  validationAction: "warn",
  collation: { locale: "en", strength: 2 }
})

db.patients.createIndex({ email: 1 }, { name: "email_unique", unique: true })
db.patients.createIndex({ age: -1, email: 1 }, { name: "age_email" })
db.patients.createIndex(
  { status: 1 },
  { name: "status_partial", partialFilterExpression: { status: { $exists: true } } }
)

db.patients.insertMany([
  {
    _id: ObjectId(), email: "ada@example.invalid", age: NumberInt(37),
    longValue: NumberLong("9223372036854770000"), amount: NumberDecimal("1234.5001"),
    doubleValue: 1.25, enabled: true, nil: null,
    at: ISODate("2024-01-02T03:04:05.006Z"), stamp: Timestamp(1700000000, 7),
    binary: BinData(0, "AAECAwQFBgcICQ=="), uuid: UUID("00112233-4455-6677-8899-aabbccddeeff"),
    pattern: /patient/i, nested: { tags: ["alpha", NumberInt(2), null] },
    low: MinKey(), high: MaxKey(), status: "active"
  },
  {
    _id: "patient-2", email: "grace@example.invalid", age: NumberLong(44),
    amount: NumberDecimal("0.00000001"), nested: { empty: {}, values: [] }, status: "inactive"
  }
])

db.createCollection("visits")
db.visits.insertMany([
  { _id: 1, patientId: "patient-2", kind: "checkup" },
  { _id: 2, patientId: "patient-2", kind: "followup" }
])
db.createView("patient_visits", "visits", [
  { $lookup: { from: "patients", localField: "patientId", foreignField: "_id", as: "patient" } }
])

db.createCollection("empty_fixture")
```

Optionally add TTL coverage in the separate `ttl_fixture` collection. A FULL
run containing a TTL index is expected to report content validation as
**uncertain** and exit nonzero; this is the approved conservative behavior.

```javascript
db.createCollection("ttl_fixture")
db.ttl_fixture.createIndex({ expiresAt: 1 }, { name: "expires_at", expireAfterSeconds: 0 })
db.ttl_fixture.insertOne({ _id: 1, expiresAt: ISODate("2099-01-01T00:00:00Z"), value: "future" })
```

For opt-in security coverage, create the custom role and user through an
authorized SOURCE security administrator. This is fixture setup, not a
migration write:

```javascript
use dmt_qa_src_a17c
db.createRole({
  role: "dmt_qa_reader_role",
  privileges: [{ resource: { db: "dmt_qa_src_a17c", collection: "patients" }, actions: ["find"] }],
  roles: []
})
db.createUser({ user: "dmt_qa_reader", pwd: passwordPrompt(), roles: ["dmt_qa_reader_role"] })
```

If testing inherited roles, create a second custom parent and make the selected
role inherit it; confirm the migration reports the direct role graph without
flattening effective privileges. Use only disposable accounts and an isolated
server. Never select the migration's own TARGET connection account.

### 4b. Verify automatic managed-principal deletion

Use only the isolated verified-TLS pair. Keep `dmt_qa_reader` and
`dmt_qa_reader_role` in the temporary YAML allowlist from section 3 for every
run, including after deleting them from SOURCE. Add an independent TARGET-only
user and custom role through the authorized TARGET administrator and record
their roles/permissions:

```javascript
use dmt_qa_tgt_a17c
db.createRole({ role: "dmt_qa_independent_role", privileges: [], roles: ["read"] })
db.createUser({ user: "dmt_qa_independent_user", pwd: passwordPrompt(), roles: ["read"] })
```

Run the first and repeat FULL commands from section 5. Confirm the selected
SOURCE user/role appear on TARGET, then verify the independent TARGET user,
role and grants remain unchanged. Existing managed TARGET user passwords are
preserved; SOURCE credential hashes are not read. Save report/audit evidence.

With migration stopped, remove the selected fixture principals from SOURCE
through the authorized SOURCE security administrator:

```javascript
use dmt_qa_src_a17c
db.dropUser("dmt_qa_reader")
db.dropRole("dmt_qa_reader_role")
```

Keep both names in `migration.mongodb_security` and run FULL again. Expected:
preflight completes SOURCE discovery and validates identity, ownership,
dependencies and permissions before application data changes. It deletes only
the verified managed TARGET user and role, user before role, then validates
both are absent. Terminal output and JSON/HTML/audit records identify the
successful deletions and journal state `APPLIED`; exit code is zero. Verify the
independent TARGET user, role and grants remain unchanged and the migration
made no SOURCE writes.

Repeat with all selected SOURCE users and roles removed to test an empty
approved SOURCE security inventory; retain the names in the YAML allowlist to
authorize deletion. Clearing/removing allowlist names does not authorize
deletion. Add a newly selected SOURCE principal between runs and verify it is
discovered and synchronized. For interrupted recovery, use only a separate
disposable clone or offline fault injection: pending user deletion may resume
only with the same native `userId` and owner marker; an ambiguous role drop
blocks for review. Never edit or reset the ownership journal.

## 4a. Register the configured pair explicitly

After fixture/account setup, use the scoped registration credentials and the
existing secret-provider prompts. Do not manually create internal collections or
UUIDs. From the project root:

```powershell
python -m migration_platform --config "$mongoConfig" --mongodb-register-identity
# Verify idempotence: identities and history must remain unchanged.
python -m migration_platform --config "$mongoConfig" --mongodb-register-identity
```

Expect `registered`, then `already_registered`. Switch to normal migration
credentials (SOURCE read-only, including identity reads) before FULL. See the
[exact permission list and recovery procedure](MONGODB_FULL_MIGRATION.md#permissions).
Save the registration output and both metadata UUIDs for acceptance comparison;
never include credentials or application documents in shared artifacts.
Repeat with a separate YAML for each independent database pair. Do not reassign
an existing pair's binding or reuse its ownership records for another database.
SOURCE contains `_dmt_migration_identity`; TARGET contains that collection and
`_dmt_migration_ownership`. Neither collection is counted as application data.

## 5. Establish TARGET baseline and run FULL

Connect to the scratch TARGET database and manually create a uniquely named
independent collection. Record its contents for later comparison:

```javascript
use dmt_qa_tgt_a17c
db.createCollection("manual_keep_a17c")
db.manual_keep_a17c.insertOne({ _id: "keep", owner: "manual fixture" })
db.createView("manual_view_keep_a17c", "manual_keep_a17c", [])
db.manual_keep_a17c.find().toArray()
db.getCollectionInfos({ name: "manual_view_keep_a17c" })
```

Validate the temporary YAML and execute:

```powershell
python -c "import sys, yaml; yaml.safe_load(open(sys.argv[1], encoding='utf-8'))" $mongoConfig
python -m migration_platform --config $mongoConfig --mode full --no-live-ui --exit-after-run
```

Expected: process exit `0` (unless TTL fixture was included); MongoDB BSON
validation succeeds for non-TTL collections; collection, document, metadata,
view and optional security phases succeed; `manual_keep_a17c` remains unchanged;
SOURCE documents and registered identity remain unchanged during FULL. Save JSON, HTML and
JSONL audit artifacts by run ID.

Verify in mongosh:

```javascript
use dmt_qa_src_a17c
db.patients.countDocuments() // 2
db._dmt_migration_identity.findOne({ _id: "__identity__" })
db.patients.getIndexes().map(i => i.name)
db.getCollectionInfos({ name: "patient_visits" })
db.getCollectionNames().includes("_dmt_migration_ownership") // false on SOURCE

use dmt_qa_tgt_a17c
db.patients.countDocuments() // 2
db.patients.find({ _id: "patient-2" }).toArray()
db.patients.getIndexes().map(i => i.name)
db.getCollectionInfos({ name: "patient_visits" })
db.manual_keep_a17c.find().toArray() // same single fixture document
db.getCollectionInfos({ name: "manual_view_keep_a17c" }) // same view definition
db.getCollectionNames().includes("_dmt_migration_ownership") // true on TARGET only
db.getCollection("_dmt_migration_ownership").find({ _id: { $ne: "__scope_lock__" } }).count()
```

Do not print or attach real application records to the report. Use only the
synthetic fixture above when visually inspecting values.

## 6. Repeat FULL and source-change scenarios

1. Add a manual document to the managed TARGET `patients` collection, then run
   FULL again. Expected: that document is removed because FULL replaces data
   for verified managed collections; the manual-only collection remains.
2. Change SOURCE `patient-2`, run FULL, then verify the changed BSON value on
   TARGET. Expected: one document with the original `_id`, no duplicate.
3. Insert a third SOURCE patient, run FULL, and confirm target count becomes 3.
4. Delete that patient from SOURCE, run FULL, and confirm it is absent from
   TARGET.
5. Create a new ordinary SOURCE collection, populate it, run FULL, and confirm
   it appears on TARGET. Drop a migration-managed SOURCE application
   application collection (never either framework metadata collection), run FULL, and confirm only the
   verified obsolete managed TARGET collection is removed.
6. Confirm `empty_fixture` exists on TARGET with count 0.
7. Modify the SOURCE view pipeline through a fresh isolated scenario, rerun,
   and verify the managed view definition changes. In another isolated
   scenario remove the source view and verify only its verified managed TARGET
   view is removed.
8. Add an extra independent index to an already managed TARGET collection;
   rerun and verify the independent index remains. Do not replace an index
   currently referenced by the managed ledger.
9. For security: confirm selected user/role, direct membership and mapped
   database privileges on TARGET; authenticate as the newly created TARGET
   user using its separate secret; confirm existing target password is
   unchanged on a repeat migration. Verify unrelated users/roles and their
   grants remain.

Expected successful reports show content comparison results, ownership and
UUID evidence, actual synchronization counts, view/security validation and
preserved target-only objects. Document counts must not be used alone as proof.
The SOURCE fixture's counts, values, collection definitions and view definition
must remain unchanged. The reserved ownership collection must exist only on
TARGET.

## 7. Restart, client-machine and negative cases

Run each destructive/conflict case on a fresh scratch pair or disposable clone.

- **Service restart:** complete a non-TTL run, restart the dedicated MongoDB
  service, reconnect and rerun. Expected: ownership continuity and UUID checks
  succeed. For replica set, repeat with the replica-set configuration intact.
- **Different client:** copy only the temporary config template (no secrets)
  to a second authorized developer machine, set that machine's own secret
  environment securely, connect to the same deployments, and rerun. Expected:
  persistent server-side identity is recognized; process ID and client
  hostname do not determine ownership.
- **Same database:** set SOURCE/TARGET to the same endpoint and database.
  Expected: preflight rejects before any target modification; verify a known
  sentinel and collection inventory remain unchanged.
- **Same-name manual collection:** on a fresh pair, pre-create a source-name
  collection on TARGET without a ledger record. Expected: migration blocks;
  the collection and its documents remain unchanged.
- **Managed collection replaced by a different kind:** on a disposable clone,
  replace a managed ordinary TARGET collection with a same-name view. Expected:
  UUID/kind ownership validation blocks before the replacement object changes.
- **Reserved metadata name:** on a fresh TARGET, create a view named
  `_dmt_migration_ownership` (or a manually created ordinary collection
  without a valid marker). Expected: migration blocks and preserves the object.
- **Replacement deployment:** after a successful run, point the temporary
  configuration at a separate disposable TARGET with the same database name
  and a pre-existing same-name collection. Expected: no old ownership record
  is reused; preflight blocks on missing/mismatched registration and preserves it. A
  physical clone that preserves all MongoDB IDs cannot be distinguished; see
  the limitation table below.
- **Complete TARGET replacement:** point the configured TARGET at a fresh empty
  disposable database while retaining registered SOURCE evidence. FULL and
  registration must both block; SOURCE's binding prevents silent re-onboarding.
  Do not drop a database as part of this procedure.
- **Total historical evidence loss:** use a wholly new disposable pair, representing
  loss of both identities and the ledger. FULL must block missing registration.
  Explicit registration can onboard it: no independent registry exists to prove
  prior history. This is the accepted limitation, not guaranteed replacement detection.
- **All SOURCE application collections removed:** after a registered baseline,
  remove only disposable application fixtures (including their dependent views).
  Retain `_dmt_migration_identity`. FULL must succeed with zero application
  collections, remove verified obsolete managed TARGET collections and preserve
  independent TARGET objects and both internal collections. Add a new application
  collection and verify automatic discovery on the next FULL.
- **Identity corruption/loss:** on disposable fixtures, test missing identity,
  changed identity/native UUID, mismatched binding and invalid schema separately.
  FULL and repeat registration must block without application-data changes.
- **Interrupted/concurrent registration:** use offline fault injection for creation,
  binding and activation failures. Empty/PENDING identity records or an ACTIVE
  lock must survive, block FULL and require operator review; do not force-reset.
- **Corrupt/missing ledger:** on a disposable TARGET clone only, test absent,
  malformed and mismatched ownership records. Expected: fail closed before
  application collection writes. Preserve the original run evidence.
- **Concurrent run:** start a long migration in one process, attempt another
  with the same scope. Expected: conditional lock rejects the second process.
- **Interrupted operation:** stop only the disposable test process at an
  observed journaled phase or simulate an interruption in unit tests. Confirm
  a known, released journal state can safely rerun after the first process has
  stopped. For an ambiguous/uncertain write or lock, expected: block and
  require operator inspection; no automatic takeover.
- **No database drop:** capture database identity and unrelated target
  database names before/after. Expected: migration issues no `dropDatabase`.
- **TTL:** include `ttl_fixture`. Expected: report says validation uncertain
  and process exits `1`, even if all observed TTL documents compare equal.
- **TLS/security permission:** repeat security preflight with TARGET TLS
  disabled or missing a required action on a scratch deployment. Expected:
  security migration blocks before app-data clearing. Collection-only test
  remains separate from this security test.

For every negative scenario, save the final terminal output, JSON/HTML report,
and JSONL audit log; verify no credentials or document values appear. Record
the exact phase and target modification summary. Do not manually clear locks or
edit ledger records.

## 8. Secure cleanup

After acceptance evidence is saved and the process is stopped, verify the
database names literally before cleanup. The following is the only database
drop allowed by this guide and must target only the two unique scratch names:

```javascript
use dmt_qa_src_a17c
db.getName() // must equal dmt_qa_src_a17c before continuing
db.dropDatabase()

use dmt_qa_tgt_a17c
db.getName() // must equal dmt_qa_tgt_a17c before continuing
db.dropDatabase()
```

Do not run cleanup against any other name. Retain logs/reports separately.
Remove temporary environment variables:

```powershell
Remove-Item Env:SECRET_MONGODB_SOURCE_PASSWORD -ErrorAction SilentlyContinue
Remove-Item Env:SECRET_MONGODB_TARGET_PASSWORD -ErrorAction SilentlyContinue
Remove-Item Env:SECRET_MONGODB_TARGET_QA_USER_PASSWORD -ErrorAction SilentlyContinue
```

## 9. Final acceptance checklist

This table records the final evidence state. The manual setup and scenario
instructions in sections 1–8 remain a reusable procedure; the closure status
below supersedes the old pending-live checklist and task reports.

### Task 1–15 functional acceptance matrix

| Task | Scope | Final status | Evidence boundary |
|---|---|---|---|
| 1 | MongoDB connector and FULL CLI integration | **Passed within tested scope** | Live FULL and retry runs completed through the existing CLI. |
| 2 | Configuration, verified TLS and authentication | **Passed within tested scope** | Verified TLS/authenticated live security runs; no certificate verification bypass. |
| 3 | Dedicated least-privilege SOURCE/TARGET accounts | **Passed for tested scoped accounts** | Database-scoped migration passed; insufficient security privileges were rejected with zero TARGET modifications. Every possible action/scope combination was not exhaustively tested live. |
| 4 | Identity registration and corruption protection | **Corrupted identity rejection passed live; interrupted registration offline-only** | Missing/corrupted identity rejects safely. Registration interruption is covered by permanent offline fault-injection tests, not live acceptance. |
| 5 | Ownership ledger, identity/UUID verification and reconnect persistence | **Passed within tested scope** | Restart/pair-isolation, managed ownership and recovery-history evidence verified. No ownership metadata was manually reset. |
| 6 | FULL BSON synchronization and repeat/deletion reconciliation | **Passed live** | FULL, repeat, deletion, BSON equality and post-recovery retry passed. |
| 7 | ACTIVE/UNCERTAIN lock protection and recovery safety | **Passed live** | Both lock states protected; read-only inspection, invalid authorization rejection, approved recovery and retry passed. |
| 8 | Indexes, validators, native collection metadata | **Passed for supported metadata** | Live metadata coverage and permanent regression suite; unsupported features remain blocked. |
| 9 | Immutable collection-option mismatch | **Passed against real MongoDB catalog metadata** | SOURCE/TARGET `listCollections` and `listIndexes` responses reached the direct planner, which rejected the collation mismatch specifically as immutable. Normal FULL ownership/UUID gates were not bypassed. Temporary fixtures were removed. |
| 10 | Native views and definition validation | **Passed within tested scope** | Live functional view synchronization passed; views are validated by definition, not query-result comparison. |
| 11 | Users, roles, privileges and deletion protection | **Passed within tested scope** | Live user/role sync, account protection, role dependency ordering, updates/deletion and independent principal preservation passed. |
| 12 | Restart persistence and multiple-pair isolation | **Passed live** | Operator-confirmed; not repeated for closure. |
| 13 | Negative testing and recovery | **Passed for reported acceptance set** | Original negative batch **13/13 live passed**; subsequent identity, lock, security deletion, controlled failure, authorization and recovery retry checks passed. This is not a claim that every possible negative scenario was live-tested. |
| 14 | Terminal, dashboard, JSON, HTML and audit reporting | **Functional corrections passed live; static report structure reviewed** | Latest report files were inspected without running another migration. Browser visual review remains open. |
| 15 | Final regression, documentation and project closure | **Complete for development and functional acceptance** | Six-engine complete unit regression: **2,511 passed**. Documentation/evidence review and `git diff --check` complete; production readiness is not claimed. |

### Confirmed live evidence

- Latest saved ordinary FULL run: `fc2e2389c569443b888616876d92d6a0`.
  Its report records application package version **0.5.0**, MongoDB 9.0.8 on
  both endpoints, PyMongo 4.15.4, Python 3.13.4, six successful collections,
  8 SOURCE documents read, 8 TARGET acknowledgements, successful exact BSON
  validation (8 matched; zero missing, extra or mismatched), zero failures,
  and 1.07 seconds (reported as 1.1 seconds). The accepted run used the
  `mongo_admin` TLS/env profile. This does not represent a live run on 0.6.0.
- Successful post-recovery FULL retry: `44e3b5dddec1443997146a4695e88242`.
  Managed-role deletion reconciliation, independent data/security preservation,
  and exact BSON validation succeeded.
- Recovery inspection was recoverable with zero blockers; incorrect
  authorization was rejected; the operator-approved recovery transitioned the
  lock from `UNCERTAIN` to `RELEASED`. The subsequent retry preserved recovery
  history: one entry matched the failed run, and the lock remained `RELEASED`.
- The Task 13 negative test batch passed **13/13 live**. Dedicated database-
  scoped migration accounts passed. Insufficient security permission rejection
  made zero TARGET modifications.
- Corrupted identity rejection, separate SOURCE/TARGET connection-account
  protection, dependent-role deletion ordering, and ACTIVE/UNCERTAIN lock
  protection passed live.
- MongoDB reporting corrections were functionally verified live. Static review
  of `reports/44e3b5dddec1443997146a4695e88242.html` and its JSON confirms
  MongoDB-specific sections, two loaded documents, views `not_applicable`,
  independent TARGET object reporting, and absence of relational-only stage
  labels and row terminology. No browser-based visual review was performed.
- The immutable-option check used real MongoDB catalog responses and a direct
  call to the metadata planner. It asserted the immutable-collation rejection
  branch specifically, rather than a preceding UUID or same-name ownership
  error. This was a planner check, not a FULL migration of an ownership-conflict
  fixture.

### Minimum privileges and remaining acceptance boundaries

The [Permissions section in the FULL runbook](MONGODB_FULL_MIGRATION.md#permissions)
records the exact action families and conditional scopes used by preflight.
Dedicated database-scoped accounts and one insufficient-security-privilege
case passed live. Exhaustive live verification of every minimum action/scope
combination remains incomplete; preflight checks the actual plan and fails
closed when the required catalog or mutation actions are unavailable.

Interrupted identity registration has permanent offline regression coverage
only. HTML structure and report data were reviewed statically, but browser
visual review remains pending. The broader live integration suite was not run
as part of final closure; only previously recorded offline-safe integration
checks count as integration evidence. The last recorded focused MongoDB Ruff
check passed; repository-wide Ruff has pre-existing findings (130 in shared
orchestrator code and seven in CLI code in the previously recorded run) and
was not rerun for this documentation-only closure. No fresh test, lint, compile,
or live migration was run for this final documentation update.

Operational limitations remain: TTL expiration may make content validation
uncertain; unsupported collection types/options block; views are validated by
definition rather than query results; MongoDB standalone runs do not provide a
cross-database snapshot; identical external recreation of a role/view may be
indistinguishable from the prior definition. MongoDB CDC, cross-engine
migration and unconditional production readiness are outside this acceptance.

### Historical report structure review

The saved `44e3b5dddec1443997146a4695e88242` HTML report contains Migration
Overview, Migration Timeline, MongoDB Document Migration, Validation, MongoDB
FULL Synchronization Status, MongoDB Users/Roles/Privileges, Phase Details and
Runtime Manifest sections. The matching JSON status is `success`; view sync is
`not_applicable` with zero views. The HTML source contains no
`apply_sequence_ownership`, `advance_sequences`, “rows migrated” or relational
execution-stage labels. This is structural/source review, not screenshot or
browser visual acceptance.

The final offline HTML timeline correction adds **Connect** to the normal
MongoDB migration timeline and includes **MongoDB Recovery** only when the run
contains an actual `mongodb_recovery` phase. The shared template, layout,
styling and status rendering are unchanged, and the other five engines are
untouched. Focused report regressions passed (48 tests across MongoDB FULL,
recovery and report-manifest tests), and `git diff --check` passed. No live
migration was run; saved historical reports were not regenerated.

### Temporary resources and cleanup inventory

No destructive cleanup was performed. The immutable-option fixture databases
were removed by the local check. The temporary Phase 11 runner and its
runner-specific helper scripts were removed after testing; permanent
`tests/unit/test_mongodb_*.py` regressions remain.

Preserve these known resources unless separately approved for cleanup:

- Historical recovery/source-target databases, ownership ledgers, identity
  markers, recovery history, journals and failed-run evidence, including the
  `dmt_recovery_b012c5e0_source` / `dmt_recovery_b012c5e0_target` pair used for
  the successful `44e3b5dddec1443997146a4695e88242` retry.
- The `dmt_p11_source` / `dmt_p11_target` historical security pair and the
  `dmt_p13_387eabae_source` / `dmt_p13_387eabae_target` functional/negative QA
  pair, with their ownership records and reports.
- Healthy `dmt_healthcare_qa_source` / `dmt_healthcare_qa_target` databases and
  their ownership records.
- Active TLS CA/server certificates under `D:\MongoDB\TLS-phase11`.
- All run reports/manifests under `reports/`, including the successful
  `44e3b5dddec1443997146a4695e88242` and `a316995a73dd4f71a3687f1f3db8f074`
  HTML/JSON files.
- Temporary Phase 11 runner attempts `9a3c69f4b7`, `ca508cd59a`, and
  `b1d817f36c` ended during isolated mongod startup, before security scenarios
  ran. Diagnostics recorded a TLS peer-certificate rejection/readiness failure,
  a reused temporary `db0` path, and two cleanup errors in the final attempt.
  The raw JSON, Markdown, and startup logs were removed after review. These
  blocked attempts do not change the successful Task 11–13 evidence above.
- The main `config/mongodb_local_to_local.yaml`. It references the existing
  healthcare QA database pair, uses `mongo_admin` on both endpoints, verified
  TLS and the `env` secrets provider. It is the normal FULL profile, not a
  disposable E2E config; preserve its database identity and ownership evidence.

No local source inventory can prove whether untracked temporary databases,
secrets or files exist outside the repository, and this session did not query
MongoDB or delete any resource. Inventory those locally by exact name before
requesting separate cleanup approval. Never wildcard-delete databases, remove
active certificates, or discard recovery evidence as part of routine cleanup.

## 10. Project closure

Task 15 is **complete for development and MongoDB FULL functional acceptance
within the tested scope**. The final acceptance matrix distinguishes live
results, offline-only registration-interruption coverage, static HTML review,
and operational limits. This record does not claim 15/15 live coverage or
unconditional production readiness.
