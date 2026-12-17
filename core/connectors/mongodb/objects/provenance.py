"""Durable ownership journal for ordinary MongoDB target collections.

The journal is intentionally conservative: a pending creation is never proof that
the collection was created by this process after an interruption.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from core.connectors.mongodb.objects.catalog import (
    FRAMEWORK_RESERVED_COLLECTION,
    INTERNAL_COLLECTIONS,
    collection_name,
)
from core.connectors.mongodb.preflight import CheckFailed, operation

METADATA_COLLECTION = FRAMEWORK_RESERVED_COLLECTION
METADATA_SCHEMA_VERSION = 1
OWNERSHIP_RECORD_SCHEMA_VERSION = 2
MARKER_ID = "__schema__"
LOCK_ID = "__scope_lock__"
VIEW_LEDGER_ID = ObjectId("000000000000000000000009")
SECURITY_LEDGER_ID = "__security_ledger__"
ACTIVE = "ACTIVE"
PENDING_CREATE = "PENDING_CREATE"
PENDING_CLEAR = "PENDING_CLEAR"
PENDING_LOAD = "PENDING_LOAD"
PENDING_DROP = "PENDING_DROP"
FAILED = "FAILED"
REMOVED = "REMOVED"
UNCERTAIN = "UNCERTAIN"


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid(item: Any) -> Any:
    value = item.definition.get("info", {}).get("uuid") if item else None
    return value


def _scope_identity(
    hellos: dict[str, dict[str, Any]],
    endpoints: dict[str, Any],
    source_inventory: dict[str, Any],
    target_inventory: dict[str, Any],
    objects: list[str],
    previous_scope: dict[str, Any] | None = None,
    ownership_records: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Use replica-set IDs or persistent MongoDB collection UUID anchors."""
    scope: dict[str, Any] = {}
    for role in ("source", "target"):
        hello = hellos[role]
        config = endpoints[role]._config
        replica_id = getattr(endpoints[role], "_ownership_replica_set_id", None)
        previous_role = previous_scope.get(role, {}) if isinstance(previous_scope, dict) else {}
        if not isinstance(previous_role, dict):
            raise CheckFailed(
                "Ownership metadata scope is malformed or ambiguous; refusing reconciliation."
            )
        previous_deployment = previous_role.get("deployment", {})
        if not isinstance(previous_deployment, dict):
            raise CheckFailed(
                "Ownership metadata deployment identity is malformed; refusing reconciliation."
            )
        if "process_id" in previous_deployment:
            raise CheckFailed(
                "Legacy standalone ownership metadata is scoped by transient process IDs and cannot be "
                "reconciled safely. Its history was preserved; review or explicitly re-register ownership "
                "before retrying."
            )
        if hello.get("setName") and isinstance(replica_id, ObjectId):
            identity = {"topology": "replica_set", "replica_set_id": str(replica_id)}
        else:
            if role == "source":
                anchor_name = previous_deployment.get("anchor_collection")
                if anchor_name is None:
                    anchor_name = next(
                        (
                            name
                            for name in sorted(objects)
                            if isinstance(
                                _uuid(source_inventory.get(name)), (bytes, bytearray, memoryview)
                            )
                        ),
                        None,
                    )
                anchor_item = source_inventory.get(anchor_name) if anchor_name else None
                anchor_uuid = _uuid(anchor_item)
                expected_uuid = previous_deployment.get("anchor_uuid")
                anchor_matches = (
                    anchor_name
                    and isinstance(anchor_uuid, (bytes, bytearray, memoryview))
                    and (expected_uuid is None or expected_uuid == anchor_uuid)
                )
                alternate_anchor_matches = any(
                    name not in {MARKER_ID, LOCK_ID, VIEW_LEDGER_ID}
                    and isinstance(record.get("source_name"), str)
                    and isinstance(record.get("source_uuid"), (bytes, bytearray, memoryview))
                    and _uuid(source_inventory.get(record["source_name"])) == record["source_uuid"]
                    for name, record in (ownership_records or {}).items()
                )
                if not anchor_matches and not alternate_anchor_matches:
                    raise CheckFailed(
                        "Standalone SOURCE identity anchor is missing or changed and no previously managed "
                        "SOURCE collection UUID remains to establish continuity. No target deletion or reload "
                        "will be performed; restore the anchor or review the SOURCE replacement manually."
                    )
                identity = {
                    "topology": "standalone",
                    "anchor_collection": previous_deployment.get("anchor_collection", anchor_name),
                    "anchor_uuid": previous_deployment.get("anchor_uuid", anchor_uuid),
                }
            else:
                metadata_uuid = _uuid(target_inventory.get(METADATA_COLLECTION))
                if metadata_uuid is None:
                    if previous_deployment:
                        raise CheckFailed(
                            "Standalone TARGET ownership collection is missing; its durable database identity "
                            "cannot be verified. Existing target objects remain unmodified."
                        )
                    # The target ledger is created only after read-only preflight.
                    # initialize() replaces this sentinel with that collection's UUID.
                    identity = {"topology": "standalone", "ownership_collection_uuid": None}
                else:
                    if not isinstance(metadata_uuid, (bytes, bytearray, memoryview)):
                        raise CheckFailed(
                            "Standalone TARGET ownership collection UUID is malformed."
                        )
                    identity = {
                        "topology": "standalone",
                        "ownership_collection_uuid": metadata_uuid,
                    }
        scope[role] = {"database": config["database"], "deployment": identity}
    return scope


def _collection(db):
    """Use acknowledged majority writes and primary reads for durable journal state."""
    return db.get_collection(
        METADATA_COLLECTION,
        write_concern=WriteConcern(w="majority", j=True),
        read_concern=ReadConcern("majority"),
    )


def _records(coll) -> dict[str, dict[str, Any]]:
    rows = list(coll.find({}))
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or not (
            isinstance(row.get("_id"), str) or row.get("_id") == VIEW_LEDGER_ID
        ):
            raise CheckFailed(
                "Ownership metadata contains a malformed record; refusing reconciliation."
            )
        if row["_id"] in by_id:
            raise CheckFailed(
                "Ownership metadata contains duplicate identifiers; refusing reconciliation."
            )
        by_id[row["_id"]] = row
    marker = by_id.get(MARKER_ID)
    if not marker:
        raise CheckFailed(
            f"Reserved collection {METADATA_COLLECTION} exists without a valid ownership marker; refusing to replace it."
        )
    if marker.get("schema_version") != METADATA_SCHEMA_VERSION:
        raise CheckFailed(
            "Ownership metadata schema version is unsupported; refusing reconciliation."
        )
    if set(marker) not in (
        {"_id", "schema_version", "scope", "created_at"},
        {"_id", "schema_version", "scope", "created_at", "identity_binding"},
    ) or not isinstance(marker.get("created_at"), datetime):
        raise CheckFailed("Ownership metadata marker is malformed; refusing reconciliation.")
    marker_scope = marker.get("scope")
    if (
        not isinstance(marker_scope, dict)
        or set(marker_scope) != {"source", "target"}
        or any(
            not isinstance(marker_scope.get(role), dict)
            or not isinstance(marker_scope[role].get("database"), str)
            or not isinstance(marker_scope[role].get("deployment"), dict)
            for role in ("source", "target")
        )
    ):
        raise CheckFailed(
            "Ownership metadata scope is malformed or ambiguous; refusing reconciliation."
        )
    lock = by_id.get(LOCK_ID)
    if lock is not None:
        base_fields = {"_id", "scope", "state", "run_id", "updated_at"}
        lock_fields = set(lock)
        history = lock.get("recovery_history", [])
        valid_history = isinstance(history, list) and all(
            isinstance(item, dict)
            and set(item)
            == {
                "schema_version",
                "previous_run_id",
                "plan_digest",
                "operator",
                "confirmed_previous_process_stopped",
                "approved_at",
            }
            and item.get("schema_version") == 1
            and isinstance(item.get("previous_run_id"), str)
            and bool(item.get("previous_run_id"))
            and isinstance(item.get("plan_digest"), str)
            and re.fullmatch(r"[0-9a-f]{64}", item["plan_digest"]) is not None
            and isinstance(item.get("operator"), str)
            and bool(item.get("operator").strip())
            and item.get("confirmed_previous_process_stopped") is True
            and isinstance(item.get("approved_at"), datetime)
            for item in history
        )
        if (
            lock_fields not in (base_fields, base_fields | {"recovery_history"})
            or lock.get("scope") != marker_scope
            or lock.get("state") not in {"ACTIVE", "RELEASED", "UNCERTAIN"}
            or not isinstance(lock.get("run_id"), str)
            or not lock.get("run_id")
            or not isinstance(lock.get("updated_at"), datetime)
            or not valid_history
        ):
            raise CheckFailed("Ownership migration lock is malformed; refusing reconciliation.")
    record_fields_v1 = {
        "_id",
        "schema_version",
        "scope",
        "source_name",
        "target_name",
        "object_type",
        "source_uuid",
        "target_uuid",
        "run_id",
        "state",
        "updated_at",
    }
    view_ledger = by_id.get(VIEW_LEDGER_ID)
    if view_ledger is not None and (
        set(view_ledger)
        != {
            "_id",
            "schema_version",
            "scope",
            "object_type",
            "managed_views",
            "run_id",
            "updated_at",
        }
        or view_ledger.get("schema_version") != 3
        or view_ledger.get("object_type") != "view_ledger"
        or not isinstance(view_ledger.get("managed_views"), dict)
        or not isinstance(view_ledger.get("run_id"), str)
        or not isinstance(view_ledger.get("updated_at"), datetime)
        or view_ledger.get("scope") != marker_scope
    ):
        raise CheckFailed(
            "MongoDB managed-view ledger is malformed or belongs to another ownership scope."
        )
    security_ledger = by_id.get(SECURITY_LEDGER_ID)
    if security_ledger is not None and (
        set(security_ledger)
        not in (
            {
                "_id",
                "schema_version",
                "scope",
                "managed_users",
                "managed_roles",
                "operations",
                "run_id",
                "updated_at",
            },
            {
                "_id",
                "schema_version",
                "scope",
                "managed_users",
                "managed_roles",
                "operations",
                "run_id",
                "updated_at",
                "recovery_baselines",
            },
        )
        or security_ledger.get("schema_version") != 1
        or not isinstance(security_ledger.get("managed_users"), dict)
        or not isinstance(security_ledger.get("managed_roles"), dict)
        or not isinstance(security_ledger.get("operations"), list)
        or (
            "recovery_baselines" in security_ledger
            and not isinstance(security_ledger.get("recovery_baselines"), dict)
        )
        or not isinstance(security_ledger.get("run_id"), str)
        or not isinstance(security_ledger.get("updated_at"), datetime)
        or security_ledger.get("scope") != marker_scope
        or any(
            not isinstance(item, dict) for item in security_ledger.get("managed_users", {}).values()
        )
        or any(
            not isinstance(item, dict) for item in security_ledger.get("managed_roles", {}).values()
        )
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("object"), str)
            or not isinstance(item.get("operation"), str)
            or item.get("state") not in {"PENDING", "APPLIED", "FAILED"}
            or not isinstance(item.get("run_id"), str)
            or not isinstance(item.get("updated_at"), datetime)
            for item in security_ledger.get("operations", [])
        )
    ):
        raise CheckFailed(
            "MongoDB security ownership ledger is malformed or belongs to another scope."
        )
    if security_ledger is not None:
        pending_operations = {
            (item["object"], item["operation"])
            for item in security_ledger["operations"]
            if item["state"] == "PENDING"
        }
        for key, item in security_ledger["managed_users"].items():
            if (
                not isinstance(key, str)
                or not isinstance(item.get("token"), str)
                or not item["token"]
                or not isinstance(item.get("source_db"), str)
                or not isinstance(item.get("source_user_id"), (str, bytes, bytearray, memoryview))
                or (
                    item.get("user_id") is not None
                    and not isinstance(item.get("user_id"), (str, bytes, bytearray, memoryview))
                )
                or not isinstance(item.get("managed_roles"), list)
                or any(
                    not isinstance(ref, dict)
                    or set(ref) != {"role", "db"}
                    or not isinstance(ref.get("role"), str)
                    or not isinstance(ref.get("db"), str)
                    for ref in item.get("managed_roles", [])
                )
                or (item.get("user_id") is None and (key, "createUser") not in pending_operations)
            ):
                raise CheckFailed(
                    f"MongoDB security ownership evidence for user {key!r} is incomplete or malformed."
                )
        for key, item in security_ledger["managed_roles"].items():
            complete = isinstance(item.get("source_definition"), dict) and isinstance(
                item.get("target_definition"), dict
            )
            pending_create = (key, "createRole") in pending_operations
            if (
                not isinstance(key, str)
                or not isinstance(item.get("source_db"), str)
                or not isinstance(item.get("source_role"), str)
                or not (complete or pending_create)
            ):
                raise CheckFailed(
                    f"MongoDB security ownership evidence for role {key!r} is incomplete or malformed."
                )
    if any(
        name not in {MARKER_ID, LOCK_ID, VIEW_LEDGER_ID, SECURITY_LEDGER_ID}
        and not (
            row.get("schema_version") == METADATA_SCHEMA_VERSION
            and set(row) == record_fields_v1
            or row.get("schema_version") == OWNERSHIP_RECORD_SCHEMA_VERSION
            and set(row) == record_fields_v1 | {"managed_metadata"}
        )
        for name, row in by_id.items()
    ):
        raise CheckFailed("Ownership metadata contains an unexpected or malformed record field.")
    return by_id


def validate_and_plan(
    target,
    source_inventory,
    target_inventory,
    objects,
    hellos,
    *,
    source_engine="mongodb",
    target_engine="mongodb",
    require_registration=False,
):
    """Read-only ownership preflight. Returns the verified scope and proposed states."""
    target_db = target._db
    endpoint_roles = {"target": target}
    if source_engine == "mongodb":
        endpoint_roles["source"] = target._ownership_source
    else:
        raise CheckFailed(
            "Reliable source deployment identity is unavailable for MongoDB ownership tracking; use a MongoDB SOURCE or an explicitly supported identity provider."
        )
    registered_scope = None
    if require_registration:
        from core.connectors.mongodb.objects.identity import verify_pair

        registered_scope = verify_pair(target._ownership_source, target)
    existing = target_inventory.get(METADATA_COLLECTION)
    if existing is not None and existing.kind != "ordinary":
        raise CheckFailed(
            f"Reserved ownership collection {METADATA_COLLECTION} has type {existing.kind}; refusing to use it."
        )
    with operation(
        target._config,
        "target",
        "Ownership preflight",
        "read ownership metadata",
        METADATA_COLLECTION,
        preflight=True,
    ):
        if existing is None:
            scope = _scope_identity(
                hellos, endpoint_roles, source_inventory, target_inventory, objects
            )
            # If the ordinary application source uses the reserved identifier, it
            # is a name collision and must not be hidden as internal framework data.
            if METADATA_COLLECTION in objects:
                raise CheckFailed(
                    "Source collection conflicts with the framework-reserved ownership name."
                )
            planned = {}
            for name in objects:
                if target_inventory.get(name) is not None:
                    raise CheckFailed(
                        f"Existing TARGET collection {name!r} has no verified migration ownership record; same-name conflict."
                    )
                planned[name] = "eligible_create"
            for name, item in target_inventory.items():
                if name != METADATA_COLLECTION and name not in objects and item.kind != "system":
                    planned[name] = "independent"
            return {"scope": scope, "records": None, "new": True, "plan": planned}
        if METADATA_COLLECTION in objects:
            raise CheckFailed(
                "Source collection conflicts with the framework-reserved ownership name."
            )
        records = _records(_collection(target_db))
        scope = (
            registered_scope
            if registered_scope is not None
            else _scope_identity(
                hellos,
                endpoint_roles,
                source_inventory,
                target_inventory,
                objects,
                records[MARKER_ID].get("scope"),
                records,
            )
        )
        if records[MARKER_ID].get("scope") != scope:
            raise CheckFailed(
                "Ownership metadata SOURCE/TARGET scope differs from this migration; refusing reconciliation."
            )
        lock = records.get(LOCK_ID)
        if not lock or not isinstance(lock.get("state"), str):
            raise CheckFailed(
                "Ownership migration lock is missing or malformed; refusing reconciliation."
            )
        if not isinstance(lock.get("run_id"), str) or not lock.get("run_id"):
            raise CheckFailed(
                "Ownership migration lock has no valid run identity; refusing reconciliation."
            )
        if lock.get("state") in {"ACTIVE", "UNCERTAIN"}:
            raise CheckFailed(
                "An active or uncertain migration ownership lock exists; inspect the previous run before retrying."
            )
        if lock.get("state") != "RELEASED":
            raise CheckFailed(
                "Ownership migration lock has an unsupported state; refusing reconciliation."
            )
        if lock.get("scope") != scope:
            raise CheckFailed(
                "Ownership lock SOURCE/TARGET scope differs; refusing reconciliation."
            )

        planned = {}
        source_names = set(objects)
        managed_names = set()
        for name, record in records.items():
            if name in {MARKER_ID, LOCK_ID, VIEW_LEDGER_ID, SECURITY_LEDGER_ID}:
                continue
            if not _valid_record(record, scope):
                raise CheckFailed(
                    f"Ownership record for {name!r} is malformed or belongs to another scope."
                )
            managed_names.add(name)
            actual = target_inventory.get(name)
            state = record["state"]
            if state == UNCERTAIN:
                raise CheckFailed(
                    f"Collection {name!r} has uncertain ownership state; refusing reconciliation."
                )
            if state == PENDING_CREATE:
                if actual is not None:
                    raise CheckFailed(
                        f"Collection {name!r} exists with interrupted ownership state; a pending record does not prove ownership."
                    )
                planned[name] = (
                    "pending_create_retry" if name in source_names else "pending_create_orphan"
                )
                continue
            if state == REMOVED:
                if actual is not None:
                    raise CheckFailed(
                        f"Previously removed managed collection {name!r} reappeared without a new ownership intent; refusing takeover."
                    )
                planned[name] = "recreate_managed" if name in source_names else "already_removed"
                continue
            if actual is not None and (
                actual.kind != "ordinary" or _uuid(actual) != record.get("target_uuid")
            ):
                raise CheckFailed(
                    f"Managed collection {name!r} UUID/type differs from its ownership record."
                )
            if name in source_names:
                source_item = source_inventory.get(record.get("source_name"))
                source_uuid = _uuid(source_item)
                if not isinstance(source_uuid, (bytes, bytearray, memoryview)):
                    raise CheckFailed(
                        f"Current SOURCE collection identity for {record.get('source_name')!r} is unavailable; "
                        "ownership cannot be reconciled safely."
                    )
                if record.get("source_uuid") != source_uuid:
                    raise CheckFailed(
                        f"SOURCE collection {record.get('source_name')!r} UUID differs from its ownership record; "
                        "the SOURCE collection or database may have been replaced."
                    )
            if state in {PENDING_CLEAR, PENDING_LOAD, PENDING_DROP, FAILED}:
                if actual is None:
                    if state == PENDING_DROP and name not in source_names:
                        planned[name] = "obsolete_already_absent"
                    elif name in source_names:
                        planned[name] = "missing_managed"
                    else:
                        planned[name] = "obsolete_already_absent"
                else:
                    planned[name] = (
                        "clear_and_reload" if name in source_names else "remove_obsolete"
                    )
                continue
            if state != ACTIVE:
                raise CheckFailed(f"Collection {name!r} has unsupported ownership state {state!r}.")
            if actual is None:
                planned[name] = (
                    "missing_managed" if name in source_names else "obsolete_already_absent"
                )
            else:
                planned[name] = "clear_and_reload" if name in source_names else "remove_obsolete"
        for name in objects:
            if name == METADATA_COLLECTION:
                raise CheckFailed(
                    "Source collection conflicts with the framework-reserved ownership name."
                )
            actual = target_inventory.get(name)
            if name in managed_names:
                if actual is None and planned.get(name) not in {
                    "pending_create_retry",
                    "recreate_managed",
                    "missing_managed",
                }:
                    planned[name] = "missing_managed"
                continue
            if actual is not None:
                raise CheckFailed(
                    f"Existing TARGET collection {name!r} has no verified migration ownership record; same-name conflict."
                )
            planned[name] = "eligible_create"
        for name in managed_names - source_names:
            if planned.get(name) not in {"already_removed", "pending_create_orphan"}:
                planned.setdefault(name, "obsolete_already_absent")
        for name, item in target_inventory.items():
            if (
                name not in INTERNAL_COLLECTIONS
                and name not in managed_names
                and name not in source_names
                and item.kind != "system"
            ):
                planned[name] = "independent"
        return {"scope": scope, "records": records, "new": False, "plan": planned}


def _valid_record(record, scope):
    valid = (
        record.get("source_name") not in INTERNAL_COLLECTIONS
        and record.get("target_name") not in INTERNAL_COLLECTIONS
        and record.get("schema_version")
        in {METADATA_SCHEMA_VERSION, OWNERSHIP_RECORD_SCHEMA_VERSION}
        and isinstance(record.get("source_name"), str)
        and bool(record.get("source_name"))
        and isinstance(record.get("target_name"), str)
        and record.get("_id") == record.get("target_name")
        and record.get("object_type") == "collection"
        and isinstance(record.get("run_id"), str)
        and bool(record.get("run_id"))
        and record.get("scope") == scope
        and record.get("state")
        in {
            ACTIVE,
            PENDING_CREATE,
            PENDING_CLEAR,
            PENDING_LOAD,
            PENDING_DROP,
            FAILED,
            REMOVED,
            UNCERTAIN,
        }
        and isinstance(record.get("updated_at"), datetime)
        and (
            record.get("schema_version") == METADATA_SCHEMA_VERSION
            and "managed_metadata" not in record
            or (
                record.get("schema_version") == OWNERSHIP_RECORD_SCHEMA_VERSION
                and isinstance(record.get("managed_metadata"), dict)
                and isinstance(record["managed_metadata"].get("indexes"), dict)
                and isinstance(record["managed_metadata"].get("validator"), dict)
            )
        )
        and (
            record.get("source_uuid") is None
            or isinstance(record.get("source_uuid"), (bytes, bytearray, memoryview))
        )
        and (
            record.get("target_uuid") is None
            if record.get("state") == PENDING_CREATE
            else isinstance(record.get("target_uuid"), (bytes, bytearray, memoryview))
        )
    )
    if not valid:
        return False
    try:
        collection_name(record["source_name"])
        collection_name(record["target_name"])
    except CheckFailed:
        return False
    return True


def initialize(target, plan, run_id):
    """Create the metadata ledger only after all read-only checks have passed."""
    target_identity = plan["scope"]["target"]["deployment"]
    if (
        target_identity.get("topology") == "standalone"
        and target_identity.get("ownership_collection_uuid") is None
    ):
        rows = list(target._db.list_collections(filter={"name": METADATA_COLLECTION}))
        metadata_uuid = rows[0].get("info", {}).get("uuid") if len(rows) == 1 else None
        if not isinstance(metadata_uuid, (bytes, bytearray, memoryview)):
            raise CheckFailed(
                "Standalone TARGET ownership collection UUID could not be verified after creation; "
                "the migration will not write application collections."
            )
        target_identity["ownership_collection_uuid"] = metadata_uuid
        target._ownership_scope = plan["scope"]
    coll = _collection(target._db)
    try:
        coll.insert_one(
            {
                "_id": MARKER_ID,
                "schema_version": METADATA_SCHEMA_VERSION,
                "scope": plan["scope"],
                "created_at": _now(),
            }
        )
        view_ledger = {
            "_id": VIEW_LEDGER_ID,
            "schema_version": 3,
            "scope": plan["scope"],
            "object_type": "view_ledger",
            "managed_views": {},
            "run_id": run_id,
            "updated_at": _now(),
        }
        coll.insert_one(view_ledger)
    except DuplicateKeyError:
        raise CheckFailed(
            "Ownership metadata appeared concurrently; retry after inspecting the target."
        ) from None
    plan["records"] = {VIEW_LEDGER_ID: view_ledger}
    # If this insert fails, the marker-without-lock state is deliberately
    # rejected by later preflight rather than repaired automatically.
    coll.insert_one(
        {
            "_id": LOCK_ID,
            "scope": plan["scope"],
            "state": "ACTIVE",
            "run_id": run_id,
            "updated_at": _now(),
        }
    )


def acquire_lock(target, run_id):
    coll = _collection(target._db)
    result = coll.update_one(
        {"_id": LOCK_ID, "scope": target._ownership_scope, "state": "RELEASED"},
        {"$set": {"state": "ACTIVE", "run_id": run_id, "updated_at": _now()}},
    )
    if result.modified_count != 1:
        raise CheckFailed(
            "Could not conditionally acquire the ownership lock; another or uncertain migration may be active."
        )


def upgrade_metadata_records(target):
    """Add empty Task 8 ownership evidence without adopting existing target metadata."""
    records = target._ownership_plan.get("records") or {}
    coll = _collection(target._db)
    active_run_id = getattr(target, "_ownership_run_id", None)
    if not active_run_id:
        active_run_id = (records.get(LOCK_ID) or {}).get("run_id")
    if not isinstance(active_run_id, str) or not active_run_id:
        raise CheckFailed(
            "Active migration run identity is unavailable for managed-view ledger setup."
        )
    for name, record in records.items():
        if (
            name in {MARKER_ID, LOCK_ID, VIEW_LEDGER_ID, SECURITY_LEDGER_ID}
            or record.get("schema_version") == OWNERSHIP_RECORD_SCHEMA_VERSION
        ):
            continue
        result = coll.update_one(
            {
                "_id": name,
                "scope": target._ownership_scope,
                "run_id": record.get("run_id"),
                "state": record.get("state"),
                "target_uuid": record.get("target_uuid"),
                "schema_version": METADATA_SCHEMA_VERSION,
            },
            {
                "$set": {
                    "schema_version": OWNERSHIP_RECORD_SCHEMA_VERSION,
                    "managed_metadata": {"indexes": {}, "validator": {}},
                }
            },
        )
        if result.modified_count != 1:
            raise CheckFailed(
                f"Could not safely upgrade ownership metadata for collection {name!r}; "
                "its history was retained and no collection data was cleared."
            )
        record.update(
            schema_version=OWNERSHIP_RECORD_SCHEMA_VERSION,
            managed_metadata={"indexes": {}, "validator": {}},
        )
    view_record = records.get(VIEW_LEDGER_ID)
    if view_record is None:
        view_record = {
            "_id": VIEW_LEDGER_ID,
            "schema_version": 3,
            "scope": target._ownership_scope,
            "object_type": "view_ledger",
            "managed_views": {},
            "run_id": active_run_id,
            "updated_at": _now(),
        }
        try:
            coll.insert_one(view_record)
        except DuplicateKeyError:
            raise CheckFailed(
                "A managed-view ledger appeared concurrently; refusing to overwrite it."
            ) from None
        records[VIEW_LEDGER_ID] = view_record
    else:
        result = coll.update_one(
            {
                "_id": VIEW_LEDGER_ID,
                "scope": target._ownership_scope,
                "schema_version": 3,
                "object_type": "view_ledger",
            },
            {"$set": {"run_id": active_run_id, "updated_at": _now()}},
        )
        if result.modified_count != 1:
            raise CheckFailed("Could not safely acquire the managed-view ledger for this run.")
        view_record["run_id"] = active_run_id
        view_record["updated_at"] = _now()


def set_managed_views(target, managed_views):
    records = target._ownership_plan.get("records") or {}
    record = records.get(VIEW_LEDGER_ID)
    if (
        not isinstance(record, dict)
        or record.get("scope") != target._ownership_scope
        or record.get("schema_version") != 3
        or record.get("object_type") != "view_ledger"
        or record.get("run_id") != target._ownership_run_id
        or not isinstance(managed_views, dict)
    ):
        raise CheckFailed("Managed-view ownership ledger is unavailable or malformed.")
    result = _collection(target._db).update_one(
        {
            "_id": VIEW_LEDGER_ID,
            "scope": target._ownership_scope,
            "schema_version": 3,
            "object_type": "view_ledger",
            "run_id": target._ownership_run_id,
        },
        {"$set": {"managed_views": managed_views, "updated_at": _now()}},
    )
    if result.modified_count != 1:
        raise CheckFailed(
            "Managed-view ownership ledger changed concurrently; refusing the view operation."
        )
    record["managed_views"] = managed_views
    record["updated_at"] = _now()


def set_managed_metadata(target, name, metadata):
    records = target._ownership_plan.get("records") or {}
    record = records.get(name)
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != OWNERSHIP_RECORD_SCHEMA_VERSION
    ):
        raise CheckFailed(f"Collection {name!r} has no versioned metadata ownership record.")
    result = _collection(target._db).update_one(
        {
            "_id": name,
            "scope": target._ownership_scope,
            "run_id": record.get("run_id"),
            "state": record.get("state"),
            "target_uuid": record.get("target_uuid"),
        },
        {"$set": {"managed_metadata": metadata, "updated_at": _now()}},
    )
    if result.modified_count != 1:
        raise CheckFailed(f"Metadata ownership record for {name!r} changed concurrently.")
    record["managed_metadata"] = metadata
    record["updated_at"] = _now()


def release_lock(target, run_id, *, uncertain=False):
    _collection(target._db).update_one(
        {"_id": LOCK_ID, "scope": target._ownership_scope, "run_id": run_id, "state": "ACTIVE"},
        {"$set": {"state": "UNCERTAIN" if uncertain else "RELEASED", "updated_at": _now()}},
    )


def set_operation_state(target, name, state, *, expected_states):
    """Conditionally persist a collection operation state under the active run lock."""
    records = target._ownership_plan.get("records") or {}
    record = records.get(name)
    if not isinstance(record, dict) or record.get("state") not in set(expected_states):
        raise CheckFailed(
            f"Ownership state for collection {name!r} changed before {state} could be recorded."
        )
    now = _now()
    result = _collection(target._db).update_one(
        {
            "_id": name,
            "scope": target._ownership_scope,
            "run_id": record.get("run_id"),
            "state": record.get("state"),
            "target_uuid": record.get("target_uuid"),
        },
        {"$set": {"state": state, "run_id": target._ownership_run_id, "updated_at": now}},
    )
    if result.modified_count != 1:
        raise CheckFailed(
            f"Ownership record for collection {name!r} changed concurrently; refusing {state}."
        )
    record.update(state=state, run_id=target._ownership_run_id, updated_at=now)


def mark_operation_failed(target, name, pending_state):
    """Record a failed attempt while preserving a UUID-verified retry path."""
    try:
        set_operation_state(target, name, FAILED, expected_states={pending_state})
    except Exception:  # noqa: BLE001 - retain the durable pending state if this update fails
        return


def register_created(
    target, source_name, target_name, source_uuid, run_id, *, creation_options=None
):
    """Journal intent before create; verify UUID before activation."""
    if source_name in INTERNAL_COLLECTIONS or target_name in INTERNAL_COLLECTIONS:
        raise CheckFailed("Internal metadata cannot be registered as an application collection.")
    collection_name(source_name)
    collection_name(target_name)
    coll = _collection(target._db)
    doc = {
        "_id": target_name,
        "schema_version": OWNERSHIP_RECORD_SCHEMA_VERSION,
        "scope": target._ownership_scope,
        "source_name": source_name,
        "target_name": target_name,
        "object_type": "collection",
        "source_uuid": source_uuid,
        "target_uuid": None,
        "run_id": run_id,
        "state": PENDING_CREATE,
        "managed_metadata": {"indexes": {}, "validator": {}},
        "updated_at": _now(),
    }
    plan_state = target._ownership_plan["plan"].get(target_name)
    retained_metadata = {"indexes": {}, "validator": {}}
    if plan_state in {"missing_managed", "pending_create_retry", "recreate_managed"}:
        record = target._ownership_plan["records"].get(target_name)
        retained_metadata = record.get("managed_metadata", retained_metadata)
        expected_state = (
            PENDING_CREATE
            if plan_state == "pending_create_retry"
            else REMOVED
            if plan_state == "recreate_managed"
            else ACTIVE
        )
        result = coll.update_one(
            {
                "_id": target_name,
                "scope": target._ownership_scope,
                "source_name": source_name,
                "target_name": target_name,
                "run_id": record.get("run_id"),
                "state": expected_state,
                "target_uuid": record.get("target_uuid"),
            },
            {
                "$set": {
                    "state": PENDING_CREATE,
                    "run_id": run_id,
                    "target_uuid": None,
                    "source_uuid": source_uuid,
                    "schema_version": OWNERSHIP_RECORD_SCHEMA_VERSION,
                    "managed_metadata": retained_metadata,
                    "updated_at": _now(),
                }
            },
        )
        if result.modified_count != 1:
            raise CheckFailed(
                f"Ownership record for {target_name!r} changed concurrently; refusing creation."
            )
    else:
        try:
            coll.insert_one(doc)
        except DuplicateKeyError:
            raise CheckFailed(
                f"Ownership intent for {target_name!r} already exists; refusing takeover."
            ) from None
    # Leave pending history intact if creation, UUID verification or activation
    # fails; another run must not claim an ambiguous object.
    target._db.create_collection(
        target_name,
        check_exists=False,
        **dict(creation_options or {}),
    )
    with operation(
        target._config,
        "target",
        "Ownership registration",
        "verify created collection UUID",
        target_name,
        peer_database=target._ownership_source._config.get("database"),
    ):
        rows = list(target._db.list_collections(filter={"name": target_name}))
        if len(rows) != 1:
            raise CheckFailed("Created collection identity could not be verified.")
        uuid = rows[0].get("info", {}).get("uuid")
        if not isinstance(uuid, (bytes, bytearray, memoryview)):
            raise CheckFailed("Target collection UUID evidence is missing after creation.")
    result = coll.update_one(
        {
            "_id": target_name,
            "scope": target._ownership_scope,
            "source_name": source_name,
            "target_name": target_name,
            "run_id": run_id,
            "state": PENDING_CREATE,
            "target_uuid": None,
        },
        {"$set": {"state": ACTIVE, "target_uuid": uuid, "updated_at": _now()}},
    )
    if result.modified_count != 1:
        raise CheckFailed("Ownership activation lost its conditional state transition.")
    active_record = dict(doc)
    active_record.update(state=ACTIVE, target_uuid=uuid, managed_metadata=retained_metadata)
    if target._ownership_plan["records"] is None:
        target._ownership_plan["records"] = {}
    target._ownership_plan["records"][target_name] = active_record


def verify_active(target, name, *, allowed_states=None):
    """Recheck live collection identity before data access authorized by ownership."""
    if not target._ownership_started:
        raise CheckFailed(
            "Ownership preflight and scope lock are required before target data access."
        )
    records = target._ownership_plan.get("records") or {}
    record = records.get(name)
    allowed_states = set(allowed_states or {ACTIVE})
    if (
        not isinstance(record, dict)
        or record.get("state") not in allowed_states
        or record.get("scope") != target._ownership_scope
        or record.get("target_name") != name
        or not isinstance(record.get("target_uuid"), (bytes, bytearray, memoryview))
    ):
        raise CheckFailed(f"Collection {name!r} has no verified active ownership record.")
    with operation(
        target._config,
        "target",
        "Ownership verification",
        "recheck target collection UUID",
        name,
        peer_database=target._ownership_source._config.get("database"),
    ):
        coll = _collection(target._db)
        lock = coll.find_one({"_id": LOCK_ID})
        if (
            not isinstance(lock, dict)
            or lock.get("state") != "ACTIVE"
            or lock.get("run_id") != target._ownership_run_id
            or lock.get("scope") != target._ownership_scope
        ):
            raise CheckFailed("The migration no longer holds the matching active ownership lock.")
        current = coll.find_one({"_id": name})
        if (
            not isinstance(current, dict)
            or current.get("state") != record.get("state")
            or current.get("run_id") != record.get("run_id")
            or current.get("scope") != target._ownership_scope
            or current.get("target_uuid") != record["target_uuid"]
        ):
            raise CheckFailed(f"Ownership record for collection {name!r} changed after preflight.")
        rows = list(target._db.list_collections(filter={"name": name}))
        if len(rows) != 1:
            raise CheckFailed(
                f"Managed collection {name!r} is missing or ambiguous before data access."
            )
        actual_uuid = rows[0].get("info", {}).get("uuid")
        if actual_uuid != record["target_uuid"]:
            raise CheckFailed(
                f"Managed collection {name!r} UUID changed after preflight; refusing target data access."
            )


def finish_existing_scope(target, run_id):
    release_lock(target, run_id)
