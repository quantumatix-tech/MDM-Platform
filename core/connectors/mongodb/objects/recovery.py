"""Read-only MongoDB FULL recovery inspection and conditional lock release."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import UTC, datetime

from bson import BSON
from pymongo import ReturnDocument

from core.audit_logger import audit_log
from core.connectors.mongodb.objects import catalog, identity, metadata, provenance, security, views
from core.connectors.mongodb.preflight import CheckFailed

RECOVERY_SCHEMA_VERSION = 1


def _digest(value):
    def canonical(item):
        if isinstance(item, Mapping):
            return {str(key): canonical(item[key]) for key in sorted(item, key=str)}
        if isinstance(item, (list, tuple)):
            return [canonical(value) for value in item]
        if isinstance(item, set):
            return [canonical(value) for value in sorted(item, key=repr)]
        return item

    return hashlib.sha256(BSON.encode(canonical(value))).hexdigest()


def _recovery_history(lock):
    history = lock.get("recovery_history", []) if isinstance(lock, dict) else []
    if not isinstance(history, list):
        return None
    legacy = lock.get("recovery") if isinstance(lock, dict) else None
    if isinstance(legacy, dict):
        history = [*history, legacy]
    return history


def _valid_security_baseline(baseline, scope, run_id):
    if (
        not isinstance(baseline, dict)
        or baseline.get("scope") != scope
        or baseline.get("run_id") != run_id
        or not isinstance(baseline.get("target_database"), str)
        or not baseline.get("target_database")
        or type(baseline.get("global_inventory")) is not bool
        or not isinstance(baseline.get("created_at"), datetime)
        or not isinstance(baseline.get("fingerprints"), dict)
        or set(baseline["fingerprints"]) != {"users", "roles"}
        or not isinstance(baseline.get("excluded_users"), list)
        or not isinstance(baseline.get("excluded_roles"), list)
    ):
        return False
    for values in baseline["fingerprints"].values():
        if not isinstance(values, dict) or any(
            not isinstance(key, str)
            or not isinstance(value, str)
            or re.fullmatch(r"[0-9a-f]{64}", value) is None
            for key, value in values.items()
        ):
            return False
    return all(
        all(isinstance(key, str) for key in baseline[field])
        and len(set(baseline[field])) == len(baseline[field])
        for field in ("excluded_users", "excluded_roles")
    )


def inspect_recovery(source, target, failed_run_id):
    """Inspect recoverability without writing to either MongoDB endpoint."""
    if not isinstance(failed_run_id, str) or not failed_run_id:
        raise CheckFailed("A specific failed MongoDB run ID is required for recovery inspection.")
    scope = identity.verify_pair(source, target)
    target._ownership_source = source
    target._ownership_scope = scope
    coll = provenance._collection(target._db)
    records = provenance._records(coll)
    marker = records.get(provenance.MARKER_ID, {})
    lock = records.get(provenance.LOCK_ID)
    checks = []
    blockers = []

    def check(area, status, detail):
        checks.append({"area": area, "status": status, "detail": detail})
        if status in {"conflict", "unverifiable"}:
            blockers.append({"area": area, "reason": detail})

    if (
        marker.get("scope") != scope
        or marker.get("identity_binding") != identity._read(target, "target")["binding"]
    ):
        check(
            "identity_and_pair",
            "conflict",
            "Registered identity and ownership marker do not bind the same database pair.",
        )
    else:
        check(
            "identity_and_pair",
            "verified",
            "Registered SOURCE/TARGET identities and ownership collection UUID match.",
        )

    if not isinstance(lock, dict) or lock.get("scope") != scope:
        check(
            "failed_run_lock",
            "conflict",
            "The ownership lock is missing, malformed, or scoped to another pair.",
        )
    elif lock.get("state") == "RELEASED" and any(
        isinstance(item, dict) and item.get("previous_run_id") == failed_run_id
        for item in (_recovery_history(lock) or [])
    ):
        prior_recovery = next(
            item
            for item in reversed(_recovery_history(lock) or [])
            if isinstance(item, dict) and item.get("previous_run_id") == failed_run_id
        )
        return {
            "schema_version": RECOVERY_SCHEMA_VERSION,
            "status": "already_recovered",
            "failed_run_id": failed_run_id,
            "target_database": target._config["database"],
            "checks": [
                {
                    "area": "failed_run_lock",
                    "status": "verified",
                    "detail": "This failed run was already recovered.",
                }
            ],
            "blockers": [],
            "plan_digest": prior_recovery.get("plan_digest"),
            "actions": ["Run a normal FULL migration; it will acquire the released scope lock."],
        }
    elif (
        lock.get("state") != "UNCERTAIN"
        or lock.get("run_id") != failed_run_id
        or not isinstance(lock.get("updated_at"), datetime)
        or _recovery_history(lock) is None
        or any(
            isinstance(item, dict) and item.get("previous_run_id") == failed_run_id
            for item in (_recovery_history(lock) or [])
        )
    ):
        check(
            "failed_run_lock",
            "conflict",
            "The lock is not UNCERTAIN for the requested failed run; recovery will not take over another run.",
        )
    else:
        check(
            "failed_run_lock",
            "verified",
            "The scope lock is UNCERTAIN for the requested failed run.",
        )

    # Confirm collection ledger identity before considering any application object.
    source_inventory = catalog.discover(source._db, source._config, "source")
    target_inventory = catalog.discover(target._db, target._config, "target")
    collection_checks = []
    for name, record in records.items():
        if name in {
            provenance.MARKER_ID,
            provenance.LOCK_ID,
            provenance.VIEW_LEDGER_ID,
            provenance.SECURITY_LEDGER_ID,
        }:
            continue
        if not provenance._valid_record(record, scope):
            collection_checks.append(
                {
                    "name": name,
                    "status": "conflict",
                    "reason": "Ownership record is malformed or out of scope.",
                }
            )
            continue
        if record.get("state") == provenance.UNCERTAIN:
            collection_checks.append(
                {
                    "name": name,
                    "status": "unverifiable",
                    "reason": "Collection ownership itself is UNCERTAIN.",
                }
            )
            continue
        target_item = target_inventory.get(name)
        source_item = source_inventory.get(record.get("source_name"))
        if record.get("state") == provenance.REMOVED and target_item is not None:
            collection_checks.append(
                {
                    "name": name,
                    "status": "conflict",
                    "reason": "A collection marked REMOVED reappeared; recovery will not adopt it.",
                }
            )
            continue
        if record.get("state") == provenance.PENDING_CREATE:
            if target_item is not None:
                collection_checks.append(
                    {
                        "name": name,
                        "status": "conflict",
                        "reason": "A collection exists for a pending creation with no recorded target UUID.",
                    }
                )
                continue
        elif target_item is not None and (
            target_item.kind != "ordinary"
            or provenance._uuid(target_item) != record.get("target_uuid")
        ):
            collection_checks.append(
                {
                    "name": name,
                    "status": "conflict",
                    "reason": "TARGET collection type or UUID differs from the ownership record.",
                }
            )
            continue
        if source_item is not None and provenance._uuid(source_item) != record.get("source_uuid"):
            collection_checks.append(
                {
                    "name": name,
                    "status": "conflict",
                    "reason": "SOURCE collection UUID differs from the ownership record.",
                }
            )
            continue
        collection_checks.append(
            {
                "name": name,
                "status": "verified",
                "reason": "SOURCE/TARGET collection UUID evidence is consistent.",
            }
        )
    collection_conflicts = [item for item in collection_checks if item["status"] != "verified"]
    check(
        "collections_and_uuids",
        "conflict"
        if any(item["status"] == "conflict" for item in collection_conflicts)
        else "unverifiable"
        if collection_conflicts
        else "verified",
        (
            "One or more collection ownership records cannot be reconciled; see collection_checks."
            if collection_conflicts
            else "All managed collection records match the current pair scope and available UUID evidence."
        ),
    )

    metadata_conflicts = []
    collection_plan = {}
    managed_names = {
        name
        for name in records
        if name
        not in {
            provenance.MARKER_ID,
            provenance.LOCK_ID,
            provenance.VIEW_LEDGER_ID,
            provenance.SECURITY_LEDGER_ID,
        }
    }
    # Catalog discovery intentionally includes framework collections so their
    # UUIDs remain available to identity/ownership validation. Application
    # metadata planning must use the same internal-namespace exclusion as
    # normal FULL object discovery; identity.verify_pair above already checks
    # the registered identity collections and ownership ledger UUID.
    source_application_inventory = {
        name: item
        for name, item in source_inventory.items()
        if name not in catalog.INTERNAL_COLLECTIONS
    }
    target_application_inventory = {
        name: item
        for name, item in target_inventory.items()
        if name not in catalog.INTERNAL_COLLECTIONS
    }
    for name, source_item in source_application_inventory.items():
        if source_item.kind != "ordinary":
            continue
        target_item = target_inventory.get(name)
        ownership_record = records.get(name)
        if ownership_record is None and target_item is not None:
            metadata_conflicts.append(
                f"SOURCE collection {name!r} collides with an unowned TARGET object."
            )
            collection_plan[name] = "conflict"
            continue
        collection_plan[name] = (
            "clear_and_reload" if target_item is not None else "recreate_managed"
        )
        try:
            metadata.build_metadata_plan(
                source_item,
                target_item,
                ownership_record,
                target_is_new=target_item is None,
            )
        except CheckFailed as exc:
            metadata_conflicts.append(str(exc))
    for name in target_application_inventory:
        if name not in source_application_inventory and name not in managed_names:
            collection_plan[name] = "independent"
        elif name in managed_names and name not in source_application_inventory:
            collection_plan[name] = "remove_obsolete"
    check(
        "indexes_validators_and_collection_options",
        "conflict" if metadata_conflicts else "verified",
        "; ".join(metadata_conflicts)
        if metadata_conflicts
        else "Read-only metadata planning found no ownership conflict; FULL will rerun metadata preflight before writes.",
    )

    view_ledger = records.get(provenance.VIEW_LEDGER_ID)
    if (
        not isinstance(view_ledger, dict)
        or view_ledger.get("schema_version") != 3
        or view_ledger.get("scope") != scope
        or not isinstance(view_ledger.get("managed_views"), dict)
    ):
        check(
            "views",
            "unverifiable",
            "View ownership ledger is missing, malformed, or scoped to another pair.",
        )
    else:
        try:
            views.plan_views(
                source_application_inventory,
                target_application_inventory,
                view_ledger,
                collection_plan,
            )
        except CheckFailed as exc:
            check("views", "conflict", str(exc))
        else:
            check(
                "views",
                "verified",
                "Read-only view planning verified recorded definitions and dependencies; FULL will rerun view preflight before writes.",
            )

    security_ledger = records.get(provenance.SECURITY_LEDGER_ID)
    security_ops = []
    principal_evidence = None
    security_journal = None
    historical_security_snapshot_available = False
    if (
        isinstance(security_ledger, dict)
        and security_ledger.get("schema_version") == 1
        and security_ledger.get("scope") == scope
        and isinstance(security_ledger.get("managed_users"), dict)
        and isinstance(security_ledger.get("managed_roles"), dict)
    ):
        security_journal = security_ledger.get("operations")
        if isinstance(security_journal, list):
            security_ops = [
                item
                for item in security_journal
                if isinstance(item, dict) and item.get("run_id") == failed_run_id
            ]
    if security_ops:
        baseline = (security_ledger.get("recovery_baselines") or {}).get(failed_run_id)
        if not _valid_security_baseline(baseline, scope, failed_run_id):
            check(
                "security_independent_snapshot",
                "unverifiable",
                "No durable pre-sync independent-principal snapshot exists for this run; current definitions cannot prove historical equality.",
            )
        else:
            historical_security_snapshot_available = True
            users, roles = security._all_target_principals(target)
            principal_evidence = {"users": users, "roles": roles}
            if not baseline["global_inventory"]:
                users = [item for item in users if item.get("db") == baseline["target_database"]]
                roles = [item for item in roles if item.get("db") == baseline["target_database"]]
            observed = security._principal_fingerprints(
                users, roles, baseline["excluded_users"], baseline["excluded_roles"]
            )
            if observed != baseline["fingerprints"]:
                check(
                    "security_independent_snapshot",
                    "conflict",
                    "Independent TARGET users, roles, grants, or memberships differ from the durable pre-sync snapshot.",
                )
            else:
                check(
                    "security_independent_snapshot",
                    "verified",
                    "Independent TARGET principal fingerprints match the durable pre-sync snapshot.",
                )
            check(
                "security_ledger",
                "verified",
                "Security journal is present; normal FULL preflight must revalidate managed identities and definitions before retry.",
            )
            users_by_key = {
                security._key(item.get("db", ""), item.get("user", "")): item for item in users
            }
            roles_by_key = {
                security._key(item.get("db", ""), item.get("role", "")): item for item in roles
            }
            latest_operations = {}
            for item in security_journal:
                latest_operations[item["object"]] = item
            managed_conflicts = []
            for key, entry in security_ledger.get("managed_users", {}).items():
                if not isinstance(entry, dict):
                    managed_conflicts.append(f"Managed user record {key!r} is malformed.")
                    continue
                user = users_by_key.get(key)
                deleted = entry.get("deletion_state") == "DELETED"
                if deleted and user is not None:
                    managed_conflicts.append(f"Deleted managed user {key!r} reappeared.")
                elif user is None and not deleted:
                    latest = latest_operations.get(key, {})
                    if (
                        latest.get("operation") != "dropUser"
                        or latest.get("state") not in {"PENDING", "UNCERTAIN", "APPLIED"}
                        or entry.get("user_id") is None
                        or not entry.get("token")
                    ):
                        managed_conflicts.append(
                            f"Managed user {key!r} is absent without conclusive deletion evidence."
                        )
                elif not deleted and (
                    entry.get("user_id") is None
                    or user.get("userId") != entry.get("user_id")
                    or (user.get("customData") or {}).get(security._OWNER_FIELD)
                    != entry.get("token")
                ):
                    managed_conflicts.append(
                        f"Managed user {key!r} identity evidence does not match."
                    )
            for key, entry in security_ledger.get("managed_roles", {}).items():
                if not isinstance(entry, dict):
                    managed_conflicts.append(f"Managed role record {key!r} is malformed.")
                    continue
                role = roles_by_key.get(key)
                deleted = entry.get("deletion_state") == "DELETED"
                if deleted and role is not None:
                    managed_conflicts.append(f"Deleted managed role {key!r} reappeared.")
                elif not deleted:
                    expected = entry.get("target_definition")
                    if not isinstance(expected, dict):
                        managed_conflicts.append(
                            f"Managed role {key!r} lacks verifiable ownership or definition evidence."
                        )
                        continue
                    if role is None:
                        latest = latest_operations.get(key, {})
                        if latest.get("operation") == "dropRole" and latest.get("state") in {
                            "PENDING",
                            "UNCERTAIN",
                            "APPLIED",
                        }:
                            continue
                        managed_conflicts.append(
                            f"Managed role {key!r} is absent without conclusive deletion evidence."
                        )
                        continue
                    target_database = target._config["database"]
                    observed_role = {
                        "privileges": security._privileges(
                            role.get("privileges", []), target_database, target_database
                        ),
                        "roles": sorted(role.get("roles", []), key=repr),
                        "authenticationRestrictions": security._restrictions(
                            role.get("authenticationRestrictions", [])
                        ),
                    }
                    if observed_role != expected:
                        managed_conflicts.append(
                            f"Managed role {key!r} differs from its recorded definition."
                        )
            check(
                "managed_security_objects",
                "conflict" if managed_conflicts else "verified",
                "; ".join(managed_conflicts)
                if managed_conflicts
                else "Managed user identity markers and role definitions match the ownership ledger.",
            )
    elif security_ledger is None:
        check("security_ledger", "verified", "No security ownership ledger is present.")
    elif (
        security_ledger.get("schema_version") != 1
        or security_ledger.get("scope") != scope
        or not isinstance(security_ledger.get("managed_users"), dict)
        or not isinstance(security_ledger.get("managed_roles"), dict)
    ):
        check(
            "security_ledger",
            "unverifiable",
            "Security ownership ledger is malformed or out of scope.",
        )
    else:
        check(
            "security_ledger",
            "verified",
            "Security ownership ledger is structurally valid; normal FULL preflight must revalidate current definitions.",
        )

    # PENDING followed by APPLIED is an acknowledged operation history, not an
    # unresolved outcome. Other pending states are left to the domain preflight
    # which can compare the actual before/after definitions without mutation.
    if (security_ledger is not None and not isinstance(security_journal, list)) or (
        isinstance(security_journal, list)
        and any(
            not isinstance(item, dict)
            or not isinstance(item.get("object"), str)
            or not isinstance(item.get("operation"), str)
            or not isinstance(item.get("run_id"), str)
            or item.get("state") not in {"PENDING", "APPLIED", "FAILED", "UNCERTAIN"}
            for item in security_journal
        )
    ):
        check(
            "operation_journal",
            "unverifiable",
            "Security operation journal contains unsupported or malformed states.",
        )
    else:
        check(
            "operation_journal",
            "verified",
            "Run-scoped journal entries are structurally valid; normal FULL preflight performs operation-specific reconciliation.",
        )

    check(
        "migration_process_and_change_freeze",
        "operator_confirmation_required",
        "MongoDB cannot prove that an external migration process is stopped; apply requires the operator to confirm it and freeze competing migration, DDL, data and security changes.",
    )

    lock_evidence = {
        "_id": lock.get("_id") if isinstance(lock, dict) else None,
        "scope": scope,
        "state": lock.get("state") if isinstance(lock, dict) else None,
        "run_id": lock.get("run_id") if isinstance(lock, dict) else None,
        "updated_at": lock.get("updated_at") if isinstance(lock, dict) else None,
        "collection_checks": collection_checks,
        "checks": checks,
        "blockers": blockers,
        "source_inventory_digest": _digest(
            {name: item.definition for name, item in source_inventory.items()}
        ),
        "target_inventory_digest": _digest(
            {name: item.definition for name, item in target_inventory.items()}
        ),
        "ownership_ledger_digest": _digest({str(key): value for key, value in records.items()}),
        "principal_catalog_digest": _digest(principal_evidence)
        if principal_evidence is not None
        else None,
    }
    plan_digest = _digest(lock_evidence)
    status = "recoverable" if not blockers else "blocked"
    return {
        "schema_version": RECOVERY_SCHEMA_VERSION,
        "status": status,
        "failed_run_id": failed_run_id,
        "target_database": target._config["database"],
        "checks": checks,
        "collection_checks": collection_checks,
        "blockers": blockers,
        "plan_digest": plan_digest,
        "actions": (
            ["Explicitly approve release of this UNCERTAIN lock, then rerun normal FULL preflight."]
            if status == "recoverable"
            else []
        ),
        "operator_confirmation_required": status == "recoverable",
        "historical_security_snapshot_available": historical_security_snapshot_available,
    }


def apply_recovery(
    source, target, failed_run_id, *, plan_digest, operator, confirmation, previous_process_stopped
):
    """Release only a freshly revalidated UNCERTAIN lock using a CAS update."""
    if not isinstance(operator, str) or not operator.strip():
        raise CheckFailed("Recovery application requires a named operator confirmation.")
    if previous_process_stopped is not True:
        raise CheckFailed("Operator must confirm the previous migration process has stopped.")
    if confirmation != f"RECOVER:{failed_run_id}":
        raise CheckFailed("Recovery approval must exactly match RECOVER:<failed-run-id>.")

    report = inspect_recovery(source, target, failed_run_id)
    if report["status"] == "already_recovered":
        if report.get("plan_digest") != plan_digest:
            raise CheckFailed(
                "Recovery plan digest differs from the already applied recovery record."
            )
        return report
    if report["status"] != "recoverable":
        raise CheckFailed(
            "MongoDB recovery is blocked: "
            + "; ".join(item["reason"] for item in report["blockers"])
        )
    if report["plan_digest"] != plan_digest:
        raise CheckFailed(
            "MongoDB recovery plan is stale; inspect again and review the new evidence."
        )

    coll = provenance._collection(target._db)
    lock = coll.find_one({"_id": provenance.LOCK_ID})
    latest_report = inspect_recovery(source, target, failed_run_id)
    if latest_report.get("status") != "recoverable":
        raise CheckFailed(
            "MongoDB recovery evidence changed or became unverifiable immediately before lock transition."
        )
    if latest_report.get("plan_digest") != plan_digest:
        raise CheckFailed(
            "MongoDB recovery plan is stale; inspect again and review the new evidence."
        )
    now = datetime.now(UTC)
    recovery_record = {
        "schema_version": RECOVERY_SCHEMA_VERSION,
        "previous_run_id": failed_run_id,
        "plan_digest": plan_digest,
        "operator": operator.strip(),
        "confirmed_previous_process_stopped": True,
        "approved_at": now,
    }
    result = coll.find_one_and_update(
        {
            "_id": provenance.LOCK_ID,
            "scope": target._ownership_scope,
            "state": "UNCERTAIN",
            "run_id": failed_run_id,
            "updated_at": lock.get("updated_at") if isinstance(lock, dict) else None,
        },
        {
            "$set": {"state": "RELEASED", "updated_at": now},
            "$push": {"recovery_history": recovery_record},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not isinstance(result, dict) or result.get("state") != "RELEASED":
        raise CheckFailed("Recovery lock changed concurrently; no lock transition was applied.")
    audit_log(
        "mongodb_recovery_apply",
        "approved",
        {
            "failed_run_id": failed_run_id,
            "operator": operator.strip(),
            "plan_digest": plan_digest,
            "lock_transition": "UNCERTAIN_TO_RELEASED",
        },
    )
    report["status"] = "recovered"
    report["actions"] = [
        "Run normal FULL migration; ownership and object preflight will run again before data changes."
    ]
    report["recovery"] = {
        "operator": operator.strip(),
        "approved_at": now.isoformat(),
        "lock_transition": "UNCERTAIN_TO_RELEASED",
    }
    return report
