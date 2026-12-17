# Task 5 — Final internal identity correction

Implementation completed on 2026-12-14. At the time of this report, live
verification was pending and no live databases were connected or modified.
Subsequent identity and FULL functional acceptance is recorded in the
[Task 15 closure matrix](MONGODB_E2E_TESTING.md#task-15-final-closure). This
dated implementation report remains historical evidence; Task 10 deletion
behavior, CDC and cross-engine mapping were not changed by that correction.

## Design and behavior

Explicit registration creates `_dmt_migration_identity` in SOURCE and TARGET
and initializes the existing TARGET `_dmt_migration_ownership` if absent.
It generates random identity UUIDs automatically, reads native collection UUIDs,
and binds both identities to the ownership scope and ownership collection UUID.
The binding is retained in both identity records and the ownership marker.
No control database, registry, environment-specific constant or manual UUID
configuration was introduced. Existing YAML endpoints and secret providers are reused.

Normal FULL requires ACTIVE registration. SOURCE remains read-only, and the
identity collections are excluded from application discovery/counts/copy/clear/drop.
Managed collections retain their individual UUID checks. Independent TARGET
objects remain protected. Views cannot reference framework metadata. The registered
pair is rechecked before acquiring the migration lock, after acquisition and
during final native validation.

Server/machine/connector restarts and client aliases do not change the stored
identity. Empty SOURCE is supported even after all application collections are
removed: FULL removes only verified obsolete managed TARGET collections and
still performs native inventory and metadata validation. New SOURCE collections
are discovered on subsequent runs. The generic orchestrator's empty-object
validation result was corrected narrowly for this MongoDB FULL case.

## Registration, compatibility and recovery

From the repository root, with `$mongoConfig` pointing to a configured YAML:

```powershell
python -m migration_platform --config "$mongoConfig" --mongodb-register-identity
python -m migration_platform --config "$mongoConfig" --mode full --no-live-ui --exit-after-run
```

Use scoped registration credentials for the first command, then switch to the
normal read-only SOURCE credentials before FULL. The registration command exits
without migrating application data. Passwords resolve through the configured
secret provider; the [user guide](../USER_GUIDE.md#mongodb-to-mongodb-full-quick-start)
includes secure PowerShell prompts. The [runbook](MONGODB_FULL_MIGRATION.md#permissions)
lists registration and normal migration permissions; root is not required.

Repeated registration verifies existing evidence without rewriting identities.
Independent database pairs use their own YAML and internal registration. A database
is bound to one pair; registration does not automatically reassign an existing peer.
No additional mandatory configuration fields were added.

Legacy transition verifies the old scope and UUID evidence and obtains the
existing conditional ownership lock before registration writes. Existing per-object
records, original scope and creation timestamp are preserved; the marker gains
`identity_binding`. Ordinary ownership record schema versions remain unchanged.
Older code that rejects the extended marker must not be used to run this pair.
Transient-process legacy scopes, lost legacy continuity, untracked same-name
collections and ambiguous records require operator review, never automatic adoption.

Exclusive native collection creation and conditional activation protect concurrent
registration. PENDING rows, incomplete collections, conflicting bindings and active
or uncertain locks block migration/re-registration after interruption. Recovery
requires reviewing acknowledged writes, native UUIDs and ownership history and
authorizing evidence restoration. There is no force-reset or destructive recovery
command. Existing interrupted application-operation journals remain in place.

## Accepted limitations

- Missing registered identity always blocks normal FULL; FULL never regenerates it.
- Surviving peer or ownership-marker bindings block replacement registration.
- Complete loss of all historical identity and ownership evidence may be
  indistinguishable from first onboarding. Explicit registration still requires
  operator authorization. This is the accepted internal-storage limitation.
- Exact physical clones preserving all identity records and native UUIDs may be
  indistinguishable. Database-wide snapshot guarantees are unchanged; pause
  competing application writes and DDL.
- Interrupted registration requires operator review. It is not automatically
  resumed across the two standalone databases.
- Live standalone/replica-set registration, restart and acceptance checks remain
  pending until the authorized manual testing phase.

## Files created or modified by this correction

Implementation:

- [objects/identity.py](../../core/connectors/mongodb/objects/identity.py) — new registration, verification and binding logic.
- [objects/provenance.py](../../core/connectors/mongodb/objects/provenance.py) — registered-scope verification, compatible marker extension and reserved-name guards.
- [objects/catalog.py](../../core/connectors/mongodb/objects/catalog.py) — shared internal-name protection and report exclusion.
- [objects/views.py](../../core/connectors/mongodb/objects/views.py) — reject internal metadata dependencies.
- [source.py](../../core/connectors/mongodb/source.py) — exclude internal application objects.
- [target.py](../../core/connectors/mongodb/target.py) — identity rechecks, clearing/deletion protection and count exclusion.
- [preflight.py](../../core/connectors/mongodb/preflight.py) — require registration and exclude SOURCE identity; correct validation diagnostic argument binding.
- [orchestrator.py](../../core/orchestrator.py) — allow valid empty registered MongoDB SOURCE synchronization.
- [CLI](../../migration_platform/__main__.py) — explicit registration flag, existing secret resolution, sanitized output and exit.

Tests:

- [test_mongodb_identity.py](../../tests/unit/test_mongodb_identity.py) — 35 new focused cases.
- [test_mongodb_provenance.py](../../tests/unit/test_mongodb_provenance.py) — retain existing diagnostic assertions while isolating the new registration prerequisite.
- [test_mongodb_discovery.py](../../tests/unit/test_mongodb_discovery.py) — same prerequisite isolation for the existing unsupported-options test; original no-write assertions retained.

Documentation/configuration:

- [FULL runbook](MONGODB_FULL_MIGRATION.md).
- [E2E guide and requirements traceability](MONGODB_E2E_TESTING.md).
- [Architecture guide](../architecture/platform_architecture.md).
- [User guide](../USER_GUIDE.md).
- [Troubleshooting guide](../e2e/troubleshooting.md).
- [YAML example](../../config/mongodb_local_to_local.yaml) — registration instructions; no extra database configuration.
- This implementation report.

Other pre-existing workspace changes were preserved.

## Verification

Final results: **295 MongoDB tests passed**, **2,413 complete unit tests passed**,
and **one offline integration check passed**. Ruff passed for all MongoDB code
and focused test files; `git diff --check`, compilation, YAML parsing and CLI
help checks passed. Full-file shared CLI/orchestrator lint retains seven/130
pre-existing findings outside this correction, respectively.

Final command results are recorded in the
[E2E verification evidence](MONGODB_E2E_TESTING.md#task-5-final-internal-identity-correction--offline-verification).
The 35 added tests cover registration/idempotence, independent pairs,
standalone/replica-set process restarts, different clients, empty SOURCE,
new collections, identity/UUID corruption and replacement, missing metadata,
interruption/concurrency, legacy preservation, independent TARGET protection,
no SOURCE writes in FULL, reserved metadata, CLI secrets and scoped permissions.
The complete unit suite retains relational and Cosmos regression coverage.
