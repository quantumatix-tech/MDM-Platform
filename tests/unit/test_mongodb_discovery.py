"""Offline catalog and FULL workflow tests with database-scoped PyMongo responses."""

import json
from collections import defaultdict
from unittest.mock import MagicMock, patch

import pytest
from bson import BSON, SON, Binary, Decimal128, Int64, ObjectId, Regex
from pymongo.errors import OperationFailure

from core.connectors.mongodb.preflight import MongoMigrationError, run_preflight
from core.orchestrator import MigrationOrchestrator
from tests.unit.test_mongodb_preflight import check, grant, pair


def descriptor(name, kind="collection", **options):
    return {"name": name, "type": kind, "options": options, "info": {"readOnly": kind == "view"}}


def index(name, key, **options):
    return {"name": name, "key": key, "v": 2, **options}


ID = index("_id_", {"_id": 1})


def catalog(server, rows, indexes=None):
    collections = defaultdict(MagicMock)
    server.db.__getitem__.side_effect = collections.__getitem__
    server.db.get_collection.side_effect = lambda name, **_options: collections[name]
    server.db.list_collections.return_value = rows
    for row in rows:
        name = row["name"]
        collections[name].list_indexes.return_value = (indexes or {}).get(name, [ID])
        collections[name].count_documents.return_value = 0
    return collections


def test_native_catalog_fidelity_and_database_scope():
    (source, _), (src, _) = pair()
    name = "客户.sales & returns"
    literal = Decimal128("1.000000000001")
    opts = {
        "validator": {"x": {"$gte": literal}},
        "validationLevel": "moderate",
        "validationAction": "warn",
        "collation": {"locale": "fr"},
    }
    row = descriptor(name, **opts)
    row["info"]["uuid"] = Binary(bytes(range(16)), 4)
    row["idIndex"] = ID
    views = [
        {
            "$lookup": {
                "from": "other",
                "as": "o",
                "pipeline": [{"$unionWith": {"coll": "archive", "pipeline": []}}],
            }
        },
        {"$facet": {"walk": [{"$graphLookup": {"from": "graph"}}]}},
        {"$match": {"x": literal}},
        {"$project": {"constant": {"$literal": {"$unionWith": "literal-only"}}}},
    ]
    view = descriptor("report", "view", viewOn=name, pipeline=views, collation={"locale": "fr"})
    indexes = [
        ID,
        index("compound", SON([("b", -1), ("a", 1)]), unique=True, sparse=True),
        index("expiry", {"date": 1}, expireAfterSeconds=Int64(300)),
        index("partial", {"x": 1}, partialFilterExpression={"x": Regex("^ok")}, hidden=True),
        index(
            "search",
            {"_fts": "text", "_ftsx": 1},
            weights={"title": 2},
            textIndexVersion=3,
            default_language="english",
            language_override="lang",
        ),
        index("sphere", {"place": "2dsphere"}, **{"2dsphereIndexVersion": 3}),
        index("plane", {"p": "2d"}, bits=26, min=-180, max=180),
        index("hash", {"digest": "hashed"}),
        index(
            "wild",
            {"$**": 1},
            wildcardProjection={"data": 1},
            collation={"locale": "simple"},
            futureSetting={"token": ObjectId()},
            ns="original.namespace",
        ),
    ]
    collections = catalog(src, [row, view, descriptor("empty")], {name: indexes})
    # Neither an empty cursor nor mixed document shapes may determine a definition.
    collections[name].find.return_value = [{"a": 1}, {"b": [3, "x"]}]
    items = source.discover_inventory()
    assert set(source.list_objects()) == {name, "empty"}
    assert source.get_schema("empty").columns == source.get_schema(name).columns == []
    assert BSON.encode(items[name].definition) == BSON.encode(row)
    assert BSON.encode(items["report"].definition) == BSON.encode(view)
    assert items["report"].dependencies == (name, "other", "archive", "graph")
    for raw in indexes:
        item = items[name].indexes[raw["name"]]
        assert BSON.encode(item.definition) == BSON.encode(raw)
        assert item.keys == tuple(raw["key"].items())
        assert item.default_id == (raw["name"] == "_id_")
    wild = items[name].indexes["wild"]
    assert wild.server_metadata == {"v": 2, "ns": "original.namespace"}
    assert wild.options["futureSetting"] == indexes[-1]["futureSetting"]
    with pytest.raises(MongoMigrationError, match="ordinary collections"):
        list(source.export_full("report"))
    src.client.list_databases.assert_not_called()
    src.db.list_collections.assert_called_once_with()
    collections["report"].list_indexes.assert_not_called()
    for coll in collections.values():
        coll.find_one.assert_not_called()
        coll.find.assert_not_called()
        coll.bulk_write.assert_not_called()
    src.db.create_collection.assert_not_called()


def test_list_collections_id_index_collation_matches_expanded_list_indexes_definition():
    (source, _), (src, _) = pair()
    collation = {"locale": "en", "strength": 2}
    expanded = {
        "locale": "en",
        "caseLevel": False,
        "caseFirst": "off",
        "strength": 2,
        "numericOrdering": False,
        "alternate": "non-ignorable",
        "maxVariable": "punct",
        "normalization": False,
        "backwards": False,
        "version": "57.1",
    }
    row = descriptor("collation_test", collation=collation)
    row["idIndex"] = index("_id_", {"_id": 1}, unique=True, collation=collation)
    indexes = [index("_id_", {"_id": 1}, unique=True, collation=expanded)]
    catalog(src, [row], {"collation_test": indexes})

    inventory = source.discover_inventory()

    assert inventory["collation_test"].indexes["_id_"].options["collation"] == expanded


@pytest.mark.parametrize(
    ("row", "kind"),
    [
        (descriptor("c", capped=True, size=1024), "capped"),
        (descriptor("ts", "timeseries", timeseries={"timeField": "t"}), "time-series"),
        (descriptor("cluster", clusteredIndex={"key": {"_id": 1}, "unique": True}), "clustered"),
        (descriptor("qa", encryptedFields={"fields": []}), "encrypted"),
        (descriptor("future", "futureType"), "unknown type futureType"),
        (descriptor("futureOption", futureMode={"sensitive": 1}), "unsupported options"),
        (descriptor("system.views"), "system"),
        (descriptor("readable"), "ordinary"),
    ],
)
def test_classification_and_matching_target_blockers(row, kind):
    endpoints, (src, dst) = pair()
    name = row["name"]
    catalog(src, [descriptor(name)])
    target = catalog(dst, [row])
    item = endpoints[1].discover_inventory()[name]
    assert item.kind == kind
    if kind == "system":
        assert check(endpoints)["collection_count"] == 0
        target[name].list_indexes.assert_not_called()
    elif kind == "ordinary":
        assert not item.blockers
    else:
        with pytest.raises(MongoMigrationError, match="Endpoint: TARGET") as error:
            check(endpoints)
        assert kind in str(error.value)
        assert "sensitive" not in str(error.value)
    dst.db.create_collection.assert_not_called()
    target[name].bulk_write.assert_not_called()


@pytest.mark.parametrize("structure", ["canonical", "missing-files", "nonunique", "wrong-order"])
def test_gridfs_requires_both_collections_and_index_evidence(structure):
    (source, _), (src, _) = pair()
    files, chunks = "media.files", "media.chunks"
    fk = SON([("filename", 1), ("uploadDate", 1)])
    ck = SON([("files_id", 1), ("n", 1)])
    rows = [descriptor(chunks)]
    if structure != "missing-files":
        rows.append(descriptor(files))
    if structure == "wrong-order":
        ck = SON(reversed(ck.items()))
    catalog(
        src,
        rows,
        {
            chunks: [ID, index("parts", ck, unique=structure != "nonunique")],
            files: [ID, index("file_info", fk)],
        },
    )
    items = source.discover_inventory()
    assert {item.kind for item in items.values()} == (
        {"GridFS"} if structure == "canonical" else {"ordinary"}
    )


@pytest.mark.parametrize(
    "case",
    [
        "missing-type",
        "missing-info",
        "missing-options",
        "name-only",
        "duplicate-collection",
        "duplicate-index",
        "missing-keys",
        "missing-id",
        "id-disagreement",
        "truncated-collections",
        "truncated-indexes",
        "incomplete-view",
    ],
)
def test_partial_or_malformed_inventory_never_cached(case):
    (source, _), (src, _) = pair()
    row = descriptor("coll")
    coll = catalog(src, [row])["coll"]
    source.discover_inventory()

    def truncated(first):
        yield first
        raise OperationFailure("sensitive-filter", code=43, details={"codeName": "CursorNotFound"})

    if case.startswith("missing-") and case.split("-")[1] in {"type", "info", "options"}:
        del row[case.split("-")[1]]
    elif case == "name-only":
        src.db.list_collections.return_value = [{"name": "coll"}]
    elif case == "duplicate-collection":
        src.db.list_collections.return_value = [row, row]
    elif case == "duplicate-index":
        coll.list_indexes.return_value = [ID, ID]
    elif case == "missing-keys":
        coll.list_indexes.return_value = [{"name": "index"}]
    elif case == "missing-id":
        coll.list_indexes.return_value = []
    elif case == "id-disagreement":
        row["idIndex"] = index("_id_", {"different": 1})
    elif case == "incomplete-view":
        row.update(type="view")
    elif case == "truncated-collections":
        src.db.list_collections.return_value = truncated(row)
    else:
        coll.list_indexes.return_value = truncated(ID)
    with pytest.raises(MongoMigrationError) as exc:
        source.discover_inventory()
    message = str(exc.value)
    assert "Discovery preflight" in message and "Target modifications: NONE" in message
    assert "sensitive-filter" not in message
    if case.startswith("truncated"):
        assert "Error code: 43" in message and "CursorNotFound" in message
    assert source._inventory is None


@pytest.mark.parametrize("confirmed", [True, False])
def test_target_only_index_access_must_be_verified(confirmed):
    endpoints, (_, dst) = pair()
    coll = catalog(dst, [descriptor("independent")])["independent"]
    if confirmed:
        dst.info["authenticatedUserPrivileges"] = [grant("", "", "listCollections")]
    else:
        coll.list_indexes.side_effect = OperationFailure("denied private-payload", code=13)
    with pytest.raises(MongoMigrationError) as error:
        check(endpoints)
    text = str(error.value)
    assert all(
        s in text
        for s in [
            "Collection: independent",
            "Operation: listIndexes",
            "Database: destination",
            "Endpoint: TARGET",
            "Location:",
            "Suggested resolution:",
            "Migration status: FAILED",
            "Target modifications: NONE",
        ]
    )
    if confirmed:
        assert "Missing privilege: listIndexes" in text
        coll.list_indexes.assert_not_called()
    else:
        assert "unverifiable" in text and "Error code: 13" in text and "private-payload" not in text
    dst.db.create_collection.assert_not_called()
    coll.bulk_write.assert_not_called()


@pytest.mark.parametrize("blocker", ["view", "readOnly", "id-option"])
def test_full_stops_before_any_write_and_reports_blockers(blocker, monkeypatch):
    # Registration is an independent prerequisite; keep this test focused on
    # unsupported catalog options without changing its no-write assertions.
    monkeypatch.setattr("core.connectors.mongodb.objects.identity.verify_pair", lambda *_: None)
    endpoints, (src, dst) = pair()
    row = descriptor("blocked")
    indexes = [ID]
    if blocker == "readOnly":
        row["info"]["readOnly"] = True
    elif blocker == "id-option":
        indexes = [dict(ID, futureOption="private-literal")]
    else:
        row = descriptor(
            "blocked", "view", viewOn="plain", pipeline=[{"$match": {"v": "private-literal"}}]
        )
    row["info"]["uuid"] = Binary(bytes(range(16)), 4)
    source = catalog(src, [descriptor("plain"), row], {"blocked": indexes})
    target = catalog(dst, [])
    config = {role: {"engine": "mongodb"} for role in ("source", "target")}
    with patch("pymongo.MongoClient", side_effect=[src.client, dst.client]):
        result = MigrationOrchestrator(*endpoints, config).run_full()
    assert result["status"] == "failed"
    report = result["phases"]["mongodb_preflight"]
    assert report["status"] == "failed"
    if blocker != "id-option":
        assert report["endpoints"]["source"]["inventory"]["blocked"]["copy_blockers"]
    else:
        assert "unsupported option" in report["error"]
    assert result["phases"]["target_modifications"] == "NONE"
    assert "private-literal" not in json.dumps(result)
    dst.db.create_collection.assert_not_called()
    for name in ["plain", "blocked"]:
        source[name].find.assert_not_called()
        target[name].bulk_write.assert_not_called()


@pytest.mark.parametrize(
    ("unsupported_kind", "expected_reason"),
    [
        ("capped", "capped"),
        ("time-series", "time-series"),
        ("clustered", "clustered"),
        ("GridFS", "GridFS"),
        ("encrypted", "encrypted"),
        ("unsupported options", "unsupported options"),
        ("unknown type futureType", "unknown type futureType"),
    ],
)
def test_full_rejects_unsupported_source_collections_before_target_changes(
    unsupported_kind, expected_reason, monkeypatch
):
    monkeypatch.setattr("core.connectors.mongodb.objects.identity.verify_pair", lambda *_: None)
    endpoints, (src, dst) = pair()
    rows = [descriptor("items")]
    indexes = {"items": [ID]}
    if unsupported_kind == "GridFS":
        rows.extend([descriptor("qa_bucket.files"), descriptor("qa_bucket.chunks")])
        indexes.update(
            {
                "qa_bucket.files": [
                    ID,
                    index("filename_uploadDate", {"filename": 1, "uploadDate": 1}),
                ],
                "qa_bucket.chunks": [
                    ID,
                    index("files_id_n", {"files_id": 1, "n": 1}, unique=True),
                ],
            }
        )
        object_name = "qa_bucket.chunks"
    elif unsupported_kind == "capped":
        rows.append(descriptor("qa_capped", capped=True, size=1024))
        object_name = "qa_capped"
    elif unsupported_kind == "time-series":
        rows.append(descriptor("qa_timeseries", "timeseries", timeseries={"timeField": "at"}))
        object_name = "qa_timeseries"
    elif unsupported_kind == "clustered":
        rows.append(descriptor("qa_clustered", clusteredIndex={"key": {"_id": 1}, "unique": True}))
        object_name = "qa_clustered"
    elif unsupported_kind == "encrypted":
        rows.append(descriptor("qa_encrypted", encryptedFields={"fields": []}))
        object_name = "qa_encrypted"
    elif unsupported_kind == "unsupported options":
        rows.append(descriptor("qa_future_option", futureOption={"mode": "opaque"}))
        object_name = "qa_future_option"
    else:
        rows.append(descriptor("qa_future_type", "futureType"))
        object_name = "qa_future_type"
    source = catalog(src, rows, indexes)
    target = catalog(dst, [])
    audit_events = []
    monkeypatch.setattr(
        "core.connectors.mongodb.preflight.audit_log",
        lambda phase, status, details=None, **_kwargs: audit_events.append(
            {"phase": phase, "status": status, "details": details}
        ),
    )
    config = {role: {"engine": "mongodb"} for role in ("source", "target")}
    with patch("pymongo.MongoClient", side_effect=[src.client, dst.client]):
        result = MigrationOrchestrator(*endpoints, config).run_full()

    assert result["status"] == "failed"
    assert result["phases"]["target_modifications"] == "NONE"
    unsupported = result["phases"]["mongodb_preflight"]["unsupported_collections"]
    assert unsupported["status"] == "blocked"
    if unsupported_kind == "GridFS":
        object_name = "qa_bucket.files"
    assert {item["name"] for item in unsupported["objects"]} == (
        {"qa_bucket.files", "qa_bucket.chunks"} if unsupported_kind == "GridFS" else {object_name}
    )
    assert object_name in result["error"] and expected_reason in result["error"]
    assert any(
        event["phase"] == "mongodb_unsupported_collections"
        and event["status"] == "blocked"
        and object_name in repr(event["details"])
        for event in audit_events
    )
    from core.reporting.report_builder import ReportBuilder

    report_builder = ReportBuilder(result, 0.0, 1.0)
    assert object_name in repr(report_builder.build_json())
    assert object_name in report_builder.build_html()
    dst.db.create_collection.assert_not_called()
    assert not any(coll.bulk_write.called for coll in target.values())
    assert not any(coll.find.called for coll in source.values())


def test_full_still_filters_internal_system_collections_and_supports_views(monkeypatch):
    monkeypatch.setattr("core.connectors.mongodb.objects.identity.verify_pair", lambda *_: None)
    endpoints, (src, dst) = pair()
    src.client.server_info.return_value = {"version": "8.0.0"}
    dst.client.server_info.return_value = {"version": "8.0.0"}
    source = catalog(
        src,
        [
            descriptor("items"),
            descriptor("system.profile"),
            descriptor("report_view", "view", viewOn="items", pipeline=[]),
            descriptor("_dmt_migration_identity"),
        ],
    )
    catalog(dst, [])
    from core.connectors.mongodb.objects import provenance

    def checked_plan(_target, _source, target_inventory, objects, *_args, **_kwargs):
        return {
            "scope": {},
            "records": {},
            "new": False,
            "plan": {
                name: "eligible_create" if name not in target_inventory else "managed"
                for name in objects
            },
        }

    with patch.object(provenance, "validate_and_plan", side_effect=checked_plan):
        report, objects = run_preflight(*endpoints, "mongodb", "mongodb")

    assert objects == ["items"]
    assert report["unsupported_collections"] == {
        "status": "passed",
        "objects": [],
    }
    assert report["view_count"] == 1
    assert report["endpoints"]["source"]["inventory"]["system.profile"]["kind"] == "system"
    assert source["system.profile"].list_indexes.call_count == 0
    assert not any(coll.create_collection.called for coll in [src.db, dst.db])


def test_full_uses_only_checked_application_names_and_preserves_target_only_objects():
    endpoints, (src, dst) = pair()
    names = ["data", "discover", "客户.sales & returns", "sales-history"]
    source = catalog(src, [*(descriptor(n) for n in names), descriptor("system.profile")])
    target = catalog(dst, [descriptor(names[0]), descriptor("independent", capped=True)])
    for name in names:
        target[name].count_documents.return_value = 0
    cfg = {role: {"engine": "mongodb"} for role in ("source", "target")}
    from core.connectors.mongodb import MongoTargetConnector

    with (
        patch("pymongo.MongoClient", side_effect=[src.client, dst.client]),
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
        patch.object(
            MongoTargetConnector,
            "create_object_if_missing",
            side_effect=lambda schema: (
                dst.db.create_collection(schema.name, check_exists=False)
                if schema.name != names[0]
                else None
            ),
        ),
        patch("core.connectors.mongodb.objects.provenance.validate_and_plan") as ownership_plan,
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
        result = MigrationOrchestrator(*endpoints, cfg).run_full()
    assert result["status"] == "success", result
    phases = result["phases"]
    assert phases["discover"]["objects"] == names
    assert set(phases["mongodb_objects"]) == set(names)
    assert phases["data"]["status"] == "SUCCESS"
    report = phases["mongodb_preflight"]["endpoints"]["target"]
    assert report["inventory"]["independent"]["kind"] == "capped"
    caps = report["capabilities"]
    for obj in ["index", "view", "validator", "collection_uuid", "collection_options"]:
        assert caps[obj + "_discovery"]["supported"]
    for obj in ["indexes", "validators"]:
        assert caps[obj]["supported"]
    assert caps["views"]["supported"]
    assert caps["ownership"]["supported"]
    for db in (src.db, dst.db):
        db.list_collections.assert_called_once_with()
        db.list_collection_names.assert_not_called()
        db.drop_collection.assert_not_called()
    for name in names:
        source[name].list_indexes.assert_called_once_with()
        source[name].find_one.assert_not_called()
    source["system.profile"].find.assert_not_called()
    target["independent"].list_indexes.assert_called_once_with()
    target["independent"].find.assert_not_called()
    target["independent"].bulk_write.assert_not_called()
    assert [c.args[0] for c in dst.db.create_collection.call_args_list] == names[1:]


def test_direct_copy_does_not_claim_to_apply_collection_metadata():
    (source, target), (src, dst) = pair()
    row = descriptor("checked", validationAction="warn", validator={"x": {"$type": "double"}})
    source_coll = catalog(src, [row])["checked"]
    target_coll = catalog(dst, [row])["checked"]
    for endpoint in (source, target):
        endpoint.discover_inventory()
    assert len(list(source.export_full("checked"))) == 0
    with pytest.raises(MongoMigrationError, match="Ownership preflight"):
        target.upsert_batch("checked", iter([{"x": 1}]))
    source_coll.find.assert_called_once_with()
    target_coll.bulk_write.assert_not_called()
    dst.db.create_collection.assert_not_called()


def test_relational_target_never_receives_an_empty_column_projection():
    (source, _), (src, _) = pair()
    target = MagicMock()
    cfg = {"source": {"engine": "mongodb"}, "target": {"engine": "mysql"}}
    with patch("pymongo.MongoClient", return_value=src.client):
        result = MigrationOrchestrator(source, target, cfg).run_full()
    assert result["status"] == "failed"
    assert "relational column mapping" in result["phases"]["mongodb_preflight"]["error"]
    target.ensure_database_exists.assert_not_called()
    target.create_object_if_missing.assert_not_called()
