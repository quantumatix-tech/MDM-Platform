"""Read-only catalog, dependency, ownership, and FULL synchronization tests for MongoDB views."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from bson import Binary, Decimal128, ObjectId

from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
from core.connectors.mongodb.objects import provenance
from core.connectors.mongodb.objects.catalog import CollectionMetadata
from core.connectors.mongodb.objects.views import (
    definitions_match,
    metadata_validation,
    plan_views,
    validate_target_version,
    view_definition,
)
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError


def item(name, kind="ordinary", *, view_on=None, pipeline=None, collation=None):
    options = {}
    if kind == "view":
        options.update(viewOn=view_on, pipeline=deepcopy(pipeline or []))
        if collation is not None:
            options["collation"] = deepcopy(collation)
    return CollectionMetadata(
        {
            "name": name,
            "type": "view" if kind == "view" else "collection",
            "options": options,
            "info": {
                "readOnly": kind == "view",
                "uuid": ObjectId() if kind == "ordinary" else None,
            },
        },
        kind,
    )


def entry(definition, state="ACTIVE"):
    return {
        "state": state,
        "definition": deepcopy(definition),
        "run_id": "prior-run",
        "updated_at": datetime.now(UTC),
    }


def test_catalog_view_definition_preserves_pipeline_order_collation_and_bson_types():
    source = item(
        "view_a",
        "view",
        view_on="records",
        pipeline=[
            {"$match": {"price": {"$gte": Decimal128("10.50")}}},
            {"$sort": {"created": -1, "name": 1}},
        ],
        collation={"locale": "fr", "strength": 2},
    )
    definition = view_definition(source)
    assert definition["viewOn"] == "records"
    assert [next(iter(stage)) for stage in definition["pipeline"]] == ["$match", "$sort"]
    assert definition["pipeline"][0]["$match"]["price"]["$gte"] == Decimal128("10.50")
    assert definition["collation"] == {"locale": "fr", "strength": 2}


def test_source_enumerates_views_separately_from_document_collections():
    source = MongoSourceConnector({"database": "source"})
    source._inventory = {
        "records": item("records"),
        "v": item("v", "view", view_on="records", pipeline=[{"$match": {"x": 1}}]),
    }
    assert source.list_objects() == ["records"]
    assert source.list_views() == {"v": {"viewOn": "records", "pipeline": [{"$match": {"x": 1}}]}}


def test_nested_lookup_union_and_facet_dependencies_are_topologically_ordered():
    inventory = {
        "records": item("records"),
        "regions": item("regions"),
        "v_base": item("v_base", "view", view_on="records", pipeline=[]),
        "v_join": item(
            "v_join",
            "view",
            view_on="v_base",
            pipeline=[
                {
                    "$lookup": {
                        "from": "regions",
                        "as": "region",
                        "pipeline": [{"$unionWith": {"coll": "v_region", "pipeline": []}}],
                    }
                },
            ],
        ),
        "v_region": item("v_region", "view", view_on="regions", pipeline=[]),
        "v_final": item(
            "v_final",
            "view",
            view_on="v_join",
            pipeline=[
                {
                    "$facet": {
                        "other": [
                            {
                                "$graphLookup": {
                                    "from": "v_region",
                                    "startWith": "$x",
                                    "connectFromField": "x",
                                    "connectToField": "x",
                                    "as": "graph",
                                }
                            }
                        ]
                    }
                }
            ],
        ),
    }
    plan = plan_views(inventory, {}, None, {})
    assert plan["order"].index("v_base") < plan["order"].index("v_join")
    assert plan["order"].index("v_region") < plan["order"].index("v_join")
    assert plan["order"].index("v_join") < plan["order"].index("v_final")
    assert plan["dependencies"]["v_join"] == ("v_base", "regions", "v_region")


def test_missing_and_circular_view_dependencies_fail_before_target_operations():
    missing = {"v": item("v", "view", view_on="absent", pipeline=[])}
    with pytest.raises(CheckFailed, match="missing or unsupported source object"):
        plan_views(missing, {}, None, {})
    cyclic = {
        "v_a": item("v_a", "view", view_on="v_b", pipeline=[]),
        "v_b": item("v_b", "view", view_on="v_a", pipeline=[]),
    }
    with pytest.raises(CheckFailed, match="dependency cycle"):
        plan_views(cyclic, {}, None, {})


def test_pipeline_dependencies_detect_cycles_and_reject_external_object_shapes():
    source = {
        "records": item("records"),
        "v_a": item(
            "v_a", "view", view_on="records", pipeline=[{"$lookup": {"from": "v_b", "as": "b"}}]
        ),
        "v_b": item("v_b", "view", view_on="records", pipeline=[{"$unionWith": "v_a"}]),
    }
    with pytest.raises(CheckFailed, match="dependency cycle"):
        plan_views(source, {}, None, {})
    external = {
        "records": item("records"),
        "v": item(
            "v",
            "view",
            view_on="records",
            pipeline=[{"$lookup": {"from": {"db": "other", "coll": "x"}, "as": "x"}}],
        ),
    }
    with pytest.raises(CheckFailed, match="unsupported or unresolved reference"):
        plan_views(external, {}, None, {})


def test_nested_output_stages_and_incompatible_view_collations_are_blocked():
    output = {
        "records": item("records"),
        "v": item(
            "v",
            "view",
            view_on="records",
            pipeline=[
                {
                    "$lookup": {
                        "from": "records",
                        "pipeline": [{"$facet": {"x": [{"$merge": "out"}]}}],
                    }
                }
            ],
        ),
    }
    with pytest.raises(CheckFailed, match="cannot write aggregation results"):
        plan_views(output, {}, None, {})
    collation = {
        "records": item("records"),
        "v_base": item(
            "v_base", "view", view_on="records", pipeline=[], collation={"locale": "fr"}
        ),
        "v_child": item(
            "v_child", "view", view_on="v_base", pipeline=[], collation={"locale": "en"}
        ),
    }
    with pytest.raises(CheckFailed, match="collation incompatible"):
        plan_views(collation, {}, None, {})


def test_new_view_is_planned_for_create_and_untracked_same_name_is_never_adopted():
    source = {"records": item("records"), "v": item("v", "view", view_on="records", pipeline=[])}
    plan = plan_views(source, {}, None, {})
    assert plan["actions"]["v"] == {
        "action": "create",
        "desired": {"viewOn": "records", "pipeline": []},
    }
    with pytest.raises(CheckFailed, match="never adopted"):
        plan_views(source, {"v": source["v"]}, None, {})


def test_repeat_unchanged_and_changed_managed_views_use_durable_ledger_evidence():
    old = {"viewOn": "records", "pipeline": [{"$match": {"active": True}}]}
    source = {
        "records": item("records"),
        "v": item("v", "view", view_on="records", pipeline=old["pipeline"]),
    }
    target = {"v": item("v", "view", view_on="records", pipeline=old["pipeline"])}
    ledger = {"managed_views": {"v": entry(old)}}
    unchanged = plan_views(source, target, ledger, {})
    assert unchanged["actions"]["v"]["action"] == "unchanged"
    changed_source = {
        "records": item("records"),
        "v": item("v", "view", view_on="records", pipeline=[{"$match": {"active": False}}]),
    }
    changed = plan_views(changed_source, target, ledger, {})
    assert changed["actions"]["v"]["action"] == "update"
    target["v"] = item("v", "view", view_on="records", pipeline=[{"$match": {"other": True}}])
    with pytest.raises(CheckFailed, match="independent replacement cannot be ruled out"):
        plan_views(changed_source, target, ledger, {})


def test_pending_view_states_recover_only_when_live_definition_matches_journal():
    old = {"viewOn": "records", "pipeline": [{"$match": {"active": True}}]}
    desired = {"viewOn": "records", "pipeline": [{"$match": {"active": False}}]}
    source = {
        "records": item("records"),
        "v": item("v", "view", view_on="records", pipeline=desired["pipeline"]),
    }
    pending_create = {"managed_views": {"v": entry(old, "PENDING_CREATE")}}
    assert plan_views(source, {}, pending_create, {})["actions"]["v"]["action"] == "create"
    with pytest.raises(CheckFailed, match="interrupted creation"):
        plan_views(
            source,
            {"v": item("v", "view", view_on="records", pipeline=old["pipeline"])},
            pending_create,
            {},
        )

    pending_update = entry(old, "PENDING_UPDATE")
    pending_update["desired"] = desired
    after = {"v": item("v", "view", view_on="records", pipeline=desired["pipeline"])}
    assert (
        plan_views(source, after, {"managed_views": {"v": pending_update}}, {})["actions"]["v"][
            "action"
        ]
        == "finalize_update"
    )
    before = {"v": item("v", "view", view_on="records", pipeline=old["pipeline"])}
    assert (
        plan_views(source, before, {"managed_views": {"v": pending_update}}, {})["actions"]["v"][
            "action"
        ]
        == "update"
    )
    with pytest.raises(CheckFailed, match="interrupted update"):
        plan_views(
            source,
            {"v": item("v", "view", view_on="records", pipeline=[{"$match": {"other": 1}}])},
            {"managed_views": {"v": pending_update}},
            {},
        )

    pending_drop = entry(old, "PENDING_DROP")
    assert (
        plan_views(source, {}, {"managed_views": {"v": pending_drop}}, {})["actions"]["v"]["action"]
        == "create"
    )


def test_source_view_cannot_replace_target_collection_and_removed_managed_view_is_planned():
    old = {"viewOn": "records", "pipeline": []}
    ledger = {"managed_views": {"retired": entry(old)}}
    target = {"retired": item("retired", "view", view_on="records", pipeline=[])}
    removed = plan_views({"records": item("records")}, target, ledger, {})
    assert removed["actions"]["retired"]["action"] == "remove"
    source_with_conflict = {
        "records": item("records"),
        "retired": item("retired", "view", view_on="records", pipeline=[]),
    }
    target_collection = {"retired": item("retired")}
    with pytest.raises(CheckFailed, match="View/collection name conflict"):
        plan_views(source_with_conflict, target_collection, ledger, {})


def test_independent_target_view_depending_on_managed_view_or_collection_removal_blocks():
    source = {"records": item("records")}
    obsolete = {"viewOn": "records", "pipeline": []}
    target = {
        "obsolete": item("obsolete", "view", view_on="records", pipeline=[]),
        "independent": item("independent", "view", view_on="obsolete", pipeline=[]),
    }
    ledger = {"managed_views": {"obsolete": entry(obsolete)}}
    with pytest.raises(CheckFailed, match="Independent target view 'independent' depends"):
        plan_views(source, target, ledger, {})
    target = {"independent": item("independent", "view", view_on="records", pipeline=[])}
    with pytest.raises(CheckFailed, match="planned for removal"):
        plan_views(source, target, None, {"records": "remove_obsolete"})


def test_independent_target_views_without_destructive_dependencies_are_preserved():
    source = {"records": item("records"), "v": item("v", "view", view_on="records", pipeline=[])}
    target = {"manual": item("manual", "view", view_on="records", pipeline=[])}
    plan = plan_views(source, target, None, {})
    assert plan["target_only_preserved"] == ["manual"]


class ViewLedger:
    def __init__(self, row):
        self.row = deepcopy(row)

    def update_one(self, query, update):
        if query.get("_id") != provenance.VIEW_LEDGER_ID:
            return SimpleNamespace(modified_count=0)
        if self.row.get("run_id") != query.get("run_id"):
            return SimpleNamespace(modified_count=0)
        self.row.update(deepcopy(update["$set"]))
        return SimpleNamespace(modified_count=1)


class ViewDB:
    def __init__(self, ledger_row):
        self.ledger = ViewLedger(ledger_row)
        self.views = {}
        self.commands = []

    def get_collection(self, _name, **_options):
        return self.ledger

    def list_collections(self, filter):
        name = filter["name"]
        definition = self.views.get(name)
        if definition is None:
            return []
        options = {"viewOn": definition["viewOn"], "pipeline": deepcopy(definition["pipeline"])}
        if definition.get("collation") is not None:
            options["collation"] = deepcopy(definition["collation"])
        return [{"name": name, "type": "view", "options": options}]

    def command(self, command):
        self.commands.append(deepcopy(command))
        name = command.get("create", command.get("collMod", command.get("drop")))
        if "create" in command or "collMod" in command:
            definition = {"viewOn": command["viewOn"], "pipeline": deepcopy(command["pipeline"])}
            if command.get("collation") is not None:
                definition["collation"] = deepcopy(command["collation"])
            self.views[name] = definition
        elif "drop" in command:
            self.views.pop(name, None)
        return {"ok": 1}


def managed_target(initial_views=None, ledger=None):
    ledger_row = {
        "_id": provenance.VIEW_LEDGER_ID,
        "schema_version": 3,
        "scope": {"test": True},
        "object_type": "view_ledger",
        "managed_views": deepcopy(ledger or {}),
        "run_id": "current-run",
        "updated_at": datetime.now(UTC),
    }
    db = ViewDB(ledger_row)
    db.views.update(deepcopy(initial_views or {}))
    target = MongoTargetConnector({"database": "target"})
    target._db = db
    target._ownership_scope = ledger_row["scope"]
    target._ownership_run_id = ledger_row["run_id"]
    target._ownership_started = True
    target._ownership_source = SimpleNamespace(_config={"database": "source"})
    target._ownership_plan = {"records": {provenance.VIEW_LEDGER_ID: ledger_row}}
    target._full_sync_report = {
        "views": {
            "status": "pending",
            "created": [],
            "updated": [],
            "unchanged": [],
            "removed": [],
            "preserved": [],
            "conflicting": [],
            "failed": [],
            "validation": {},
        }
    }
    return target, ledger_row


def test_first_full_creates_view_with_native_definition_and_records_ownership():
    desired = {"viewOn": "records", "pipeline": [{"$match": {"amount": Decimal128("1.20")}}]}
    target, ledger = managed_target()
    target._view_plan = {
        "order": ["v"],
        "source_views": {"v": desired},
        "dependencies": {"v": ("records",)},
        "actions": {"v": {"action": "create", "desired": desired}},
    }
    result = target.apply_full_sync_views()
    assert result["status"] == "success"
    assert result["created"] == ["v"]
    assert target._db.commands[0]["create"] == "v"
    assert target._db.views["v"] == desired
    assert ledger["managed_views"]["v"]["state"] == "ACTIVE"
    assert definitions_match(ledger["managed_views"]["v"]["definition"], desired)


def test_managed_view_update_uses_collmod_and_preserves_pipeline_stage_order():
    before = {"viewOn": "records", "pipeline": [{"$match": {"a": 1}}]}
    desired = {"viewOn": "records", "pipeline": [{"$match": {"b": 2}}, {"$sort": {"x": -1}}]}
    target, ledger = managed_target({"v": before}, {"v": entry(before)})
    target._view_plan = {
        "order": ["v"],
        "source_views": {"v": desired},
        "dependencies": {"v": ("records",)},
        "actions": {"v": {"action": "update", "previous": before, "desired": desired}},
    }
    result = target.apply_full_sync_views()
    assert result["updated"] == ["v"]
    assert target._db.commands[0]["collMod"] == "v"
    assert [next(iter(s)) for s in target._db.views["v"]["pipeline"]] == ["$match", "$sort"]
    assert ledger["managed_views"]["v"]["definition"] == desired


def test_managed_view_removal_is_journaled_and_drops_only_verified_definition():
    old = {"viewOn": "records", "pipeline": []}
    target, ledger = managed_target({"v": old}, {"v": entry(old)})
    target._view_plan = {
        "actions": {"v": {"action": "remove", "previous": old}},
        "removals_order": ["v"],
    }
    report = target._full_sync_report["views"]
    target._prepare_managed_view_removals(report)
    assert target._db.commands[0]["drop"] == "v"
    assert report["removed"] == ["v"]
    assert ledger["managed_views"]["v"]["state"] == "REMOVED"


def test_collation_change_uses_journaled_drop_and_native_create():
    before = {"viewOn": "records", "pipeline": [], "collation": {"locale": "fr"}}
    desired = {"viewOn": "records", "pipeline": [], "collation": {"locale": "en"}}
    target, ledger = managed_target({"v": before}, {"v": entry(before)})
    target._view_plan = {
        "order": ["v"],
        "source_views": {"v": desired},
        "dependencies": {"v": ("records",)},
        "actions": {"v": {"action": "update", "previous": before, "desired": desired}},
    }
    result = target.apply_full_sync_views()
    assert result["updated"] == ["v"]
    assert [next(iter(command)) for command in target._db.commands] == ["drop", "create"]
    assert ledger["managed_views"]["v"]["definition"] == desired


def test_interrupted_creation_records_intent_and_retries_when_view_remains_absent(monkeypatch):
    desired = {"viewOn": "records", "pipeline": []}
    target, ledger = managed_target()
    target._view_plan = {
        "order": ["v"],
        "source_views": {"v": desired},
        "dependencies": {"v": ("records",)},
        "actions": {"v": {"action": "create", "desired": desired}},
    }
    create = target._create_managed_view

    def fail_create(_name, _definition):
        raise RuntimeError("simulated create failure")

    monkeypatch.setattr(target, "_create_managed_view", fail_create)
    first = target.apply_full_sync_views()
    assert first["status"] == "failed"
    assert ledger["managed_views"]["v"]["state"] == "PENDING_CREATE"
    target._ownership_run_id = "retry-run"
    ledger["run_id"] = "retry-run"
    target._db.ledger.row["run_id"] = "retry-run"
    planned = plan_views(
        {"records": item("records"), "v": item("v", "view", view_on="records", pipeline=[])},
        {},
        {"managed_views": ledger["managed_views"]},
        {},
    )
    target._view_plan = planned
    target._full_sync_report["views"] = {
        "status": "pending",
        "created": [],
        "updated": [],
        "unchanged": [],
        "removed": [],
        "preserved": [],
        "failed": [],
        "validation": {},
    }
    monkeypatch.setattr(target, "_create_managed_view", create)
    second = target.apply_full_sync_views()
    assert second["status"] == "success"
    assert ledger["managed_views"]["v"]["state"] == "ACTIVE"


def test_target_view_metadata_validation_is_separate_from_result_validation():
    definition = {"viewOn": "records", "pipeline": [{"$match": {"x": 1}}]}
    result = metadata_validation(definition, deepcopy(definition), "v", "v")
    assert result["status"] == "success"
    assert result["name_matches"] and result["pipeline_matches"] and result["collation_matches"]
    assert result["query_result_validation"] == "not performed; metadata-only"


def test_target_version_must_be_known_and_not_older_than_source_for_views():
    validate_target_version("7.0.9", "8.0.1")
    with pytest.raises(CheckFailed, match="cannot be established"):
        validate_target_version("8.0.0", "7.0.12")
    with pytest.raises(CheckFailed, match="cannot be established"):
        validate_target_version("unavailable", "8.0.0")


def view_preflight_pair():
    from tests.unit.test_mongodb_preflight import pair

    endpoints, servers = pair()
    source, _target = servers
    for server in servers:
        server.client.server_info.return_value = {"version": "8.0.0"}
        server.db.list_collections.return_value = [
            {
                "name": "records",
                "type": "collection",
                "options": {},
                "info": {"readOnly": False, "uuid": Binary(ObjectId().binary, 4)},
            }
        ]
        server.db["records"].list_indexes.return_value = [
            {"name": "_id_", "key": {"_id": 1}, "v": 2}
        ]
    views = [
        {
            "name": "v_base",
            "type": "view",
            "options": {"viewOn": "records", "pipeline": []},
            "info": {"readOnly": True},
        },
        {
            "name": "v_child",
            "type": "view",
            "options": {"viewOn": "v_base", "pipeline": [{"$match": {"active": True}}]},
            "info": {"readOnly": True},
        },
    ]
    source.db.list_collections.return_value.append(deepcopy(views[0]))
    source.db.list_collections.return_value.append(deepcopy(views[1]))
    return endpoints, servers


def test_preflight_separates_views_from_collection_documents_and_plans_dependencies(monkeypatch):
    from core.connectors.mongodb.objects import provenance
    from tests.unit.test_mongodb_preflight import run_preflight

    endpoints, _servers = view_preflight_pair()
    monkeypatch.setattr(
        provenance,
        "validate_and_plan",
        lambda *_args, **_kwargs: {
            "scope": {},
            "records": None,
            "new": True,
            "plan": {"records": "eligible_create"},
        },
    )
    report, objects = run_preflight(*endpoints, "mongodb", "mongodb")
    assert objects == ["records"]
    assert report["collection_count"] == 1
    assert report["view_count"] == 2
    assert report["views"]["dependency_order"] == ["v_base", "v_child"]
    assert report["views"]["planned_actions"] == {"v_base": "create", "v_child": "create"}


def test_preflight_rejects_missing_target_find_permission_for_view_dependency(monkeypatch):
    from core.connectors.mongodb import preflight as preflight_module
    from core.connectors.mongodb.objects import provenance
    from tests.unit.test_mongodb_preflight import run_preflight

    endpoints, servers = view_preflight_pair()
    monkeypatch.setattr(
        provenance,
        "validate_and_plan",
        lambda *_args, **_kwargs: {
            "scope": {},
            "records": None,
            "new": True,
            "plan": {"records": "eligible_create"},
        },
    )
    original_require = preflight_module._require

    def reject_view_dependency(grants, database, collection, action):
        if database == "destination" and collection == "v_base" and action == "find":
            raise CheckFailed("Missing privilege: find on dependent target view.")
        return original_require(grants, database, collection, action)

    monkeypatch.setattr(preflight_module, "_require", reject_view_dependency)
    with pytest.raises(
        MongoMigrationError, match="Missing privilege: find on dependent target view"
    ):
        run_preflight(*endpoints, "mongodb", "mongodb")
    servers[1].db.create_collection.assert_not_called()
