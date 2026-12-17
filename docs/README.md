# Migration Platform Documentation

This directory contains project documentation organized by topic.

There is no repository-root `README.md`; this file is the documentation
index. New MongoDB FULL users should start at
[`USER_GUIDE.md`](USER_GUIDE.md), continue to the
[MongoDB-to-MongoDB FULL runbook](mongodb/MONGODB_FULL_MIGRATION.md), and use
the [manual E2E guide](mongodb/MONGODB_E2E_TESTING.md) for the acceptance
record. Task 15 development and functional QA are complete within the tested
MongoDB FULL scope. The latest recovery retry passed as
`44e3b5dddec1443997146a4695e88242`; the latest saved ordinary FULL report is
`fc2e2389c569443b888616876d92d6a0` (six collections; 8 BSON documents copied
and exactly matched). Its recorded package version is **0.5.0**. The current
six-engine unit regression is **2,518 passed**, and the Task 13 negative batch
passed **13/13 live**. Live and
offline evidence are separated in the [final acceptance record](mongodb/MONGODB_E2E_TESTING.md#task-15-final-closure).
This is not an unconditional production-readiness claim. Interrupted
identity-registration coverage remains offline-only, HTML has not had a visual
browser review, and repository-wide lint and broader integration limitations
remain documented there. Task 5 uses explicit internal identity registration;
managed user and custom role deletion remains allowlist-approved and
ownership-, identity-, dependency- and permission-checked.

## Index

| Document | Description |
|---|---|
| [platform_architecture.md](architecture/platform_architecture.md) | System architecture, connector contracts and pipeline |
| [troubleshooting.md](e2e/troubleshooting.md) | Operational troubleshooting and failure handling |
| [USER_GUIDE.md](USER_GUIDE.md) | Complete user guide: install, config reference, CLI, troubleshooting |
| [release_process.md](release_process.md) | Release checks and release procedure |
| [postgresql/README.md](postgresql/README.md) | PostgreSQL documentation entry point |
| [mssql/README.md](mssql/README.md) | MSSQL documentation entry point |
| [postgresql/POSTGRESQL_LOCAL_AUDIT_PHASE_1.md](postgresql/POSTGRESQL_LOCAL_AUDIT_PHASE_1.md) | Final PostgreSQL local audit report |
| [postgresql/POSTGRESQL_OBJECT_SUPPORT_MATRIX.md](postgresql/POSTGRESQL_OBJECT_SUPPORT_MATRIX.md) | PostgreSQL object migration support matrix |
| [postgresql/POSTGRESQL_TEST_GUIDE.md](postgresql/POSTGRESQL_TEST_GUIDE.md) | PostgreSQL E2E test guide with exact commands |
| [postgresql/POSTGRESQL_LIMITATIONS.md](postgresql/POSTGRESQL_LIMITATIONS.md) | Current PostgreSQL migration limitations |
| [mssql/MSSQL_LOCAL_AUDIT.md](mssql/MSSQL_LOCAL_AUDIT.md) | MSSQL Local→Local final audit report |
| [mssql/MSSQL_OBJECT_SUPPORT_MATRIX.md](mssql/MSSQL_OBJECT_SUPPORT_MATRIX.md) | MSSQL object migration support matrix |
| [mssql/MSSQL_TEST_GUIDE.md](mssql/MSSQL_TEST_GUIDE.md) | MSSQL E2E test guide with exact commands |
| [mssql/MSSQL_LIMITATIONS.md](mssql/MSSQL_LIMITATIONS.md) | Current MSSQL migration limitations |
| [oracle/01_Oracle_Setup_and_Migration_Guide.md](oracle/01_Oracle_Setup_and_Migration_Guide.md) | Oracle setup and migration guide |
| [oracle/03_Oracle_Migration_Flow_and_Connector_Design.md](oracle/03_Oracle_Migration_Flow_and_Connector_Design.md) | Oracle migration flow and connector design |
| [oracle/02_Oracle_Object_Support_Matrix.md](oracle/02_Oracle_Object_Support_Matrix.md) | Oracle capability boundaries and evidence classification |
| [oracle/04_Oracle_Existing_Target_and_Permission_Handling.md](oracle/04_Oracle_Existing_Target_and_Permission_Handling.md) | Oracle existing-target handling and permissions |
| [mongodb/MONGODB_FULL_MIGRATION.md](mongodb/MONGODB_FULL_MIGRATION.md) | MongoDB-to-MongoDB FULL ownership, overwrite, permissions, limitations and recovery |
| [mongodb/MONGODB_E2E_TESTING.md](mongodb/MONGODB_E2E_TESTING.md) | MongoDB FULL manual E2E procedure, final Tasks 1–15 acceptance matrix, limitations and cleanup inventory |
| [oracle/ORACLE_TEST_GUIDE.md](oracle/ORACLE_TEST_GUIDE.md) | Safe unit, integration, and Oracle E2E test commands |
| [oracle/05_Oracle_Testing_and_Acceptance_Runbook.md](oracle/05_Oracle_Testing_and_Acceptance_Runbook.md) | Oracle testing and acceptance runbook |

## Oracle local-to-local quick start

Use the [Oracle setup and migration guide](oracle/01_Oracle_Setup_and_Migration_Guide.md)
and [testing/acceptance runbook](oracle/05_Oracle_Testing_and_Acceptance_Runbook.md)
for environment setup, commands, and live-status boundaries. For existing
target and permission behavior, see
[Oracle existing-target handling](oracle/04_Oracle_Existing_Target_and_Permission_Handling.md).

The final corrected local acceptance includes FULL run
`bfd97adbdcd14347a5108d8ef6792e72` and repeat FULL run
`f79b3095da5e406e92e75416a3f1fc8e`. Both report five tables, 50 rows, zero
migration errors, and `managed_object_status_validation.status = verified`.
The supplied independent read-only scan found no missing or mismatched SOURCE
objects, INVALID TARGET objects, or TARGET compilation errors. See the
[Oracle setup guide](oracle/01_Oracle_Setup_and_Migration_Guide.md) for scope and limits.
