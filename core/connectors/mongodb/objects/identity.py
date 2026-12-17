"""Explicit database-pair registration; normal migration only reads these records."""

from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

from bson import Binary
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from core.connectors.mongodb.objects import provenance
from core.connectors.mongodb.objects.catalog import INTERNAL_COLLECTIONS, discover
from core.connectors.mongodb.preflight import (
    CheckFailed,
    _hello,
    _identity,
    _privileges,
    _require,
    _topology,
    operation,
)

IDENTITY_COLLECTION = "_dmt_migration_identity"
IDENTITY_ID = "__identity__"
SCHEMA_VERSION = 1


def _collection(endpoint):
    return endpoint._db.get_collection(
        IDENTITY_COLLECTION,
        read_concern=ReadConcern("majority"),
        write_concern=WriteConcern(w="majority", j=True),
    )


def _uuid(endpoint, name):
    rows = list(endpoint._db.list_collections(filter={"name": name}))
    if not rows:
        return None
    if (
        len(rows) != 1
        or rows[0].get("name") != name
        or rows[0].get("type") != "collection"
        or rows[0].get("options")
        or rows[0].get("info", {}).get("readOnly")
    ):
        raise CheckFailed("Internal metadata collection has an unsupported type or options.")
    value = rows[0].get("info", {}).get("uuid")
    if not isinstance(value, Binary) or value.subtype != 4 or len(value) != 16:
        raise CheckFailed("Internal metadata collection UUID is missing or malformed.")
    return value


def _read(endpoint, role):
    with operation(
        endpoint._config,
        role,
        "Ownership identity",
        "read registered identity",
        IDENTITY_COLLECTION,
        preflight=True,
    ):
        native_uuid = _uuid(endpoint, IDENTITY_COLLECTION)
        if native_uuid is None:
            return None
        rows = list(_collection(endpoint).find({}))
        if len(rows) != 1:
            raise CheckFailed(
                "Identity metadata is incomplete or ambiguous; explicit operator review is required."
            )
        row = rows[0]
        if (
            not isinstance(row, dict)
            or set(row)
            != {
                "_id",
                "schema_version",
                "identity",
                "collection_uuid",
                "database",
                "state",
                "binding",
            }
            or row.get("_id") != IDENTITY_ID
            or row.get("schema_version") != SCHEMA_VERSION
            or not isinstance(row.get("identity"), Binary)
            or row["identity"].subtype != 4
            or len(row["identity"]) != 16
            or row.get("collection_uuid") != native_uuid
            or row.get("database") != endpoint._config["database"]
            or row.get("state") not in {"PENDING", "ACTIVE"}
            or not isinstance(row.get("binding"), dict)
        ):
            raise CheckFailed(
                "Registered identity is corrupted or its database/collection UUID changed."
            )
        return row


def _descriptor(row):
    return {key: row[key] for key in ("identity", "collection_uuid", "database")}


def verify_pair(source, target):
    """Fail closed, including when only the peer retains registration evidence."""
    src, dst = _read(source, "source"), _read(target, "target")
    if src is None or dst is None:
        raise CheckFailed(
            "Registered SOURCE or TARGET identity is missing. FULL never registers or repairs identity; "
            "use explicit registration for a new pair, or review and restore existing metadata."
        )
    binding = src["binding"]
    if (
        src["state"] != "ACTIVE"
        or dst["state"] != "ACTIVE"
        or binding != dst["binding"]
        or set(binding) != {"source", "target", "ownership_scope", "ownership_uuid"}
        or binding.get("source") != _descriptor(src)
        or binding.get("target") != _descriptor(dst)
        or src["identity"] == dst["identity"]
        or src["collection_uuid"] == dst["collection_uuid"]
    ):
        raise CheckFailed(
            "Identity pair mismatch or interrupted registration; operator review is required."
        )
    with operation(
        target._config,
        "target",
        "Ownership identity",
        "verify registered ownership ledger",
        provenance.METADATA_COLLECTION,
        preflight=True,
    ):
        if _uuid(target, provenance.METADATA_COLLECTION) != binding["ownership_uuid"]:
            raise CheckFailed(
                "Registered ownership ledger is missing or replaced; refusing fresh initialization."
            )
        records = provenance._records(provenance._collection(target._db))
        if (
            records[provenance.MARKER_ID]["scope"] != binding["ownership_scope"]
            or records[provenance.MARKER_ID].get("identity_binding") != binding
        ):
            raise CheckFailed(
                "Registered identity and ownership scope differ; refusing reconciliation."
            )
    return deepcopy(binding["ownership_scope"])


def _new_scope(rows):
    return {
        role: {
            "database": row["database"],
            "deployment": {
                "topology": "registered",
                "identity": row["identity"],
                "identity_collection_uuid": row["collection_uuid"],
            },
        }
        for role, row in rows.items()
    }


def register_pair(source, target):
    """Called only by the explicit registration command, never by FULL.

    No distributed transaction is assumed on standalone servers. Any incomplete
    write leaves a pending identity or ownership lock, requiring operator review.
    A database participates in one registered pair; independent pairs use their
    own configured databases. Existing bindings are never reassigned here.
    """
    endpoints = {"source": source, "target": target}
    hellos = {}
    for role, endpoint in endpoints.items():
        with operation(
            endpoint._config,
            role,
            "Ownership registration",
            "inspect registration endpoint",
            preflight=True,
        ):
            if endpoint._config["database"].casefold() in {"admin", "local", "config"}:
                raise CheckFailed("MongoDB internal databases cannot be registered.")
            hellos[role] = _hello(endpoint)
            _topology(hellos[role])
    with operation(
        source._config,
        "source",
        "Ownership registration",
        "compare registration endpoints",
        preflight=True,
    ):
        _identity(source, target, hellos)
    previous = {role: _read(endpoint, role) for role, endpoint in endpoints.items()}
    if any(row is not None for row in previous.values()):
        verify_pair(source, target)
        # Also validate lock state, managed UUIDs and pending operations on repeats.
        inventories = {role: discover(ep._db, ep._config, role) for role, ep in endpoints.items()}
        target._ownership_source = source
        provenance.validate_and_plan(
            target,
            inventories["source"],
            inventories["target"],
            _objects(inventories["source"]),
            hellos,
            require_registration=True,
        )
        return {"status": "already_registered"}

    inventories = {role: discover(ep._db, ep._config, role) for role, ep in endpoints.items()}
    target._ownership_source = source
    objects = _objects(inventories["source"])
    legacy = provenance.METADATA_COLLECTION in inventories["target"]
    if provenance.METADATA_COLLECTION in inventories["source"]:
        raise CheckFailed(
            "SOURCE contains ownership metadata; refusing an ambiguous registration role."
        )
    if legacy:
        marker = provenance._records(provenance._collection(target._db))[provenance.MARKER_ID]
        if "identity_binding" in marker or any(
            value.get("deployment", {}).get("topology") == "registered"
            for value in marker["scope"].values()
        ):
            raise CheckFailed(
                "Previously registered identity is missing; restore evidence after operator review."
            )
        # Verify original evidence before creating any new metadata. Retain every
        # original record and scope; the new binding pins the legacy ledger UUID.
        plan = provenance.validate_and_plan(
            target, inventories["source"], inventories["target"], objects, hellos
        )
    else:
        if set(objects) & set(inventories["target"]):
            raise CheckFailed(
                "Untracked same-name TARGET collections cannot be adopted by registration."
            )
        plan = None
    for role, endpoint in endpoints.items():
        with operation(
            endpoint._config,
            role,
            "Ownership registration",
            "check scoped registration privileges",
            preflight=True,
        ):
            grants = _privileges(endpoint, role)
            db = endpoint._config["database"]
            for action in ("createCollection", "find", "insert", "update"):
                _require(grants, db, IDENTITY_COLLECTION, action)
            if role == "target":
                for action in ("find", "insert", "update"):
                    _require(grants, db, provenance.METADATA_COLLECTION, action)
                if not legacy:
                    _require(grants, db, provenance.METADATA_COLLECTION, "createCollection")
    run_id = str(uuid4())
    if legacy:
        target._ownership_scope = plan["scope"]
        provenance.acquire_lock(target, run_id)
    rows = {}
    for role, endpoint in endpoints.items():
        with operation(
            endpoint._config,
            role,
            "Ownership registration",
            "create permanent identity",
            IDENTITY_COLLECTION,
        ):
            # No check-then-upsert: create fails if another registration won.
            endpoint._db.create_collection(
                IDENTITY_COLLECTION, check_exists=False, writeConcern={"w": "majority", "j": True}
            )
            row = {
                "_id": IDENTITY_ID,
                "schema_version": SCHEMA_VERSION,
                "identity": Binary(uuid4().bytes, 4),
                "collection_uuid": _uuid(endpoint, IDENTITY_COLLECTION),
                "database": endpoint._config["database"],
                "state": "PENDING",
                "binding": {},
            }
            _collection(endpoint).insert_one(row)
            rows[role] = row
    if not legacy:
        plan = {"scope": _new_scope(rows)}
        with operation(
            target._config,
            "target",
            "Ownership registration",
            "initialize registered ownership ledger",
            provenance.METADATA_COLLECTION,
        ):
            target._db.create_collection(
                provenance.METADATA_COLLECTION,
                check_exists=False,
                writeConcern={"w": "majority", "j": True},
            )
            provenance.initialize(target, plan, run_id)
    binding = {
        "source": _descriptor(rows["source"]),
        "target": _descriptor(rows["target"]),
        "ownership_scope": plan["scope"],
        "ownership_uuid": _uuid(target, provenance.METADATA_COLLECTION),
    }
    with operation(
        target._config,
        "target",
        "Ownership registration",
        "bind permanent ownership identity",
        provenance.METADATA_COLLECTION,
    ):
        result = provenance._collection(target._db).update_one(
            {
                "_id": provenance.MARKER_ID,
                "scope": plan["scope"],
                "identity_binding": {"$exists": False},
            },
            {"$set": {"identity_binding": binding}},
        )
        if result.modified_count != 1:
            raise CheckFailed(
                "Ownership identity binding changed concurrently; review incomplete registration."
            )
    for role, endpoint in endpoints.items():
        with operation(
            endpoint._config,
            role,
            "Ownership registration",
            "activate registered identity",
            IDENTITY_COLLECTION,
        ):
            result = _collection(endpoint).update_one(
                rows[role], {"$set": {"binding": binding, "state": "ACTIVE"}}
            )
            if result.modified_count != 1:
                raise CheckFailed(
                    "Identity changed concurrently; registration requires operator review."
                )
    target._ownership_scope = plan["scope"]
    verify_pair(source, target)
    with operation(
        target._config,
        "target",
        "Ownership registration",
        "release registration lock",
        provenance.METADATA_COLLECTION,
    ):
        result = provenance._collection(target._db).update_one(
            {
                "_id": provenance.LOCK_ID,
                "scope": plan["scope"],
                "run_id": run_id,
                "state": "ACTIVE",
            },
            {"$set": {"state": "RELEASED", "updated_at": provenance._now()}},
        )
        if result.modified_count != 1:
            raise CheckFailed(
                "Registration lock changed; review incomplete registration before FULL."
            )
    return {"status": "registered", "legacy_history_preserved": legacy}


def _objects(inventory):
    return [
        name
        for name, item in inventory.items()
        if item.kind == "ordinary" and name not in INTERNAL_COLLECTIONS
    ]
