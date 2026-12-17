"""Offline tests for durable MongoDB target object ownership tracking."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bson import Binary, ObjectId
from pymongo.errors import DuplicateKeyError

from core.connectors.mongodb.objects import provenance
from core.connectors.mongodb.objects.catalog import CollectionMetadata
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError


class Ledger:
    def __init__(self, rows=()):
        self.rows = {row["_id"]: deepcopy(row) for row in rows}
        self.fail_insert = None
        self.fail_update = None

    def find(self, _query):
        return [deepcopy(row) for row in self.rows.values()]

    def find_one(self, query):
        row = self.rows.get(query.get("_id"))
        return deepcopy(row) if row is not None else None

    def insert_one(self, row):
        if self.fail_insert:
            raise self.fail_insert
        if row["_id"] in self.rows:
            raise DuplicateKeyError("duplicate")
        self.rows[row["_id"]] = deepcopy(row)
        return SimpleNamespace(inserted_id=row["_id"])

    def update_one(self, query, update):
        if self.fail_update:
            raise self.fail_update
        row = self.rows.get(query.get("_id"))
        if row is None or any(row.get(key) != value for key, value in query.items()):
            return SimpleNamespace(modified_count=0)
        row.update(deepcopy(update.get("$set", {})))
        return SimpleNamespace(modified_count=1)


class TargetDB:
    def __init__(self, rows=()):
        self.ledger = Ledger(rows)
        self.collections = {}
        self.created = []
        self.creation_options = {}
        self.create_error = None
        self.no_uuid = False

    def get_collection(self, _name, **_options):
        return self.ledger

    def create_collection(self, name, check_exists=False, **options):
        assert check_exists is False
        self.created.append(name)
        self.creation_options[name] = deepcopy(options)
        if self.create_error:
            raise self.create_error
        uuid = None if self.no_uuid else Binary(ObjectId().binary, 4)
        self.collections[name] = uuid
        return MagicMock()

    def list_collections(self, filter):
        name = filter["name"]
        uuid = self.collections.get(name)
        return [] if uuid is None else [{"name": name, "info": {"uuid": uuid}}]


def item(name, uuid=None):
    return CollectionMetadata(
        {"name": name, "type": "collection", "options": {}, "info": {"uuid": uuid}},
        "ordinary",
    )


def migration_scope():
    return {
        "source": {
            "database": "source",
            "deployment": {"topology": "replica_set", "replica_set_id": "111111111111111111111111"},
        },
        "target": {
            "database": "target",
            "deployment": {"topology": "replica_set", "replica_set_id": "222222222222222222222222"},
        },
    }


def active_record(name, target_uuid, scope=None, source_uuid=None):
    return {
        "_id": name,
        "schema_version": provenance.METADATA_SCHEMA_VERSION,
        "scope": scope or migration_scope(),
        "source_name": name,
        "target_name": name,
        "object_type": "collection",
        "source_uuid": source_uuid or Binary(ObjectId().binary, 4),
        "target_uuid": target_uuid,
        "run_id": "previous-run",
        "state": provenance.ACTIVE,
        "updated_at": datetime.now(UTC),
    }


def stored_rows(*records, scope=None, lock_state="RELEASED"):
    selected_scope = scope or migration_scope()
    return [
        {
            "_id": provenance.MARKER_ID,
            "schema_version": provenance.METADATA_SCHEMA_VERSION,
            "scope": selected_scope,
            "created_at": datetime.now(UTC),
        },
        {
            "_id": provenance.LOCK_ID,
            "scope": selected_scope,
            "state": lock_state,
            "run_id": "old-run",
            "updated_at": datetime.now(UTC),
        },
        *records,
    ]


def target_with(rows=()):
    source = SimpleNamespace(
        _config={"database": "source", "host": "source.machine"},
        _ownership_replica_set_id=ObjectId("111111111111111111111111"),
    )
    return SimpleNamespace(
        _config={"database": "target", "host": "target.example", "password": "secret"},
        _db=TargetDB(rows),
        _ownership_source=source,
        _ownership_replica_set_id=ObjectId("222222222222222222222222"),
    )


def hello_pair():
    return {
        "source": {"setName": "source-replica", "topologyVersion": {"processId": ObjectId()}},
        "target": {"setName": "target-replica", "topologyVersion": {"processId": ObjectId()}},
    }


def use_replica_set_identity(server, name):
    server.hello["setName"] = name
    server.client.topology_description.topology_type_name = "ReplicaSetWithPrimary"


def test_initialize_and_persistent_ownership_after_connector_restart():
    target = target_with()
    plan = {"scope": migration_scope()}
    provenance.initialize(target, plan, "run-1")
    target._ownership_scope = plan["scope"]
    target._ownership_plan = {"plan": {"patients": "eligible_create"}, "records": None}
    source_uuid = Binary(ObjectId().binary, 4)
    provenance.register_created(target, "patients", "patients", source_uuid, "run-1")

    # The replacement connector reads only the durable target ledger.
    restarted = target_with(target._db.ledger.rows.values())
    rows = provenance._records(provenance._collection(restarted._db))
    assert rows["patients"]["state"] == provenance.ACTIVE
    assert rows["patients"]["source_uuid"] == source_uuid
    assert rows["patients"]["target_uuid"] == target._db.collections["patients"]


def test_replica_set_ownership_survives_process_and_client_machine_changes():
    target = target_with()
    hellos = hello_pair()
    endpoints = {"source": target._ownership_source, "target": target}
    original = provenance._scope_identity(hellos, endpoints, {}, {}, [])

    restarted_hellos = deepcopy(hellos)
    restarted_hellos["source"]["topologyVersion"]["processId"] = ObjectId()
    restarted_hellos["target"]["topologyVersion"]["processId"] = ObjectId()
    target._ownership_source._config["host"] = "developer-machine-2"
    target._config["host"] = "developer-machine-2"
    restarted = provenance._scope_identity(restarted_hellos, endpoints, {}, {}, [])

    assert restarted == original


def test_standalone_ownership_uses_source_anchor_and_target_ledger_uuids():
    target = target_with()
    target._ownership_replica_set_id = None
    target._ownership_source._ownership_replica_set_id = None
    standalone_hellos = {
        role: {"topologyVersion": {"processId": ObjectId()}} for role in ("source", "target")
    }
    source_uuid = Binary(ObjectId().binary, 4)
    source_inventory = {"patients": item("patients", source_uuid)}
    plan = provenance.validate_and_plan(
        target, source_inventory, {}, ["patients"], standalone_hellos
    )
    assert plan["scope"]["source"]["deployment"] == {
        "topology": "standalone",
        "anchor_collection": "patients",
        "anchor_uuid": source_uuid,
    }
    assert plan["scope"]["target"]["deployment"]["ownership_collection_uuid"] is None

    manual_target = target_with()
    manual_target._ownership_replica_set_id = None
    manual_target._ownership_source._ownership_replica_set_id = None
    with pytest.raises(MongoMigrationError, match="no verified migration ownership record"):
        provenance.validate_and_plan(
            manual_target,
            source_inventory,
            {"patients": item("patients", Binary(ObjectId().binary, 4))},
            ["patients"],
            standalone_hellos,
        )
    assert manual_target._db.created == []

    target._db.create_collection(provenance.METADATA_COLLECTION, check_exists=False)
    provenance.initialize(target, plan, "standalone-run")
    target_uuid = target._db.collections[provenance.METADATA_COLLECTION]
    target._ownership_scope = plan["scope"]
    target._ownership_plan = plan
    plan["plan"]["patients"] = "eligible_create"
    provenance.register_created(target, "patients", "patients", source_uuid, "standalone-run")
    provenance.release_lock(target, "standalone-run")
    persisted_scope = deepcopy(plan["scope"])
    assert persisted_scope["target"]["deployment"]["ownership_collection_uuid"] == target_uuid

    restarted = target_with(target._db.ledger.rows.values())
    restarted._ownership_replica_set_id = None
    restarted._ownership_source._ownership_replica_set_id = None
    restarted._ownership_source._config["host"] = "developer-machine-2"
    restarted._config["host"] = "developer-machine-2"
    restarted._db.collections.update(target._db.collections)
    restarted_inventory = {
        provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION, target_uuid),
        "patients": item("patients", target._db.collections["patients"]),
    }
    restarted_hellos = {
        role: {"topologyVersion": {"processId": ObjectId()}} for role in ("source", "target")
    }
    resumed_plan = provenance.validate_and_plan(
        restarted,
        source_inventory,
        restarted_inventory,
        ["patients"],
        restarted_hellos,
    )
    assert resumed_plan["scope"] == persisted_scope
    assert resumed_plan["plan"]["patients"] == "clear_and_reload"

    replaced_source = {"patients": item("patients", Binary(ObjectId().binary, 4))}
    with pytest.raises(CheckFailed, match="identity anchor is missing or changed"):
        provenance._scope_identity(
            restarted_hellos,
            {"source": restarted._ownership_source, "target": restarted},
            replaced_source,
            restarted_inventory,
            ["patients"],
            persisted_scope,
        )

    replaced_target_inventory = {
        provenance.METADATA_COLLECTION: item(
            provenance.METADATA_COLLECTION, Binary(ObjectId().binary, 4)
        )
    }
    replaced_target_scope = provenance._scope_identity(
        restarted_hellos,
        {"source": restarted._ownership_source, "target": restarted},
        source_inventory,
        replaced_target_inventory,
        ["patients"],
        persisted_scope,
    )
    assert replaced_target_scope != persisted_scope


def test_deleted_standalone_source_anchor_reconciles_only_with_another_managed_uuid():
    anchor_uuid = Binary(ObjectId().binary, 4)
    remaining_source_uuid = Binary(ObjectId().binary, 4)
    anchor_target_uuid = Binary(ObjectId().binary, 4)
    remaining_target_uuid = Binary(ObjectId().binary, 4)
    scope = {
        "source": {
            "database": "source",
            "deployment": {
                "topology": "standalone",
                "anchor_collection": "patients",
                "anchor_uuid": anchor_uuid,
            },
        },
        "target": migration_scope()["target"],
    }
    rows = stored_rows(
        active_record("patients", anchor_target_uuid, scope, source_uuid=anchor_uuid),
        active_record("other", remaining_target_uuid, scope, source_uuid=remaining_source_uuid),
        scope=scope,
    )
    target = target_with(rows)
    target._ownership_source._ownership_replica_set_id = None
    target_inventory = {
        provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
        "patients": item("patients", anchor_target_uuid),
        "other": item("other", remaining_target_uuid),
    }
    plan = provenance.validate_and_plan(
        target,
        {"other": item("other", remaining_source_uuid)},
        target_inventory,
        ["other"],
        {
            "source": {"topologyVersion": {"processId": ObjectId()}},
            "target": {"setName": "target-rs"},
        },
    )
    assert plan["scope"] == scope
    assert plan["plan"]["other"] == "clear_and_reload"
    assert plan["plan"]["patients"] == "remove_obsolete"


def test_interrupted_obsolete_drop_with_absent_collection_is_finalized_on_safe_retry(monkeypatch):
    record = active_record("retired", Binary(ObjectId().binary, 4))
    record.update(state=provenance.PENDING_DROP, run_id="interrupted-run")
    target = target_with(stored_rows(record))
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    plan = provenance.validate_and_plan(
        target,
        {},
        {provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION)},
        [],
        hello_pair(),
    )
    assert plan["plan"]["retired"] == "obsolete_already_absent"
    target._ownership_scope = plan["scope"]
    target._ownership_run_id = "retry-run"
    target._ownership_plan = plan
    from core.connectors.mongodb import MongoTargetConnector

    connector = MongoTargetConnector({"database": "target"})
    connector._db = target._db
    connector._ownership_scope = target._ownership_scope
    connector._ownership_run_id = target._ownership_run_id
    connector._ownership_plan = target._ownership_plan
    connector._ownership_source = target._ownership_source
    connector._ownership_started = True
    connector._finalize_absent_obsolete_collection("retired")
    assert target._db.ledger.rows["retired"]["state"] == provenance.REMOVED


def test_legacy_process_scoped_metadata_is_preserved_and_blocked():
    legacy_scope = {
        "source": {
            "database": "source",
            "deployment": {"topology": "standalone", "process_id": "old-source-process"},
        },
        "target": {
            "database": "target",
            "deployment": {"topology": "standalone", "process_id": "old-target-process"},
        },
    }
    legacy_record = active_record("patients", Binary(ObjectId().binary, 4), scope=legacy_scope)
    rows = stored_rows(legacy_record, scope=legacy_scope)
    target = target_with(rows)
    before = deepcopy(target._db.ledger.rows)

    with pytest.raises(MongoMigrationError, match="transient process IDs"):
        provenance.validate_and_plan(
            target,
            {"patients": item("patients", legacy_record["source_uuid"])},
            {
                provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
                "patients": item("patients", legacy_record["target_uuid"]),
            },
            ["patients"],
            {role: {"topologyVersion": {"processId": ObjectId()}} for role in ("source", "target")},
        )

    assert target._db.ledger.rows == before
    assert target._db.created == []


def test_replica_set_and_database_replacements_change_durable_scope():
    target = target_with()
    hellos = hello_pair()
    endpoints = {"source": target._ownership_source, "target": target}
    original = provenance._scope_identity(hellos, endpoints, {}, {}, [])

    target._ownership_source._ownership_replica_set_id = ObjectId()
    changed_source_deployment = provenance._scope_identity(hellos, endpoints, {}, {}, [])
    assert changed_source_deployment != original

    target._ownership_source._ownership_replica_set_id = ObjectId("111111111111111111111111")
    target._ownership_replica_set_id = ObjectId()
    changed_target_deployment = provenance._scope_identity(hellos, endpoints, {}, {}, [])
    assert changed_target_deployment != original

    target._ownership_replica_set_id = ObjectId("222222222222222222222222")
    target._config["database"] = "replacement_database"
    changed_target_database = provenance._scope_identity(hellos, endpoints, {}, {}, [])
    assert changed_target_database != original


def test_classifies_managed_independent_and_removed_without_deleting(monkeypatch):
    kept_uuid = Binary(ObjectId().binary, 4)
    removed_uuid = Binary(ObjectId().binary, 4)
    source_uuid = Binary(ObjectId().binary, 4)
    rows = stored_rows(
        active_record("kept", kept_uuid, source_uuid=source_uuid),
        active_record("removed", removed_uuid),
    )
    target = target_with(rows)
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    plan = provenance.validate_and_plan(
        target,
        {"kept": item("kept", source_uuid)},
        {
            provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
            "kept": item("kept", kept_uuid),
            "removed": item("removed", removed_uuid),
            "manual": item("manual", Binary(ObjectId().binary, 4)),
        },
        ["kept"],
        hello_pair(),
    )
    assert plan["plan"] == {
        "kept": "clear_and_reload",
        "removed": "remove_obsolete",
        "manual": "independent",
    }
    assert target._db.created == []


def test_changed_source_collection_uuid_is_a_replacement_conflict(monkeypatch):
    record = active_record("patients", Binary(ObjectId().binary, 4))
    target = target_with(stored_rows(record))
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())

    with pytest.raises(MongoMigrationError, match="SOURCE collection.*UUID differs"):
        provenance.validate_and_plan(
            target,
            {"patients": item("patients", Binary(ObjectId().binary, 4))},
            {
                provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
                "patients": item("patients", record["target_uuid"]),
            },
            ["patients"],
            hello_pair(),
        )
    assert target._db.created == []


def test_missing_source_collection_uuid_blocks_ambiguous_legacy_record(monkeypatch):
    target_uuid = Binary(ObjectId().binary, 4)
    record = active_record("patients", target_uuid, source_uuid=None)
    record["source_uuid"] = None
    target = target_with(stored_rows(record))
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())

    with pytest.raises(MongoMigrationError, match="SOURCE collection identity.*unavailable"):
        provenance.validate_and_plan(
            target,
            {"patients": item("patients")},
            {
                provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
                "patients": item("patients", target_uuid),
            },
            ["patients"],
            hello_pair(),
        )
    assert target._db.created == []


@pytest.mark.parametrize("source_engine", ["postgresql", "mysql", "mssql", "oracle"])
def test_cross_engine_source_has_no_supported_mongodb_ownership_identity(
    source_engine, monkeypatch
):
    target = target_with()
    with pytest.raises(CheckFailed, match="Reliable source deployment identity"):
        provenance.validate_and_plan(
            target, {}, {}, [], hello_pair(), source_engine=source_engine, target_engine="mongodb"
        )
    assert target._db.created == []


def test_existing_untracked_same_name_is_a_conflict(monkeypatch):
    target = target_with()
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    with pytest.raises(MongoMigrationError, match="no verified migration ownership record"):
        provenance.validate_and_plan(
            target,
            {},
            {"patients": item("patients", Binary(ObjectId().binary, 4))},
            ["patients"],
            hello_pair(),
        )
    assert target._db.created == []


def test_legacy_collection_ownership_upgrade_adds_empty_metadata_without_adopting_indexes():
    target_uuid = Binary(ObjectId().binary, 4)
    source_uuid = Binary(ObjectId().binary, 4)
    legacy = active_record("patients", target_uuid, source_uuid=source_uuid)
    rows = stored_rows(legacy)
    target = target_with(rows)
    target._ownership_run_id = "current-run"
    target._ownership_plan = {"records": {row["_id"]: deepcopy(row) for row in rows}}
    target._ownership_scope = migration_scope()

    provenance.upgrade_metadata_records(target)

    stored = target._db.ledger.rows["patients"]
    assert stored["schema_version"] == provenance.OWNERSHIP_RECORD_SCHEMA_VERSION
    assert stored["managed_metadata"] == {"indexes": {}, "validator": {}}
    assert stored["source_uuid"] == source_uuid
    assert stored["target_uuid"] == target_uuid
    assert stored["state"] == provenance.ACTIVE
    assert target._db.ledger.rows[provenance.VIEW_LEDGER_ID]["managed_views"] == {}


def test_missing_collection_is_created_with_source_immutable_options_and_metadata_ledger():
    target = target_with()
    target._ownership_scope = migration_scope()
    target._ownership_run_id = "new-run"
    target._ownership_started = True
    target._ownership_plan = {
        "records": None,
        "plan": {"patients": "eligible_create"},
    }
    options = {"collation": {"locale": "fr", "strength": 2}}

    provenance.register_created(
        target,
        "patients",
        "patients",
        Binary(ObjectId().binary, 4),
        "new-run",
        creation_options=options,
    )

    assert target._db.creation_options["patients"] == options
    record = target._ownership_plan["records"]["patients"]
    assert record["managed_metadata"] == {"indexes": {}, "validator": {}}


def test_reserved_name_collision_and_missing_marker_fail_closed(monkeypatch):
    target = target_with()
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    with pytest.raises(MongoMigrationError, match="framework-reserved"):
        provenance.validate_and_plan(target, {}, {}, [provenance.METADATA_COLLECTION], hello_pair())
    target = target_with()
    target_inventory = {provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION)}
    with pytest.raises(MongoMigrationError, match="marker"):
        provenance.validate_and_plan(target, {}, target_inventory, [], hello_pair())


@pytest.mark.parametrize("damage", ["version", "scope", "lock", "malformed"])
def test_invalid_history_fails_closed(monkeypatch, damage):
    rows = stored_rows()
    if damage == "version":
        rows[0]["schema_version"] = 99
    elif damage == "scope":
        rows[0]["scope"] = {"other": "migration"}
    elif damage == "lock":
        rows.pop(1)
    else:
        rows.append({"_id": "bad", "schema_version": 1})
    target = target_with(rows)
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    with pytest.raises(MongoMigrationError):
        provenance.validate_and_plan(
            target,
            {},
            {provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION)},
            [],
            hello_pair(),
        )


def test_target_uuid_recreation_is_conflict(monkeypatch):
    original = Binary(ObjectId().binary, 4)
    source_uuid = Binary(ObjectId().binary, 4)
    target = target_with(stored_rows(active_record("patients", original, source_uuid=source_uuid)))
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    with pytest.raises(MongoMigrationError, match="UUID/type differs"):
        provenance.validate_and_plan(
            target,
            {"patients": item("patients", source_uuid)},
            {
                provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
                "patients": item("patients", Binary(ObjectId().binary, 4)),
            },
            ["patients"],
            hello_pair(),
        )


def test_pending_creation_retries_only_when_collection_is_still_absent(monkeypatch):
    pending = active_record("patients", None)
    pending.update(state=provenance.PENDING_CREATE, target_uuid=None, run_id="interrupted")
    target = target_with(stored_rows(pending))
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    plan = provenance.validate_and_plan(
        target,
        {},
        {provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION)},
        ["patients"],
        hello_pair(),
    )
    assert plan["plan"]["patients"] == "pending_create_retry"
    target._ownership_scope = plan["scope"]
    target._ownership_plan = plan
    provenance.register_created(target, "patients", "patients", pending["source_uuid"], "retry-run")
    assert target._db.ledger.rows["patients"]["state"] == provenance.ACTIVE


def test_pending_creation_with_existing_collection_is_ambiguous(monkeypatch):
    pending = active_record("patients", None)
    pending.update(state=provenance.PENDING_CREATE, target_uuid=None)
    target = target_with(stored_rows(pending))
    monkeypatch.setattr(provenance, "_scope_identity", lambda *_: migration_scope())
    with pytest.raises(MongoMigrationError, match="pending record does not prove ownership"):
        provenance.validate_and_plan(
            target,
            {},
            {
                provenance.METADATA_COLLECTION: item(provenance.METADATA_COLLECTION),
                "patients": item("patients", Binary(ObjectId().binary, 4)),
            },
            ["patients"],
            hello_pair(),
        )


def test_ownership_conflict_diagnostic_is_sanitized_and_has_no_write(monkeypatch):
    # Isolate the existing ownership-conflict diagnostic from registration,
    # whose persistent read/write boundary is covered in test_mongodb_identity.
    monkeypatch.setattr("core.connectors.mongodb.objects.identity.verify_pair", lambda *_: None)
    from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
    from core.connectors.mongodb.preflight import run_preflight
    from tests.unit.test_mongodb_preflight import Server

    source_server, target_server = Server("source"), Server("target")
    use_replica_set_identity(source_server, "source-rs")
    use_replica_set_identity(target_server, "target-rs")
    source = MongoSourceConnector({"database": "source", "host": "source-host"})
    target = MongoTargetConnector(
        {"database": "target", "host": "target-host", "password": "private-secret"}
    )
    source._client, source._db = source_server.client, source_server.db
    target._client, target._db = target_server.client, target_server.db
    target_server.db.list_collections.return_value = [
        {"name": "records", "type": "collection", "options": {}, "info": {"readOnly": False}}
    ]
    with pytest.raises(MongoMigrationError) as error:
        run_preflight(source, target, "mongodb", "mongodb")
    text = str(error.value)
    assert "no verified migration ownership record" in text
    assert "Target modifications: NONE" in text and "Migration status: FAILED" in text
    assert "Location:" in text and "private-secret" not in text
    target_server.db.create_collection.assert_not_called()
    target_server.db["records"].bulk_write.assert_not_called()


def test_metadata_permission_failure_is_preflight_only(monkeypatch):
    monkeypatch.setattr("core.connectors.mongodb.objects.identity.verify_pair", lambda *_: None)
    from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
    from core.connectors.mongodb.preflight import run_preflight
    from tests.unit.test_mongodb_preflight import Server, grant

    source_server, target_server = Server("source"), Server("target")
    use_replica_set_identity(source_server, "source-rs")
    use_replica_set_identity(target_server, "target-rs")
    target_server.db.list_collections.return_value = []
    target_server.info["authenticatedUserPrivileges"] = [
        grant("target", "", "listCollections", "listIndexes", "createCollection"),
        grant("target", "records", "find", "insert", "update"),
    ]
    source = MongoSourceConnector({"database": "source", "host": "source-host"})
    target = MongoTargetConnector({"database": "target", "host": "target-host"})
    source._client, source._db = source_server.client, source_server.db
    target._client, target._db = target_server.client, target_server.db
    with pytest.raises(MongoMigrationError, match="Missing privilege: find") as error:
        run_preflight(source, target, "mongodb", "mongodb")
    assert "SOURCE database: source" in str(error.value)
    assert "Target modifications: NONE" in str(error.value)
    source_server.db.create_collection.assert_not_called()
    source_server.db["records"].bulk_write.assert_not_called()
    target_server.db.create_collection.assert_not_called()
    target_server.db["records"].bulk_write.assert_not_called()


def test_conditional_scope_lock_refuses_overlapping_run():
    target = target_with(stored_rows(lock_state="ACTIVE"))
    target._ownership_scope = migration_scope()
    with pytest.raises(CheckFailed, match="another or uncertain"):
        provenance.acquire_lock(target, "new-run")


def test_recovered_lock_history_validates_and_normal_full_retry_preserves_it():
    target_scope = migration_scope()
    approved_at = datetime.now(UTC)
    history = [
        {
            "schema_version": 1,
            "previous_run_id": "failed-run",
            "plan_digest": "a" * 64,
            "operator": "qa-operator",
            "confirmed_previous_process_stopped": True,
            "approved_at": approved_at,
        }
    ]
    rows = stored_rows(scope=target_scope)
    rows[1]["recovery_history"] = deepcopy(history)
    target = target_with(rows)
    target._ownership_scope = target_scope

    records = provenance._records(target._db.ledger)
    assert records[provenance.LOCK_ID]["recovery_history"] == history
    provenance.acquire_lock(target, "retry-run")

    lock = target._db.ledger.rows[provenance.LOCK_ID]
    assert lock["state"] == "ACTIVE"
    assert lock["run_id"] == "retry-run"
    assert lock["recovery_history"] == history


@pytest.mark.parametrize(
    "history",
    [
        "not-a-list",
        [{"schema_version": 1}],
        [
            {
                "schema_version": 1,
                "previous_run_id": "failed-run",
                "plan_digest": "bad-digest",
                "operator": "operator",
                "confirmed_previous_process_stopped": True,
                "approved_at": datetime.now(UTC),
            }
        ],
        [
            {
                "schema_version": 1,
                "previous_run_id": "failed-run",
                "plan_digest": "a" * 64,
                "operator": "operator",
                "confirmed_previous_process_stopped": False,
                "approved_at": datetime.now(UTC),
            }
        ],
        [
            {
                "schema_version": 1,
                "previous_run_id": "failed-run",
                "plan_digest": "a" * 64,
                "operator": "operator",
                "confirmed_previous_process_stopped": True,
                "approved_at": datetime.now(UTC),
                "unrecognized": "field",
            }
        ],
    ],
)
def test_malformed_recovery_history_blocks_ownership_reconciliation(history):
    rows = stored_rows()
    rows[1]["recovery_history"] = history
    target = target_with(rows)
    with pytest.raises(CheckFailed, match="migration lock is malformed"):
        provenance._records(target._db.ledger)


def test_interrupted_creation_retains_pending_intent():
    target = target_with()
    target._ownership_scope = migration_scope()
    target._ownership_plan = {"plan": {"patients": "eligible_create"}, "records": None}
    target._db.create_error = RuntimeError("server unavailable")
    with pytest.raises(RuntimeError, match="server unavailable"):
        provenance.register_created(target, "patients", "patients", None, "run-1")
    assert target._db.ledger.rows["patients"]["state"] == provenance.PENDING_CREATE


def test_uuid_verification_failure_keeps_collection_pending():
    target = target_with()
    target._ownership_scope = migration_scope()
    target._ownership_plan = {"plan": {"patients": "eligible_create"}, "records": None}
    target._db.no_uuid = True
    with pytest.raises(MongoMigrationError, match="identity could not be verified"):
        provenance.register_created(target, "patients", "patients", None, "run-1")
    assert target._db.ledger.rows["patients"]["state"] == provenance.PENDING_CREATE


def test_failed_activation_write_keeps_intent_pending():
    target = target_with()
    target._ownership_scope = migration_scope()
    target._ownership_plan = {"plan": {"patients": "eligible_create"}, "records": None}
    target._db.ledger.fail_update = RuntimeError("write acknowledgement lost")
    with pytest.raises(RuntimeError, match="write acknowledgement lost"):
        provenance.register_created(target, "patients", "patients", None, "run-1")
    assert target._db.ledger.rows["patients"]["state"] == provenance.PENDING_CREATE
    assert "patients" in target._db.collections


def test_failed_intent_write_prevents_application_collection_creation():
    target = target_with()
    target._ownership_scope = migration_scope()
    target._ownership_plan = {"plan": {"patients": "eligible_create"}, "records": None}
    target._db.ledger.fail_insert = RuntimeError("metadata unavailable")
    with pytest.raises(RuntimeError, match="metadata unavailable"):
        provenance.register_created(target, "patients", "patients", None, "run-1")
    assert target._db.created == []
    assert "patients" not in target._db.collections


def test_rechecks_lock_record_and_live_uuid_before_target_access():
    expected_uuid = Binary(ObjectId().binary, 4)
    target_scope = migration_scope()
    record = active_record("patients", expected_uuid, target_scope)
    rows = stored_rows(record, scope=target_scope, lock_state="ACTIVE")
    rows[1]["run_id"] = "run-1"
    target = target_with(rows)
    target._ownership_scope = target_scope
    target._ownership_run_id = "run-1"
    target._ownership_started = True
    target._ownership_plan = {"records": {"patients": record}}
    target._db.collections["patients"] = expected_uuid
    provenance.verify_active(target, "patients")

    target._db.collections["patients"] = Binary(ObjectId().binary, 4)
    with pytest.raises(MongoMigrationError, match="UUID changed after preflight") as error:
        provenance.verify_active(target, "patients")
    assert "SOURCE database: source" in str(error.value)
