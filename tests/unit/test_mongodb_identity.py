"""Offline registration tests with persistent catalogs and conditional writes."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from bson import Binary, ObjectId
from pymongo.errors import CollectionInvalid

from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
from core.connectors.mongodb.objects import identity, provenance
from core.connectors.mongodb.objects.catalog import INTERNAL_COLLECTIONS, require_copy_support
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError, run_preflight
from core.orchestrator import MigrationOrchestrator
from tests.unit.test_mongodb_provenance import Ledger, active_record, stored_rows


class Collection(Ledger):
    def __init__(self, db, name):
        super().__init__()
        self.db, self.name = db, name

    def list_indexes(self):
        return [{"name": "_id_", "key": {"_id": 1}, "v": 2}]

    def insert_one(self, row):
        self.db.writes.append((self.name, "insert"))
        return super().insert_one(row)

    def update_one(self, query, update):
        self.db.writes.append((self.name, "update"))
        if self.db.fail == (self.name, "update"):
            raise RuntimeError("simulated lost acknowledgment")
        row = self.rows.get(query.get("_id"))
        for key, value in query.items():
            if (
                isinstance(value, dict)
                and set(value) == {"$exists"}
                and (row is None or (key in row) != value["$exists"])
            ):
                return SimpleNamespace(modified_count=0)
        plain = {k: v for k, v in query.items() if not (isinstance(v, dict) and "$exists" in v)}
        return super().update_one(plain, update)


class Database:
    def __init__(self):
        self.catalog = {}
        self.data = {}
        self.writes = []
        self.fail = None

    def create_collection(self, name, **_kwargs):
        if name in self.catalog:
            raise CollectionInvalid("already exists")
        if self.fail == (name, "create"):
            raise RuntimeError("simulated interrupted registration")
        self.writes.append((name, "create"))
        self.catalog[name] = {
            "name": name,
            "type": "collection",
            "options": {},
            "info": {"uuid": Binary(uuid4().bytes, 4), "readOnly": False},
        }
        self.data[name] = Collection(self, name)
        return self.data[name]

    def list_collections(self, filter=None):
        return deepcopy(
            [row for name, row in self.catalog.items() if not filter or name == filter["name"]]
        )

    def get_collection(self, name, **_kwargs):
        return self.data[name]

    def __getitem__(self, name):
        return self.data[name]

    def command(self, name, *args, **_kwargs):
        if name == "connectionStatus":
            return {"authInfo": {"authenticatedUsers": []}}
        if name == "drop":
            target = args[0]
            self.writes.append((target, "drop"))
            del self.catalog[target]
            del self.data[target]
            return {"ok": 1}
        raise AssertionError(name)


def pair(names=("source", "target"), *, replica=False, replica_ids=None):
    endpoints = []
    for cls, name in zip((MongoSourceConnector, MongoTargetConnector), names):
        endpoint = cls({"database": name, "host": "configured-endpoint"})
        endpoint._db = Database()
        endpoint._client = MagicMock()
        endpoint._client.topology_description.topology_type_name = (
            "ReplicaSetWithPrimary" if replica else "Single"
        )
        endpoint._client.server_info.return_value = {
            "version": "8.0.0",
            "versionArray": [8, 0, 0, 0],
        }
        hello = {"isWritablePrimary": True, "topologyVersion": {"processId": ObjectId()}}
        rid = replica_ids[len(endpoints)] if replica_ids else ObjectId()
        if replica:
            hello["setName"] = name + "-rs"

        def command(cmd, _hello=hello, _rid=rid):
            if cmd == "hello":
                return deepcopy(_hello)
            if cmd == "replSetGetConfig":
                return {"config": {"_id": _hello["setName"], "settings": {"replicaSetId": _rid}}}
            if cmd == "getCmdLineOpts":
                return {"parsed": {"security": {"authorization": "disabled"}}}
            raise AssertionError(cmd)

        endpoint._client.admin.command.side_effect = command
        endpoints.append(endpoint)
    return endpoints


def row(endpoint):
    return endpoint._db.data[identity.IDENTITY_COLLECTION].rows[identity.IDENTITY_ID]


def marker(target):
    return target._db.data[provenance.METADATA_COLLECTION].rows[provenance.MARKER_ID]


def check(source, target):
    return run_preflight(source, target, "mongodb", "mongodb")


@pytest.mark.parametrize("replica", [False, True])
def test_registration_repeat_restart_and_different_client(replica):
    source, target = pair(replica=replica)
    source._db.create_collection("patients")
    assert identity.register_pair(source, target)["status"] == "registered"
    scope = identity.verify_pair(source, target)
    before = deepcopy(
        (
            source._db.data[identity.IDENTITY_COLLECTION].rows,
            target._db.data[provenance.METADATA_COLLECTION].rows,
        )
    )
    source._db.writes.clear()
    target._db.writes.clear()
    assert identity.register_pair(source, target)["status"] == "already_registered"
    assert not source._db.writes and not target._db.writes
    # Brand-new clients, process IDs and client-side endpoint aliases, same stored catalogs.
    replica_ids = (
        [
            ep._client.admin.command("replSetGetConfig")["config"]["settings"]["replicaSetId"]
            for ep in (source, target)
        ]
        if replica
        else None
    )
    restarted_source, restarted_target = pair(replica=replica, replica_ids=replica_ids)
    assert (
        restarted_source._client.admin.command("hello")["topologyVersion"]["processId"]
        != source._client.admin.command("hello")["topologyVersion"]["processId"]
    )
    restarted_source._db, restarted_target._db = source._db, target._db
    restarted_source._config["host"] = "another-client-alias"
    assert identity.verify_pair(restarted_source, restarted_target) == scope
    report, objects = check(restarted_source, restarted_target)
    assert report["status"] == "passed" and objects == ["patients"]
    assert (
        source._db.data[identity.IDENTITY_COLLECTION].rows,
        target._db.data[provenance.METADATA_COLLECTION].rows,
    ) == before
    assert not source._db.writes


def test_multiple_independent_pairs_and_wrong_endpoint():
    first, second = pair(), pair()
    identity.register_pair(*first)
    identity.register_pair(*second)
    assert row(first[0])["identity"] != row(second[0])["identity"]
    with pytest.raises(CheckFailed, match="mismatch"):
        identity.verify_pair(first[0], second[1])
    assert identity.register_pair(*second)["status"] == "already_registered"


def test_empty_source_removes_only_obsolete_managed_target_and_new_objects_discovered():
    source, target = pair()
    source._db.create_collection("old")
    target._db.create_collection("manual")
    identity.register_pair(source, target)
    scope = identity.verify_pair(source, target)
    target._db.create_collection("old")
    ledger = target._db.data[provenance.METADATA_COLLECTION]
    ledger.insert_one(
        active_record(
            "old",
            target._db.catalog["old"]["info"]["uuid"],
            scope,
            source._db.catalog["old"]["info"]["uuid"],
        )
    )
    del source._db.catalog["old"], source._db.data["old"]
    source._db.writes.clear()
    report, objects = check(source, target)
    assert report["status"] == "passed" and objects == []
    assert target._ownership_plan["plan"] == {"old": "remove_obsolete", "manual": "independent"}
    target.begin_ownership("empty-run")
    target.prepare_full_sync()
    assert "old" not in target._db.catalog and "manual" in target._db.catalog
    assert INTERNAL_COLLECTIONS <= set(target._db.catalog)
    assert not source._db.writes
    target.finish_ownership()
    source._db.create_collection("new")
    _, objects = check(source, target)
    assert objects == ["new"]
    assert target._ownership_plan["plan"]["new"] == "eligible_create"


@pytest.mark.parametrize(
    "damage",
    [
        "source_missing",
        "target_missing",
        "ledger_missing",
        "ledger_record",
        "uuid",
        "source_uuid",
        "identity",
        "binding",
        "schema",
        "extra",
        "state",
    ],
)
def test_missing_replaced_or_corrupt_evidence_blocks_full_and_registration(damage):
    source, target = pair()
    identity.register_pair(source, target)
    if damage in {"source_missing", "target_missing", "ledger_missing"}:
        endpoint = source if damage == "source_missing" else target
        name = (
            provenance.METADATA_COLLECTION
            if damage == "ledger_missing"
            else identity.IDENTITY_COLLECTION
        )
        del endpoint._db.catalog[name], endpoint._db.data[name]
    elif damage == "ledger_record":
        del target._db.data[provenance.METADATA_COLLECTION].rows[provenance.MARKER_ID]
    elif damage in {"uuid", "source_uuid"}:
        endpoint = source if damage == "source_uuid" else target
        endpoint._db.catalog[identity.IDENTITY_COLLECTION]["info"]["uuid"] = Binary(
            uuid4().bytes, 4
        )
    elif damage == "extra":
        row(target)["unexpected"] = True
    else:
        key = "schema_version" if damage == "schema" else damage
        row(target)[key] = "corrupt"
    source._db.writes.clear()
    target._db.writes.clear()
    for action in (check, identity.register_pair):
        with pytest.raises((CheckFailed, MongoMigrationError)):
            action(source, target)
    assert not source._db.writes and not target._db.writes


def test_both_identity_collections_lost_but_ledger_survives_blocks_registration():
    source, target = pair()
    identity.register_pair(source, target)
    for endpoint in (source, target):
        del (
            endpoint._db.catalog[identity.IDENTITY_COLLECTION],
            endpoint._db.data[identity.IDENTITY_COLLECTION],
        )
    with pytest.raises(CheckFailed, match="Previously registered"):
        identity.register_pair(source, target)


@pytest.mark.parametrize("failure", ["target_create", "source_activate", "target_activate"])
def test_registration_interruption_is_not_silently_repaired(failure):
    source, target = pair()
    endpoint = source if failure == "source_activate" else target
    endpoint._db.fail = (
        identity.IDENTITY_COLLECTION,
        "create" if failure == "target_create" else "update",
    )
    with pytest.raises(MongoMigrationError):
        identity.register_pair(source, target)
    endpoint._db.fail = None
    before = deepcopy(row(source))
    with pytest.raises((CheckFailed, MongoMigrationError)):
        identity.register_pair(source, target)
    with pytest.raises((CheckFailed, MongoMigrationError)):
        check(source, target)
    assert row(source) == before


def test_concurrent_registration_create_is_exclusive(monkeypatch):
    source, target = pair()
    create = source._db.create_collection

    def competing_create(name, **kwargs):
        create(name, **kwargs)  # another process won the native collection creation
        return create(name, **kwargs)

    monkeypatch.setattr(source._db, "create_collection", competing_create)
    with pytest.raises(MongoMigrationError):
        identity.register_pair(source, target)
    assert not target._db.writes
    with pytest.raises(MongoMigrationError, match="incomplete"):
        identity.register_pair(source, target)


def test_existing_legacy_records_preserved_and_anchor_can_then_be_removed():
    source, target = pair()
    source._db.create_collection("patients")
    target._db.create_collection("patients")
    target._db.create_collection(provenance.METADATA_COLLECTION)
    scope = {
        "source": {
            "database": "source",
            "deployment": {
                "topology": "standalone",
                "anchor_collection": "patients",
                "anchor_uuid": source._db.catalog["patients"]["info"]["uuid"],
            },
        },
        "target": {
            "database": "target",
            "deployment": {
                "topology": "standalone",
                "ownership_collection_uuid": target._db.catalog[provenance.METADATA_COLLECTION][
                    "info"
                ]["uuid"],
            },
        },
    }
    record = active_record(
        "patients",
        target._db.catalog["patients"]["info"]["uuid"],
        scope,
        source._db.catalog["patients"]["info"]["uuid"],
    )
    ledger = target._db.data[provenance.METADATA_COLLECTION]
    ledger.rows = {r["_id"]: deepcopy(r) for r in stored_rows(record, scope=scope)}
    assert identity.register_pair(source, target)["legacy_history_preserved"]
    assert ledger.rows["patients"] == record
    assert marker(target)["scope"] == scope
    del source._db.catalog["patients"], source._db.data["patients"]
    assert check(source, target)[1] == []
    assert target._ownership_plan["plan"]["patients"] == "remove_obsolete"


def test_unregistered_full_and_untracked_same_name_registration_are_blocked():
    source, target = pair()
    with pytest.raises(MongoMigrationError, match="identity is missing"):
        check(source, target)
    source._db.create_collection("patients")
    target._db.create_collection("patients")
    with pytest.raises(CheckFailed, match="Untracked"):
        identity.register_pair(source, target)
    assert identity.IDENTITY_COLLECTION not in source._db.catalog


def test_same_database_registration_rejected_before_writes():
    source, target = pair(("same", "same"))
    target._client = source._client
    with pytest.raises(MongoMigrationError, match="Same database"):
        identity.register_pair(source, target)
    assert not source._db.writes and not target._db.writes


@pytest.mark.parametrize("name", sorted(INTERNAL_COLLECTIONS))
def test_internal_metadata_cannot_be_copied_cleared_or_dropped(name):
    _, target = pair()
    with pytest.raises(CheckFailed, match="reserved"):
        require_copy_support(name, None)
    with pytest.raises(RuntimeError):
        target._prepare_clear_and_reload(name, {})
    with pytest.raises(RuntimeError):
        target._remove_obsolete_collection(name, {})
    assert not target._db.writes


def test_registered_active_lock_blocks_other_migration_and_registration():
    source, target = pair()
    identity.register_pair(source, target)
    check(source, target)
    target.begin_ownership("first")
    with pytest.raises(MongoMigrationError, match="active or uncertain"):
        check(source, target)
    with pytest.raises(MongoMigrationError, match="active or uncertain"):
        identity.register_pair(source, target)


def test_complete_empty_full_uses_registered_identity_without_source_writes(monkeypatch):
    source, target = pair()
    identity.register_pair(source, target)
    source_db, target_db = source._db, target._db
    source_db.writes.clear()
    for endpoint in (source, target):
        monkeypatch.setattr(endpoint, "connect", lambda: None)
        monkeypatch.setattr(endpoint, "close", lambda: None)
    config = {"source": {"engine": "mongodb"}, "target": {"engine": "mongodb"}}
    result = MigrationOrchestrator(source, target, config).run_full()
    assert result["status"] == "success", result
    assert not source_db.writes
    assert set(target_db.catalog) == INTERNAL_COLLECTIONS


def test_application_uuid_replacement_after_registration_is_rejected():
    source, target = pair()
    source._db.create_collection("patients")
    identity.register_pair(source, target)
    target._db.create_collection("patients")
    scope = identity.verify_pair(source, target)
    target._db.data[provenance.METADATA_COLLECTION].insert_one(
        active_record(
            "patients",
            Binary(uuid4().bytes, 4),
            scope,
            source._db.catalog["patients"]["info"]["uuid"],
        )
    )
    with pytest.raises(MongoMigrationError, match="UUID/type differs"):
        check(source, target)


def test_complete_evidence_loss_requires_explicit_onboarding():
    source, target = pair()
    identity.register_pair(source, target)
    # Loss of every historical record is indistinguishable from new endpoints.
    source._db, target._db = Database(), Database()
    with pytest.raises(MongoMigrationError, match="identity is missing"):
        check(source, target)
    assert not source._db.writes and not target._db.writes
    assert identity.register_pair(source, target)["status"] == "registered"


def test_surviving_peer_prevents_replaced_target_onboarding():
    source, target = pair()
    identity.register_pair(source, target)
    target._db = Database()
    with pytest.raises(CheckFailed, match="identity is missing"):
        identity.register_pair(source, target)
    assert not target._db.writes


def test_identity_change_between_preflight_and_target_preparation_blocks():
    source, target = pair()
    identity.register_pair(source, target)
    check(source, target)
    row(source)["identity"] = Binary(uuid4().bytes, 4)
    target._db.writes.clear()
    with pytest.raises(CheckFailed, match="mismatch"):
        target.begin_ownership("changed-source")
    assert not target._db.writes


def test_registration_privilege_failure_precedes_metadata_writes():
    source, target = pair()
    source._config["username"] = "scoped-account"
    source._db.command = lambda *_args, **_kwargs: {
        "authInfo": {
            "authenticatedUsers": [{"user": "scoped-account", "db": "source"}],
            "authenticatedUserPrivileges": [],
        }
    }
    with pytest.raises(MongoMigrationError, match="Missing privilege: createCollection"):
        identity.register_pair(source, target)
    assert not source._db.writes and not target._db.writes


def test_ownership_initialization_interruption_preserves_pending_identities():
    source, target = pair()
    target._db.fail = (provenance.METADATA_COLLECTION, "create")
    with pytest.raises(MongoMigrationError):
        identity.register_pair(source, target)
    assert row(source)["state"] == row(target)["state"] == "PENDING"
    target._db.fail = None
    with pytest.raises(CheckFailed, match="interrupted"):
        identity.register_pair(source, target)


def test_registration_cli_uses_secret_provider_and_does_not_run_full(monkeypatch, tmp_path, capsys):
    from migration_platform import __main__ as cli

    source, target = pair()
    for endpoint in (source, target):
        endpoint._config["password_secret"] = "configured-secret"
        monkeypatch.setattr(endpoint, "connect", lambda: None)
        monkeypatch.setattr(endpoint, "close", lambda: None)
    config = tmp_path / "configured.yaml"
    config.write_text(
        json.dumps({"source": {"engine": "mongodb"}, "target": {"engine": "mongodb"}})
    )
    endpoints = iter((source, target))
    monkeypatch.setattr(cli, "instantiate_connector", lambda *_: next(endpoints))
    resolver = MagicMock()
    resolver.resolve.return_value = "private-registration-password"
    monkeypatch.setattr(cli, "create_secret_provider", lambda *_: resolver)
    full = MagicMock(side_effect=AssertionError("registration must not start FULL"))
    monkeypatch.setattr(cli, "MigrationOrchestrator", full)
    monkeypatch.setattr(
        "sys.argv", ["migration_platform", "--config", str(config), "--mongodb-register-identity"]
    )
    cli.main()
    output = capsys.readouterr()
    assert '"status": "registered"' in output.out
    assert "private-registration-password" not in output.out + output.err
    assert resolver.resolve.call_count == 2
    full.assert_not_called()


def test_registered_views_cannot_reference_identity_metadata():

    source, target = pair()
    identity.register_pair(source, target)
    source._db.catalog["identity_view"] = {
        "name": "identity_view",
        "type": "view",
        "options": {"viewOn": identity.IDENTITY_COLLECTION, "pipeline": []},
        "info": {"readOnly": True},
    }
    with pytest.raises((CheckFailed, MongoMigrationError), match="internal metadata"):
        check(source, target)
