"""Offline coverage for MongoDB collection-scoped FULL replacement."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from bson import Binary, ObjectId

from core.connectors.mongodb import MongoTargetConnector
from core.connectors.mongodb.objects import provenance
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError
from core.reporting.report_builder import ReportBuilder
from tests.unit.test_mongodb_provenance import Ledger, active_record, migration_scope


class DataCollection:
    def __init__(self, documents):
        self.documents = list(documents)

    def delete_many(self, query):
        assert query == {}
        count = len(self.documents)
        self.documents.clear()
        return SimpleNamespace(acknowledged=True, deleted_count=count)

    def with_options(self, **_kwargs):
        return self


class FullSyncDB:
    def __init__(self, record, *, lock_state="ACTIVE"):
        scope = migration_scope()
        rows = [
            {
                "_id": provenance.MARKER_ID,
                "schema_version": provenance.METADATA_SCHEMA_VERSION,
                "scope": scope,
                "created_at": datetime.now(UTC),
            },
            {
                "_id": provenance.LOCK_ID,
                "scope": scope,
                "state": lock_state,
                "run_id": "current-run",
                "updated_at": datetime.now(UTC),
            },
            record,
        ]
        self.ledger = Ledger(rows)
        self.collections = {record["target_name"]: record["target_uuid"]}
        self.data = {record["target_name"]: DataCollection([{"_id": 1}, {"_id": 2}])}
        self.dropped = []
        self.drop_response = {"ok": 1}

    def get_collection(self, _name, **_kwargs):
        return self.ledger

    def __getitem__(self, name):
        return self.data[name]

    def list_collections(self, filter):
        name = filter["name"]
        if name not in self.collections:
            return []
        return [{"name": name, "info": {"uuid": self.collections[name]}}]

    def command(self, command, name, **kwargs):
        assert command == "drop"
        assert kwargs["writeConcern"] == {"w": "majority", "j": True}
        self.dropped.append(name)
        if self.drop_response.get("ok"):
            self.collections.pop(name, None)
            self.data.pop(name, None)
        return self.drop_response


def make_target(name="patients", *, state=provenance.ACTIVE, data=None):
    target_uuid = Binary(ObjectId().binary, 4)
    record = active_record(name, target_uuid)
    record["state"] = state
    db = FullSyncDB(record)
    if data is not None:
        db.data[name] = DataCollection(data)
    target = MongoTargetConnector({"database": "target"})
    target._db = db
    target._ownership_scope = migration_scope()
    target._ownership_run_id = "current-run"
    target._ownership_started = True
    target._ownership_source = SimpleNamespace(_config={"database": "source"})
    target._ownership_plan = {
        "scope": migration_scope(),
        "records": {name: deepcopy(record)},
        "source_objects": [name],
        "plan": {name: "clear_and_reload"},
    }
    return target


def test_full_sync_clears_documents_and_preserves_collection_uuid():
    target = make_target()
    uuid = target._db.collections["patients"]
    report = {"managed_collections_cleared": [], "documents_removed": 0, "failed_operations": []}

    target._prepare_clear_and_reload("patients", report)

    assert target._db.data["patients"].documents == []
    assert target._db.collections["patients"] == uuid
    assert target._db.ledger.rows["patients"]["state"] == provenance.PENDING_LOAD
    assert report["documents_removed"] == 2
    assert report["managed_collections_cleared"] == [
        {"collection": "patients", "documents_removed": 2}
    ]


def test_empty_managed_collection_is_preserved_and_marked_for_reload():
    target = make_target(data=[])
    uuid = target._db.collections["patients"]
    report = {"managed_collections_cleared": [], "documents_removed": 0, "failed_operations": []}
    target._prepare_clear_and_reload("patients", report)
    assert target._db.collections["patients"] == uuid
    assert report["documents_removed"] == 0
    target.complete_full_sync_object("patients")
    assert target._db.ledger.rows["patients"]["state"] == provenance.ACTIVE


def test_failed_clear_retains_retryable_ownership_intent(monkeypatch):
    target = make_target()
    monkeypatch.setattr(
        target._db.data["patients"],
        "delete_many",
        lambda _query: (_ for _ in ()).throw(RuntimeError("simulated target failure")),
    )
    report = {"managed_collections_cleared": [], "documents_removed": 0, "failed_operations": []}
    with pytest.raises(MongoMigrationError, match="delete_many"):
        target._prepare_clear_and_reload("patients", report)
    assert target._db.ledger.rows["patients"]["state"] == provenance.FAILED
    assert (
        target._db.collections["patients"]
        == target._ownership_plan["records"]["patients"]["target_uuid"]
    )
    assert report["status"] == "failed"


def test_obsolete_collection_drop_is_uuid_guarded_and_journaled():
    target = make_target("obsolete")
    target._ownership_plan["plan"] = {"obsolete": "remove_obsolete"}
    target._ownership_plan["source_objects"] = []
    report = {"obsolete_managed_collections_removed": [], "failed_operations": []}
    target._remove_obsolete_collection("obsolete", report)
    assert target._db.dropped == ["obsolete"]
    assert target._db.ledger.rows["obsolete"]["state"] == provenance.REMOVED
    assert report["obsolete_managed_collections_removed"] == ["obsolete"]


def test_drop_failure_keeps_managed_collection_retryable():
    target = make_target("obsolete")
    target._ownership_plan["plan"] = {"obsolete": "remove_obsolete"}
    target._ownership_plan["source_objects"] = []
    target._db.drop_response = {"ok": 0}
    report = {"obsolete_managed_collections_removed": [], "failed_operations": []}
    with pytest.raises(MongoMigrationError, match="drop_collection"):
        target._remove_obsolete_collection("obsolete", report)
    assert target._db.ledger.rows["obsolete"]["state"] == provenance.FAILED
    assert (
        target._db.collections["obsolete"]
        == target._ownership_plan["records"]["obsolete"]["target_uuid"]
    )


def test_independent_collections_and_reserved_ledger_are_never_in_full_plan():
    target = make_target()
    target._ownership_plan["plan"] = {
        "patients": "clear_and_reload",
        "manual": "independent",
    }
    target._ownership_plan["records"]["manual"] = None
    target._db.collections["manual"] = Binary(ObjectId().binary, 4)
    target._db.data["manual"] = DataCollection([{"_id": "manual"}])
    report = target.prepare_full_sync()
    assert target._db.data["manual"].documents == [{"_id": "manual"}]
    assert provenance.METADATA_COLLECTION not in target._db.dropped
    assert report["independent_collections_preserved"] == ["manual"]


def test_unacknowledged_drop_does_not_claim_success():
    target = make_target("obsolete")
    target._ownership_plan["plan"] = {"obsolete": "remove_obsolete"}
    target._ownership_plan["source_objects"] = []
    target._db.drop_response = {"ok": 0}
    report = {"obsolete_managed_collections_removed": [], "failed_operations": []}
    with pytest.raises(RuntimeError):
        target._remove_obsolete_collection("obsolete", report)
    assert report["obsolete_managed_collections_removed"] == []


def test_full_preparation_refuses_missing_active_ownership_record():
    target = make_target()
    target._ownership_plan["records"].clear()
    report = {"managed_collections_cleared": [], "documents_removed": 0, "failed_operations": []}
    with pytest.raises(CheckFailed):
        target._prepare_clear_and_reload("patients", report)


def test_collection_uuid_is_rechecked_immediately_before_clear():
    target = make_target()
    target._db.collections["patients"] = Binary(ObjectId().binary, 4)
    original_documents = list(target._db.data["patients"].documents)
    report = {"managed_collections_cleared": [], "documents_removed": 0, "failed_operations": []}
    with pytest.raises(MongoMigrationError, match="UUID changed"):
        target._prepare_clear_and_reload("patients", report)
    assert target._db.data["patients"].documents == original_documents
    assert report["documents_removed"] == 0


def test_full_plan_cannot_clear_or_drop_reserved_ownership_collection():
    target = make_target()
    target._ownership_plan["plan"] = {provenance.METADATA_COLLECTION: "remove_obsolete"}
    with pytest.raises(RuntimeError, match="reserved ownership collection"):
        target.prepare_full_sync()
    assert target._db.dropped == []
    assert provenance.MARKER_ID in target._db.ledger.rows


def test_full_sync_report_displays_actual_mongodb_operation_counts():
    phases = {
        "full_target_sync": {
            "strategy": "collection-scoped-clear-and-reload",
            "status": "success",
            "collections_discovered": ["patients", "visits"],
            "created": ["visits"],
            "managed_collections_cleared": [{"collection": "patients", "documents_removed": 3}],
            "documents_removed": 3,
            "obsolete_managed_collections_removed": ["old"],
            "independent_collections_preserved": ["manual"],
            "failed_operations": [],
            "partial_target_state": "none",
        }
    }
    section = ReportBuilder({"phases": phases}, 0.0, 1.0)._full_sync_section(phases)
    for value in (
        "Collections discovered: 2",
        "Collections created: 1",
        "Managed collections cleared: 1",
        "Documents removed: 3",
        "Obsolete managed collections removed: 1",
        "Independent collections preserved: 1",
    ):
        assert value in section


def test_mongodb_report_uses_mongodb_terms_and_actual_read_counts():
    phases = {
        "mongodb_preflight": {"status": "passed", "collection_count": 1},
        "discover": {"objects": ["billing"]},
        "full_target_sync": {
            "status": "success",
            "collections_discovered": ["billing"],
            "documents_attempted": 3,
            "documents_loaded": 2,
            "documents_failed": 1,
            "views": {"status": "success"},
        },
        "data": {
            "status": "PARTIAL_SUCCESS",
            "documents_read": 3,
            "success": 2,
            "failure": 1,
            "tables": {"billing": {"status": "FAILED", "documents_read": 3}},
        },
        "mongodb_view_sync": {
            "status": "success",
            "created": [],
            "updated": [],
            "unchanged": [],
            "removed": [],
            "preserved": [],
        },
        "target_modifications": "CONFIRMED",
    }
    html_report = ReportBuilder(
        {"run_id": "mongo-report", "status": "failed", "mode": "full", "phases": phases},
        0.0,
        1.0,
    ).build_html()
    assert "Collections discovered" in html_report
    assert "SOURCE BSON documents read" in html_report
    assert "Documents acknowledged by TARGET" in html_report
    assert 'MongoDB views synchronized</div><div class="card-value">0' in html_report
    assert "MongoDB Document Migration" in html_report
    assert 'Migration Timeline <span class="section-sub">(8 phases)' in html_report
    assert '<div class="phase-name">🔌 Connect</div>' in html_report
    assert "MongoDB Recovery" not in html_report
    for relational_term in (
        "Schemas</div>",
        "Custom Types</div>",
        "MQTs</div>",
        "Sequences</div>",
        "Grants</div>",
    ):
        assert relational_term not in html_report
    assert "SOURCE BSON documents read: 3" in html_report
    assert "Failed document operations: 1" in html_report


def test_mongodb_terminal_summary_uses_collection_and_actual_document_counts(capsys):
    from migration_platform.__main__ import print_data_load_statuses

    print_data_load_statuses(
        {
            "phases": {
                "mongodb_preflight": {"status": "passed"},
                "data": {
                    "documents_read": 2,
                    "counts": {"SUCCESS": 1, "FAILED": 0, "SKIPPED": 0},
                    "tables": {
                        "records": {
                            "status": "SUCCESS",
                            "reason": "loaded",
                            "documents_read": 2,
                        }
                    },
                },
            }
        }
    )
    output = capsys.readouterr().out
    assert "MongoDB Collections : SUCCESS 1, FAILED 0, SKIPPED 0" in output
    assert "SOURCE BSON documents actually read: 2" in output
    assert "[SUCCESS] Collection records; SOURCE BSON documents read 2: loaded" in output
