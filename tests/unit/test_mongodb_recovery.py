"""Offline tests for MongoDB UNCERTAIN-lock recovery evidence and CAS safety."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from bson import Binary, ObjectId

from core.connectors.mongodb.objects import provenance, recovery, security
from core.connectors.mongodb.objects.catalog import INTERNAL_COLLECTIONS
from core.connectors.mongodb.preflight import CheckFailed

RUN_ID = "failed-run-1"
SCOPE = {
    "source": {"database": "source_db", "deployment": {"topology": "standalone"}},
    "target": {"database": "target_db", "deployment": {"topology": "standalone"}},
}
BINDING = {"source": "registered-source", "target": "registered-target"}


class RecoveryCollection:
    def __init__(self, records):
        self.records = deepcopy(records)
        self.writes = []
        self.fail_cas = False

    def find_one(self, query):
        return deepcopy(self.records.get(query.get("_id")))

    def find(self, _query):
        return [deepcopy(record) for record in self.records.values()]

    def find_one_and_update(self, query, update, return_document=None):
        self.writes.append((deepcopy(query), deepcopy(update)))
        if self.fail_cas:
            return None
        lock = self.records.get(query.get("_id"))
        if not isinstance(lock, dict) or any(
            lock.get(key) != value for key, value in query.items()
        ):
            return None
        lock.update(deepcopy(update.get("$set", {})))
        for key, value in update.get("$push", {}).items():
            lock.setdefault(key, []).append(deepcopy(value))
        return deepcopy(lock)

    def update_one(self, query, update):
        lock = self.records.get(query.get("_id"))
        if not isinstance(lock, dict) or any(
            lock.get(key) != value for key, value in query.items()
        ):
            return SimpleNamespace(modified_count=0)
        lock.update(deepcopy(update.get("$set", {})))
        return SimpleNamespace(modified_count=1)


def _identity_records(run_id=RUN_ID, state="UNCERTAIN"):
    now = datetime.now(UTC)
    return {
        provenance.MARKER_ID: {
            "_id": provenance.MARKER_ID,
            "schema_version": 1,
            "scope": SCOPE,
            "created_at": now,
            "identity_binding": BINDING,
        },
        provenance.LOCK_ID: {
            "_id": provenance.LOCK_ID,
            "scope": SCOPE,
            "state": state,
            "run_id": run_id,
            "updated_at": now,
        },
        provenance.VIEW_LEDGER_ID: {
            "_id": provenance.VIEW_LEDGER_ID,
            "schema_version": 3,
            "scope": SCOPE,
            "object_type": "view_ledger",
            "managed_views": {},
            "run_id": run_id,
            "updated_at": now,
        },
    }


@pytest.fixture
def recovery_env(monkeypatch):
    records = _identity_records()
    collection = RecoveryCollection(records)
    source = SimpleNamespace(_db=object(), _config={"database": "source_db"})
    target = SimpleNamespace(_db=object(), _config={"database": "target_db"})
    monkeypatch.setattr(recovery.identity, "verify_pair", lambda *_: deepcopy(SCOPE))
    monkeypatch.setattr(recovery.identity, "_read", lambda *_: {"binding": deepcopy(BINDING)})
    monkeypatch.setattr(recovery.provenance, "_collection", lambda *_args: collection)
    monkeypatch.setattr(
        recovery.provenance, "_records", lambda *_args: deepcopy(collection.records)
    )
    monkeypatch.setattr(recovery.catalog, "discover", lambda *_args: {})
    monkeypatch.setattr(recovery.provenance, "_valid_record", lambda *_args: True)
    monkeypatch.setattr(recovery, "audit_log", lambda *_args, **_kwargs: None)
    return source, target, collection


def test_recovery_inspection_is_read_only_and_returns_digest(recovery_env):
    source, target, collection = recovery_env

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "recoverable"
    assert plan["plan_digest"]
    assert collection.writes == []


def test_current_security_failure_without_historical_independent_snapshot_is_blocked(
    recovery_env,
    monkeypatch,
):
    source, target, collection = recovery_env
    collection.records[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": SCOPE,
        "managed_users": {},
        "managed_roles": {},
        "operations": [
            {
                "object": "target_db.billing_reader",
                "operation": "createRole",
                "state": "PENDING",
                "run_id": RUN_ID,
            },
            {
                "object": "target_db.billing_reader",
                "operation": "role_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
            },
        ],
    }
    monkeypatch.setattr(recovery.security, "_all_target_principals", lambda *_: ([], []))

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(
        "No durable pre-sync independent-principal snapshot" in item["reason"]
        for item in plan["blockers"]
    )


def registered_recovery_pair(
    *, source_has_billing=True, target_has_billing=True, billing_owned=True
):
    """Create real registered identity/ownership collections using offline Mongo fixtures."""
    from tests.unit.test_mongodb_identity import pair

    source, target = pair(names=("source_db", "target_db"))
    from core.connectors.mongodb.objects import identity

    identity.register_pair(source, target)
    scope = identity.verify_pair(source, target)
    source_billing = source._db.create_collection("billing") if source_has_billing else None
    target_billing = target._db.create_collection("billing") if target_has_billing else None
    target_ledger = target._db.data[provenance.METADATA_COLLECTION]
    if billing_owned and source_billing is not None and target_billing is not None:
        source_uuid = source._db.catalog["billing"]["info"]["uuid"]
        target_uuid = target._db.catalog["billing"]["info"]["uuid"]
        target_ledger.rows["billing"] = {
            "_id": "billing",
            "schema_version": provenance.OWNERSHIP_RECORD_SCHEMA_VERSION,
            "source_name": "billing",
            "target_name": "billing",
            "object_type": "collection",
            "source_uuid": source_uuid,
            "target_uuid": target_uuid,
            "state": provenance.ACTIVE,
            "run_id": RUN_ID,
            "scope": scope,
            "updated_at": datetime.now(UTC),
            "managed_metadata": {"indexes": {}, "validator": {}},
        }
    target_ledger.rows[provenance.LOCK_ID].update(state="UNCERTAIN", run_id=RUN_ID)
    security_operation_time = datetime.now(UTC)
    target_ledger.rows[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": scope,
        "managed_users": {},
        "managed_roles": {},
        "operations": [
            {
                "object": "target_db.billing_reader",
                "operation": "createRole",
                "state": "PENDING",
                "run_id": RUN_ID,
                "updated_at": security_operation_time,
            },
            {
                "object": "target_db.billing_reader",
                "operation": "role_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
                "updated_at": security_operation_time,
            },
        ],
        "run_id": RUN_ID,
        "updated_at": security_operation_time,
    }
    return source, target


def test_registered_identity_collections_are_not_application_metadata_conflicts():
    source, target = registered_recovery_pair()

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert [item["area"] for item in plan["blockers"]] == ["security_independent_snapshot"]
    assert not any("_dmt_migration_identity" in item.get("reason", "") for item in plan["blockers"])
    assert INTERNAL_COLLECTIONS <= set(target._db.catalog)


def test_registered_application_same_name_collection_conflict_still_blocks(monkeypatch):
    source, target = registered_recovery_pair(billing_owned=False)
    monkeypatch.setattr(
        recovery.security,
        "_all_target_principals",
        lambda *_: ([], []),
    )
    target._db.data[provenance.METADATA_COLLECTION].rows[provenance.SECURITY_LEDGER_ID][
        "recovery_baselines"
    ] = {
        RUN_ID: {
            "scope": target._db.data[provenance.METADATA_COLLECTION].rows[provenance.MARKER_ID][
                "scope"
            ],
            "run_id": RUN_ID,
            "target_database": "target_db",
            "global_inventory": True,
            "created_at": datetime.now(UTC),
            "fingerprints": {"users": {}, "roles": {}},
            "excluded_users": [],
            "excluded_roles": [],
        },
    }

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(
        item["area"] == "indexes_validators_and_collection_options" for item in plan["blockers"]
    )
    assert any(
        "billing" in item["reason"] and "unowned TARGET" in item["reason"]
        for item in plan["blockers"]
    )


def test_security_recovery_baseline_field_is_accepted_in_durable_ledger():
    _source, target = registered_recovery_pair()
    security_ledger = target._db.data[provenance.METADATA_COLLECTION].rows[
        provenance.SECURITY_LEDGER_ID
    ]
    security_ledger["recovery_baselines"] = {
        RUN_ID: {
            "scope": security_ledger["scope"],
            "run_id": RUN_ID,
            "target_database": "target_db",
            "global_inventory": True,
            "created_at": datetime.now(UTC),
            "fingerprints": {"users": {}, "roles": {}},
            "excluded_users": [],
            "excluded_roles": [],
        },
    }

    rows = provenance._records(provenance._collection(target._db))

    assert rows[provenance.SECURITY_LEDGER_ID]["recovery_baselines"][RUN_ID]["run_id"] == RUN_ID


def test_verified_partial_security_sync_with_snapshot_is_recoverable(recovery_env, monkeypatch):
    source, target, collection = recovery_env
    user_id = Binary(ObjectId().binary, 4)
    role = {
        "role": "billing_reader",
        "db": "target_db",
        "isBuiltin": False,
        "privileges": [
            {"resource": {"db": "target_db", "collection": "billing"}, "actions": ["find"]}
        ],
        "roles": [],
        "authenticationRestrictions": [],
    }
    user = {
        "user": "billing_user",
        "db": "target_db",
        "userId": user_id,
        "customData": {security._OWNER_FIELD: "fixture-owner"},
        "roles": [],
        "mechanisms": ["SCRAM-SHA-256"],
        "authenticationRestrictions": [],
    }
    collection.records[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": SCOPE,
        "managed_users": {
            "target_db.billing_user": {
                "target_user": "billing_user",
                "user_id": user_id,
                "token": "fixture-owner",
            }
        },
        "managed_roles": {
            "target_db.billing_reader": {
                "target_definition": {
                    "privileges": deepcopy(role["privileges"]),
                    "roles": [],
                    "authenticationRestrictions": [],
                },
            }
        },
        "operations": [
            {
                "object": "target_db.billing_reader",
                "operation": "createRole",
                "state": "PENDING",
                "run_id": RUN_ID,
            },
            {
                "object": "target_db.billing_reader",
                "operation": "role_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
            },
        ],
        "recovery_baselines": {
            RUN_ID: {
                "scope": SCOPE,
                "run_id": RUN_ID,
                "created_at": datetime.now(UTC),
                "target_database": "target_db",
                "global_inventory": True,
                "fingerprints": {"users": {}, "roles": {}},
                "excluded_users": ["target_db.billing_user"],
                "excluded_roles": ["target_db.billing_reader"],
            }
        },
    }
    monkeypatch.setattr(recovery.security, "_all_target_principals", lambda *_: ([user], [role]))

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "recoverable"
    assert plan["historical_security_snapshot_available"] is True
    assert {item["area"] for item in plan["checks"]} >= {
        "managed_security_objects",
        "security_independent_snapshot",
    }


def test_recovery_application_uses_conditional_lock_transition(recovery_env):
    source, target, collection = recovery_env
    plan = recovery.inspect_recovery(source, target, RUN_ID)

    result = recovery.apply_recovery(
        source,
        target,
        RUN_ID,
        plan_digest=plan["plan_digest"],
        operator="qa-operator",
        confirmation=f"RECOVER:{RUN_ID}",
        previous_process_stopped=True,
    )

    assert result["status"] == "recovered"
    assert len(collection.writes) == 1
    assert collection.records[provenance.LOCK_ID]["state"] == "RELEASED"
    recovery_record = collection.records[provenance.LOCK_ID]["recovery_history"][0]
    assert recovery_record["operator"] == "qa-operator"
    assert recovery_record["plan_digest"] == plan["plan_digest"]


def test_repeated_recovery_is_idempotent(recovery_env):
    source, target, collection = recovery_env
    plan = recovery.inspect_recovery(source, target, RUN_ID)
    kwargs = {
        "plan_digest": plan["plan_digest"],
        "operator": "qa-operator",
        "confirmation": f"RECOVER:{RUN_ID}",
        "previous_process_stopped": True,
    }

    first = recovery.apply_recovery(source, target, RUN_ID, **kwargs)
    second = recovery.apply_recovery(source, target, RUN_ID, **kwargs)

    assert first["status"] == "recovered"
    assert second["status"] == "already_recovered"
    assert len(collection.writes) == 1


def test_released_recovery_lock_can_be_acquired_by_normal_full_retry(recovery_env):
    source, target, collection = recovery_env
    plan = recovery.inspect_recovery(source, target, RUN_ID)
    recovery.apply_recovery(
        source,
        target,
        RUN_ID,
        plan_digest=plan["plan_digest"],
        operator="qa-operator",
        confirmation=f"RECOVER:{RUN_ID}",
        previous_process_stopped=True,
    )

    provenance.acquire_lock(target, "retry-run")

    assert collection.records[provenance.LOCK_ID]["state"] == "ACTIVE"
    assert collection.records[provenance.LOCK_ID]["run_id"] == "retry-run"


def test_recovery_apply_history_passes_normal_ownership_validation_and_full_lock_retry(
    recovery_env, monkeypatch
):
    source, target, recovery_collection = recovery_env
    inspection = recovery.inspect_recovery(source, target, RUN_ID)
    recovery.apply_recovery(
        source,
        target,
        RUN_ID,
        plan_digest=inspection["plan_digest"],
        operator="qa-operator",
        confirmation=f"RECOVER:{RUN_ID}",
        previous_process_stopped=True,
    )
    recovered_lock = recovery_collection.records[provenance.LOCK_ID]

    # Validate the exact recovery-produced history with the production lock
    # parser, using the registered scope shape used by normal ownership plans.
    migration_scope = {
        "source": {"database": "source", "deployment": {"topology": "standalone"}},
        "target": {"database": "target", "deployment": {"topology": "standalone"}},
    }
    ordinary_records = {
        provenance.MARKER_ID: {
            "_id": provenance.MARKER_ID,
            "schema_version": 1,
            "scope": migration_scope,
            "created_at": datetime.now(UTC),
        },
        provenance.LOCK_ID: {
            **recovered_lock,
            "scope": migration_scope,
        },
    }
    ownership_collection = RecoveryCollection(ordinary_records)
    assert (
        provenance._records(ownership_collection)[provenance.LOCK_ID]["recovery_history"]
        == recovered_lock["recovery_history"]
    )
    monkeypatch.setattr(provenance, "_collection", lambda *_args: ownership_collection)
    target._ownership_scope = migration_scope
    provenance.acquire_lock(target, "retry-run")

    final_lock = ownership_collection.records[provenance.LOCK_ID]
    assert final_lock["state"] == "ACTIVE"
    assert final_lock["run_id"] == "retry-run"
    assert final_lock["recovery_history"] == recovered_lock["recovery_history"]


def test_recovery_history_is_preserved_across_later_failed_runs(recovery_env):
    source, target, collection = recovery_env
    first = recovery.inspect_recovery(source, target, RUN_ID)
    recovery.apply_recovery(
        source,
        target,
        RUN_ID,
        plan_digest=first["plan_digest"],
        operator="qa-operator",
        confirmation=f"RECOVER:{RUN_ID}",
        previous_process_stopped=True,
    )
    provenance.acquire_lock(target, "failed-run-2")
    lock = collection.records[provenance.LOCK_ID]
    lock.update(state="UNCERTAIN", run_id="failed-run-2", updated_at=datetime.now(UTC))

    second = recovery.inspect_recovery(source, target, "failed-run-2")
    recovery.apply_recovery(
        source,
        target,
        "failed-run-2",
        plan_digest=second["plan_digest"],
        operator="qa-operator",
        confirmation="RECOVER:failed-run-2",
        previous_process_stopped=True,
    )

    assert [
        item["previous_run_id"]
        for item in collection.records[provenance.LOCK_ID]["recovery_history"]
    ] == [RUN_ID, "failed-run-2"]


def test_active_lock_and_wrong_confirmation_are_rejected(recovery_env):
    source, target, collection = recovery_env
    collection.records[provenance.LOCK_ID]["state"] = "ACTIVE"
    plan = recovery.inspect_recovery(source, target, RUN_ID)
    assert plan["status"] == "blocked"
    with pytest.raises(CheckFailed, match="approval must exactly match"):
        recovery.apply_recovery(
            source,
            target,
            RUN_ID,
            plan_digest=plan["plan_digest"],
            operator="qa-operator",
            confirmation="RECOVER:wrong",
            previous_process_stopped=True,
        )
    assert collection.writes == []


def test_stale_recovery_plan_is_rejected(recovery_env):
    source, target, collection = recovery_env
    plan = recovery.inspect_recovery(source, target, RUN_ID)
    collection.records[provenance.LOCK_ID]["updated_at"] = datetime.now(UTC)

    with pytest.raises(CheckFailed, match="plan is stale"):
        recovery.apply_recovery(
            source,
            target,
            RUN_ID,
            plan_digest=plan["plan_digest"],
            operator="qa-operator",
            confirmation=f"RECOVER:{RUN_ID}",
            previous_process_stopped=True,
        )
    assert collection.writes == []


def test_missing_pair_binding_is_blocked(recovery_env, monkeypatch):
    source, target, collection = recovery_env
    collection.records[provenance.MARKER_ID]["identity_binding"] = {"source": "wrong"}

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(item["area"] == "identity_and_pair" for item in plan["blockers"])


def test_identity_pair_verification_failure_stops_inspection(recovery_env, monkeypatch):
    source, target, _collection = recovery_env
    monkeypatch.setattr(
        recovery.identity,
        "verify_pair",
        lambda *_: (_ for _ in ()).throw(CheckFailed("pair mismatch")),
    )

    with pytest.raises(CheckFailed, match="pair mismatch"):
        recovery.inspect_recovery(source, target, RUN_ID)


def test_collection_uuid_mismatch_blocks_recovery(recovery_env, monkeypatch):
    source, target, collection = recovery_env
    source_uuid = Binary(ObjectId().binary, 4)
    target_uuid = Binary(ObjectId().binary, 4)
    other_uuid = Binary(ObjectId().binary, 4)
    now = datetime.now(UTC)
    collection.records["billing"] = {
        "_id": "billing",
        "schema_version": 2,
        "object_type": "collection",
        "source_name": "billing",
        "target_name": "billing",
        "source_uuid": source_uuid,
        "target_uuid": target_uuid,
        "state": "PENDING_LOAD",
        "scope": SCOPE,
        "run_id": RUN_ID,
        "updated_at": now,
        "managed_metadata": {"indexes": {}, "validator": {}},
    }
    source_item = SimpleNamespace(
        kind="ordinary",
        definition={"info": {"uuid": source_uuid}, "name": "billing"},
        options={},
        indexes={},
    )
    target_item = SimpleNamespace(
        kind="ordinary",
        definition={"info": {"uuid": other_uuid}, "name": "billing"},
        options={},
        indexes={},
    )
    monkeypatch.setattr(
        recovery.catalog,
        "discover",
        lambda _db, _config, role: {"billing": source_item if role == "source" else target_item},
    )
    monkeypatch.setattr(recovery.metadata, "build_metadata_plan", lambda *_args, **_kwargs: {})

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(item["area"] == "collections_and_uuids" for item in plan["blockers"])


def test_metadata_and_view_conflicts_are_reported_before_recovery(recovery_env, monkeypatch):
    source, target, _collection = recovery_env
    source_item = SimpleNamespace(
        kind="ordinary",
        definition={"info": {"uuid": Binary(ObjectId().binary, 4)}, "name": "billing"},
        options={},
        indexes={},
    )
    monkeypatch.setattr(
        recovery.catalog,
        "discover",
        lambda _db, _config, role: {"billing": source_item} if role == "source" else {},
    )
    monkeypatch.setattr(
        recovery.metadata,
        "build_metadata_plan",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(CheckFailed("index ownership conflict")),
    )
    monkeypatch.setattr(
        recovery.views,
        "plan_views",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(CheckFailed("view dependency conflict")),
    )

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert {item["area"] for item in plan["blockers"]} >= {
        "indexes_validators_and_collection_options",
        "views",
    }


def test_independent_principal_modification_blocks_recovery(recovery_env, monkeypatch):
    source, target, collection = recovery_env
    user = {
        "user": "manual_user",
        "db": "target_db",
        "userId": Binary(ObjectId().binary, 4),
        "roles": [],
    }
    collection.records[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": SCOPE,
        "managed_users": {},
        "managed_roles": {},
        "operations": [
            {
                "object": "target_db.billing_user",
                "operation": "user_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
            },
        ],
        "recovery_baselines": {
            RUN_ID: {
                "scope": SCOPE,
                "run_id": RUN_ID,
                "created_at": datetime.now(UTC),
                "target_database": "target_db",
                "global_inventory": True,
                "fingerprints": {"users": {"target_db.manual_user": "a" * 64}, "roles": {}},
                "excluded_users": ["target_db.billing_user"],
                "excluded_roles": ["target_db.billing_reader"],
            }
        },
    }
    monkeypatch.setattr(recovery.security, "_all_target_principals", lambda *_: ([user], []))

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(item["area"] == "security_independent_snapshot" for item in plan["blockers"])


def test_database_scoped_security_snapshot_ignores_unrelated_auth_databases(
    recovery_env, monkeypatch
):
    source, target, collection = recovery_env
    in_scope_user = {
        "user": "manual_user",
        "db": "target_db",
        "userId": Binary(ObjectId().binary, 4),
        "roles": [],
    }
    outside_user = {
        "user": "other_user",
        "db": "other_db",
        "userId": Binary(ObjectId().binary, 4),
        "roles": [],
    }
    in_scope_roles = [{"role": "manual_reader", "db": "target_db", "privileges": [], "roles": []}]
    outside_roles = [{"role": "other_reader", "db": "other_db", "privileges": [], "roles": []}]
    target_hash = security._principal_fingerprints([in_scope_user], in_scope_roles)
    collection.records[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": SCOPE,
        "managed_users": {},
        "managed_roles": {},
        "operations": [
            {
                "object": "target_db.billing_user",
                "operation": "user_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
            }
        ],
        "recovery_baselines": {
            RUN_ID: {
                "scope": SCOPE,
                "run_id": RUN_ID,
                "created_at": datetime.now(UTC),
                "target_database": "target_db",
                "global_inventory": False,
                "fingerprints": target_hash,
                "excluded_users": [],
                "excluded_roles": [],
            }
        },
    }
    monkeypatch.setattr(
        recovery.security,
        "_all_target_principals",
        lambda *_: ([in_scope_user, outside_user], [*in_scope_roles, *outside_roles]),
    )

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "recoverable"


def test_managed_user_identity_mismatch_blocks_recovery(recovery_env, monkeypatch):
    source, target, collection = recovery_env
    user = {
        "user": "billing_user",
        "db": "target_db",
        "userId": Binary(ObjectId().binary, 4),
        "customData": {security._OWNER_FIELD: "expected-owner"},
        "roles": [],
    }
    collection.records[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": SCOPE,
        "managed_users": {
            "target_db.billing_user": {
                "target_user": "billing_user",
                "user_id": Binary(ObjectId().binary, 4),
                "token": "expected-owner",
            }
        },
        "managed_roles": {},
        "operations": [
            {
                "object": "target_db.billing_user",
                "operation": "user_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
            }
        ],
        "recovery_baselines": {
            RUN_ID: {
                "scope": SCOPE,
                "run_id": RUN_ID,
                "created_at": datetime.now(UTC),
                "target_database": "target_db",
                "global_inventory": True,
                "fingerprints": {"users": {}, "roles": {}},
                "excluded_users": ["target_db.billing_user"],
                "excluded_roles": ["target_db.billing_reader"],
            }
        },
    }
    monkeypatch.setattr(recovery.security, "_all_target_principals", lambda *_: ([user], []))

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(item["area"] == "managed_security_objects" for item in plan["blockers"])


def test_managed_role_definition_mismatch_blocks_recovery(recovery_env, monkeypatch):
    source, target, collection = recovery_env
    role = {
        "role": "billing_reader",
        "db": "target_db",
        "isBuiltin": False,
        "privileges": [
            {
                "resource": {"db": "target_db", "collection": "billing"},
                "actions": ["find", "insert"],
            }
        ],
        "roles": [],
        "authenticationRestrictions": [],
    }
    collection.records[provenance.SECURITY_LEDGER_ID] = {
        "_id": provenance.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": SCOPE,
        "managed_users": {},
        "managed_roles": {
            "target_db.billing_reader": {
                "target_definition": {
                    "privileges": [
                        {
                            "resource": {"db": "target_db", "collection": "billing"},
                            "actions": ["find"],
                        }
                    ],
                    "roles": [],
                    "authenticationRestrictions": [],
                },
            }
        },
        "operations": [
            {
                "object": "target_db.billing_reader",
                "operation": "role_sync",
                "state": "APPLIED",
                "run_id": RUN_ID,
            }
        ],
        "recovery_baselines": {
            RUN_ID: {
                "scope": SCOPE,
                "run_id": RUN_ID,
                "created_at": datetime.now(UTC),
                "target_database": "target_db",
                "global_inventory": True,
                "fingerprints": {"users": {}, "roles": {}},
                "excluded_users": ["target_db.billing_user"],
                "excluded_roles": ["target_db.billing_reader"],
            }
        },
    }
    monkeypatch.setattr(recovery.security, "_all_target_principals", lambda *_: ([], [role]))

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "blocked"
    assert any(item["area"] == "managed_security_objects" for item in plan["blockers"])


def test_pending_collection_load_with_matching_uuids_is_recoverable_for_full_retry(
    recovery_env, monkeypatch
):
    source, target, collection = recovery_env
    source_uuid = Binary(ObjectId().binary, 4)
    target_uuid = Binary(ObjectId().binary, 4)
    now = datetime.now(UTC)
    collection.records["billing"] = {
        "_id": "billing",
        "schema_version": 2,
        "object_type": "collection",
        "source_name": "billing",
        "target_name": "billing",
        "source_uuid": source_uuid,
        "target_uuid": target_uuid,
        "state": "PENDING_LOAD",
        "scope": SCOPE,
        "run_id": RUN_ID,
        "updated_at": now,
        "managed_metadata": {"indexes": {}, "validator": {}},
    }
    source_item = SimpleNamespace(
        kind="ordinary",
        definition={"info": {"uuid": source_uuid}, "name": "billing"},
        options={},
        indexes={},
    )
    target_item = SimpleNamespace(
        kind="ordinary",
        definition={"info": {"uuid": target_uuid}, "name": "billing"},
        options={},
        indexes={},
    )
    monkeypatch.setattr(
        recovery.catalog,
        "discover",
        lambda _db, _config, role: {"billing": source_item if role == "source" else target_item},
    )
    monkeypatch.setattr(recovery.metadata, "build_metadata_plan", lambda *_args, **_kwargs: {})

    plan = recovery.inspect_recovery(source, target, RUN_ID)

    assert plan["status"] == "recoverable"
    assert plan["collection_checks"] == [
        {
            "name": "billing",
            "status": "verified",
            "reason": "SOURCE/TARGET collection UUID evidence is consistent.",
        }
    ]


def test_cas_race_blocks_without_releasing_lock(recovery_env):
    source, target, collection = recovery_env
    plan = recovery.inspect_recovery(source, target, RUN_ID)
    collection.fail_cas = True

    with pytest.raises(CheckFailed, match="changed concurrently"):
        recovery.apply_recovery(
            source,
            target,
            RUN_ID,
            plan_digest=plan["plan_digest"],
            operator="qa-operator",
            confirmation=f"RECOVER:{RUN_ID}",
            previous_process_stopped=True,
        )
    assert collection.records[provenance.LOCK_ID]["state"] == "UNCERTAIN"


def test_recovery_report_registry_is_available_for_html(recovery_env, tmp_path):
    from core.reporting.report_builder import _MONGODB_PHASE_META, ReportBuilder

    assert any(key == "mongodb_recovery" for key, _label, _icon in _MONGODB_PHASE_META)
    result = {
        "run_id": "recovery-report",
        "status": "failed",
        "mode": "mongodb_recovery",
        "phases": {
            "mongodb_recovery": {"status": "blocked", "blockers": [{"reason": "unverifiable"}]},
        },
    }
    html_path, json_path = ReportBuilder(result, 0.0, 1.0).save(directory=str(tmp_path))
    assert "MongoDB Recovery" in Path(html_path).read_text(encoding="utf-8")
    assert '"mongodb_recovery"' in Path(json_path).read_text(encoding="utf-8")
