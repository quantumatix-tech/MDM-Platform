from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from threading import Thread
from uuid import uuid4

# Reconfigure stdout/stderr to UTF-8 on Windows (avoids cp1252 UnicodeEncodeError with rich)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.audit_logger import audit_log, configure_file_logging, get_run_id, set_run_id
from core.connectors import (
    CosmosMongoTargetConnector,
    DB2SourceConnector,
    DB2TargetConnector,
    MongoSourceConnector,
    MongoTargetConnector,
    MSSQLSourceConnector,
    MSSQLTargetConnector,
    MySQLSourceConnector,
    MySQLTargetConnector,
    OracleSourceConnector,
    OracleTargetConnector,
    PostgresSourceConnector,
    PostgresTargetConnector,
)
from core.connectors.mongodb import MongoDBCDCUnsupportedError, reject_mongodb_cdc
from core.orchestrator import MigrationOrchestrator
from core.preflight import assert_python_version
from core.progress_display import NoopProgressDisplay, create_progress_display
from core.reporting.report_builder import ReportBuilder
from core.runtime_manifest import build_runtime_manifest, save_manifest
from core.secrets import create_secret_provider
from core.status_server import StatusServer

from . import __version__

SOURCE_CONNECTORS = {
    "postgresql": PostgresSourceConnector,
    "mongodb": MongoSourceConnector,
    "mysql": MySQLSourceConnector,
    "mssql": MSSQLSourceConnector,
    "oracle": OracleSourceConnector,
    "db2": DB2SourceConnector,
}

TARGET_CONNECTORS = {
    "postgresql": PostgresTargetConnector,
    "mongodb": MongoTargetConnector,
    "mysql": MySQLTargetConnector,
    "mssql": MSSQLTargetConnector,
    "oracle": OracleTargetConnector,
    "db2": DB2TargetConnector,
    "cosmos_mongo": CosmosMongoTargetConnector,
}


# ---------------------------------------------------------------------------
# Compound reporter — fans out updates to StatusServer + RichProgressDisplay
# ---------------------------------------------------------------------------
class _CompoundReporter:
    """Forwards all status and table-stats updates to every registered reporter."""

    def __init__(self, reporters: list, *, mongodb: bool = False) -> None:
        self._reporters = reporters
        self._mongodb = mongodb

    def update_status(self, phase: str, progress: int, errors: list[str] | None = None) -> None:
        for r in self._reporters:
            if hasattr(r, "update_status"):
                r.update_status(phase, progress, errors)

    def record_table_stats(self, table: str, source_rows: int, success: int, failure: int) -> None:
        if self._mongodb and not any(
            isinstance(reporter, NoopProgressDisplay) for reporter in self._reporters
        ):
            print(f"  → {table}: {success}/{source_rows} MongoDB documents acknowledged, {failure} failed")
        for r in self._reporters:
            if hasattr(r, "record_table_stats"):
                r.record_table_stats(table, source_rows, success, failure)

    def prompt(self, message: str) -> str:
        for reporter in self._reporters:
            prompt = getattr(reporter, "prompt", None)
            if callable(prompt):
                return prompt(message)
        raise RuntimeError("Interactive approval is unavailable in this CLI session")


def instantiate_connector(connector_cls, connection_config):
    return connector_cls(connection_config)


def _safe_summary_text(value: object, limit: int = 240) -> str:
    text = " ".join(str(value).split())
    text = re.sub(
        r"(?i)\b(password|passwd|pwd|secret|token|access_key)\s*[:=]\s*[^\s,;]+",
        r"\1=<redacted>", text,
    )
    text = re.sub(r"(://[^:/\s]+:)[^@/\s]+@", r"\1<redacted>@", text)
    return text[:limit] + ("…" if len(text) > limit else "")


def print_object_failures(result: dict, limit: int = 5) -> None:
    """Print concise, credential-redacted object failures in the final summary."""
    phases = result.get("phases", {})
    if diagnostic := phases.get("connection_failure") or phases.get("mongodb_failure"):
        print("\n".join(diagnostic))
        return
    if "mongodb_preflight" in phases:
        details = [failure["error"] for failure in phases.get("object_failures", [])]
        if result.get("error"):
            details.append(result["error"])
        for message in dict.fromkeys(details):
            print(message)
        return
    failures = result.get("phases", {}).get("object_failures", []) or []
    if not failures:
        failures = [
            {"phase": "migration", "object": "<migration>", "error": error}
            for error in (result.get("errors", []) or [])
        ]
        if not failures and result.get("error"):
            failures = [{
                "phase": "migration", "object": "<migration>",
                "error": result["error"],
            }]
    if not failures:
        return
    print(f"  Object Errors : {len(failures)}")
    for failure in failures[:limit]:
        phase = _safe_summary_text(failure.get("phase", "migration"), 40)
        obj = _safe_summary_text(failure.get("object", "<unknown>"), 80)
        reason = _safe_summary_text(failure.get("error", "Migration failed"), 8192)
        print(f"    - [{phase}] {obj}: {reason}")
    if len(failures) > limit:
        print(f"    - … {len(failures) - limit} more; see JSON report for details")


def print_data_load_statuses(result: dict) -> None:
    """Print per-object data outcomes, including dependency and policy skips."""
    data = result.get("phases", {}).get("data", {}) or {}
    is_mongodb = "mongodb_preflight" in result.get("phases", {})
    tables = data.get("tables", {}) if isinstance(data, dict) else {}
    if not tables:
        return
    counts = data.get("counts", {})
    print(
        ("  MongoDB Collections : " if is_mongodb else "  Data Tables : ")
        +
        f"SUCCESS {counts.get('SUCCESS', 0)}, "
        f"FAILED {counts.get('FAILED', 0)}, "
        f"SKIPPED {counts.get('SKIPPED', 0)}"
    )
    if is_mongodb:
        print(f"  SOURCE BSON documents actually read: {data.get('documents_read', 0)}")
    for table, outcome in tables.items():
        status = _safe_summary_text(outcome.get("status", "UNKNOWN"), 20)
        reason = _safe_summary_text(outcome.get("reason", ""), 8192)
        object_kind = "Collection " if is_mongodb else ""
        read_count = f"; SOURCE BSON documents read {outcome.get('documents_read', 0)}" if is_mongodb else ""
        print(f"    - [{status}] {object_kind}{_safe_summary_text(table, 120)}{read_count}: {reason}")


def main():
    parser = argparse.ArgumentParser(
        description="Migration Platform — enterprise-grade data migration tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"migration-platform {__version__}",
        help="Show the Migration Platform version and exit",
    )
    parser.add_argument("--config", required=True, help="Path to YAML config file")
    parser.add_argument(
        "--mongodb-register-identity", action="store_true",
        help="Explicitly authorize one-time MongoDB SOURCE/TARGET identity registration and exit",
    )
    parser.add_argument(
        "--mongodb-recovery", choices=["inspect", "apply"],
        help="Inspect MongoDB FULL recovery evidence (read-only), or apply a reviewed recovery plan",
    )
    parser.add_argument("--mongodb-recovery-run-id", help="Failed MongoDB FULL run ID to inspect or recover")
    parser.add_argument("--mongodb-recovery-plan-digest", help="Digest emitted by recovery inspection; required for apply")
    parser.add_argument("--mongodb-recovery-operator", help="Named operator approving recovery application")
    parser.add_argument("--mongodb-recovery-confirmation", help="Must be exactly RECOVER:<failed-run-id> for apply")
    parser.add_argument(
        "--mongodb-recovery-confirm-previous-stopped", action="store_true",
        help="Confirm that the failed migration process has stopped and migration activity is frozen",
    )
    parser.add_argument(
        "--mode",
        choices=["full", "cdc-incremental", "cdc-continuous"],
        default="full",
        help="Migration mode (default: full)",
    )
    parser.add_argument(
        "--port", type=int, default=8080,
        help="Status dashboard port (default: 8080)",
    )
    parser.add_argument(
        "--no-live-ui", action="store_true",
        help="Disable rich terminal UI (raw JSON output)",
    )
    parser.add_argument(
        "--exit-after-run",
        action="store_true",
        help="Exit after writing reports instead of keeping the status server open",
    )
    parser.add_argument(
        "--oracle-overwrite-plan", action="store_true",
        help="Print a read-only Oracle FULL schema replacement plan and exit",
    )
    parser.add_argument(
        "--oracle-permission-adopt-legacy", action="store_true",
        help="Explicitly review and approve legacy Oracle grants whose framework ownership is untracked",
    )
    args = parser.parse_args()

    # requires-python is only enforced by pip at install time; re-check at
    # startup so an interpreter downgraded after install fails fast.
    assert_python_version()

    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    source_cfg = config.get("source", {})
    target_cfg = config.get("target", {})
    source_type = source_cfg.get("engine")
    target_type = target_cfg.get("engine")
    try:
        reject_mongodb_cdc(args.mode, source_type, target_type)
    except MongoDBCDCUnsupportedError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
    if args.oracle_permission_adopt_legacy and not (
        args.mode == "full" and source_type == "oracle" and target_type == "oracle"
    ):
        raise SystemExit("--oracle-permission-adopt-legacy requires Oracle-to-Oracle FULL mode")

    if source_type not in SOURCE_CONNECTORS:
        raise SystemExit(f"Unknown source engine: {source_type!r}. Available: {list(SOURCE_CONNECTORS)}")
    if target_type not in TARGET_CONNECTORS:
        raise SystemExit(f"Unknown target engine: {target_type!r}. Available: {list(TARGET_CONNECTORS)}")

    source_connection = dict(source_cfg.get("connection", {}))
    # security_users may be declared under migration: rather than under
    # source.connection:; merge it so the source connector can apply the
    # account allowlist without querying mysql.user.
    if "security_users" not in source_connection:
        migration_security_users = config.get("migration", {}).get("security_users")
        if migration_security_users is not None:
            source_connection["security_users"] = migration_security_users
    source = instantiate_connector(SOURCE_CONNECTORS[source_type], source_connection)
    target_connection = dict(target_cfg.get("connection", {}))
    target_connection["source_engine"] = source_type
    target = instantiate_connector(TARGET_CONNECTORS[target_type], target_connection)

    if args.mongodb_recovery:
        if args.mode != "full" or source_type != "mongodb" or target_type != "mongodb":
            raise SystemExit("--mongodb-recovery requires MongoDB-to-MongoDB FULL configuration")
        if not args.mongodb_recovery_run_id:
            raise SystemExit("--mongodb-recovery-run-id is required")
        if args.mongodb_recovery == "apply" and not all((
            args.mongodb_recovery_plan_digest, args.mongodb_recovery_operator,
            args.mongodb_recovery_confirmation, args.mongodb_recovery_confirm_previous_stopped,
        )):
            raise SystemExit(
                "Recovery apply requires --mongodb-recovery-plan-digest, --mongodb-recovery-operator, "
                "--mongodb-recovery-confirmation RECOVER:<run-id>, and "
                "--mongodb-recovery-confirm-previous-stopped"
            )
        if target._config.get("ssl", True) is not True:
            raise SystemExit("MongoDB recovery requires verified TARGET TLS; certificate verification cannot be disabled")

        from core.connectors.mongodb.objects.recovery import apply_recovery, inspect_recovery
        from core.connectors.mongodb.preflight import CheckFailed

        recovery_run_id = uuid4().hex
        set_run_id(recovery_run_id)
        recovery_log = configure_file_logging(log_dir="logs", suppress_stdout=False)
        report = None
        connected = []
        started = time.time()
        audit_log("mongodb_recovery", "started", {
            "action": args.mongodb_recovery,
            "failed_run_id": args.mongodb_recovery_run_id,
            "source_database": source._config.get("database"),
            "target_database": target._config.get("database"),
        })
        try:
            resolver = create_secret_provider(config)
            for endpoint in (source, target):
                secret_ref = endpoint._config.get("password_secret")
                if secret_ref:
                    endpoint._config["password"] = resolver.resolve(secret_ref)
                connected.append(endpoint)
                endpoint.connect()
            if args.mongodb_recovery == "inspect":
                report = inspect_recovery(source, target, args.mongodb_recovery_run_id)
            else:
                report = apply_recovery(
                    source,
                    target,
                    args.mongodb_recovery_run_id,
                    plan_digest=args.mongodb_recovery_plan_digest,
                    operator=args.mongodb_recovery_operator,
                    confirmation=args.mongodb_recovery_confirmation,
                    previous_process_stopped=args.mongodb_recovery_confirm_previous_stopped,
                )
        except Exception as exc:  # noqa: BLE001 - reports use redacted messages and never include driver documents
            safe_message = str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__
            report = {
                "schema_version": 1,
                "status": "blocked",
                "failed_run_id": args.mongodb_recovery_run_id,
                "blockers": [{"area": "recovery", "reason": safe_message}],
                "checks": [],
                "actions": [],
            }
        finally:
            for endpoint in reversed(connected):
                try:
                    endpoint.close()
                except Exception as exc:  # noqa: BLE001 - preserve the primary recovery result during cleanup
                    report.setdefault("cleanup_warnings", []).append(type(exc).__name__)

        status = report.get("status") if isinstance(report, dict) else "blocked"
        success = status in {"recoverable", "recovered", "already_recovered"}
        audit_log("mongodb_recovery_inspection", status or "blocked", {
            "failed_run_id": args.mongodb_recovery_run_id,
            "plan_digest": report.get("plan_digest"),
            "checks": [{"area": item.get("area"), "status": item.get("status")}
                       for item in report.get("checks", [])],
            "blocker_areas": [item.get("area") for item in report.get("blockers", [])],
        })
        audit_log("mongodb_recovery", "completed" if success else "blocked", {
            "action": args.mongodb_recovery,
            "failed_run_id": args.mongodb_recovery_run_id,
            "status": status,
            "blocker_count": len(report.get("blockers", [])),
        })
        result = {
            "run_id": recovery_run_id,
            "status": "success" if success else "failed",
            "mode": "mongodb_recovery",
            "phases": {"mongodb_recovery": report},
            "errors": [item.get("reason", "Recovery blocked") for item in report.get("blockers", [])],
        }
        end_time = time.time()
        html_path, json_path = ReportBuilder(
            result, started, end_time, audit_log_path=recovery_log
        ).save()
        print(json.dumps({"recovery": report, "audit_log": recovery_log,
                          "html_report": html_path, "json_report": json_path}, indent=2, default=str))
        raise SystemExit(0 if success else 2)

    if args.mongodb_register_identity:
        if args.mode != "full" or source_type != "mongodb" or target_type != "mongodb":
            raise SystemExit("--mongodb-register-identity requires MongoDB-to-MongoDB FULL configuration")
        from core.connectors.mongodb.objects.identity import register_pair

        try:
            resolver = create_secret_provider(config)
            for endpoint in (source, target):
                if endpoint._config.get("password_secret"):
                    endpoint._config["password"] = resolver.resolve(endpoint._config["password_secret"])
                endpoint.connect()
            print(json.dumps(register_pair(source, target), sort_keys=True))
        except Exception as exc:  # noqa: BLE001 - never expose driver documents or credentials
            from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError

            message = str(exc) if isinstance(exc, (CheckFailed, MongoMigrationError)) else type(exc).__name__
            print(f"MongoDB identity registration failed: {message}", file=sys.stderr)
            raise SystemExit(1) from None
        finally:
            source.close()
            target.close()
        return

    if args.oracle_overwrite_plan:
        orchestrator = MigrationOrchestrator(source, target, config)
        try:
            plan = orchestrator.plan_oracle_schema_replacement(mode=args.mode)
            print(json.dumps(plan, indent=2, sort_keys=True))
            return
        except Exception as exc:
            print(f"Oracle schema replacement planning failed: {exc}", file=sys.stderr)
            raise SystemExit(2) from None

    # Db2 privilege grants may require a separate SECADM identity.
    security_executor_conn = None
    sec_connector = None
    sec_cfg = config.get("security_executor", {})
    if sec_cfg and source_type == "db2" and target_type == "db2":
        sec_type = sec_cfg.get("engine", target_type)
        sec_connection = dict(sec_cfg.get("connection", {}))
        sec_connection["source_engine"] = source_type
        sec_connector = instantiate_connector(
            TARGET_CONNECTORS.get(sec_type, TARGET_CONNECTORS[target_type]), sec_connection
        )
        sec_resolver = create_secret_provider(config)
        if "password_secret" in sec_connection:
            sec_connector._config["password"] = sec_resolver.resolve(
                sec_connection["password_secret"]
            )
        sec_connector.connect()
        security_executor_conn = getattr(sec_connector, "_conn", None)
        if security_executor_conn is None or not hasattr(security_executor_conn, "cursor"):
            raise SystemExit("Security executor connection failed: _conn is None")
        with security_executor_conn.cursor() as cursor:
            cursor.execute("SELECT CURRENT SERVER, SESSION_USER FROM SYSIBM.SYSDUMMY1")
            row = cursor.fetchone()
            database = str(row[0]).strip().upper() if row else ""
            username = str(row[1]).strip().upper() if row else ""
            cursor.execute(
                "SELECT SECURITYADMAUTH FROM SYSCAT.DBAUTH "
                "WHERE GRANTEE = SESSION_USER AND GRANTEETYPE = 'U'"
            )
            authority = cursor.fetchone()
        target_database = str(target_connection.get("database", "")).strip().upper()
        if target_database and database != target_database:
            raise SystemExit(
                f"Security executor connected to wrong database: {database} != {target_database}"
            )
        migration_user = str(target_connection.get("username", "")).strip().upper()
        if username == migration_user:
            raise SystemExit(f"Security executor must differ from migration user: {username}")
        if not authority or str(authority[0]).strip().upper() not in ("Y", "G"):
            raise SystemExit("Security executor lacks SECADM authority")

    # ---- Audit log to file (suppress stdout noise when rich is active) ----
    use_live_ui = not args.no_live_ui
    log_path = configure_file_logging(log_dir="logs", suppress_stdout=use_live_ui)
    run_id = get_run_id()
    mode = args.mode

    # ---- Status server (browser dashboard at http://localhost:{port}) ----
    status_server = StatusServer(
        host="0.0.0.0", port=args.port,
        mongodb=source_type == target_type == "mongodb",
    )
    status_server.start()
    status_server.set_mode(mode)
    status_thread = Thread(target=status_server.run, daemon=True)
    status_thread.start()

    # ---- Rich terminal progress display ----
    progress_display = create_progress_display(
        run_id, mode, mongodb=source_type == target_type == "mongodb"
    )
    if args.no_live_ui:
        progress_display = NoopProgressDisplay()

    # ---- Compound reporter (fans out to both) ----
    reporter = _CompoundReporter(
        [status_server, progress_display],
        mongodb=source_type == target_type == "mongodb",
    )

    orchestrator = MigrationOrchestrator(source, target, config, status_server=reporter)

    start_time = time.time()

    with progress_display:
        if not use_live_ui:
            print(f"Live dashboard: http://localhost:{args.port}/")
            print(f"Audit log:      {log_path}")

        if args.mode == "full":
            result = orchestrator.run_full(
                approve_legacy_permissions=args.oracle_permission_adopt_legacy
            )
        elif args.mode == "cdc-incremental":
            result = orchestrator.run_cdc(max_iterations=1)
        elif args.mode == "cdc-continuous":
            result = orchestrator.run_cdc(max_iterations=None)
        else:
            raise SystemExit(f"Unsupported mode: {args.mode!r}")

        # ---- Push final table stats to both reporters ----
        phases = result.get("phases", {})
        objects = phases.get("discover", {}).get("objects", []) or []
        for obj in objects:
            stats = phases.get("mongodb_objects", phases) if "mongodb_preflight" in phases else phases
            od = stats.get(obj, {})
            src = (
                od.get("documents_read", 0)
                if "mongodb_preflight" in phases
                else od.get("source_rows", od.get("initial_sync_rows", 0)) or 0
            )
            suc = od.get("success", 0) or 0
            fail = od.get("failure", 0) or 0
            reporter.record_table_stats(obj, src, suc, fail)
        if source_type == target_type == "mongodb":
            finalize_display = getattr(progress_display, "apply_mongodb_result", None)
            if callable(finalize_display):
                finalize_display(result)

    end_time = time.time()

    # ---- Build runtime manifest ----
    secret_provider = create_secret_provider(config)
    manifest = build_runtime_manifest(
        config=config,
        source_connector=source,
        target_connector=target,
        secret_provider=secret_provider,
    )
    manifest["run_id"] = run_id
    manifest_path = save_manifest(manifest)

    # ---- Generate reports ----
    builder = ReportBuilder(
        result, start_time, end_time, manifest=manifest, audit_log_path=log_path
    )
    html_path, json_path = builder.save()
    result["report"] = {"html": html_path, "json": json_path, "manifest": manifest_path}

    # ---- Detect local network IP (so same-network colleagues can open reports) ----
    import socket
    try:
        _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _s.connect(("8.8.8.8", 80))
        local_ip = _s.getsockname()[0]
        _s.close()
    except Exception:
        local_ip = "localhost"

    # ---- Optional: upload to Azure Blob Storage for a public shareable URL ----
    azure_url: str | None = None
    azure_cfg = config.get("reporting", {}).get("azure_blob", {})
    if azure_cfg.get("connection_string"):
        try:
            from core.report_uploader import upload_report
            upload_result = upload_report(html_path, json_path, run_id, azure_cfg)
            azure_url = upload_result["html_url"]
            expiry = upload_result["expiry"][:10]  # just the date
            print(f"\n  [Azure] Report uploaded! Expires: {expiry}")
            print(f"  Shareable URL: {azure_url}")
        except Exception as exc:
            print(f"\n  [Azure] Upload skipped: {exc}")

    # ---- Final summary ----
    status_icon = "+" if result.get("status") in ("success", "completed") else "!"
    sep = "-" * 62
    print(f"\n{sep}")
    print(f"  {status_icon}  Migration {result.get('status', 'done').upper()}")
    print(sep)
    print(f"  Run ID      : {run_id}")
    print(f"  Mode        : {mode}")
    print(f"  Duration    : {round(end_time - start_time, 1)}s")
    preflight = phases.get("mongodb_preflight", {})
    security_preflight = preflight.get("security")
    if isinstance(security_preflight, dict):
        print(
            "  MongoDB security preflight: "
            f"{security_preflight.get('status', 'unknown')}; "
            f"{len(security_preflight.get('selected_users', []))} selected user(s), "
            f"{len(security_preflight.get('selected_custom_roles', []))} selected custom role(s), "
            f"{len(security_preflight.get('obsolete_users', []))} obsolete user(s), "
            f"{len(security_preflight.get('obsolete_roles', []))} obsolete role(s) planned."
        )
        if security_preflight.get("operational_change_freeze_required"):
            print(
                "  MongoDB FULL change freeze required: pause application writes, competing DDL, "
                "and administrative security changes for the complete run."
            )
    if preflight.get("status") == "passed":
        print(f"  MongoDB preflight passed: {preflight['identity']}; "
              f"{preflight['collection_count']} source collection(s).")
        if preflight.get("view_count") is not None:
            print(f"    SOURCE views: {preflight['view_count']}.")
        for role, endpoint in preflight["endpoints"].items():
            print(f"    {role.upper()} {endpoint['database']}: {endpoint['topology']}, "
                  f"version {endpoint['version']}, {endpoint['authorization']}")
    full_sync = phases.get("full_target_sync", {})
    if isinstance(full_sync, dict) and "collections_discovered" in full_sync:
        print(
            "  MongoDB FULL: "
            f"{len(full_sync['collections_discovered'])} discovered, "
            f"{len(full_sync.get('created', []))} created, "
            f"{len(full_sync.get('managed_collections_cleared', []))} managed cleared, "
            f"{full_sync.get('documents_removed', 0)} documents removed, "
            f"{len(full_sync.get('obsolete_managed_collections_removed', []))} obsolete managed removed, "
            f"{len(full_sync.get('independent_collections_preserved', []))} independent preserved."
        )
        if "documents_attempted" in full_sync:
            print(
                "  MongoDB documents: "
                f"{full_sync['documents_attempted']} attempted, "
                f"{full_sync.get('documents_loaded', 0)} acknowledged by TARGET (matched/inserted), "
                f"{full_sync.get('documents_failed', 0)} failed, "
                f"{full_sync.get('documents_uncertain', 0)} uncertain across "
                f"{full_sync.get('batches_processed', 0)} batch(es)."
            )
            if full_sync.get("retry_attempts"):
                print(f"  MongoDB retries: {full_sync['retry_attempts']}.")
        metadata_sync = full_sync.get("metadata", {})
        if metadata_sync:
            print(
                "  MongoDB metadata: "
                f"{metadata_sync.get('status', 'pending')}; "
                f"{len(metadata_sync.get('indexes_created_after_load', []))} indexes created, "
                f"{len(metadata_sync.get('indexes_removed_before_load', []))} managed indexes removed, "
                f"{len(metadata_sync.get('validators_applied', []))} validators applied, "
                f"{len(metadata_sync.get('failed_operations', []))} failures."
            )
            if metadata_sync.get("ttl_validation_limited"):
                print("  MongoDB TTL collections: exact document-count validation may be affected by TTL expiration.")
        view_sync = full_sync.get("views", {})
        if view_sync:
            print(
                "  MongoDB views: "
                f"{view_sync.get('status', 'pending')}; "
                f"{len(view_sync.get('created', []))} created, "
                f"{len(view_sync.get('updated', []))} updated, "
                f"{len(view_sync.get('unchanged', []))} unchanged, "
                f"{len(view_sync.get('removed', []))} removed, "
                f"{len(view_sync.get('preserved', []))} independent preserved, "
                f"{len(view_sync.get('failed', []))} failed."
            )
        if full_sync.get("failed_operations"):
            print(f"  MongoDB FULL failures: {len(full_sync['failed_operations'])}; inspect reports and audit log.")
        if full_sync.get("partial_target_state") not in (None, "none"):
            print(f"  MongoDB FULL partial target state: {full_sync['partial_target_state']}")
    security_sync = phases.get("mongodb_security_sync")
    if isinstance(security_sync, dict):
        print(
            "  MongoDB security: "
            f"{security_sync.get('status', 'unknown')}; "
            f"{len(security_sync.get('created_users', []))} users created, "
            f"{len(security_sync.get('updated_users', []))} users updated, "
            f"{len(security_sync.get('created_roles', []))} roles created, "
            f"{len(security_sync.get('updated_roles', []))} roles updated, "
            f"{len(security_sync.get('removed_users', []))} users deleted, "
            f"{len(security_sync.get('removed_roles', []))} roles deleted, "
            f"{len(security_sync.get('unchanged', []))} unchanged, "
            f"{len(security_sync.get('preserved', []))} independent entries preserved, "
            f"{len(security_sync.get('conflicts', []))} conflicts, "
            f"{len(security_sync.get('failed', []))} failures, "
            f"{len(security_sync.get('failed_deletions', []))} failed deletions, "
            f"{len(security_sync.get('uncertain_deletions', []))} uncertain deletions."
        )
        if security_sync.get("partial_target_state") not in (None, "none"):
            print(f"  MongoDB security partial target state: {security_sync['partial_target_state']}")
    content_validation = phases.get("mongodb_content_validation")
    if isinstance(content_validation, dict):
        collections = content_validation.get("collections", {})
        print(
            "  MongoDB BSON validation: "
            f"{content_validation.get('status', 'unknown')}; "
            f"{len(collections)} collection(s), "
            f"{sum(item.get('source_documents_read', 0) for item in collections.values())} SOURCE physical document reads, "
            f"{sum(item.get('target_documents_read', 0) for item in collections.values())} TARGET physical document reads, "
            f"{sum(item.get('source_unique_documents', 0) for item in collections.values())} unique SOURCE documents, "
            f"{sum(item.get('target_unique_documents', 0) for item in collections.values())} unique TARGET documents, "
            f"{sum(item.get('matched', 0) for item in collections.values())} matched, "
            f"{sum(item.get('missing', 0) for item in collections.values())} missing, "
            f"{sum(item.get('extra', 0) for item in collections.values())} extra, "
            f"{sum(item.get('mismatched', 0) for item in collections.values())} mismatched."
        )
    for role, endpoint in preflight.get("endpoints", {}).items():
        if "inventory" in endpoint:
            items = endpoint["inventory"]
            indexes = sum(item["indexes"] for item in items.values())
            print(f"    {role.upper()} discovery: {len(items)} object(s), {indexes} index(es).")
            if preflight.get("status") == "failed" and role == "source":
                for name, item in items.items():
                    if item["copy_blockers"]:
                        print(f"      {name}: " + ". ".join(item["copy_blockers"]))
    print_object_failures(result)
    print_data_load_statuses(result)
    if "target_modifications" in phases:
        print(f"  Target modifications at end of run: {phases['target_modifications']}")
    print(f"  Audit Log   : {log_path}")
    print(f"  HTML Report : {os.path.abspath(html_path)}")
    print(f"  JSON Report : {os.path.abspath(json_path)}")
    print(sep)
    print(f"  Local URL   : http://localhost:{args.port}/reports/{os.path.basename(html_path)}")
    print(f"  Network URL : http://{local_ip}:{args.port}/reports/{os.path.basename(html_path)}")
    print(f"  All Reports : http://{local_ip}:{args.port}/reports/")
    if azure_url:
        print(f"  Public URL  : {azure_url}")
    print(sep)

    mongo_failed = "mongodb" in (source_type, target_type) and result.get("status") not in ("success", "completed")
    if args.exit_after_run or mongo_failed:
        status_server.stop()
        raise SystemExit(0 if result.get("status") in ("success", "completed") else 1)

    # ---- Open latest report automatically ----
    try:
        import subprocess
        subprocess.Popen(["explorer", os.path.abspath(html_path)], shell=True)
    except Exception:
        pass

    # ---- Keep report server alive permanently (Ctrl+C to stop) ----
    # Make the server thread non-daemon so the process stays alive.
    # This means http://localhost:{port}/reports/ remains accessible
    # until the user explicitly stops it.
    print(f"\n  Report server is running at http://{local_ip}:{args.port}/")
    print(f"  Share that URL with your team to view all migration reports.")
    print(f"  Press Ctrl+C to stop the server.\n")

    try:
        status_server.run()   # blocks until Ctrl+C
    except KeyboardInterrupt:
        print("\n  Server stopped.")


if __name__ == "__main__":
    main()
