"""Native index, validator, and collection-option metadata planning tests."""

from collections import OrderedDict
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from bson import BSON, Decimal128, ObjectId

from core.connectors.mongodb import MongoTargetConnector
from core.connectors.mongodb.objects import provenance
from core.connectors.mongodb.objects.catalog import CollectionMetadata, IndexMetadata
from core.connectors.mongodb.objects.metadata import (
    build_metadata_plan,
    index_definition,
    index_plan,
    index_signature,
    make_index_model,
    metadata_validation,
    normalized_validator,
    validate_target_index_compatibility,
)
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError


def idx(name, keys, **options):
    return IndexMetadata({"name": name, "key": OrderedDict(keys), "v": 2, **options})


def coll(name="records", *, options=None, indexes=None):
    return CollectionMetadata(
        {
            "name": name,
            "type": "collection",
            "options": options or {},
            "info": {"readOnly": False, "uuid": ObjectId()},
        },
        "ordinary",
        indexes={"_id_": idx("_id_", [("_id", 1)]), **(indexes or {})},
    )


def test_index_definition_preserves_compound_order_and_native_options():
    definition = index_definition(
        idx(
            "compound",
            [("second", -1), ("first", 1)],
            unique=True,
            sparse=True,
            partialFilterExpression={"score": {"$gt": Decimal128("1.2")}},
            collation={"locale": "fr", "strength": 2},
            hidden=True,
        )
    )
    assert definition["key"] == [("second", -1), ("first", 1)]
    assert definition["unique"] and definition["sparse"] and definition["hidden"]
    assert BSON.encode(definition["partialFilterExpression"])
    assert list(make_index_model(definition).document["key"].items()) == definition["key"]


@pytest.mark.parametrize(
    ("name", "keys", "options"),
    [
        ("ttl", [("created", 1)], {"expireAfterSeconds": 900}),
        (
            "text",
            [("_fts", "text"), ("_ftsx", 1)],
            {
                "weights": OrderedDict([("title", 3), ("body", 1)]),
                "default_language": "english",
                "language_override": "lang",
                "textIndexVersion": 3,
            },
        ),
        ("hash", [("token", "hashed")], {}),
        ("sphere", [("point", "2dsphere")], {"2dsphereIndexVersion": 3}),
        ("plane", [("point", "2d")], {"bits": 26, "min": -180, "max": 180}),
        ("wild", [("$**", 1)], {"wildcardProjection": {"secret": 0}}),
    ],
)
def test_supported_native_index_types(name, keys, options):
    definition = index_definition(idx(name, keys, **options))
    if name == "text":
        assert definition["key"] == [("title", "text"), ("body", "text")]
        assert definition["weights"] == options["weights"]
    else:
        assert definition["key"] == keys
    assert make_index_model(definition).document["name"] == name


def test_text_and_2d_indexes_keep_simple_collation_on_collated_collections():
    default_collation = {"locale": "en", "strength": 2}
    source = coll(
        options={"collation": default_collation},
        indexes={
            "text": idx("text", [("_fts", "text"), ("_ftsx", 1)], weights={"title": 2}),
            "plane": idx("plane", [("point", "2d")]),
        },
    )

    plan = build_metadata_plan(source, None, target_is_new=True)

    assert plan["indexes"]["desired"]["text"]["collation"] == {"locale": "simple"}
    assert plan["indexes"]["desired"]["plane"]["collation"] == {"locale": "simple"}
    assert make_index_model(plan["indexes"]["desired"]["text"]).document["collation"] == {
        "locale": "simple"
    }


def test_ttl_settings_are_retained_and_mark_document_validation_limited():
    source = coll(indexes={"expiry": idx("expiry", [("at", 1)], expireAfterSeconds=30)})
    plan = build_metadata_plan(source, None, target_is_new=True)
    assert plan["ttl_present"]
    assert plan["indexes"]["desired"]["expiry"]["expireAfterSeconds"] == 30


def test_default_id_index_accepts_inherited_expanded_collation_and_is_never_planned():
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
    source = coll(
        options={"collation": collation},
        indexes={
            "_id_": idx("_id_", [("_id", 1)], unique=True, collation=expanded),
        },
    )
    target = coll(
        options={"collation": expanded},
        indexes={
            "_id_": idx("_id_", [("_id", 1)], unique=True, collation=collation),
        },
    )

    plan = build_metadata_plan(source, target)

    assert plan["indexes"]["create"] == []
    assert plan["indexes"]["replace"] == []
    assert plan["indexes"]["drop"] == []


def test_default_id_index_accepts_supported_inherited_storage_engine_options():
    storage_engine = {"wiredTiger": {"configString": "prefix_compression=false"}}
    source = coll(
        options={"indexOptionDefaults": {"storageEngine": storage_engine}},
        indexes={"_id_": idx("_id_", [("_id", 1)], unique=True, storageEngine=storage_engine)},
    )
    target = coll(
        options={"indexOptionDefaults": {"storageEngine": storage_engine}},
        indexes={"_id_": idx("_id_", [("_id", 1)], unique=True, storageEngine=storage_engine)},
    )

    plan = build_metadata_plan(source, target)

    assert plan["indexes"]["create"] == []
    assert plan["immutable_options"]["indexOptionDefaults"] == {"storageEngine": storage_engine}


def test_default_id_inherited_collection_options_are_forwarded_to_managed_creation():
    from core.connectors.base import Schema

    options = {
        "collation": {"locale": "en", "strength": 2, "version": "57.1"},
        "indexOptionDefaults": {
            "storageEngine": {"wiredTiger": {"configString": "prefix_compression=false"}}
        },
    }
    target = MongoTargetConnector({"database": "target"})
    target._inventory = {}
    target._ownership_started = True
    target._ownership_run_id = "run"
    target._ownership_source = SimpleNamespace(
        _config={"database": "source"},
        _inventory={"collation_test": coll(options=options)},
    )
    target._ownership_plan = {"plan": {"collation_test": "eligible_create"}}
    plan = build_metadata_plan(
        target._ownership_source._inventory["collation_test"], None, target_is_new=True
    )
    target._metadata_plan = {"collation_test": plan}
    schema = Schema(name="collation_test", columns=[])

    with patch.object(provenance, "register_created") as register:
        target.create_object_if_missing(schema)

    creation_options = register.call_args.kwargs["creation_options"]
    assert creation_options["collation"] == {"locale": "en", "strength": 2}
    assert creation_options["indexOptionDefaults"] == options["indexOptionDefaults"]


def test_creation_options_strip_only_server_generated_collation_version():
    source = coll(
        options={
            "collation": {"locale": "en", "strength": 2, "version": "57.1"},
            "indexOptionDefaults": {
                "storageEngine": {"wiredTiger": {"configString": "prefix_compression=false"}}
            },
        }
    )

    plan = build_metadata_plan(source, None, target_is_new=True)

    assert plan["immutable_options"]["collation"] == {"locale": "en", "strength": 2}
    assert plan["immutable_options"]["indexOptionDefaults"] == source.options["indexOptionDefaults"]


def test_approved_server_metadata_batch_survives_bson_and_builds_native_indexes():
    expanded_collation = {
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
    storage_engine = {"wiredTiger": {"configString": "prefix_compression=false"}}
    options = BSON(
        BSON.encode(
            {
                "collation": expanded_collation,
                "indexOptionDefaults": {"storageEngine": storage_engine},
                "validator": {
                    "$jsonSchema": {
                        "bsonType": "object",
                        "required": ["patient_id"],
                        "properties": {"patient_id": {"bsonType": "string"}},
                    }
                },
                "validationLevel": "strict",
                "validationAction": "error",
            }
        )
    ).decode()
    rows = [
        {
            "name": "_id_",
            "key": {"_id": 1},
            "v": 2,
            "unique": True,
            "collation": expanded_collation,
            "storageEngine": storage_engine,
        },
        {
            "name": "patient_id_1",
            "key": {"patient_id": 1},
            "unique": True,
            "storageEngine": storage_engine,
            "v": 2,
            "ns": "database.billing",
        },
        {
            "name": "status_1_amount_-1",
            "key": {"status": 1, "amount": -1},
            "sparse": True,
            "partialFilterExpression": {"status": {"$in": ["PENDING", "PAID"]}},
            "v": 2,
        },
        {
            "name": "search_text",
            "key": {"_fts": "text", "_ftsx": 1},
            "weights": {"title": 5, "body": 1},
            "default_language": "english",
            "language_override": "lang",
            "textIndexVersion": 3,
            "collation": {"locale": "simple"},
            "v": 2,
        },
        {"name": "patient_hash", "key": {"patient_id": "hashed"}, "v": 2},
        {
            "name": "location_2dsphere",
            "key": {"location": "2dsphere"},
            "2dsphereIndexVersion": 3,
            "v": 2,
        },
        {
            "name": "coordinate_2d",
            "key": {"coordinate": "2d"},
            "bits": 26,
            "min": -180,
            "max": 180,
            "collation": {"locale": "simple"},
            "v": 2,
        },
        {"name": "all_fields", "key": {"$**": 1}, "wildcardProjection": {"private": 0}, "v": 2},
        {"name": "hidden_status", "key": {"status": 1}, "hidden": True, "v": 2},
    ]
    indexes = {row["name"]: IndexMetadata(BSON(BSON.encode(row)).decode()) for row in rows}
    source = coll(options=options, indexes=indexes)

    plan = build_metadata_plan(source, None, target_is_new=True)

    desired = plan["indexes"]["desired"]
    assert set(desired) == set(indexes) - {"_id_"}
    assert desired["patient_id_1"]["storageEngine"] == storage_engine
    assert desired["search_text"]["key"] == [("title", "text"), ("body", "text")]
    assert desired["search_text"]["collation"] == {"locale": "simple"}
    assert desired["coordinate_2d"]["collation"] == {"locale": "simple"}
    assert desired["location_2dsphere"]["2dsphereIndexVersion"] == 3
    assert desired["all_fields"]["wildcardProjection"] == {"private": 0}
    assert desired["hidden_status"]["hidden"] is True
    assert plan["validator"].get("validationLevel", "strict") == "strict"
    assert plan["validator"].get("validationAction", "error") == "error"
    assert all(
        BSON.encode(make_index_model(definition).document) for definition in desired.values()
    )


def test_unknown_index_option_is_rejected_before_any_target_work():
    source = coll(indexes={"future": idx("future", [("x", 1)], futureMode="private")})
    with pytest.raises(CheckFailed, match="unsupported option"):
        build_metadata_plan(source, None, target_is_new=True)


@pytest.mark.parametrize(
    ("keys", "options", "message"),
    [
        ([("token", "hashed")], {"unique": True}, "cannot be unique"),
        ([("created", 1), ("tenant", 1)], {"expireAfterSeconds": 60}, "exactly one key"),
        ([("value", 1)], {"weights": {"value": 2}}, "text-only options"),
        ([("value", 1)], {"2dsphereIndexVersion": 3}, "2dsphere-only option"),
        ([("point", "2d")], {"collation": {"locale": "en"}}, "only simple collation"),
    ],
)
def test_invalid_index_option_combinations_are_rejected(keys, options, message):
    with pytest.raises(CheckFailed, match=message):
        index_definition(idx("invalid", keys, **options))


def test_version_gated_index_options_are_checked_against_target_server():
    hidden = coll(indexes={"hidden": idx("hidden", [("x", 1)], hidden=True)})
    with pytest.raises(CheckFailed, match="supporting hidden index"):
        validate_target_index_compatibility(hidden, "4.2.0", {})
    with pytest.raises(CheckFailed, match="featureCompatibilityVersion"):
        validate_target_index_compatibility(hidden, "7.0.0", {}, "6.0")
    validate_target_index_compatibility(hidden, "7.0.0", {}, "7.0")
    wildcard = coll(indexes={"wild": idx("wild", [("$**", 1)])})
    validate_target_index_compatibility(wildcard, "4.2.0", {})
    with pytest.raises(CheckFailed, match="version could not be verified"):
        validate_target_index_compatibility(wildcard, "unavailable", {})
    validate_target_index_compatibility(wildcard, "unavailable", {"maxWireVersion": 8})


def test_storage_engine_options_require_verified_target_engine_support():
    storage_engine = {"wiredTiger": {"configString": "prefix_compression=false"}}
    source = coll(options={"indexOptionDefaults": {"storageEngine": storage_engine}})

    validate_target_index_compatibility(source, "9.0.8", {}, target_storage_engines=["wiredTiger"])
    with pytest.raises(CheckFailed, match="does not support SOURCE storage engine"):
        validate_target_index_compatibility(
            source, "9.0.8", {}, target_storage_engines=["inMemory"]
        )
    with pytest.raises(CheckFailed, match="could not be verified"):
        validate_target_index_compatibility(source, "9.0.8", {}, target_storage_engines=None)


def test_wildcard_constraints_and_version_gates_are_checked_before_target_work():
    with pytest.raises(CheckFailed, match="incompatible"):
        index_definition(idx("wild_unique", [("$**", 1)], unique=True))
    with pytest.raises(CheckFailed, match="incompatible"):
        index_definition(idx("wild_ttl", [("$**", 1)], expireAfterSeconds=30))
    descending = coll(indexes={"wild_desc": idx("wild_desc", [("$**", -1)])})
    with pytest.raises(CheckFailed, match="compound or descending wildcard"):
        validate_target_index_compatibility(descending, "6.0.0", {})
    validate_target_index_compatibility(descending, "7.0.0", {})


def test_manual_target_indexes_are_preserved_and_not_adopted_by_name_alone():
    source = coll(indexes={"source_idx": idx("source_idx", [("x", 1)])})
    target = coll(indexes={"target_manual": idx("target_manual", [("y", -1)])})
    plan = index_plan(source, target, ownership_record=None)
    assert plan["create"] == [index_definition(source.indexes["source_idx"])]
    assert plan["drop"] == []
    assert "target_manual" not in plan["desired"]


def test_repeat_full_with_unchanged_managed_index_performs_no_replacement():
    source_index = idx("managed", [("tenant", 1), ("created", -1)], unique=True)
    source = coll(indexes={"managed": source_index})
    target = coll(indexes={"managed": deepcopy(source_index)})
    definition = index_definition(source_index)
    owner = {
        "managed_metadata": {"indexes": {"managed": {"state": "ACTIVE", "definition": definition}}}
    }
    plan = index_plan(source, target, owner)
    assert plan["create"] == []
    assert plan["replace"] == []
    assert plan["drop"] == []
    assert plan["preserved"] == ["managed"]


def test_same_name_manual_conflict_is_blocked():
    source = coll(indexes={"by_value": idx("by_value", [("value", 1)])})
    target = coll(indexes={"by_value": idx("by_value", [("other", 1)])})
    with pytest.raises(CheckFailed, match="Same-name index conflict"):
        index_plan(source, target, ownership_record=None)


def test_missing_or_corrupt_index_ownership_evidence_is_rejected():
    source = coll(indexes={"managed": idx("managed", [("new", 1)])})
    target = coll(indexes={"managed": idx("managed", [("old", 1)])})
    with pytest.raises(CheckFailed, match="Same-name index conflict"):
        index_plan(source, target, {"managed_metadata": {"indexes": {}}})
    with pytest.raises(CheckFailed, match="malformed"):
        index_plan(source, target, {"managed_metadata": {"indexes": []}})


def test_changed_or_removed_managed_indexes_are_planned_only_with_definition_evidence():
    old = index_definition(idx("managed", [("old", 1)], unique=True))
    source = coll(indexes={"managed": idx("managed", [("new", 1)], unique=True)})
    target = coll(indexes={"managed": idx("managed", [("old", 1)], unique=True)})
    owner = {"managed_metadata": {"indexes": {"managed": {"state": "ACTIVE", "definition": old}}}}
    planned = index_plan(source, target, owner)
    assert planned["replace"] == [
        {
            "name": "managed",
            "previous": old,
            "desired": index_definition(source.indexes["managed"]),
        }
    ]

    source_without = coll()
    planned = index_plan(source_without, target, owner)
    assert planned["drop"] == [{"name": "managed", "previous": old}]


def test_bson_serialized_ownership_reconciles_managed_partial_index_after_restart():
    """Persisted key arrays decode as lists; planning must survive that round trip."""
    previous = index_definition(
        idx(
            "idx_partial_pending",
            [("status", 1), ("amount", -1)],
            partialFilterExpression={"status": "PENDING"},
        )
    )
    # BSON round-tripping models the record read by a fresh process. In
    # particular, tuple key pairs become nested arrays/lists here.
    decoded_owner = BSON(
        BSON.encode(
            {
                "managed_metadata": {
                    "indexes": {"idx_partial_pending": {"state": "ACTIVE", "definition": previous}}
                }
            }
        )
    ).decode()
    source = coll(
        indexes={
            "idx_partial_pending": idx(
                "idx_partial_pending",
                [("status", 1), ("amount", -1)],
                partialFilterExpression={"status": "PAID"},
            )
        }
    )
    target = coll(
        indexes={
            "idx_partial_pending": idx(
                "idx_partial_pending",
                [("status", 1), ("amount", -1)],
                partialFilterExpression={"status": "PENDING"},
            )
        }
    )

    plan = index_plan(source, target, decoded_owner)

    assert plan["replace"] == [
        {
            "name": "idx_partial_pending",
            "previous": index_definition(target.indexes["idx_partial_pending"]),
            "desired": index_definition(source.indexes["idx_partial_pending"]),
        }
    ]


def test_bson_serialized_ownership_comparison_preserves_array_order_and_detects_changes():
    old = index_definition(
        idx(
            "managed",
            [("a", 1), ("b", -1)],
            partialFilterExpression={"status": {"$in": ["PENDING", "RETRY"]}},
        )
    )
    restored = BSON(BSON.encode({"definition": old})).decode()["definition"]
    same = index_definition(
        idx(
            "managed",
            [("a", 1), ("b", -1)],
            partialFilterExpression={"status": {"$in": ["PENDING", "RETRY"]}},
        )
    )
    reordered = index_definition(
        idx(
            "managed",
            [("b", -1), ("a", 1)],
            partialFilterExpression={"status": {"$in": ["PENDING", "RETRY"]}},
        )
    )
    assert index_signature(restored) == index_signature(same)
    assert index_signature(restored) != index_signature(reordered)


def test_full_plan_combines_managed_index_update_and_obsolete_index_deletion():
    previous_update = index_definition(idx("update_me", [("old", 1)]))
    previous_delete = index_definition(idx("delete_me", [("retired", 1)], sparse=True))
    source = coll(indexes={"update_me": idx("update_me", [("new", 1)])})
    target = coll(
        indexes={
            "update_me": idx("update_me", [("old", 1)]),
            "delete_me": idx("delete_me", [("retired", 1)], sparse=True),
        }
    )
    owner = BSON(
        BSON.encode(
            {
                "managed_metadata": {
                    "indexes": {
                        "update_me": {"state": "ACTIVE", "definition": previous_update},
                        "delete_me": {"state": "ACTIVE", "definition": previous_delete},
                    }
                }
            }
        )
    ).decode()

    plan = index_plan(source, target, owner)

    assert [item["name"] for item in plan["replace"]] == ["update_me"]
    assert [item["name"] for item in plan["drop"]] == ["delete_me"]


def test_interrupted_index_operations_resume_only_from_recorded_before_or_after_definition():
    previous = index_definition(idx("managed", [("old", 1)]))
    desired = index_definition(idx("managed", [("new", 1)]))
    source = coll(indexes={"managed": idx("managed", [("new", 1)])})
    target = coll(indexes={"managed": idx("managed", [("old", 1)])})
    owner = {
        "managed_metadata": {
            "indexes": {
                "managed": {"state": "PENDING_REPLACE", "definition": previous, "desired": desired}
            }
        }
    }
    assert index_plan(source, target, owner)["replace"][0]["desired"] == desired
    target.indexes.pop("managed")
    assert index_plan(source, target, owner)["create"] == [desired]
    target.indexes["managed"] = idx("managed", [("unrelated", 1)])
    with pytest.raises(CheckFailed, match="Same-name index conflict"):
        index_plan(source, target, owner)


def test_validator_preserves_nested_bson_and_default_configuration():
    validator = {
        "$jsonSchema": {
            "bsonType": "object",
            "required": ["amount"],
            "properties": {"amount": {"bsonType": "decimal", "minimum": Decimal128("0.01")}},
        }
    }
    source = coll(
        options={"validator": validator, "validationLevel": "moderate", "validationAction": "warn"}
    )
    planned = build_metadata_plan(source, coll(), target_is_new=False)
    assert BSON.encode(planned["validator"]["validator"]) == BSON.encode(validator)
    assert planned["validator"]["validationLevel"] == "moderate"
    assert planned["validator_action"] == "apply"
    assert normalized_validator({}) == {}


def test_validator_query_expressions_and_removed_managed_validator():
    query_validator = {"$and": [{"age": {"$gte": 18}}, {"email": {"$type": "string"}}]}
    source = coll()
    target = coll(options={"validator": query_validator, "validationAction": "warn"})
    prior = {"validator": query_validator, "validationAction": "warn"}
    plan = build_metadata_plan(
        source, target, {"managed_metadata": {"indexes": {}, "validator": prior}}
    )
    assert plan["validator_action"] == "apply"
    assert plan["validator"] == {}


def test_interrupted_validator_operation_is_resumable_only_from_recorded_state():
    previous = {"validator": {"x": {"$gt": 0}}}
    desired = {"validator": {"x": {"$gt": 5}}}
    source = coll(options={"validator": desired["validator"]})
    target_before = coll(options={"validator": previous["validator"]})
    owner = {
        "managed_metadata": {
            "indexes": {},
            "validator": {
                "state": "PENDING",
                "previous": previous,
                "definition": desired,
            },
        }
    }
    assert build_metadata_plan(source, target_before, owner)["validator_action"] == "apply"
    target_after = coll(options={"validator": desired["validator"]})
    assert build_metadata_plan(source, target_after, owner)["validator_action"] == "finalize"
    target_ambiguous = coll(options={"validator": {"x": {"$gt": 8}}})
    with pytest.raises(CheckFailed, match="interrupted"):
        build_metadata_plan(source, target_ambiguous, owner)


def test_untracked_target_validator_conflict_blocks():
    source = coll(options={"validator": {"x": {"$gt": 0}}})
    target = coll(options={"validator": {"x": {"$gt": 5}}})
    with pytest.raises(CheckFailed, match="not verified as migration-managed"):
        build_metadata_plan(source, target, ownership_record=None)


def test_changed_managed_validator_is_updated_from_verified_prior_definition():
    old = {"validator": {"amount": {"$gte": 0}}}
    new = {"validator": {"amount": {"$gte": 10}}}
    source = coll(options=new)
    target = coll(options=old)
    owner = {
        "managed_metadata": {
            "indexes": {},
            "validator": {
                "state": "ACTIVE",
                "definition": old,
            },
        }
    }
    plan = build_metadata_plan(source, target, owner)
    assert plan["validator_action"] == "apply"


def test_removing_unowned_target_validator_is_rejected():
    source = coll()
    target = coll(options={"validator": {"status": "ACTIVE"}})

    with pytest.raises(CheckFailed, match="not verified as migration-managed"):
        build_metadata_plan(source, target, {"managed_metadata": {"indexes": {}, "validator": {}}})


def test_validator_ownership_verification_survives_bson_restart_round_trip():
    previous = {"validator": {"status": {"$in": ["PENDING", "RETRY"]}}}
    desired = {"validator": {"status": {"$in": ["PAID", "SETTLED"]}}}
    source = coll(options=desired)
    target = coll(options=previous)
    owner = BSON(
        BSON.encode(
            {
                "managed_metadata": {
                    "indexes": {},
                    "validator": {"state": "ACTIVE", "definition": previous},
                }
            }
        )
    ).decode()

    plan = build_metadata_plan(source, target, owner)

    assert plan["validator_action"] == "apply"


def test_immutable_collection_collation_conflict_blocks_before_clear():
    source = coll(options={"collation": {"locale": "fr"}})
    target = coll(options={"collation": {"locale": "en"}})
    with pytest.raises(CheckFailed, match="Immutable collection option"):
        build_metadata_plan(source, target)


def test_creation_time_collection_options_are_returned_for_creation():
    source = coll(
        options={
            "collation": {"locale": "fr", "strength": 2},
            "indexOptionDefaults": {
                "storageEngine": {"wiredTiger": {"configString": "block_compressor=zstd"}}
            },
        }
    )
    plan = build_metadata_plan(source, None, target_is_new=True)
    assert plan["immutable_options"] == source.options


def test_metadata_validation_reports_differences_and_preserves_extra_indexes():
    source = coll(indexes={"required": idx("required", [("x", 1)], unique=True)})
    target = coll(
        indexes={
            "required": idx("required", [("x", 1)]),
            "manual": idx("manual", [("manual", 1)]),
        }
    )
    result = metadata_validation(source, target)
    assert result["status"] == "failed"
    assert result["indexes_changed"] == ["required"]
    assert result["indexes_extra"] == ["manual"]


def test_collection_level_default_simple_collation_is_equivalent():
    left = index_definition(idx("by_x", [("x", 1)]))
    right = index_definition(idx("by_x", [("x", 1)], collation={"locale": "simple"}))
    assert index_signature(left) == index_signature(right)


def test_expanded_server_collation_and_bson_round_trip_compare_semantically():
    short = index_definition(
        idx("by_name", [("name", 1)], collation={"locale": "en", "strength": 2})
    )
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
    persisted = BSON(
        BSON.encode(
            {
                "definition": {
                    **short,
                    "collation": expanded,
                }
            }
        )
    ).decode()["definition"]
    assert index_signature(short) == index_signature(persisted)


def test_inherited_and_explicit_index_collations_are_compared_by_effective_collation():
    inherited = index_definition(idx("by_name", [("name", 1)]))
    explicit = index_definition(
        idx("by_name", [("name", 1)], collation={"locale": "fr", "strength": 2})
    )
    assert index_signature(
        inherited, default_collation={"locale": "fr", "strength": 2}
    ) == index_signature(explicit, default_collation={"locale": "fr", "strength": 2})
    assert index_signature(inherited, default_collation={"locale": "fr"}) != index_signature(
        explicit, default_collation={"locale": "fr"}
    )


class MemoryCollection:
    def __init__(self, rows):
        self.rows = deepcopy(rows)
        self.created = []
        self.dropped = []

    def list_indexes(self):
        return deepcopy(self.rows)

    def drop_index(self, name):
        self.dropped.append(name)
        self.rows = [row for row in self.rows if row["name"] != name]

    def create_indexes(self, models):
        for model in models:
            document = model.document
            row = {"name": document["name"], "key": OrderedDict(document["key"].items()), "v": 2}
            row.update(
                {key: value for key, value in document.items() if key not in {"name", "key"}}
            )
            self.rows.append(row)
            self.created.append(document["name"])


class MemoryDB:
    def __init__(self, collection):
        self.collection = collection
        self.commands = []

    def __getitem__(self, _name):
        return self.collection

    def command(self, command):
        self.commands.append(command)
        return {"ok": 1}


def managed_target(index_rows):
    record = {
        "schema_version": provenance.OWNERSHIP_RECORD_SCHEMA_VERSION,
        "target_name": "records",
        "target_uuid": ObjectId(),
        "scope": {"test": True},
        "run_id": "run-1",
        "state": provenance.ACTIVE,
        "managed_metadata": {"indexes": {}, "validator": {}},
    }
    target = MongoTargetConnector({"database": "target"})
    target._db = MemoryDB(MemoryCollection(index_rows))
    target._ownership_scope = record["scope"]
    target._ownership_run_id = record["run_id"]
    target._ownership_started = True
    target._ownership_source = SimpleNamespace(_config={"database": "source"})
    target._ownership_plan = {"records": {"records": record}, "scope": record["scope"]}
    target._save_managed_metadata = lambda _name, value: record.update(
        managed_metadata=deepcopy(value)
    )
    return target, record


def test_managed_index_replacement_is_dropped_before_load_and_recreated_after():
    old = index_definition(idx("by_value", [("old", 1)], unique=True))
    desired = index_definition(idx("by_value", [("new", 1)], unique=True))
    target, record = managed_target(
        [
            {"name": "_id_", "key": {"_id": 1}, "v": 2},
            {"name": "by_value", "key": {"old": 1}, "unique": True, "v": 2},
        ]
    )
    record["managed_metadata"]["indexes"]["by_value"] = {"state": "ACTIVE", "definition": old}
    plan = {
        "indexes": {
            "drop": [],
            "replace": [{"name": "by_value", "previous": old, "desired": desired}],
        }
    }
    report = {"metadata": {"indexes_removed_before_load": []}}
    with patch.object(provenance, "verify_active"):
        target._prepare_metadata_index_drops("records", plan, report)
    assert target._db.collection.dropped == ["by_value"]
    assert record["managed_metadata"]["indexes"]["by_value"]["state"] == "PENDING_REPLACE"

    report["metadata"]["indexes_created_after_load"] = []
    with patch.object(provenance, "verify_active"):
        target._apply_collection_indexes(
            "records",
            {"indexes": {"desired": {"by_value": desired}, "drop": []}},
            report["metadata"],
        )
    assert target._db.collection.created == ["by_value"]
    assert record["managed_metadata"]["indexes"]["by_value"] == {
        "state": "ACTIVE",
        "definition": desired,
    }


def test_failed_managed_index_creation_retains_intent_for_safe_retry():
    desired = index_definition(idx("by_value", [("value", 1)]))
    target, record = managed_target([{"name": "_id_", "key": {"_id": 1}, "v": 2}])
    plan = {"indexes": {"desired": {"by_value": desired}, "drop": []}}
    report = {"indexes_created_after_load": []}
    create = target._db.collection.create_indexes
    calls = 0

    def fail_once(models):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("simulated create failure")
        return create(models)

    target._db.collection.create_indexes = fail_once
    with (
        patch.object(provenance, "verify_active"),
        pytest.raises(MongoMigrationError, match="create_indexes"),
    ):
        target._apply_collection_indexes("records", plan, report)
    assert record["managed_metadata"]["indexes"]["by_value"]["state"] == "PENDING_CREATE"

    with patch.object(provenance, "verify_active"):
        target._apply_collection_indexes("records", plan, report)
    assert record["managed_metadata"]["indexes"]["by_value"] == {
        "state": "ACTIVE",
        "definition": desired,
    }
    assert target._db.collection.created == ["by_value"]


def test_validator_update_is_journaled_and_uses_native_collmod():
    target, record = managed_target([{"name": "_id_", "key": {"_id": 1}, "v": 2}])
    target._inventory = {"records": coll()}
    plan = {
        "validator": {"validator": {"$jsonSchema": {"bsonType": "object"}}},
        "validator_action": "apply",
        "target_validator": {},
    }
    report = {"validators_applied": []}
    with patch.object(provenance, "verify_active"):
        target._apply_collection_validator("records", plan, report)
    assert target._db.commands == [
        {
            "collMod": "records",
            "validator": plan["validator"]["validator"],
            "validationLevel": "strict",
            "validationAction": "error",
        }
    ]
    assert record["managed_metadata"]["validator"] == {
        "state": "ACTIVE",
        "definition": plan["validator"],
    }
    assert report["validators_applied"] == ["records"]
