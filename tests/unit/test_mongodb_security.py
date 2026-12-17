"""Focused tests for scoped, native MongoDB security planning and writes."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from bson import Binary, ObjectId

from core.connectors.mongodb.objects import provenance, security
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError


class SecurityDB:
    def __init__(self, database, *, users=(), roles=(), ledger=()):
        self.database = database
        self.users = [deepcopy(item) for item in users]
        self.roles = [deepcopy(item) for item in roles]
        self.commands = []
        self.ledger = {item["_id"]: deepcopy(item) for item in ledger}
        self.security_ledger = None
        self.internal_records = {}
        self.internal_uuids = {}
        self.fail_commands = {}
        self.uncertain_commands = set()

    def command(self, command):
        self.commands.append(deepcopy(command))
        command_name = next(iter(command))
        if command_name in self.fail_commands:
            raise self.fail_commands[command_name]
        if command_name in self.uncertain_commands:
            if command_name == "dropUser":
                self.users = [item for item in self.users if item["user"] != command[command_name]]
            elif command_name == "dropRole":
                self.roles = [item for item in self.roles if item["role"] != command[command_name]]
            raise TimeoutError("simulated lost command response")
        if "usersInfo" in command:
            users = command["usersInfo"]
            if users == 1:
                return {"users": deepcopy(self.users)}
            if isinstance(users, dict):
                return {
                    "users": deepcopy(
                        [
                            item
                            for item in self.users
                            if item["user"] == users["user"] and item["db"] == users["db"]
                        ]
                    )
                }
        if "rolesInfo" in command:
            roles = command["rolesInfo"]
            if roles == 1:
                catalog = self.roles
                if command.get("showBuiltinRoles") is False:
                    catalog = [item for item in catalog if item.get("isBuiltin") is not True]
                return {"roles": deepcopy(catalog)}
            if isinstance(roles, dict):
                return {
                    "roles": deepcopy(
                        [
                            item
                            for item in self.roles
                            if item["role"] == roles["role"] and item["db"] == roles["db"]
                        ]
                    )
                }
        if "createRole" in command:
            role = {"role": command["createRole"], "db": self.database}
            role.update(
                {
                    key: deepcopy(command[key])
                    for key in ("privileges", "roles", "authenticationRestrictions")
                    if key in command
                }
            )
            role["inheritedPrivileges"] = deepcopy(role["privileges"])
            self.roles.append(role)
            return {"ok": 1}
        if "createUser" in command:
            user = {
                "user": command["createUser"],
                "db": self.database,
                "userId": Binary(ObjectId().binary, 4),
            }
            user.update(
                {
                    key: deepcopy(command[key])
                    for key in ("roles", "mechanisms", "authenticationRestrictions", "customData")
                }
            )
            user["inheritedPrivileges"] = [
                deepcopy(privilege)
                for role_ref in user["roles"]
                for source_role in self.roles
                if source_role.get("role") == role_ref.get("role")
                and source_role.get("db") == role_ref.get("db")
                for privilege in source_role.get(
                    "inheritedPrivileges", source_role.get("privileges", [])
                )
            ]
            self.users.append(user)
            return {"ok": 1}
        if "grantRolesToUser" in command:
            user = next(item for item in self.users if item["user"] == command["grantRolesToUser"])
            user["roles"].extend(deepcopy(command["roles"]))
            return {"ok": 1}
        if "updateUser" in command:
            user = next(item for item in self.users if item["user"] == command["updateUser"])
            user["authenticationRestrictions"] = deepcopy(command["authenticationRestrictions"])
            return {"ok": 1}
        if "dropUser" in command:
            name = command["dropUser"]
            self.users = [item for item in self.users if item["user"] != name]
            return {"ok": 1}
        if "dropRole" in command:
            name = command["dropRole"]
            self.roles = [item for item in self.roles if item["role"] != name]
            return {"ok": 1}
        if "revokeRolesFromUser" in command:
            user = next(
                item for item in self.users if item["user"] == command["revokeRolesFromUser"]
            )
            revoked = {repr(item) for item in command["roles"]}
            user["roles"] = [item for item in user["roles"] if repr(item) not in revoked]
            return {"ok": 1}
        raise AssertionError(f"Unexpected test command keys: {sorted(command)}")

    def get_collection(self, _name, **_options):
        if _name == "_dmt_migration_identity":
            return IdentityCollection(self, _name)
        return LedgerCollection(self)

    def list_collections(self, *, filter):
        name = filter["name"]
        if name not in self.internal_uuids:
            return iter(())
        return iter(
            [
                {
                    "name": name,
                    "type": "collection",
                    "options": {},
                    "info": {"uuid": self.internal_uuids[name]},
                }
            ]
        )


class IdentityCollection:
    def __init__(self, db, name):
        self.db = db
        self.name = name

    def find(self, _query):
        return iter(deepcopy(self.db.internal_records.get(self.name, [])))


class LedgerCollection:
    def __init__(self, db):
        self.db = db

    def find_one(self, query):
        if query.get("_id") == security.SECURITY_LEDGER_ID:
            return deepcopy(self.db.security_ledger)
        return deepcopy(self.db.ledger.get(query.get("_id")))

    def find(self, _query):
        return iter(deepcopy(list(self.db.ledger.values())))

    def insert_one(self, record):
        self.db.security_ledger = deepcopy(record)
        return SimpleNamespace(inserted_id=record["_id"])

    def replace_one(self, _query, record):
        self.db.security_ledger = deepcopy(record)
        return SimpleNamespace(modified_count=1)

    def update_one(self, _query, update):
        self.db.security_ledger.update(deepcopy(update.get("$set", {})))
        return SimpleNamespace(modified_count=1)


class RoleCatalogCollection:
    def __init__(self, db):
        self.db = db

    def find(self, _query, _projection):
        return iter(deepcopy([role for role in self.db.roles if role.get("isBuiltin") is not True]))


def role(name, privileges=(), memberships=(), *, builtin=False):
    return {
        "role": name,
        "db": "source_db",
        "isBuiltin": builtin,
        "privileges": deepcopy(list(privileges)),
        "roles": deepcopy(list(memberships)),
        "authenticationRestrictions": [],
    }


def target_role(name, privileges=(), memberships=()):
    result = role(name, privileges, memberships)
    result["db"] = "target_db"
    result["inheritedPrivileges"] = deepcopy(result["privileges"])
    result.pop("isBuiltin")
    return result


def security_record(users=None, roles=None, operations=None, *, run_id="old-run", scope=None):
    return {
        "_id": security.SECURITY_LEDGER_ID,
        "schema_version": 1,
        "scope": scope or {"source": {}, "target": {}},
        "managed_users": users or {},
        "managed_roles": roles or {},
        "operations": operations or [],
        "run_id": run_id,
        "updated_at": datetime.now(UTC),
    }


def privilege(db="source_db", collection="", *actions):
    return {"resource": {"db": db, "collection": collection}, "actions": list(actions)}


def endpoints(*, target_users=(), target_roles=(), source_user=None, source_roles=None):
    user = source_user or {
        "user": "app_user",
        "db": "source_db",
        "userId": Binary(ObjectId().binary, 4),
        "mechanisms": ["SCRAM-SHA-256"],
        "roles": [{"role": "app_role", "db": "source_db"}],
        "inheritedPrivileges": [privilege("source_db", "items", "find")],
        "authenticationRestrictions": [],
    }
    source_roles = source_roles or [
        role("app_role", [privilege("source_db", "items", "find")]),
        role("read", builtin=True),
    ]
    source_db = SecurityDB("source_db", users=[user], roles=source_roles)
    target_db = SecurityDB("target_db", users=target_users, roles=target_roles)
    source = SimpleNamespace(
        _config={"database": "source_db", "username": "src_admin"}, _db=source_db
    )
    target = SimpleNamespace(
        _config={"database": "target_db", "ssl": True, "username": "dst_admin"},
        _db=target_db,
        _ownership_plan={"records": {}},
        _ownership_scope={"source": {}, "target": {}},
        _ownership_run_id="run-1",
        _ownership_started=True,
        _ownership_uncertain=False,
        _client=MagicMock(),
    )
    target._client.admin.command.return_value = {"featureCompatibilityVersion": {"version": "8.0"}}
    target._client.admin.get_collection.side_effect = lambda name: (
        RoleCatalogCollection(target_db)
        if name == "system.roles"
        else AssertionError(f"Unexpected TARGET collection read: {name}")
    )
    return source, target, source_db, target_db


def obsolete_candidate_endpoints():
    source, target, _, target_db = endpoints(source_roles=[])
    source._db.roles = []
    source._db.users = []
    ledger = security_record(
        users={
            "target_db.removed_user": {
                "token": "owner",
                "source_db": "source_db",
                "source_user_id": Binary(ObjectId().binary, 4),
                "user_id": Binary(ObjectId().binary, 4),
                "managed_roles": [],
            }
        },
        roles={
            "target_db.removed_role": {
                "source_db": "source_db",
                "source_role": "removed_role",
                "source_definition": {},
                "target_definition": {
                    "privileges": [],
                    "roles": [],
                    "authenticationRestrictions": [],
                },
            }
        },
    )
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = ledger
    user_id = ledger["managed_users"]["target_db.removed_user"]["user_id"]
    target_db.users = [
        {
            "user": "removed_user",
            "db": "target_db",
            "userId": user_id,
            "customData": {security._OWNER_FIELD: "owner"},
            "roles": [],
        }
    ]
    target_db.roles = [target_role("removed_role")]
    target._ownership_scope = register_test_identity_pair(source._db, target_db)
    # FULL preflight has a canonical plan scope before begin_ownership copies it
    # onto the target's active scope field.
    target._ownership_plan["scope"] = deepcopy(target._ownership_scope)
    target._ownership_source = source
    ledger["scope"] = target._ownership_scope
    target_db.security_ledger = deepcopy(ledger)
    target_db.ledger[security.LOCK_ID] = {
        "_id": security.LOCK_ID,
        "scope": target._ownership_scope,
        "state": "ACTIVE",
        "run_id": target._ownership_run_id,
        "updated_at": datetime.now(UTC),
    }
    return source, target, target_db


def prepare_obsolete_security(monkeypatch, users=True, roles=True):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
        if command.get("rolesInfo") == 1
        else {"featureCompatibilityVersion": {"version": "8.0"}}
    )
    policy = {
        "users": [{"user": "removed_user"}] if users else [],
        "roles": ["removed_role"] if roles else [],
    }
    security.prepare_security(source, target, policy, None, set(), "8.0.0")
    return source, target, target_db


def register_test_identity_pair(source_db, target_db):
    """Install complete persistent identity evidence for deletion-planning tests."""
    from core.connectors.mongodb.objects import provenance

    identity_name = "_dmt_migration_identity"
    source_identity_uuid = Binary(uuid4().bytes, 4)
    target_identity_uuid = Binary(uuid4().bytes, 4)
    ownership_uuid = Binary(uuid4().bytes, 4)
    source_identity = Binary(uuid4().bytes, 4)
    target_identity = Binary(uuid4().bytes, 4)
    scope = {
        "source": {
            "database": source_db.database,
            "deployment": {
                "topology": "registered",
                "identity": source_identity,
                "identity_collection_uuid": source_identity_uuid,
            },
        },
        "target": {
            "database": target_db.database,
            "deployment": {
                "topology": "registered",
                "identity": target_identity,
                "identity_collection_uuid": target_identity_uuid,
            },
        },
    }
    descriptor_source = {
        "identity": source_identity,
        "collection_uuid": source_identity_uuid,
        "database": source_db.database,
    }
    descriptor_target = {
        "identity": target_identity,
        "collection_uuid": target_identity_uuid,
        "database": target_db.database,
    }
    binding = {
        "source": descriptor_source,
        "target": descriptor_target,
        "ownership_scope": scope,
        "ownership_uuid": ownership_uuid,
    }
    for db, identity, collection_uuid, descriptor, database in (
        (source_db, source_identity, source_identity_uuid, descriptor_source, source_db.database),
        (target_db, target_identity, target_identity_uuid, descriptor_target, target_db.database),
    ):
        db.internal_uuids[identity_name] = collection_uuid
        db.internal_records[identity_name] = [
            {
                "_id": "__identity__",
                "schema_version": 1,
                "identity": identity,
                "collection_uuid": collection_uuid,
                "database": database,
                "state": "ACTIVE",
                "binding": binding,
            }
        ]
    target_db.internal_uuids[provenance.METADATA_COLLECTION] = ownership_uuid
    target_db.ledger[provenance.MARKER_ID] = {
        "_id": provenance.MARKER_ID,
        "schema_version": provenance.METADATA_SCHEMA_VERSION,
        "scope": scope,
        "created_at": datetime.now(UTC),
        "identity_binding": binding,
    }
    return scope


class Secrets:
    def __init__(self, value="never-print-this"):
        self.value = value
        self.lookups = []

    def resolve(self, secret_ref):
        self.lookups.append(secret_ref)
        return self.value


def test_discovers_selected_users_custom_roles_maps_database_and_never_reads_hashes():
    source, target, src_db, dst_db = endpoints()
    secret = Secrets()
    redactions = set()
    result = security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user", "password_secret": "TARGET_APP_USER"}], "roles": []},
        secret,
        redactions,
        "8.0.0",
    )
    assert result["roles"]["app_role"]["privileges"] == [privilege("target_db", "items", "find")]
    assert result["users"]["app_user"]["roles"] == [{"role": "app_role", "db": "target_db"}]
    assert secret.lookups == ["TARGET_APP_USER"]
    assert redactions == {secret.value}
    assert all(
        command.get("showCredentials") is False
        for command in src_db.commands
        if "usersInfo" in command
    )
    assert not any(
        key.startswith(("create", "update")) for command in src_db.commands for key in command
    )
    assert not any(
        key.startswith(("create", "update")) for command in dst_db.commands for key in command
    )


def test_privilege_atoms_preserve_effective_resource_tuple_mapping():
    assert security._privilege_atoms([privilege("target_db", "items", "find")]) == {
        ("target_db", "items", "find")
    }


def test_obsolete_candidates_require_current_allowlist_and_prior_ledger_ownership(monkeypatch):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    # The fixture contains actual persistent identity and ledger records, so
    # deletion planning exercises the production verifier end to end.
    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
        if command.get("rolesInfo") == 1
        else {"users": []}
    )
    plan = security.prepare_security(
        source,
        target,
        {
            "users": [{"user": "removed_user"}],
            "roles": ["removed_role"],
        },
        None,
        set(),
        "8.0.0",
    )
    assert plan["source_discovery_complete"] is True
    assert plan["source_inventory"] == {"users": [], "roles": []}
    assert [(item["key"], item["source_name"]) for item in plan["obsolete_users"]] == [
        ("target_db.removed_user", "removed_user")
    ]
    assert [(item["key"], item["source_name"]) for item in plan["obsolete_roles"]] == [
        ("target_db.removed_role", "removed_role")
    ]
    assert plan["deletion_plan_validated"] is True


def test_deletion_preflight_accepts_registered_plan_scope_before_ownership_begins(monkeypatch):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    target._ownership_scope = None  # MongoTargetConnector state during read-only preflight.
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
    )

    plan = security.prepare_security(
        source,
        target,
        {"users": [{"user": "removed_user"}], "roles": ["removed_role"]},
        None,
        set(),
        "8.0.0",
    )

    assert plan["deletion_plan_validated"] is True
    assert plan["obsolete_users"][0]["target_name"] == "removed_user"
    assert plan["obsolete_roles"][0]["target_name"] == "removed_role"
    assert target._ownership_scope is None  # preflight must not activate ownership.
    assert target._ownership_plan["scope"] == target_db.security_ledger["scope"]


def test_normal_synchronization_does_not_run_deletion_identity_or_global_dependency_checks(
    monkeypatch,
):
    source, target, _, _ = endpoints()
    from core.connectors.mongodb.objects import identity

    def unexpected_identity_check(*_args):
        raise AssertionError("Deletion identity validation must not run without candidates")

    monkeypatch.setattr(identity, "verify_pair", unexpected_identity_check)
    security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user", "password_secret": "APP"}]},
        Secrets(),
        set(),
        "8.0.0",
    )
    calls = [call.args[0] for call in target._client.admin.command.call_args_list]
    assert not any(call.get("usersInfo") == {"forAllDBs": True} for call in calls)
    assert not any(call.get("rolesInfo") == 1 for call in calls)


def test_obsolete_candidates_block_when_registered_pair_identity_is_invalid(monkeypatch):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    source._db.internal_records["_dmt_migration_identity"][0]["binding"]["ownership_scope"] = {
        "different": "scope"
    }
    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
    )
    with pytest.raises(MongoMigrationError, match="Registered identity"):
        security.prepare_security(
            source,
            target,
            {"users": [{"user": "removed_user"}], "roles": ["removed_role"]},
            None,
            set(),
            "8.0.0",
        )


def test_obsolete_role_candidate_blocks_when_independent_user_depends_on_it(monkeypatch):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    target_db.users.append(
        {
            "user": "independent_user",
            "db": "other_auth_db",
            "userId": Binary(ObjectId().binary, 4),
            "roles": [{"role": "removed_role", "db": "target_db"}],
        }
    )
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
    )
    with pytest.raises(CheckFailed, match="referenced by a user"):
        security.prepare_security(
            source,
            target,
            {"users": [{"user": "removed_user"}], "roles": ["removed_role"]},
            None,
            set(),
            "8.0.0",
        )


def test_obsolete_candidates_require_drop_permissions(monkeypatch):
    source, target, _target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(
        preflight,
        "_privileges",
        lambda *_args: [
            {
                "resource": {"db": "target_db", "collection": ""},
                "actions": ["viewUser", "viewRole", "dropRole"],
            }
        ],
    )
    with pytest.raises(CheckFailed, match="Missing privilege: dropUser"):
        security.prepare_security(
            source,
            target,
            {"users": [{"user": "removed_user"}], "roles": ["removed_role"]},
            None,
            set(),
            "8.0.0",
        )


@pytest.mark.parametrize("missing_catalog", ["users", "roles"])
def test_obsolete_candidates_block_on_incomplete_cross_database_dependency_discovery(
    monkeypatch, missing_catalog
):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)

    def inspect(command):
        if command.get("usersInfo") == {"forAllDBs": True}:
            return {"users": None if missing_catalog == "users" else deepcopy(target_db.users)}
        return {}

    target._client.admin.command.side_effect = inspect
    if missing_catalog == "roles":

        class IncompleteRoleCatalog:
            def find(self, *_args):
                raise RuntimeError("incomplete catalog cursor")

        target._client.admin.get_collection.side_effect = lambda _name: IncompleteRoleCatalog()
    with pytest.raises(CheckFailed, match="incomplete|could not be read"):
        security.prepare_security(
            source,
            target,
            {"users": [{"user": "removed_user"}], "roles": ["removed_role"]},
            None,
            set(),
            "8.0.0",
        )


@pytest.mark.parametrize("dependency_kind", ["user", "role"])
@pytest.mark.parametrize("dependency_db", ["target_db", "role_only_db"])
def test_managed_role_deletion_blocks_same_and_cross_database_dependants(
    monkeypatch, dependency_kind, dependency_db
):
    source, target, target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    if dependency_kind == "user":
        target_db.users.append(
            {
                "user": "independent_reader",
                "db": dependency_db,
                "roles": [{"role": "removed_role", "db": "target_db"}],
            }
        )
        expected = "referenced by a user"
    else:
        target_db.roles.append(
            {
                "role": "independent_child",
                "db": dependency_db,
                "privileges": [],
                "roles": [{"role": "removed_role", "db": "target_db"}],
            }
        )
        expected = "referenced by another role"
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {}
    )

    with pytest.raises(CheckFailed, match=expected):
        security.prepare_security(
            source, target, {"users": [], "roles": ["removed_role"]}, None, set(), "8.0.0"
        )


@pytest.mark.parametrize("missing", ["global_view_user", "role_catalog_find"])
def test_deletion_preflight_requires_complete_catalog_privileges(monkeypatch, missing):
    source, target, _target_db = obsolete_candidate_endpoints()
    from core.connectors.mongodb import preflight

    grants = [
        {
            "resource": {"db": "target_db", "collection": ""},
            "actions": ["viewUser", "viewRole", "dropRole"],
        }
    ]
    if missing == "role_catalog_find":
        grants.append({"resource": {"db": "", "collection": ""}, "actions": ["viewUser"]})
    monkeypatch.setattr(preflight, "_privileges", lambda *_args: grants)

    with pytest.raises(CheckFailed, match="Missing privilege"):
        security.prepare_security(
            source, target, {"users": [], "roles": ["removed_role"]}, None, set(), "8.0.0"
        )


def test_apply_deletes_only_verified_managed_user_and_journals_success(monkeypatch):
    _source, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    audit_events = []
    monkeypatch.setattr(security, "audit_log", lambda **event: audit_events.append(event))

    report = security.apply_security(target)

    assert report["status"] == "success"
    assert report["removed_users"] == ["removed_user"]
    assert not target_db.users
    assert (
        target_db.security_ledger["managed_users"]["target_db.removed_user"]["deletion_state"]
        == "DELETED"
    )
    assert target_db.security_ledger["operations"][-1]["operation"] == "dropUser"
    assert target_db.security_ledger["operations"][-1]["state"] == "APPLIED"
    assert {"dropUser": "removed_user", "writeConcern": {"w": "majority"}} in target_db.commands
    assert any(
        event.get("phase") == "mongodb_security_sync" and event.get("status") == "success"
        for event in audit_events
    )

    from core.reporting.report_builder import ReportBuilder

    result = {
        "status": "success",
        "run_id": "security-test",
        "mode": "full",
        "phases": {"mongodb_preflight": {}, "mongodb_security_sync": report},
    }
    json_report = ReportBuilder(result, 0.0, 1.0).build_json()
    html_report = ReportBuilder(result, 0.0, 1.0).build_html()
    assert json_report["phases"]["mongodb_security_sync"]["removed_users"] == ["removed_user"]
    assert "MongoDB Users, Roles & Privileges" in html_report
    assert "removed_user" in html_report


def test_apply_deletes_verified_managed_role(monkeypatch):
    _source, target, target_db = prepare_obsolete_security(monkeypatch, users=False)

    report = security.apply_security(target)

    assert report["status"] == "success"
    assert report["removed_roles"] == ["removed_role"]
    assert not target_db.roles
    assert (
        target_db.security_ledger["managed_roles"]["target_db.removed_role"]["deletion_state"]
        == "DELETED"
    )
    assert target_db.security_ledger["operations"][-1]["operation"] == "dropRole"
    assert target_db.security_ledger["operations"][-1]["state"] == "APPLIED"


def test_apply_deletes_role_dependants_before_inherited_roles(monkeypatch):
    source, target, target_db = obsolete_candidate_endpoints()
    ledger = target._ownership_plan["records"][security.SECURITY_LEDGER_ID]
    parent_definition = {"privileges": [], "roles": [], "authenticationRestrictions": []}
    child_definition = {
        "privileges": [],
        "roles": [{"role": "parent_role", "db": "target_db"}],
        "authenticationRestrictions": [],
    }
    ledger["managed_roles"] = {
        "target_db.parent_role": {
            "source_db": "source_db",
            "source_role": "parent_role",
            "target_definition": parent_definition,
        },
        "target_db.child_role": {
            "source_db": "source_db",
            "source_role": "child_role",
            "target_definition": child_definition,
        },
    }
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = deepcopy(ledger)
    target_db.security_ledger = deepcopy(ledger)
    target_db.roles = [
        target_role("parent_role"),
        target_role("child_role", memberships=[{"role": "parent_role", "db": "target_db"}]),
    ]
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
    )
    security.prepare_security(
        source, target, {"users": [], "roles": ["parent_role", "child_role"]}, None, set(), "8.0.0"
    )

    report = security.apply_security(target)

    drops = [
        next(iter(command.values())) for command in target_db.commands if "dropRole" in command
    ]
    assert drops == ["child_role", "parent_role"]
    assert report["removed_roles"] == drops


def test_apply_refuses_changed_user_ownership_before_drop(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    target_db.users[0]["userId"] = Binary(uuid4().bytes, 4)

    with pytest.raises(CheckFailed, match="identity or protection"):
        security.apply_security(target)

    assert any(user["user"] == "removed_user" for user in target_db.users)
    assert not any("dropUser" in command for command in target_db.commands)


def test_apply_refuses_role_definition_changed_after_preflight(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, users=False)
    target_db.roles[0]["privileges"] = [privilege("target_db", "independent", "find")]

    with pytest.raises(CheckFailed, match="definition changed"):
        security.apply_security(target)

    assert target_db.roles
    assert not any("dropRole" in command for command in target_db.commands)


def test_apply_rechecks_registered_identity_before_drop(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    target._db.internal_records["_dmt_migration_identity"][0]["binding"]["state"] = "changed"

    with pytest.raises(MongoMigrationError, match="Identity pair mismatch"):
        security.apply_security(target)

    assert not any("dropUser" in command for command in target_db.commands)


def test_apply_reconfirms_source_principal_absence_before_drop(monkeypatch):
    source, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    source._db.users.append({"user": "removed_user", "db": "source_db"})

    with pytest.raises(CheckFailed, match="reappeared after preflight"):
        security.apply_security(target)

    assert target_db.users
    assert not any("dropUser" in command for command in target_db.commands)


def test_apply_fails_validation_if_server_reports_success_but_user_remains(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    original_command = target_db.command

    def failed_effect(command):
        if "dropUser" in command:
            target_db.commands.append(deepcopy(command))
            return {"ok": 1}
        return original_command(command)

    target_db.command = failed_effect
    with pytest.raises(CheckFailed, match="remains after security synchronization"):
        security.apply_security(target)

    assert target_db.users
    assert target._security_report["status"] == "partial_failure"
    assert target._security_report["partial_target_state"] != "none"


def test_apply_preserves_independent_target_principals_and_grants(monkeypatch):
    _source, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    independent_user = {
        "user": "kept_user",
        "db": "target_db",
        "userId": Binary(uuid4().bytes, 4),
        "customData": {"team": "independent"},
        "mechanisms": ["SCRAM-SHA-256"],
        "authenticationRestrictions": [],
        "roles": [{"role": "independent_role", "db": "target_db"}],
    }
    independent_role = target_role(
        "independent_role", [privilege("target_db", "kept_collection", "find")]
    )
    target_db.users.append(deepcopy(independent_user))
    target_db.roles.append(deepcopy(independent_role))
    target_db.roles.append(
        {
            "role": "read",
            "db": "admin",
            "isBuiltin": True,
            "privileges": [],
            "roles": [],
            "authenticationRestrictions": [],
        }
    )
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
    )
    # Rebuild the plan with independent principals included in its baseline.
    security.prepare_security(
        target._ownership_source,
        target,
        {"users": [{"user": "removed_user"}], "roles": []},
        None,
        set(),
        "8.0.0",
    )

    report = security.apply_security(target)

    assert report["status"] == "success"
    assert next(user for user in target_db.users if user["user"] == "kept_user") == independent_user
    assert (
        next(role for role in target_db.roles if role["role"] == "independent_role")
        == independent_role
    )
    assert report["validation"]["independent_principals"]["status"] == "matched"
    baseline = target_db.security_ledger["recovery_baselines"][target._ownership_run_id]
    assert baseline["fingerprints"]["users"]
    assert baseline["fingerprints"]["roles"]
    assert str(independent_user["customData"]) not in repr(baseline)


def test_security_sync_uses_consistent_builtin_role_catalog_for_independent_snapshot(monkeypatch):
    source, target, _source_db, target_db = endpoints()
    target_db.roles.extend(
        [
            target_role("manual_reader", [privilege("target_db", "notes", "find")]),
            {
                "role": "read",
                "db": "admin",
                "isBuiltin": True,
                "privileges": [],
                "roles": [],
                "authenticationRestrictions": [],
            },
        ]
    )
    target_db.ledger[security.LOCK_ID] = {
        "_id": security.LOCK_ID,
        "scope": target._ownership_scope,
        "state": "ACTIVE",
        "run_id": target._ownership_run_id,
    }
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if "usersInfo" in command
        else {"roles": deepcopy(target_db.roles)}
        if "rolesInfo" in command
        else {"featureCompatibilityVersion": {"version": "8.0"}}
    )
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user", "password_secret": "APP"}], "roles": []},
        Secrets(),
        set(),
        "8.0.0",
    )

    report = security.apply_security(target)

    assert report["status"] == "success"
    assert any(item.get("role") == "read" for item in target._security_plan["target_roles"])
    assert any(
        item.get("role") == "manual_reader" for item in target._security_plan["target_roles"]
    )
    assert report["validation"]["independent_principals"]["status"] == "matched"


def test_security_sync_still_rejects_modified_independent_role(monkeypatch):
    source, target, _source_db, target_db = endpoints()
    independent = target_role("manual_reader", [privilege("target_db", "notes", "find")])
    target_db.roles.append(deepcopy(independent))
    target_db.ledger[security.LOCK_ID] = {
        "_id": security.LOCK_ID,
        "scope": target._ownership_scope,
        "state": "ACTIVE",
        "run_id": target._ownership_run_id,
    }
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if "usersInfo" in command
        else {"roles": deepcopy(target_db.roles)}
        if "rolesInfo" in command
        else {"featureCompatibilityVersion": {"version": "8.0"}}
    )
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(preflight, "_privileges", lambda *_args: None)
    security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user", "password_secret": "APP"}], "roles": []},
        Secrets(),
        set(),
        "8.0.0",
    )
    target_db.roles[-1]["privileges"] = [privilege("target_db", "notes", "find", "insert")]

    with pytest.raises(
        CheckFailed, match="Independent TARGET users, roles, grants, or memberships changed"
    ):
        security.apply_security(target)


def test_apply_rechecks_deletion_permissions(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    from core.connectors.mongodb import preflight

    monkeypatch.setattr(
        preflight,
        "_privileges",
        lambda *_args: [
            {
                "resource": {"db": "target_db", "collection": ""},
                "actions": ["viewUser", "viewRole", "dropRole"],
            }
        ],
    )
    with pytest.raises(CheckFailed, match="Missing privilege: dropUser"):
        security.apply_security(target)

    assert not any("dropUser" in command for command in target_db.commands)


def test_apply_blocks_role_when_independent_user_appears_after_preflight(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, users=False)
    target_db.users.append(
        {
            "user": "independent_user",
            "db": "other_auth_db",
            "userId": Binary(uuid4().bytes, 4),
            "roles": [{"role": "removed_role", "db": "target_db"}],
        }
    )
    target._client.admin.command.side_effect = lambda command: (
        {"users": deepcopy(target_db.users)}
        if command.get("usersInfo") == {"forAllDBs": True}
        else {"roles": deepcopy(target_db.roles)}
    )

    with pytest.raises(CheckFailed, match="independent user"):
        security.apply_security(target)

    assert any(role["role"] == "removed_role" for role in target_db.roles)
    assert not any("dropRole" in command for command in target_db.commands)


def test_apply_blocks_cross_database_role_dependency_added_after_preflight(monkeypatch):
    _source, target, target_db = prepare_obsolete_security(monkeypatch, users=False)
    target_db.roles.append(
        {
            "role": "late_child",
            "db": "role_only_db",
            "privileges": [],
            "roles": [{"role": "removed_role", "db": "target_db"}],
        }
    )

    with pytest.raises(CheckFailed, match="referenced by an independent role"):
        security.apply_security(target)

    assert any(role["role"] == "removed_role" for role in target_db.roles)
    assert not any("dropRole" in command for command in target_db.commands)


def test_failed_native_drop_records_definitive_failure(monkeypatch):
    from pymongo.errors import OperationFailure

    _, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    target_db.fail_commands["dropUser"] = OperationFailure("permission denied", code=13)

    with pytest.raises(MongoMigrationError):
        security.apply_security(target)

    assert target_db.security_ledger["operations"][-1]["state"] == "FAILED"
    assert target._security_report["failed_deletions"] == [
        {"kind": "user", "name": "removed_user", "state": "FAILED"}
    ]
    assert target_db.users


def test_interrupted_user_deletion_is_journaled_uncertain_and_safely_reconciled(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, roles=False)
    target_db.uncertain_commands.add("dropUser")

    with pytest.raises(MongoMigrationError):
        security.apply_security(target)

    assert not target_db.users
    assert target_db.security_ledger["operations"][-1]["state"] == "UNCERTAIN"
    assert target._security_report["uncertain_deletions"] == [
        {"kind": "user", "name": "removed_user", "state": "UNCERTAIN"}
    ]

    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = deepcopy(
        target_db.security_ledger
    )
    target._ownership_run_id = "run-2"
    target_db.ledger[security.LOCK_ID]["run_id"] = "run-2"
    target._ownership_uncertain = False
    security.prepare_security(
        target._ownership_source,
        target,
        {"users": [{"user": "removed_user"}], "roles": []},
        None,
        set(),
        "8.0.0",
    )
    target_db.uncertain_commands.clear()
    before = sum("dropUser" in command for command in target_db.commands)
    report = security.apply_security(target)

    assert report["status"] == "success"
    assert target_db.security_ledger["operations"][-1]["state"] == "APPLIED"
    assert sum("dropUser" in command for command in target_db.commands) == before


def test_interrupted_role_deletion_with_role_still_present_is_ambiguous(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, users=False)
    target_db.security_ledger["operations"].append(
        {
            "object": "target_db.removed_role",
            "operation": "dropRole",
            "state": "PENDING",
            "run_id": "old-run",
            "updated_at": datetime.now(UTC),
        }
    )
    target_db.security_ledger["run_id"] = target._ownership_run_id
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = deepcopy(
        target_db.security_ledger
    )
    security.prepare_security(
        target._ownership_source,
        target,
        {"users": [], "roles": ["removed_role"]},
        None,
        set(),
        "8.0.0",
    )

    with pytest.raises(CheckFailed, match="identity is ambiguous"):
        security.apply_security(target)

    assert any(role["role"] == "removed_role" for role in target_db.roles)


def test_interrupted_managed_role_deletion_reconciles_absence_on_next_full(monkeypatch):
    _, target, target_db = prepare_obsolete_security(monkeypatch, users=False)
    target_db.security_ledger["operations"].append(
        {
            "object": "target_db.removed_role",
            "operation": "dropRole",
            "state": "UNCERTAIN",
            "run_id": "old-run",
            "updated_at": datetime.now(UTC),
        }
    )
    target_db.security_ledger["run_id"] = target._ownership_run_id
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = deepcopy(
        target_db.security_ledger
    )
    target_db.roles = [role for role in target_db.roles if role.get("role") != "removed_role"]

    security.prepare_security(
        target._ownership_source,
        target,
        {"users": [], "roles": ["removed_role"]},
        None,
        set(),
        "8.0.0",
    )
    drops_before = sum("dropRole" in command for command in target_db.commands)
    result = security.apply_security(target)

    assert result["status"] == "success"
    assert target_db.security_ledger["operations"][-1]["state"] == "APPLIED"
    assert sum("dropRole" in command for command in target_db.commands) == drops_before
    assert not any("dropRole" in command for command in target_db.commands)


def test_omitted_allowlist_entries_do_not_become_obsolete_candidates():
    source, target, _, _ = endpoints(source_roles=[])
    source._db.users = []
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = security_record(
        users={
            "target_db.removed_user": {
                "token": "owner",
                "source_db": "source_db",
                "source_user_id": Binary(ObjectId().binary, 4),
                "user_id": Binary(ObjectId().binary, 4),
                "managed_roles": [],
            }
        },
        roles={
            "target_db.removed_role": {
                "source_db": "source_db",
                "source_role": "removed_role",
                "source_definition": {},
                "target_definition": {
                    "privileges": [],
                    "roles": [],
                    "authenticationRestrictions": [],
                },
            }
        },
    )
    plan = security.prepare_security(
        source, target, {"users": [], "roles": []}, None, set(), "8.0.0"
    )
    assert plan["enabled"] is True and plan["source_discovery_complete"]
    assert plan["obsolete_users"] == plan["obsolete_roles"] == []


@pytest.mark.parametrize("field", ["users", "roles"])
def test_incomplete_source_security_catalog_is_rejected(field):
    source, target, _, _ = endpoints(source_roles=[])
    source._db.users = []
    original = source._db.command

    def incomplete(command):
        result = original(command)
        if (field == "users" and command.get("usersInfo") == 1) or (
            field == "roles" and command.get("rolesInfo") == 1
        ):
            return {field: None}
        return result

    source._db.command = incomplete
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = security_record(
        users={
            "target_db.removed_user": {
                "token": "owner",
                "source_db": "source_db",
                "source_user_id": Binary(ObjectId().binary, 4),
                "user_id": Binary(ObjectId().binary, 4),
                "managed_roles": [],
            }
        },
    )
    with pytest.raises(CheckFailed, match="unavailable or malformed"):
        security.prepare_security(
            source, target, {"users": [{"user": "removed_user"}]}, None, set(), "8.0.0"
        )


def test_role_dependency_graph_orders_parents_before_children_and_reuses_builtin():
    source, target, _, _ = endpoints(
        source_roles=[
            role(
                "leaf",
                [privilege("source_db", "items", "find")],
                [{"role": "base", "db": "source_db"}],
            ),
            role(
                "base", [privilege("source_db", "", "find")], [{"role": "read", "db": "source_db"}]
            ),
            role("read", builtin=True),
        ]
    )
    plan = security.prepare_security(source, target, {"roles": ["leaf"]}, None, set(), "8.0.0")
    assert list(plan["roles"]) == ["base", "leaf"]
    assert plan["roles"]["base"]["roles"] == [{"role": "read", "db": "target_db"}]


def test_rejects_cluster_and_cross_database_privileges():
    source, target, _, _ = endpoints(
        source_roles=[
            role("unsafe", [privilege("admin", "", "root")]),
        ]
    )
    with pytest.raises(CheckFailed, match="cluster-wide, cross-database"):
        security.prepare_security(source, target, {"roles": ["unsafe"]}, None, set(), "8.0.0")


def test_missing_secret_and_non_tls_target_fail_before_any_target_write():
    source, target, _, target_db = endpoints()
    with pytest.raises(CheckFailed, match="password_secret is required"):
        security.prepare_security(
            source, target, {"users": [{"user": "app_user"}]}, None, set(), "8.0.0"
        )
    assert not any(
        key.startswith(("create", "update")) for command in target_db.commands for key in command
    )
    target._config["ssl"] = False
    with pytest.raises(CheckFailed, match="requires verified TLS"):
        security.prepare_security(source, target, {"roles": ["app_role"]}, None, set(), "8.0.0")


def test_scram_sha256_requires_verifiable_supported_feature_compatibility_version():
    source, target, _, _ = endpoints()
    target._client.admin.command.return_value = {"featureCompatibilityVersion": {"version": "3.6"}}
    with pytest.raises(CheckFailed, match="does not support the selected SCRAM-SHA-256"):
        security.prepare_security(
            source,
            target,
            {"users": [{"user": "app_user", "password_secret": "TARGET_APP_USER"}]},
            Secrets(),
            set(),
            "8.0.0",
        )


def test_older_target_server_version_blocks_security_preflight():
    source, target, _, _ = endpoints()
    with pytest.raises(CheckFailed, match="older than SOURCE"):
        security.prepare_security(
            source,
            target,
            {"roles": ["app_role"]},
            None,
            set(),
            "6.0.9",
            "7.0.2",
        )


def test_untracked_same_name_target_user_is_preserved_and_blocked():
    target_user = {
        "user": "app_user",
        "db": "target_db",
        "userId": Binary(ObjectId().binary, 4),
        "roles": [],
        "mechanisms": ["SCRAM-SHA-256"],
    }
    source, target, _, target_db = endpoints(target_users=[target_user])
    with pytest.raises(CheckFailed, match="without verified migration ownership"):
        security.prepare_security(
            source, target, {"users": [{"user": "app_user"}]}, None, set(), "8.0.0"
        )
    assert target_db.users == [target_user]


def test_rejects_unsupported_mechanisms_and_source_connection_account():
    source, target, _, _ = endpoints(
        source_user={
            "user": "app_user",
            "db": "source_db",
            "userId": ObjectId(),
            "mechanisms": ["MONGODB-X509"],
            "roles": [],
        }
    )
    with pytest.raises(CheckFailed, match="unsupported or unverifiable authentication"):
        security.prepare_security(
            source, target, {"users": [{"user": "app_user"}]}, None, set(), "8.0.0"
        )
    source._config["username"] = "app_user"
    source._db.users[0]["mechanisms"] = ["SCRAM-SHA-256"]
    with pytest.raises(CheckFailed, match="SOURCE migration connection account"):
        security.prepare_security(
            source, target, {"users": [{"user": "app_user"}]}, None, set(), "8.0.0"
        )


def test_apply_creates_dependency_roles_and_user_with_secret_and_owner_marker():
    source, target, _, target_db = endpoints()
    secrets_provider = Secrets()
    security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user", "password_secret": "TARGET_APP_USER"}]},
        secrets_provider,
        set(),
        "8.0.0",
    )
    target._ownership_started = True
    # An already initialized collection ownership ledger contains the active lock.
    target_db.ledger[security.LOCK_ID] = {
        "_id": security.LOCK_ID,
        "scope": target._ownership_scope,
        "state": "ACTIVE",
        "run_id": target._ownership_run_id,
    }
    report = security.apply_security(target)
    assert report["status"] == "success"
    assert report["created_roles"] == ["app_role"]
    assert report["created_users"] == ["app_user"]
    created_user = target_db.users[0]
    assert created_user["customData"][security._OWNER_FIELD]
    assert created_user["roles"] == [{"role": "app_role", "db": "target_db"}]
    create_user_command = next(command for command in target_db.commands if "createUser" in command)
    assert create_user_command["pwd"] == secrets_provider.value
    assert secrets_provider.value not in repr(report)


def test_role_restriction_validation_rejects_hostname_and_non_ip_values():
    with pytest.raises(CheckFailed, match="unsupported address"):
        security._restrictions([{"clientSource": ["app.example.invalid"]}])


def test_custom_role_without_ledger_or_with_changed_definition_is_blocked():
    current_role = target_role("app_role", [privilege("target_db", "items", "find")])
    source, target, _, _ = endpoints(target_roles=[current_role])
    with pytest.raises(CheckFailed, match="without verified migration ownership"):
        security.prepare_security(source, target, {"roles": ["app_role"]}, None, set(), "8.0.0")

    source, target, _, _ = endpoints(target_roles=[current_role])
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = security_record(
        roles={
            "target_db.app_role": {
                "source_db": "source_db",
                "source_role": "app_role",
                "source_definition": {},
                "target_definition": {
                    "privileges": [privilege("target_db", "items", "update")],
                    "roles": [],
                    "authenticationRestrictions": [],
                },
            }
        },
        scope=target._ownership_scope,
    )
    with pytest.raises(CheckFailed, match="differs from its last verified ownership definition"):
        security.prepare_security(source, target, {"roles": ["app_role"]}, None, set(), "8.0.0")


def test_pending_role_creation_is_ambiguous_and_never_adopted():
    current_role = target_role("app_role", [privilege("target_db", "items", "find")])
    source, target, _, _ = endpoints(target_roles=[current_role])
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = security_record(
        roles={"target_db.app_role": {"source_db": "source_db", "source_role": "app_role"}},
        operations=[
            {
                "object": "target_db.app_role",
                "operation": "createRole",
                "state": "PENDING",
                "run_id": "old-run",
                "updated_at": datetime.now(UTC),
            }
        ],
        scope=target._ownership_scope,
    )
    with pytest.raises(CheckFailed, match="incomplete ownership history"):
        security.prepare_security(source, target, {"roles": ["app_role"]}, None, set(), "8.0.0")


def test_role_change_blocks_when_independent_target_principal_depends_on_it():
    current_role = target_role("app_role", [privilege("target_db", "items", "find")])
    independent_user = {
        "user": "independent",
        "db": "target_db",
        "userId": ObjectId(),
        "roles": [{"role": "app_role", "db": "target_db"}],
    }
    source, target, src_db, _ = endpoints(
        target_roles=[current_role], target_users=[independent_user]
    )
    src_db.roles[0]["privileges"] = [privilege("source_db", "items", "insert")]
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = security_record(
        roles={
            "target_db.app_role": {
                "source_db": "source_db",
                "source_role": "app_role",
                "source_definition": {"privileges": [privilege("target_db", "items", "find")]},
                "target_definition": {
                    "privileges": [privilege("target_db", "items", "find")],
                    "roles": [],
                    "authenticationRestrictions": [],
                },
            }
        },
        scope=target._ownership_scope,
    )
    with pytest.raises(CheckFailed, match="independent TARGET user"):
        security.prepare_security(source, target, {"roles": ["app_role"]}, None, set(), "8.0.0")


def test_repeat_sync_changes_only_previously_managed_user_grants_and_preserves_password():
    user_id = Binary(ObjectId().binary, 4)
    source, target, source_db, target_db = endpoints(
        source_user={
            "user": "app_user",
            "db": "source_db",
            "userId": Binary(ObjectId().binary, 4),
            "mechanisms": ["SCRAM-SHA-256"],
            "roles": [{"role": "read", "db": "source_db"}],
            "authenticationRestrictions": [],
        },
        target_roles=[target_role("app_role", [privilege("target_db", "items", "find")])],
        target_users=[
            {
                "user": "app_user",
                "db": "target_db",
                "userId": user_id,
                "customData": {security._OWNER_FIELD: "user-owner-token"},
                "mechanisms": ["SCRAM-SHA-256"],
                "authenticationRestrictions": [],
                "roles": [
                    {"role": "app_role", "db": "target_db"},
                    {"role": "independent_role", "db": "target_db"},
                ],
            }
        ],
    )
    role_target = target_db.roles[0]
    role_definition = {
        "privileges": role_target["privileges"],
        "roles": [],
        "authenticationRestrictions": [],
    }
    record = security_record(
        users={
            "target_db.app_user": {
                "token": "user-owner-token",
                "user_id": user_id,
                "source_db": "source_db",
                "source_user_id": source_db.users[0]["userId"],
                "managed_roles": [{"role": "app_role", "db": "target_db"}],
            }
        },
        roles={
            "target_db.app_role": {
                "source_db": "source_db",
                "source_role": "app_role",
                "source_definition": role_definition,
                "target_definition": role_definition,
            }
        },
        scope=target._ownership_scope,
    )
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = record
    target_db.security_ledger = deepcopy(record)
    target_db.ledger[security.LOCK_ID] = {
        "_id": security.LOCK_ID,
        "scope": target._ownership_scope,
        "state": "ACTIVE",
        "run_id": target._ownership_run_id,
    }
    security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user"}], "roles": ["app_role"]},
        None,
        set(),
        "8.0.0",
    )
    report = security.apply_security(target)
    assert report["updated_users"] == ["app_user"]
    assert not any("createUser" in command for command in target_db.commands)
    migrated_user = target_db.users[0]
    assert {tuple(sorted(item.items())) for item in migrated_user["roles"]} == {
        tuple(sorted({"role": "read", "db": "target_db"}.items())),
        tuple(sorted({"role": "independent_role", "db": "target_db"}.items())),
    }
    assert migrated_user["userId"] == user_id
    assert any("revokeRolesFromUser" in command for command in target_db.commands)
    assert any("grantRolesToUser" in command for command in target_db.commands)


def test_legacy_ledger_without_security_record_is_compatible_and_corruption_fails_closed():
    scope = {
        "source": {"database": "source_db", "deployment": {}},
        "target": {"database": "target_db", "deployment": {}},
    }
    marker = {
        "_id": provenance.MARKER_ID,
        "schema_version": provenance.METADATA_SCHEMA_VERSION,
        "scope": scope,
        "created_at": datetime.now(UTC),
    }

    class Rows:
        def __init__(self, rows):
            self.rows = rows

        def find(self, _query):
            return deepcopy(self.rows)

    assert security.SECURITY_LEDGER_ID not in provenance._records(Rows([marker]))
    corrupt = security_record(scope=scope)
    corrupt["managed_users"] = []
    with pytest.raises(CheckFailed, match="security ownership ledger is malformed"):
        provenance._records(Rows([marker, corrupt]))


def test_user_identity_mismatch_and_missing_active_lock_fail_before_writes():
    actual_id = Binary(ObjectId().binary, 4)
    source, target, _, target_db = endpoints(
        target_users=[
            {
                "user": "app_user",
                "db": "target_db",
                "userId": actual_id,
                "customData": {security._OWNER_FIELD: "managed-token"},
                "roles": [],
                "mechanisms": ["SCRAM-SHA-256"],
                "authenticationRestrictions": [],
            }
        ]
    )
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = security_record(
        users={
            "target_db.app_user": {
                "user_id": Binary(ObjectId().binary, 4),
                "token": "managed-token",
                "managed_roles": [],
            }
        },
        scope=target._ownership_scope,
    )
    with pytest.raises(CheckFailed, match="userId differs"):
        security.prepare_security(
            source, target, {"users": [{"user": "app_user"}]}, None, set(), "8.0.0"
        )

    source, target, _, target_db = endpoints()
    security.prepare_security(
        source,
        target,
        {"users": [{"user": "app_user", "password_secret": "TARGET_APP_USER"}]},
        Secrets(),
        set(),
        "8.0.0",
    )
    with pytest.raises(CheckFailed, match="matching active ownership lock"):
        security.apply_security(target)
    assert target_db.security_ledger is None
    assert not any(
        key.startswith(("create", "update", "grant", "revoke"))
        for command in target_db.commands
        for key in command
    )


def test_verified_user_restrictions_sync_without_a_password_update():
    user_id = Binary(ObjectId().binary, 4)
    restriction = {"clientSource": ["10.20.0.0/16"]}
    source, target, source_db, target_db = endpoints(
        source_user={
            "user": "app_user",
            "db": "source_db",
            "userId": Binary(ObjectId().binary, 4),
            "mechanisms": ["SCRAM-SHA-256"],
            "roles": [],
            "authenticationRestrictions": [restriction],
        },
        target_users=[
            {
                "user": "app_user",
                "db": "target_db",
                "userId": user_id,
                "customData": {security._OWNER_FIELD: "user-owner-token"},
                "mechanisms": ["SCRAM-SHA-256"],
                "roles": [],
                "authenticationRestrictions": [{"clientSource": ["10.0.0.0/8"]}],
            }
        ],
    )
    record = security_record(
        users={
            "target_db.app_user": {
                "token": "user-owner-token",
                "user_id": user_id,
                "source_db": "source_db",
                "source_user_id": source_db.users[0]["userId"],
                "managed_roles": [],
            }
        },
        scope=target._ownership_scope,
    )
    target._ownership_plan["records"][security.SECURITY_LEDGER_ID] = record
    target_db.security_ledger = deepcopy(record)
    target_db.ledger[security.LOCK_ID] = {
        "_id": security.LOCK_ID,
        "scope": target._ownership_scope,
        "state": "ACTIVE",
        "run_id": target._ownership_run_id,
    }
    security.prepare_security(
        source, target, {"users": [{"user": "app_user"}]}, None, set(), "8.0.0"
    )
    assert target._security_plan["users"]["app_user"]["update_restrictions"]
    result = security.apply_security(target)
    assert result["status"] == "success"
    command = next(command for command in target_db.commands if "updateUser" in command)
    assert "pwd" not in command
    assert command["authenticationRestrictions"] == [restriction]
    assert target_db.users[0]["authenticationRestrictions"] == [restriction]
