"""Content-level MongoDB validation tests without a live server."""

from types import SimpleNamespace

import pytest
from bson import BSON, Int64
from bson.codec_options import CodecOptions, UuidRepresentation
from bson.raw_bson import RawBSONDocument

from core.connectors.mongodb.objects.validation import compare_collections
from core.connectors.mongodb.target import MongoTargetConnector
from core.reporting.report_builder import ReportBuilder


class Cursor:
    def __init__(self, documents):
        self.documents = list(documents)

    def sort(self, *_args):
        self.documents.sort(key=lambda item: item["_id"])
        return self

    def batch_size(self, _size):
        return self

    def __iter__(self):
        return iter(self.documents)

    def __next__(self):
        if not hasattr(self, "_iterator"):
            self._iterator = iter(self.documents)
        return next(self._iterator)

    def close(self):
        pass


class Collection:
    def __init__(self, documents, fail=None):
        self.documents = documents
        self.fail = fail

    def find(self, query=None):
        if self.fail and (self.fail == "all" or query):
            error = RuntimeError("secret-document-id and secret-document-body password=hidden")
            error.code = 8123
            raise error
        codec = CodecOptions(
            document_class=RawBSONDocument, uuid_representation=UuidRepresentation.UNSPECIFIED
        )
        documents = self.documents
        if query:
            ids = query["_id"]["$in"]
            documents = [doc for doc in documents if any(doc["_id"] == item for item in ids)]
        return Cursor([RawBSONDocument(BSON.encode(doc), codec_options=codec) for doc in documents])


class Database:
    def __init__(self, docs):
        self.collections = {"patients": Collection(docs)}

    def get_collection(self, name, **_kwargs):
        return self.collections[name]


def connectors(source_docs, target_docs, ttl=False):
    config = {"host": "mongo.example", "port": 27017, "database": "clinical"}
    source = SimpleNamespace(_db=Database(source_docs), _batch_size=2, _config=config)
    target = SimpleNamespace(
        _db=Database(target_docs),
        _metadata_plan={"patients": {"ttl_present": ttl}},
        _config={**config, "host": "target.example"},
    )
    return source, target


@pytest.mark.parametrize(
    ("failure_role", "expected_operation"),
    [
        ("source", "find/getMore BSON validation scan"),
        ("target", "find target documents by source _id batch"),
    ],
)
def test_validation_driver_diagnostics_are_role_scoped_and_sanitized(
    failure_role, expected_operation
):
    source, target = connectors(
        [{"_id": "secret-document-id", "v": "secret-document-body"}],
        [{"_id": "secret-document-id"}],
    )
    endpoint = source if failure_role == "source" else target
    endpoint._db.collections["patients"].fail = "all" if failure_role == "source" else "query"

    with pytest.raises(RuntimeError) as caught:
        compare_collections(source, target, "patients")

    diagnostic = str(caught.value)
    assert f"Endpoint: {failure_role.upper()}" in diagnostic
    assert "Database: clinical" in diagnostic
    assert "Collection: patients" in diagnostic
    assert f"Operation: {expected_operation}" in diagnostic
    assert "8123" in diagnostic
    assert "Location:" in diagnostic
    assert "secret-document-id" not in diagnostic
    assert "secret-document-body" not in diagnostic
    assert "hidden" not in diagnostic


@pytest.mark.parametrize(
    ("final_objects", "expected_status"),
    [
        ({"manual": "capped"}, "success"),
        ({}, "failed"),
        ({"manual": "ordinary"}, "failed"),
    ],
)
def test_final_inventory_checks_independent_target_object_names_and_kinds(
    final_objects, expected_status, monkeypatch
):
    target = MongoTargetConnector({"host": "target", "database": "clinical"})
    target._ownership_plan = {
        "plan": {"patients": "managed", "manual": "independent"},
        "independent_target_inventory": {"manual": {"kind": "capped"}},
    }
    target._metadata_plan = {}
    target_inventory = {
        name: SimpleNamespace(kind=kind)
        for name, kind in {"patients": "ordinary", **final_objects}.items()
    }
    monkeypatch.setattr(target, "discover_inventory", lambda: target_inventory)
    source = SimpleNamespace(
        discover_inventory=lambda: {"patients": SimpleNamespace(kind="ordinary")}
    )
    monkeypatch.setattr(
        "core.connectors.mongodb.objects.provenance.verify_active", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "core.connectors.mongodb.objects.validation.compare_collections",
        lambda *_args, **_kwargs: {"status": "success", "mismatches": []},
    )

    result = target.validate_mongodb_full(source)
    assert result["status"] == expected_status
    assert result["independent_target_objects_missing"] == (
        [] if "manual" in final_objects else ["manual"]
    )
    assert result["independent_target_object_kinds_changed"] == (
        ["manual"] if final_objects.get("manual") == "ordinary" else []
    )


def test_equal_counts_with_different_values_fail_content_validation():
    source, target = connectors([{"_id": 1, "value": "source"}], [{"_id": 1, "value": "target"}])
    result = compare_collections(source, target, "patients")
    assert result["status"] == "failed"
    assert result["matched"] == 0
    assert result["mismatched"] == 1
    assert result["source_documents_read"] == 2
    assert result["target_documents_read"] == 2
    assert result["source_unique_documents"] == 1
    assert result["target_unique_documents"] == 1
    assert "source-value-secret" not in str(result) and "target-value-secret" not in str(result)


def test_bson_numeric_type_mismatch_is_detected():
    source, target = connectors([{"_id": 1, "value": 1}], [{"_id": 1, "value": Int64(1)}])
    result = compare_collections(source, target, "patients")
    assert result["status"] == "failed"
    assert result["mismatched"] == 1


def test_missing_and_extra_identifiers_are_reported_without_values():
    source, target = connectors([{"_id": 1}, {"_id": 3}], [{"_id": 1}, {"_id": 2}])
    result = compare_collections(source, target, "patients")
    assert result["missing"] == 1
    assert result["extra"] == 1
    assert result["status"] == "failed"


def test_ttl_expiration_makes_content_validation_uncertain():
    source, target = connectors([{"_id": 1}], [{"_id": 1}], ttl=True)
    result = compare_collections(source, target, "patients")
    assert result["status"] == "uncertain"
    assert result["ttl_limited"] is True


def test_html_report_marks_mongodb_uncertainty_and_omits_relational_phases():
    report = ReportBuilder(
        {
            "run_id": "mongo-run",
            "mode": "full",
            "status": "failed",
            "phases": {
                "mongodb_preflight": {"status": "passed"},
                "mongodb_content_validation": {"status": "uncertain", "collections": {}},
            },
        },
        0.0,
        1.0,
    ).build_html()
    assert "MongoDB BSON Validation" in report
    assert "phase-warn" in report
    assert "Create Tables" not in report


def test_mongodb_json_and_html_separate_physical_reads_from_unique_documents():
    result = {
        "run_id": "mongo-counts",
        "mode": "full",
        "status": "success",
        "phases": {
            "mongodb_preflight": {"status": "passed"},
            "extensions": {"status": "skipped"},
            "create_sequences": {"status": "skipped"},
            "apply_sequence_ownership": {"status": "skipped"},
            "advance_sequences": {"status": "skipped"},
            "mongodb_content_validation": {
                "status": "success",
                "collections": {
                    "patients": {
                        "source_documents_read": 4,
                        "target_documents_read": 4,
                        "source_unique_documents": 2,
                        "target_unique_documents": 2,
                    },
                },
            },
            "full_target_sync": {"status": "success", "views": {"status": "not_applicable"}},
        },
    }
    builder = ReportBuilder(result, 0.0, 1.0)
    report = builder.build_json()
    assert "extensions" not in report["phases"]
    assert "create_sequences" not in report["phases"]
    assert "apply_sequence_ownership" not in report["phases"]
    assert "advance_sequences" not in report["phases"]
    html = builder.build_html()
    assert "Extensions" not in html
    assert "4 SOURCE physical reads" in html
    assert "2 unique SOURCE documents" in html
    assert "not_applicable" in html


def test_mongodb_html_and_json_report_migration_document_totals():
    result = {
        "run_id": "mongo-result-stats",
        "mode": "full",
        "status": "success",
        "phases": {
            "mongodb_preflight": {"status": "passed"},
            "discover": {"objects": ["billing"]},
            "mongodb_objects": {
                "billing": {
                    "status": "SUCCESS",
                    "documents_read": 8,
                    "success": 8,
                    "failure": 0,
                }
            },
            "data": {
                "status": "SUCCESS",
                "tables": {
                    "billing": {
                        "status": "SUCCESS",
                        "documents_read": 8,
                    }
                },
            },
            "full_target_sync": {"status": "success", "documents_loaded": 8, "documents_failed": 0},
        },
    }
    builder = ReportBuilder(result, 0.0, 1.0)
    json_report = builder.build_json()
    html_report = builder.build_html()

    assert json_report["phases"]["mongodb_objects"]["billing"]["documents_read"] == 8
    assert json_report["phases"]["full_target_sync"]["documents_loaded"] == 8
    assert "Documents per Collection" in html_report
    assert "SOURCE documents read" in html_report
    assert "TARGET acknowledged" in html_report
    assert "billing" in html_report


def test_live_dashboard_uses_mongodb_phases_without_changing_relational_template():
    from core.status_server import _DASHBOARD_HTML, _dashboard_html

    assert _dashboard_html() == _DASHBOARD_HTML
    dashboard = _dashboard_html(mongodb=True)
    assert "mongodb_preflight" in dashboard and "mongodb_content_validation" in dashboard
    assert "apply_sequence_ownership" not in dashboard
    assert "advance_sequences" not in dashboard
    assert "extensions" not in dashboard and "grants" not in dashboard
    assert "Collection Statistics" in dashboard


def test_mongodb_html_uses_collection_terminology_and_empty_state():
    result = {
        "run_id": "mongo-terms",
        "mode": "full",
        "status": "success",
        "phases": {
            "mongodb_preflight": {"status": "passed"},
            "discover": {"objects": ["billing"]},
            "mongodb_objects": {"billing": {"documents_read": 2, "success": 2, "failure": 0}},
            "data": {"tables": {"billing": {"status": "success"}}},
            "validation": {
                "mode": "bson",
                "checks": {
                    "billing": {
                        "match": True,
                        "source_count": 2,
                        "target_count": 2,
                    }
                },
            },
        },
    }
    html = ReportBuilder(result, 0.0, 1.0).build_html()
    assert "Documents per Collection" in html
    assert "<th>Collection</th>" in html
    assert "Rows Per Table" not in html
    assert "<th>Table</th>" not in html

    empty = ReportBuilder(
        {
            "run_id": "mongo-empty",
            "mode": "full",
            "status": "success",
            "phases": {"mongodb_preflight": {"status": "passed"}, "discover": {"objects": []}},
        },
        0.0,
        1.0,
    ).build_html()
    assert "No collection data" in empty
    assert "No table data" not in empty
