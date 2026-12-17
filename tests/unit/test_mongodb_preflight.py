"""Native MongoDB FULL safety checks. All server responses are simulated."""

import json
import sys
import traceback
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from bson import BSON, ObjectId
from bson.raw_bson import RawBSONDocument
from pymongo.errors import BulkWriteError, OperationFailure

from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
from core.connectors.mongodb.preflight import MongoMigrationError, run_preflight
from core.orchestrator import MigrationOrchestrator
from migration_platform import __main__ as cli

CONFIG = Path(__file__).resolve().parents[2] / "config" / "mongodb_local_to_local.yaml"


def grant(db="", collection="", *actions):
    return {"resource": {"db": db, "collection": collection}, "actions": list(actions)}


class Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    def batch_size(self, _size):
        return self

    def __iter__(self):
        return iter(self.rows)

    def close(self):
        self.closed = True


class Server:
    def __init__(self, db):
        self.client = MagicMock()
        self.client.topology_description.topology_type_name = "Single"
        self.db = self.client[db]
        self.client.admin.command.side_effect = self.command
        self.db.command.side_effect = self.command
        self.client.server_info.return_value = {"version": "test-version"}
        self.hello = {"isWritablePrimary": True, "topologyVersion": {"processId": ObjectId()}}
        self.rid = ObjectId()
        self.options = {"security": {"authorization": "disabled"}}
        self.info = {
            "authenticatedUsers": [{"user": "account", "db": db}],
            "authenticatedUserPrivileges": [
                grant(
                    db,
                    "",
                    "listCollections",
                    "listIndexes",
                    "find",
                    "insert",
                    "update",
                    "createCollection",
                )
            ],
        }
        self.db.list_collections.return_value = [
            {"name": "records", "type": "collection", "options": {}, "info": {"readOnly": False}}
        ]
        self.db.list_collection_names.return_value = ["records"]
        self.db.get_collection.side_effect = lambda name, **_options: self.db[name]
        coll = self.db["records"]
        coll.list_indexes.return_value = [{"name": "_id_", "key": {"_id": 1}, "v": 2}]
        coll.find_one.return_value = {"_id": 1}
        coll.count_documents.return_value = 1
        coll.find.return_value.batch_size.side_effect = lambda _: Cursor(
            [RawBSONDocument(BSON.encode({"_id": 1}))]
        )
        coll.bulk_write.return_value.upserted_count = 0
        coll.bulk_write.return_value.modified_count = 1
        coll.bulk_write.return_value.matched_count = 1

    def command(self, name, **options):
        if name == "hello":
            return self.hello.copy()
        if name == "replSetGetConfig":
            return {
                "config": {"_id": self.hello["setName"], "settings": {"replicaSetId": self.rid}}
            }
        if name == "connectionStatus":
            assert options == {"showPrivileges": True}
            return {"authInfo": self.info}
        if name == "getCmdLineOpts":
            return {"parsed": self.options}
        assert name == "ping", f"Unexpected command {name}"
        return {"ok": 1}


def pair(names=("origin", "destination")):
    endpoints, servers = [], []
    for i, (name, cls) in enumerate(
        zip(names, (MongoSourceConnector, MongoTargetConnector), strict=True)
    ):
        endpoint = cls(
            {
                "database": name,
                "host": ("alias", "127.0.0.1")[i],
                "username": f"account{i}",
                "password": f"test-value-{i}",
            }
        )
        server = Server(name)
        endpoint._client, endpoint._db = server.client, server.db
        endpoints.append(endpoint)
        servers.append(server)
    return endpoints, servers


def check(endpoints):
    def checked_plan(target, _source_inventory, target_inventory, objects, _hellos, **_kwargs):
        plan = {
            name: "managed" if name in target_inventory else "eligible_create" for name in objects
        }
        target._ownership_plan = {"scope": {}, "records": {}, "new": False, "plan": plan}
        return target._ownership_plan

    from core.connectors.mongodb.objects import provenance

    with patch.object(provenance, "validate_and_plan", side_effect=checked_plan):
        return run_preflight(*endpoints, "mongodb", "mongodb")[0]


def test_different_databases_same_server():
    endpoints, servers = pair()
    servers[1].hello = servers[0].hello
    report = check(endpoints)
    assert report["identity"] == "different database names"
    assert report["endpoints"]["target"]["version"] == "test-version"
    assert report["endpoints"]["source"]["topology"] == "standalone"
    assert report["collection_count"] == 1


@pytest.mark.parametrize(
    "case",
    ["alias", "replica_same", "replica_separate", "standalone_separate", "ambiguous", "restart"],
)
def test_identically_named_database_runtime_identity(case):
    endpoints, (src, dst) = pair(("same", "same"))
    if case == "alias":
        dst.hello = src.hello
    if case.startswith("replica"):
        src.hello["setName"] = dst.hello["setName"] = "same_set_name"
        if case == "replica_same":
            dst.rid = src.rid
    if case == "ambiguous":
        del dst.hello["topologyVersion"]
    if case == "restart":
        src.client.admin.command.side_effect = [src.hello, dst.hello]
    if case.endswith("separate"):
        assert "distinct" in check(endpoints)["identity"]
    else:
        with pytest.raises(MongoMigrationError, match="Same database|Ambiguous"):
            check(endpoints)
        dst.db.list_collections.assert_not_called()


@pytest.mark.parametrize("pattern", ["collection", "global", "anyResource"])
def test_effective_inherited_and_wildcard_grants_allow_new_ordinary_collection(pattern):
    endpoints, (_, dst) = pair()
    dst.db.list_collections.return_value = []
    dst.info["authenticatedUserRoles"] = [{"role": "customInherited"}]
    dst.info["authenticatedUserPrivileges"] = {
        "collection": [
            grant(
                "destination", "", "listCollections", "createCollection", "find", "insert", "update"
            ),
            grant("", "records", "find", "update", "insert"),
        ],
        "global": [
            grant("", "", "listCollections", "createCollection", "find", "update", "insert")
        ],
        "anyResource": [{"resource": {"anyResource": True}, "actions": ["anyAction"]}],
    }[pattern]
    assert check(endpoints)["status"] == "passed"
    dst.db.create_collection.assert_not_called()


@pytest.mark.parametrize(
    ("grants", "error"),
    [
        ([], "Missing privilege: listCollections"),
        ([grant("another_db", "", "listCollections")], "Missing privilege: listCollections"),
        (
            [{"resource": {"cluster": True}, "actions": ["anyAction"]}],
            "Missing privilege: listCollections",
        ),
        (
            [grant("", "", "listCollections", "listIndexes", "find", "insert")],
            "Missing privilege: update",
        ),
        ([grant("", "", "listCollections", "find")], "Missing privilege: createCollection"),
        (None, "Unverifiable"),
        ([{}], "Unverifiable"),
    ],
)
def test_missing_and_unverifiable(grants, error):
    endpoints, (_, dst) = pair()
    dst.db.list_collections.return_value = []
    dst.info["authenticatedUserPrivileges"] = grants
    with pytest.raises(MongoMigrationError, match=error):
        check(endpoints)


@pytest.mark.parametrize("allowed", [True, False])
def test_anonymous_needs_independent_server_evidence(allowed):
    endpoints, (src, _) = pair()
    for key in ("username", "password"):
        del endpoints[0]._config[key]
    src.info = {"authenticatedUsers": [], "authenticatedUserPrivileges": []}
    if allowed:
        assert check(endpoints)["endpoints"]["source"]["authorization"] == "authorization disabled"
    else:
        src.options["security"]["keyFile"] = "protected"
        with pytest.raises(MongoMigrationError, match="Unverifiable anonymous access"):
            check(endpoints)


@pytest.mark.parametrize(
    "response",
    [
        {"msg": "isdbgrid"},
        {"isWritablePrimary": False},
        {"serviceId": ObjectId()},
        {"isreplicaset": True},
    ],
)
def test_unsuitable_topology(response):
    endpoints, (_, dst) = pair()
    dst.hello.update(response)
    with pytest.raises(MongoMigrationError, match="Topology preflight"):
        check(endpoints)


def test_optional_version_but_required_driver_compatibility():
    endpoints, (src, _) = pair()
    src.client.server_info.side_effect = OperationFailure("denied", code=13)
    assert "denied" in check(endpoints)["endpoints"]["source"]["version"]
    src.client.topology_description.check_compatible.side_effect = RuntimeError(
        "incompatible wire versions"
    )
    with pytest.raises(MongoMigrationError, match="incompatible wire versions"):
        check(endpoints)


def test_special_target_and_source_permissions():
    endpoints, (src, dst) = pair()
    dst.db.list_collections.return_value[0].update(
        type="view", options={"viewOn": "base", "pipeline": []}
    )
    with pytest.raises(MongoMigrationError, match="ordinary collections"):
        check(endpoints)
    src.info["authenticatedUserPrivileges"] = [
        grant("origin", "", "listCollections", "listIndexes")
    ]
    with pytest.raises(MongoMigrationError, match="Missing privilege: find"):
        check(endpoints)


@pytest.mark.parametrize(
    ("planned", "missing_action"),
    [("clear_and_reload", "remove"), ("remove_obsolete", "dropCollection")],
)
def test_destructive_full_permissions_fail_before_target_application_writes(
    planned, missing_action
):
    endpoints, (_src, dst) = pair()
    dst.info["authenticatedUserPrivileges"] = [
        grant(
            "destination",
            "",
            "listCollections",
            "listIndexes",
            "find",
            "insert",
            "update",
            "createCollection",
        )
    ]
    from core.connectors.mongodb.objects import provenance

    with (
        patch.object(
            provenance,
            "validate_and_plan",
            return_value={
                "scope": {},
                "records": {},
                "new": False,
                "plan": {"records": planned},
            },
        ),
        pytest.raises(MongoMigrationError, match=f"Missing privilege: {missing_action}"),
    ):
        run_preflight(*endpoints, "mongodb", "mongodb")
    dst.db["records"].delete_many.assert_not_called()
    dst.db["records"].bulk_write.assert_not_called()
    dst.db.create_collection.assert_not_called()


@pytest.mark.parametrize("metadata_case", ["create_index", "validator_bypass"])
def test_metadata_permissions_are_verified_before_any_target_application_write(metadata_case):
    endpoints, (src, dst) = pair()
    source_row = src.db.list_collections.return_value[0]
    target_row = dst.db.list_collections.return_value[0]
    if metadata_case == "create_index":
        src.db["records"].list_indexes.return_value = [
            {"name": "_id_", "key": {"_id": 1}, "v": 2},
            {"name": "by_value", "key": {"value": 1}, "v": 2},
        ]
        missing = "createIndex"
    else:
        source_row["options"] = {"validator": {"value": {"$gt": 0}}}
        target_row["options"] = {"validator": {"value": {"$gt": 0}}}
        missing = "bypassDocumentValidation"
    for server in (src, dst):
        server.options["security"]["authorization"] = "enabled"
    dst.info["authenticatedUserPrivileges"] = [
        grant(
            "destination",
            "",
            "listCollections",
            "listIndexes",
            "find",
            "insert",
            "update",
            "createCollection",
            "remove",
            "dropCollection",
            "collMod",
        )
    ]
    from core.connectors.mongodb.objects import provenance

    plan = {
        "scope": {},
        "records": {"records": {"managed_metadata": {"indexes": {}, "validator": {}}}},
        "new": False,
        "plan": {"records": "clear_and_reload"},
    }
    with (
        patch.object(provenance, "validate_and_plan", return_value=plan),
        pytest.raises(MongoMigrationError, match=f"Missing privilege: {missing}"),
    ):
        run_preflight(*endpoints, "mongodb", "mongodb")
    dst.db["records"].delete_many.assert_not_called()
    dst.db["records"].bulk_write.assert_not_called()
    dst.db.create_collection.assert_not_called()


def test_preflight_reports_source_documents_outside_validator_without_discarding_them():
    endpoints, (src, dst) = pair()
    src.db.list_collections.return_value[0]["options"] = {
        "validator": {"value": {"$gt": 0}},
        "validationLevel": "moderate",
        "validationAction": "warn",
    }
    src.db["records"].count_documents.return_value = 3
    dst.info["authenticatedUserPrivileges"] = [
        grant(
            "destination",
            "",
            "listCollections",
            "listIndexes",
            "find",
            "insert",
            "update",
            "createCollection",
            "collMod",
        )
    ]
    from core.connectors.mongodb.objects import provenance

    plan = {
        "scope": {},
        "records": {},
        "new": False,
        "plan": {"records": "managed"},
    }
    with patch.object(provenance, "validate_and_plan", return_value=plan):
        report, _ = run_preflight(*endpoints, "mongodb", "mongodb")
    item = report["metadata_preflight"]["records"]
    assert item["source_documents_violating_validator"] == 3
    assert item["validator_action"] == "apply"
    src.db["records"].count_documents.assert_called_once_with({"$nor": [{"value": {"$gt": 0}}]})
    dst.db.create_collection.assert_not_called()


def test_post_verification_full_path_uses_checked_inventory_and_reports_capabilities():
    endpoints, (src, dst) = pair()
    for endpoint in endpoints:
        endpoint._client = endpoint._db = None  # normal CLI starts disconnected
    config = {k: {"engine": "mongodb"} for k in ("source", "target")}
    with (
        patch("pymongo.MongoClient", side_effect=[src.client, dst.client]),
        patch("core.connectors.mongodb.objects.provenance.validate_and_plan") as ownership_plan,
        patch.object(MongoTargetConnector, "begin_ownership"),
        patch.object(MongoTargetConnector, "finish_ownership"),
        patch.object(
            MongoTargetConnector,
            "prepare_full_sync",
            return_value={"strategy": "collection-scoped-clear-and-reload", "status": "success"},
        ),
        patch.object(
            MongoTargetConnector,
            "apply_full_sync_metadata",
            return_value={"status": "success", "failed_operations": []},
        ),
        patch.object(
            MongoTargetConnector,
            "validate_mongodb_full",
            return_value={"status": "success", "collections": {}, "mismatches": []},
        ),
        patch.object(MongoTargetConnector, "complete_full_sync_object"),
        patch.object(MongoTargetConnector, "finalize_full_sync"),
        patch("core.connectors.mongodb.objects.provenance.verify_active"),
    ):
        ownership_plan.side_effect = (
            lambda target, _src, target_inventory, objects, _hellos, **_kwargs: {
                "scope": {},
                "records": {},
                "new": False,
                "plan": {
                    name: "managed" if name in target_inventory else "eligible_create"
                    for name in objects
                },
            }
        )
        result = MigrationOrchestrator(*endpoints, config).run_full()
    assert result.get("status") == "success", result
    phases = result["phases"]
    assert phases["full_target_sync"]["status"] == "success"
    assert phases["apply_constraints"]["records"].startswith("handled by MongoDB metadata")
    assert phases["target_modifications"] == "CONFIRMED"
    caps = phases["mongodb_preflight"]["endpoints"]["target"]["capabilities"]
    assert caps["views"]["supported"]
    assert caps["security"]["supported"]
    assert caps["security"]["mode"] == "opt_in_scoped_native_commands"
    assert caps["recovery"]["supported"]
    assert caps["recovery"]["mode"] == "journaled_diagnose_and_rerun"
    assert not caps["cdc"]["supported"]
    assert caps["bson_preservation"]["supported"]
    assert caps["full_overwrite"]["supported"]
    assert caps["ownership"]["supported"]
    assert caps["full"]["mode"] == "partial"
    assert caps["document_upsert"]["supported"]
    src.db.list_collection_names.assert_not_called()
    src.client.close.assert_called_once()
    dst.client.close.assert_called_once()


@pytest.mark.parametrize("plain", [True, False])
@pytest.mark.parametrize("scenario", ["success", "update", "discover"])
def test_normal_cli_preflight_summary_reports_and_cleanup(
    monkeypatch, tmp_path, capsys, plain, scenario
):
    cfg = yaml.safe_load(CONFIG.read_text())
    src, dst = (Server(cfg[role]["connection"]["database"]) for role in ("source", "target"))
    allowed = scenario == "success"
    if scenario == "discover":
        dst.db["records"].list_indexes.side_effect = OperationFailure("target-private", code=13)
    if scenario == "update":
        dst.info["authenticatedUserPrivileges"] = [
            grant("", "", "listCollections", "listIndexes", "find", "insert")
        ]
    monkeypatch.chdir(tmp_path)
    for role in ("source", "target"):
        monkeypatch.setenv(
            "SECRET_" + cfg[role]["connection"]["password_secret"], f"{role}-private"
        )
    monkeypatch.setattr(
        sys,
        "argv",
        ["migration-platform", "--config", str(CONFIG)]
        + (["--no-live-ui"] if plain else [])
        + (["--exit-after-run"] if allowed else []),
    )
    with (
        patch("pymongo.MongoClient", side_effect=[src.client, dst.client]),
        patch.object(cli, "StatusServer"),
        patch("socket.socket"),
        patch.object(cli, "configure_file_logging", return_value="test.log"),
        patch.object(MongoTargetConnector, "ensure_database_exists") as prepare,
        patch.object(MongoTargetConnector, "begin_ownership"),
        patch.object(MongoTargetConnector, "finish_ownership"),
        patch.object(
            MongoTargetConnector,
            "prepare_full_sync",
            return_value={"strategy": "collection-scoped-clear-and-reload", "status": "success"},
        ),
        patch.object(
            MongoTargetConnector,
            "apply_full_sync_metadata",
            return_value={"status": "success", "failed_operations": []},
        ),
        patch.object(
            MongoTargetConnector,
            "validate_mongodb_full",
            return_value={"status": "success", "collections": {}, "mismatches": []},
        ),
        patch.object(MongoTargetConnector, "complete_full_sync_object"),
        patch.object(MongoTargetConnector, "finalize_full_sync"),
        patch("core.connectors.mongodb.objects.provenance.validate_and_plan") as ownership_plan,
        patch("core.connectors.mongodb.objects.provenance.verify_active"),
        pytest.raises(SystemExit) as caught,
    ):
        ownership_plan.side_effect = (
            lambda target, _src, target_inventory, objects, _hellos, **_kwargs: {
                "scope": {},
                "records": {},
                "new": False,
                "plan": {
                    name: "managed" if name in target_inventory else "eligible_create"
                    for name in objects
                },
            }
        )
        cli.main()
    assert caught.value.code == (0 if allowed else 1)
    prepare.assert_not_called()
    src.client.close.assert_called_once()
    dst.client.close.assert_called_once()
    dst.db.create_collection.assert_not_called()
    output = capsys.readouterr().out
    if allowed:
        dst.db["records"].bulk_write.assert_called_once()
        assert (
            "MongoDB preflight passed: different database names; 1 source collection(s)." in output
        )
        assert "SOURCE discovery: 1 object(s), 1 index(es)." in output
        assert "effective privileges" in output
        return
    dst.db["records"].bulk_write.assert_not_called()
    reason = "Missing privilege: update" if scenario == "update" else "unverifiable"
    phase = "Permission preflight" if scenario == "update" else "Discovery preflight"
    assert "target-private" not in output
    for marker in (
        phase,
        "Endpoint: TARGET",
        "Collection: records",
        reason,
        "Target modifications: NONE",
        "Migration status: FAILED",
        "Location:",
        "Audit Log",
        "HTML Report",
    ):
        assert marker in output
    for report in (tmp_path / "reports").glob("*"):
        contents = report.read_text(encoding="utf-8")
        assert "target-private" not in contents
        if "manifest" not in report.name:
            assert reason in contents


def test_bulk_write_diagnostic_withholds_document_and_secret(capsys):
    endpoints, (_, dst) = pair()
    dst.db["records"].bulk_write.side_effect = BulkWriteError(
        {
            "writeErrors": [
                {
                    "code": 11000,
                    "errmsg": "duplicate sensitive-document",
                    "op": {"password": "test-value-1"},
                }
            ]
        }
    )
    with patch("core.connectors.mongodb.objects.provenance.verify_active"):
        result = endpoints[1].upsert_batch("records", iter([{"_id": 1, "x": 1}]))
    message = json.dumps(result.errors) + capsys.readouterr().out
    assert result.failure_count == 1
    assert "11000" in message and "bulk_write" in message and "Location:" in message
    assert "sensitive-document" not in message and "test-value-1" not in message


def test_direct_traceback_and_mixed_engine_report_exclude_raw_driver_context():
    from core.orchestrator import _oracle_exception_diagnostic

    endpoints, (src, _) = pair()
    src.db.list_collections.side_effect = ValueError("sensitive-document")
    with pytest.raises(MongoMigrationError) as caught:
        endpoints[0].get_schema("records")
    trace = "".join(traceback.format_exception(caught.value))
    diagnostic = _oracle_exception_diagnostic(
        caught.value, phase="create_table", object_name="records"
    )
    assert "sensitive-document" not in trace
    assert "sensitive-document" not in json.dumps(diagnostic)
    assert "Error type: ValueError" in trace
