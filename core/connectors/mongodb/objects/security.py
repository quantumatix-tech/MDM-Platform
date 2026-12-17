"""Scoped native MongoDB user and custom-role migration.

Security synchronization is opt-in through ``migration.mongodb_security``. Only
the configured application principals and their in-scope custom-role graph are
planned. Password hashes and credentials are never requested from SOURCE.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from bson import BSON
from pymongo.errors import DuplicateKeyError

from core.audit_logger import audit_log
from core.connectors.mongodb.objects.provenance import (
    LOCK_ID,
    SECURITY_LEDGER_ID,
    _collection,
)
from core.connectors.mongodb.preflight import CheckFailed, MongoMigrationError, operation

_OWNER_FIELD = "__dmt_migration_security_owner"
_SUPPORTED_MECHANISMS = {"SCRAM-SHA-1", "SCRAM-SHA-256"}


def _now():
    return datetime.now(UTC)


def _native_command(target, command, object_name):
    command_name = next(iter(command))
    details = {
        "engine": "mongodb",
        "operation": command_name,
        "principal": object_name,
        "database": target._config.get("database"),
    }
    audit_log(phase="mongodb_security_operation", status="started", details=details)
    try:
        with operation(
            target._config,
            "target",
            "Security synchronization",
            f"{command_name} {object_name!r}",
            peer_database=getattr(target, "_ownership_source", None)
            and target._ownership_source._config.get("database"),
        ):
            result = target._db.command(command)
    except MongoMigrationError as exc:
        audit_log(
            phase="mongodb_security_operation",
            status="failed",
            details={**details, "error": str(exc)},
        )
        raise
    audit_log(phase="mongodb_security_operation", status="applied", details=details)
    return result


def _key(database: str, name: str) -> str:
    return f"{database}.{name}"


def _server_version(value):
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", str(value))
    return tuple(int(part or 0) for part in match.groups()) if match else None


def _role_ref(value: Any, source_db: str, target_db: str, builtin_roles: set[tuple[str, str]]):
    if not isinstance(value, dict) or set(value) != {"role", "db"}:
        raise CheckFailed(
            "Security role membership is malformed; migration stopped before target changes."
        )
    role, database = value.get("role"), value.get("db")
    if not isinstance(role, str) or not role or not isinstance(database, str):
        raise CheckFailed("Security role membership has an invalid name or database.")
    if database != source_db:
        raise CheckFailed(
            f"Role dependency {role!r} in database {database!r} is outside the configured SOURCE database scope."
        )
    return {"role": role, "db": target_db}


def _restrictions(value: Any):
    if value in (None, []):
        return []
    if not isinstance(value, list):
        raise CheckFailed("Authentication restrictions are malformed or unsupported.")
    result = []
    for restriction in value:
        if not isinstance(restriction, dict) or not set(restriction) <= {
            "clientSource",
            "serverAddress",
        }:
            raise CheckFailed("Authentication restriction fields are unsupported.")
        mapped = {}
        for field in ("clientSource", "serverAddress"):
            addresses = restriction.get(field)
            if addresses is None:
                continue
            if not isinstance(addresses, list) or not all(
                isinstance(item, str) for item in addresses
            ):
                raise CheckFailed("Authentication restriction address list is malformed.")
            try:
                for address in addresses:
                    ipaddress.ip_network(address, strict=False)
            except ValueError:
                raise CheckFailed(
                    "Authentication restriction contains an unsupported address; resolve it before migration."
                ) from None
            mapped[field] = list(addresses)
        result.append(mapped)
    return result


def _privileges(value: Any, source_db: str, target_db: str):
    if not isinstance(value, list):
        raise CheckFailed("Custom role direct privileges are unavailable or malformed.")
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"resource", "actions"}:
            raise CheckFailed("Custom role privilege definition is malformed.")
        resource, actions = item["resource"], item["actions"]
        if (
            not isinstance(resource, dict)
            or set(resource) != {"db", "collection"}
            or resource.get("db") != source_db
            or not isinstance(resource.get("collection"), str)
            or not isinstance(actions, list)
            or not actions
            or not all(isinstance(action, str) and action for action in actions)
        ):
            raise CheckFailed(
                "A selected custom role includes cluster-wide, cross-database or malformed privileges; "
                "no privilege is silently dropped. Narrow the role or configure a separately approved scope."
            )
        result.append(
            {
                "resource": {"db": target_db, "collection": resource["collection"]},
                "actions": sorted(set(actions)),
            }
        )
    return sorted(result, key=repr)


def _privilege_atoms(value):
    return {
        (item["resource"]["db"], item["resource"]["collection"], action)
        for item in value
        for action in item["actions"]
    }


def _source_catalog(source, source_db):
    users = source._db.command({"usersInfo": 1, "showCredentials": False}).get("users")
    roles = source._db.command(
        {
            "rolesInfo": 1,
            "showBuiltinRoles": True,
            "showPrivileges": True,
            "showAuthenticationRestrictions": True,
        }
    ).get("roles")
    if not isinstance(users, list) or not isinstance(roles, list):
        raise CheckFailed("SOURCE user/role metadata is unavailable or malformed.")
    user_by_key = {}
    for user in users:
        if (
            not isinstance(user, dict)
            or not isinstance(user.get("user"), str)
            or user.get("db") != source_db
        ):
            raise CheckFailed(
                "SOURCE returned an ambiguous user identity; no security changes are planned."
            )
        user_by_key[(source_db, user["user"])] = user
    role_by_key = {}
    for role in roles:
        if (
            not isinstance(role, dict)
            or not isinstance(role.get("role"), str)
            or not isinstance(role.get("db"), str)
        ):
            raise CheckFailed(
                "SOURCE returned an ambiguous role identity; no security changes are planned."
            )
        role_by_key[(role["db"], role["role"])] = role
    return user_by_key, role_by_key


def _parse_policy(policy, source_db):
    if not isinstance(policy, dict) or set(policy) - {"users", "roles"}:
        raise CheckFailed(
            "migration.mongodb_security must contain only users and roles selections."
        )
    users = policy.get("users", [])
    roles = policy.get("roles", [])
    if not isinstance(users, list) or not isinstance(roles, list):
        raise CheckFailed("MongoDB security users and roles selections must be lists.")
    user_names = {}
    for item in users:
        if not isinstance(item, dict) or set(item) - {"user", "db", "password_secret"}:
            raise CheckFailed(
                "Each MongoDB security user selection requires user, optional db and password_secret."
            )
        name = item.get("user")
        database = item.get("db", source_db)
        secret_ref = item.get("password_secret")
        if not isinstance(name, str) or not name or database != source_db:
            raise CheckFailed(
                "Only explicitly selected users in the configured SOURCE database are supported."
            )
        if secret_ref is not None and (not isinstance(secret_ref, str) or not secret_ref.strip()):
            raise CheckFailed(
                f"TARGET password_secret for selected user {name!r} must be non-empty."
            )
        if name in user_names:
            raise CheckFailed(f"SOURCE user {name!r} is selected more than once.")
        user_names[name] = secret_ref
    role_names = set()
    for item in roles:
        if isinstance(item, str):
            name, database = item, source_db
        elif isinstance(item, dict) and not set(item) - {"role", "db"}:
            name, database = item.get("role"), item.get("db", source_db)
        else:
            raise CheckFailed("Each MongoDB custom role selection requires role and optional db.")
        if not isinstance(name, str) or not name or database != source_db:
            raise CheckFailed(
                "Only explicitly selected custom roles in the configured SOURCE database are supported."
            )
        role_names.add(name)
    return user_names, role_names


def prepare_security(
    source,
    target,
    policy,
    secret_resolver=None,
    redaction_secrets=None,
    target_version=None,
    source_version=None,
):
    """Discover and validate the entire selected security plan without writes."""
    source_db = source._config["database"]
    target_db = target._config["database"]
    user_selections, explicitly_selected_roles = _parse_policy(policy, source_db)
    ledger = ((getattr(target, "_ownership_plan", {}) or {}).get("records") or {}).get(
        SECURITY_LEDGER_ID
    )
    managed_users = ledger.get("managed_users", {}) if isinstance(ledger, dict) else {}
    managed_roles = ledger.get("managed_roles", {}) if isinstance(ledger, dict) else {}
    if (
        not user_selections
        and not explicitly_selected_roles
        and not (managed_users or managed_roles)
    ):
        target._security_plan = {
            "enabled": False,
            "source_discovery_complete": False,
            "obsolete_users": [],
            "obsolete_roles": [],
        }
        return target._security_plan
    if source_db.casefold() in {"admin", "local", "config"} or target_db.casefold() in {
        "admin",
        "local",
        "config",
    }:
        raise CheckFailed(
            "MongoDB system databases cannot be included in application security migration scope."
        )
    source_version_key = _server_version(
        target_version if source_version is None else source_version
    )
    target_version_key = _server_version(target_version)
    if source_version_key is None or target_version_key is None:
        raise CheckFailed(
            "SOURCE and TARGET MongoDB versions must be verifiable before security migration."
        )
    if target_version_key < source_version_key:
        raise CheckFailed(
            f"TARGET MongoDB version {target_version!r} is older than SOURCE {source_version!r}; "
            "security action and restriction compatibility cannot be guaranteed."
        )
    if target._config.get("ssl", True) is not True:
        raise CheckFailed(
            "MongoDB security migration requires verified TLS for TARGET user-management commands. "
            "The local non-TLS development configuration cannot safely create or update users."
        )
    source_users, source_roles = _source_catalog(source, source_db)
    if any(
        (source_db, name) not in source_users
        and not any(
            entry.get("source_db") == source_db
            and entry.get("source_user", key.rsplit(".", 1)[-1]) == name
            and key in {_key(target_db, name), f"{target_db}.{name}"}
            for key, entry in managed_users.items()
            if isinstance(entry, dict)
        )
        for name in user_selections
    ):
        raise CheckFailed(
            "An approved SOURCE user is absent without prior managed ownership evidence."
        )
    if any(not isinstance(entry, dict) for entry in managed_users.values()) and any(
        (source_db, name) not in source_users for name in user_selections
    ):
        raise CheckFailed(
            "Managed-user ownership evidence is malformed; deletion planning is blocked."
        )
    # A selection is explicit deletion approval only for a previously managed
    # principal. New selections must resolve to a current SOURCE definition.
    obsolete_users = []
    for key, entry in managed_users.items():
        if not isinstance(entry, dict):
            continue
        source_name = entry.get("source_user", key.rsplit(".", 1)[-1])
        if entry.get("deletion_state") == "DELETED":
            continue
        if (
            entry.get("source_db") == source_db
            and source_name in user_selections
            and (source_db, source_name) not in source_users
        ):
            if key not in {_key(target_db, source_name), f"{target_db}.{source_name}"}:
                continue
            obsolete_users.append(
                {
                    "key": key,
                    "source_name": source_name,
                    "target_name": entry.get("target_user", source_name),
                    "ownership": deepcopy(entry),
                }
            )
    obsolete_role_names = {
        entry.get("source_role")
        for entry in managed_roles.values()
        if isinstance(entry, dict)
        and entry.get("source_db") == source_db
        and entry.get("source_role") in explicitly_selected_roles
        and (source_db, entry.get("source_role")) not in source_roles
        and isinstance(entry.get("target_definition"), dict)
    }
    for name in user_selections:
        if (source_db, name) not in source_users:
            continue
        if (
            name == source._config.get("username")
            and source._config.get("auth_source", source_db) == source_db
        ):
            raise CheckFailed(
                "The SOURCE migration connection account cannot be selected for security migration."
            )
        if (
            name == target._config.get("username")
            and target._config.get("auth_source", target_db) == target_db
        ):
            raise CheckFailed(
                "The TARGET migration connection account cannot be selected for security migration."
            )
    builtin_keys = {key for key, value in source_roles.items() if value.get("isBuiltin") is True}
    selected_roles: dict[tuple[str, str], dict[str, Any]] = {}
    queue = [(source_db, name) for name in sorted(explicitly_selected_roles)]
    for item in user_selections:
        if (source_db, item) not in source_users:
            if not any(candidate["source_name"] == item for candidate in obsolete_users):
                raise CheckFailed(
                    f"Selected SOURCE application user {item!r} was not found in {source_db!r}."
                )
            continue
        for role_ref in source_users[(source_db, item)].get("roles", []):
            _role_ref(role_ref, source_db, target_db, builtin_keys)
            if role_ref["db"] == source_db and (source_db, role_ref["role"]) not in builtin_keys:
                queue.append((source_db, role_ref["role"]))
    while queue:
        key = queue.pop(0)
        if key in selected_roles:
            continue
        role = source_roles.get(key)
        if role is None and key[0] == source_db and key[1] in obsolete_role_names:
            continue
        if role is None or role.get("isBuiltin") is True:
            raise CheckFailed(f"Selected custom role dependency {key[1]!r} is missing or built-in.")
        selected_roles[key] = role
        for ref in role.get("roles", []):
            _role_ref(ref, source_db, target_db, builtin_keys)
            if ref["db"] == source_db and (source_db, ref["role"]) not in builtin_keys:
                queue.append((source_db, ref["role"]))
    role_plans = {}
    pending = set(selected_roles)
    while pending:
        ready = sorted(
            key
            for key in pending
            if all(
                ref["db"] != source_db
                or (source_db, ref["role"]) in builtin_keys
                or (source_db, ref["role"]) not in pending
                for ref in selected_roles[key].get("roles", [])
            )
        )
        if not ready:
            raise CheckFailed(
                "Custom role dependency graph contains a cycle; resolve it before migration."
            )
        for key in ready:
            role = selected_roles[key]
            role_plans[key[1]] = {
                "source_db": key[0],
                "privileges": _privileges(role.get("privileges"), source_db, target_db),
                "source_effective_privileges": _privileges(
                    role.get("inheritedPrivileges", role.get("privileges")), source_db, target_db
                ),
                "roles": [
                    _role_ref(ref, source_db, target_db, builtin_keys)
                    for ref in role.get("roles", [])
                ],
                "restrictions": _restrictions(role.get("authenticationRestrictions", [])),
                "custom_data": {},
            }
            pending.remove(key)

    user_plans = {}
    source_target_users = {}
    if any(
        "SCRAM-SHA-256" in (source_users[(source_db, name)].get("mechanisms") or [])
        for name in user_selections
        if (source_db, name) in source_users
    ):
        try:
            fcv_response = target._client.admin.command(
                {"getParameter": 1, "featureCompatibilityVersion": 1}
            )
            fcv = fcv_response.get("featureCompatibilityVersion", {}).get("version")
            fcv_parts = tuple(int(part) for part in str(fcv).split(".")[:2])
        except Exception:  # noqa: BLE001 - FCV must be verifiable before applying a security plan
            raise CheckFailed(
                "TARGET featureCompatibilityVersion cannot be verified for SCRAM-SHA-256; grant read access or resolve it before migration."
            ) from None
        if len(fcv_parts) != 2 or fcv_parts < (4, 0):
            raise CheckFailed(
                f"TARGET featureCompatibilityVersion {fcv!r} does not support the selected SCRAM-SHA-256 user."
            )
    for name, secret_ref in user_selections.items():
        if (source_db, name) not in source_users:
            continue
        source_user_rows = source._db.command(
            {
                "usersInfo": {"user": name, "db": source_db},
                "showCredentials": False,
                "showPrivileges": True,
                "showAuthenticationRestrictions": True,
            }
        ).get("users", [])
        if len(source_user_rows) != 1 or not isinstance(source_user_rows[0], dict):
            raise CheckFailed(f"Selected SOURCE user {name!r} could not be uniquely inspected.")
        source_user = source_user_rows[0]
        source_target_users[name] = source_user
        mechanisms = source_user.get("mechanisms")
        if (
            not isinstance(mechanisms, list)
            or not mechanisms
            or not set(mechanisms) <= _SUPPORTED_MECHANISMS
        ):
            raise CheckFailed(
                f"SOURCE user {name!r} uses an unsupported or unverifiable authentication mechanism; "
                "password hashes will not be read or copied."
            )
        if "SCRAM-SHA-256" in mechanisms:
            try:
                version_parts = tuple(int(part) for part in str(target_version).split(".")[:2])
            except (TypeError, ValueError):
                version_parts = ()
            if len(version_parts) != 2 or version_parts < (4, 0):
                raise CheckFailed(
                    f"TARGET MongoDB version {target_version!r} cannot be verified as supporting SCRAM-SHA-256 for user {name!r}."
                )
        source_id = source_user.get("userId")
        if source_id is None:
            raise CheckFailed(f"SOURCE user {name!r} has no native userId identity evidence.")
        role_refs = [
            _role_ref(ref, source_db, target_db, builtin_keys)
            for ref in source_user.get("roles", [])
        ]
        restrictions = _restrictions(source_user.get("authenticationRestrictions", []))
        target_user = None
        if target._db.command(
            {
                "usersInfo": {"user": name, "db": target_db},
                "showCredentials": False,
            }
        ).get("users"):
            target_user = target._db.command(
                {
                    "usersInfo": {"user": name, "db": target_db},
                    "showCredentials": False,
                    "showAuthenticationRestrictions": True,
                }
            ).get("users", [None])[0]
        entry = managed_users.get(_key(target_db, name))
        target_id = target_user.get("userId") if isinstance(target_user, dict) else None
        marker = (
            (target_user.get("customData") or {}).get(_OWNER_FIELD)
            if isinstance(target_user, dict)
            else None
        )
        recover_pending = False
        if target_user is not None:
            if not isinstance(entry, dict) or entry.get("token") != marker:
                raise CheckFailed(
                    f"TARGET user {name!r} already exists without verified migration ownership; preserving it."
                )
            if entry.get("user_id") != target_id:
                pending_create = any(
                    isinstance(item, dict)
                    and item.get("object") == _key(target_db, name)
                    and item.get("operation") == "createUser"
                    and item.get("state") == "PENDING"
                    for item in (ledger or {}).get("operations", [])
                )
                if entry.get("user_id") is not None or not pending_create:
                    raise CheckFailed(
                        f"TARGET user {name!r} userId differs from its ownership evidence; preserving it."
                    )
                recover_pending = True
            if sorted(target_user.get("mechanisms", [])) != sorted(set(mechanisms)):
                raise CheckFailed(
                    f"Managed TARGET user {name!r} authentication mechanisms differ; changing them without replacing credentials is not supported safely."
                )
        prior_managed = entry.get("managed_roles", []) if isinstance(entry, dict) else []
        current_user_roles = target_user.get("roles", []) if isinstance(target_user, dict) else []
        independent_roles = [
            ref
            for ref in current_user_roles
            if repr(ref) not in {repr(item) for item in prior_managed}
        ]
        password = None
        if target_user is None:
            try:
                parsed_options = target._client.admin.command({"getCmdLineOpts": 1}).get(
                    "parsed", {}
                )
                configured_mechanisms = (
                    parsed_options.get("security", {}).get("authenticationMechanisms")
                    if isinstance(parsed_options, dict)
                    else None
                )
            except Exception:  # noqa: BLE001 - mechanism support must be verifiable before data replacement
                raise CheckFailed(
                    f"TARGET authentication mechanism configuration for user {name!r} could not be inspected."
                ) from None
            if configured_mechanisms is not None and (
                not isinstance(configured_mechanisms, list)
                or not set(mechanisms) <= set(configured_mechanisms)
            ):
                raise CheckFailed(
                    f"TARGET is not configured for all SOURCE authentication mechanisms used by user {name!r}."
                )
            if not secret_ref:
                raise CheckFailed(
                    f"TARGET password_secret is required to create new user {name!r}; no target data has been changed."
                )
            if secret_resolver is None:
                raise CheckFailed("TARGET user password secret provider is not configured.")
            try:
                password = secret_resolver.resolve(secret_ref)
            except Exception:  # noqa: BLE001 - secret-provider errors may expose credential metadata
                raise CheckFailed(
                    f"TARGET password secret for user {name!r} could not be resolved; check the reference and provider access."
                ) from None
            if not isinstance(password, str) or not password:
                raise CheckFailed(
                    f"TARGET password secret for user {name!r} resolved to an empty value."
                )
            if redaction_secrets is not None:
                redaction_secrets.add(password)
        user_plans[name] = {
            "source_db": source_db,
            "target_db": target_db,
            "source_user_id": source_id,
            "target_user_id": target_id,
            "roles": role_refs,
            "source_effective_privileges": _privileges(
                source_user.get("inheritedPrivileges", []), source_db, target_db
            ),
            "mechanisms": sorted(set(mechanisms)),
            "restrictions": restrictions,
            "update_restrictions": target_user is not None
            and _restrictions(target_user.get("authenticationRestrictions", [])) != restrictions,
            "custom_data": {},
            "password": password,
            "existing": target_user is not None,
            "recover_pending": recover_pending,
            "target_roles": deepcopy(current_user_roles),
            "managed_roles": list(entry.get("managed_roles", []))
            if isinstance(entry, dict)
            else [],
            "token": entry.get("token") if isinstance(entry, dict) else secrets.token_urlsafe(32),
            "source_roles": role_refs,
            "independent_roles": independent_roles,
        }

    for name, plan in role_plans.items():
        entry = managed_roles.get(_key(target_db, name))
        target_role = target._db.command(
            {
                "rolesInfo": {"role": name, "db": target_db},
                "showPrivileges": True,
                "showAuthenticationRestrictions": True,
            }
        ).get("roles", [])
        existing_role = target_role[0] if target_role else None
        if existing_role is not None:
            if not isinstance(entry, dict):
                raise CheckFailed(
                    f"TARGET custom role {name!r} already exists without verified migration ownership; preserving it."
                )
            previous_target = entry.get("target_definition")
            if not isinstance(previous_target, dict):
                raise CheckFailed(
                    f"TARGET role {name!r} has incomplete ownership history; role identity cannot be verified safely."
                )
            observed_target = {
                "privileges": _privileges(
                    existing_role.get("privileges", []), target_db, target_db
                ),
                "roles": sorted(existing_role.get("roles", []), key=repr),
                "authenticationRestrictions": _restrictions(
                    existing_role.get("authenticationRestrictions", [])
                ),
            }
            if observed_target != previous_target:
                raise CheckFailed(
                    f"TARGET role {name!r} differs from its last verified ownership definition; preserving it."
                )
        plan["existing"] = existing_role is not None
        plan["target_definition"] = existing_role
        plan["target_privileges"] = (
            _privileges(existing_role.get("privileges", []), target_db, target_db)
            if existing_role is not None
            else []
        )
        plan["target_roles"] = (
            sorted(existing_role.get("roles", []), key=repr) if existing_role is not None else []
        )
        plan["target_restrictions"] = (
            _restrictions(existing_role.get("authenticationRestrictions", []))
            if existing_role is not None
            else []
        )
        plan["effective_privileges"] = plan["privileges"]
        plan["effective_roles"] = plan["roles"]
        plan["preserved_privileges"] = []
        plan["preserved_roles"] = []

    target_users = target._db.command({"usersInfo": 1, "showCredentials": False}).get("users", [])
    target_roles = target._db.command(
        {
            "rolesInfo": 1,
            # Final independent-principal validation inventories built-ins too.
            # Capture the same catalog here so server built-ins are not mistaken
            # for roles that appeared during synchronization.
            "showBuiltinRoles": True,
            "showPrivileges": True,
            "showAuthenticationRestrictions": True,
        }
    ).get("roles", [])
    if not isinstance(target_users, list) or not isinstance(target_roles, list):
        raise CheckFailed("TARGET principal discovery is incomplete; security planning is blocked.")
    obsolete_roles = []
    if any(not isinstance(entry, dict) for entry in managed_roles.values()) and any(
        (source_db, name) not in source_roles for name in explicitly_selected_roles
    ):
        raise CheckFailed(
            "Managed-role ownership evidence is malformed; deletion planning is blocked."
        )
    for key, entry in managed_roles.items():
        if not isinstance(entry, dict):
            continue
        role_name = entry.get("source_role")
        if entry.get("deletion_state") == "DELETED":
            continue
        if (
            entry.get("source_db") == source_db
            and role_name in explicitly_selected_roles
            and (source_db, role_name) not in source_roles
        ):
            if not isinstance(entry.get("target_definition"), dict):
                raise CheckFailed(f"Managed role {role_name!r} has ambiguous ownership evidence.")
            if key not in {_key(target_db, role_name), f"{target_db}.{role_name}"}:
                continue
            if key != _key(target_db, role_name):
                raise CheckFailed(f"Managed role {role_name!r} ownership key is inconsistent.")
            obsolete_roles.append(
                {
                    "key": key,
                    "source_name": role_name,
                    "target_name": role_name,
                    "ownership": deepcopy(entry),
                }
            )
    deletion_plan_validated = False
    dependency_target_users = []
    dependency_target_roles = []
    if obsolete_users or obsolete_roles:
        # Persistent pair identity and cluster-wide inspection are needed only
        # when a deletion is actually proposed. Ordinary synchronization keeps
        # its existing identity and catalog checks without requiring global
        # principal-discovery privileges.
        from core.connectors.mongodb.objects.identity import verify_pair
        from core.connectors.mongodb.preflight import _privileges as effective_privileges
        from core.connectors.mongodb.preflight import _require

        ownership_plan = getattr(target, "_ownership_plan", None) or {}
        expected_scope = ownership_plan.get("scope")
        active_scope = getattr(target, "_ownership_scope", None)
        if (
            not isinstance(expected_scope, dict)
            or (active_scope is not None and active_scope != expected_scope)
            or verify_pair(source, target) != expected_scope
        ):
            raise CheckFailed("Registered identity differs from the active ownership scope.")
        target._ownership_source = source
        grants = effective_privileges(target, "target")
        deletion_actions = {"viewUser", "viewRole"}
        if obsolete_users:
            deletion_actions.add("dropUser")
        if obsolete_roles:
            deletion_actions.add("dropRole")
        for action in sorted(deletion_actions):
            _require(grants, target_db, "", action)
        # A database-scoped viewUser grant cannot prove the usersInfo
        # forAllDBs inventory complete. Custom roles are stored deployment-wide
        # in admin.system.roles, including roles whose database has no
        # application collections.
        _require(grants, "", "", "viewUser")
        _require(grants, "admin", "system.roles", "find")
        # MongoDB permits dependencies from users and roles in other
        # authentication databases, so deletion needs complete cluster-wide
        # catalogs. Failure or incomplete results blocks the plan.
        all_users, all_roles = _all_target_principals(target)
        dependency_target_users = deepcopy(all_users)
        dependency_target_roles = deepcopy(all_roles)
        target_account = (
            target._config.get("auth_source", target_db),
            target._config.get("username"),
        )
        source_account = (
            source._config.get("auth_source", source_db),
            source._config.get("username"),
        )
        obsolete_user_keys = {item["key"] for item in obsolete_users}
        obsolete_role_keys = {item["key"] for item in obsolete_roles}
        for candidate in obsolete_users:
            target_name = candidate["target_name"]
            matches = [
                u for u in target_users if u.get("db") == target_db and u.get("user") == target_name
            ]
            evidence = candidate["ownership"]
            if not matches:
                prior_state = _latest_journal_state(ledger or {}, candidate["key"], "dropUser")
                if prior_state not in {"PENDING", "UNCERTAIN", "APPLIED"}:
                    raise CheckFailed(
                        f"Managed user {target_name!r} is missing without deletion journal evidence."
                    )
                candidate["already_absent"] = True
                continue
            if (
                len(matches) != 1
                or evidence.get("user_id") is None
                or evidence.get("user_id") != matches[0].get("userId")
                or (matches[0].get("customData") or {}).get(_OWNER_FIELD) != evidence.get("token")
                or (target_db, target_name) == target_account
                or (source_db, candidate["source_name"]) == source_account
            ):
                raise CheckFailed(
                    f"Managed user {target_name!r} has ambiguous ownership or is protected."
                )
        for candidate in obsolete_roles:
            name = candidate["target_name"]
            expected = candidate["ownership"]["target_definition"]
            matches = [
                r for r in target_roles if r.get("db") == target_db and r.get("role") == name
            ]
            if not matches:
                prior_state = _latest_journal_state(ledger or {}, candidate["key"], "dropRole")
                if prior_state not in {"PENDING", "UNCERTAIN", "APPLIED"}:
                    raise CheckFailed(
                        f"Managed role {name!r} is missing without deletion journal evidence."
                    )
                candidate["already_absent"] = True
                continue
            if len(matches) != 1:
                raise CheckFailed(f"Managed role {name!r} is ambiguous on TARGET.")
            actual = matches[0]
            observed = {
                "privileges": _privileges(actual.get("privileges", []), target_db, target_db),
                "roles": sorted(actual.get("roles", []), key=repr),
                "authenticationRestrictions": _restrictions(
                    actual.get("authenticationRestrictions", [])
                ),
            }
            if observed != expected or actual.get("isBuiltin") is True:
                raise CheckFailed(
                    f"Managed role {name!r} definition differs from ownership history."
                )
            for user in all_users:
                if (
                    any(
                        ref.get("role") == name and ref.get("db") == target_db
                        for ref in user.get("roles", [])
                    )
                    and _key(user.get("db", ""), user.get("user", "")) not in obsolete_user_keys
                ):
                    raise CheckFailed(
                        f"Managed role {name!r} is referenced by a user; deletion is blocked."
                    )
            for role in all_roles:
                if (
                    any(
                        ref.get("role") == name and ref.get("db") == target_db
                        for ref in role.get("roles", [])
                    )
                    and _key(role.get("db", ""), role.get("role", "")) not in obsolete_role_keys
                ):
                    raise CheckFailed(
                        f"Managed role {name!r} is referenced by another role; deletion is blocked."
                    )
        # Delete role dependants before the roles they inherit.
        remaining = {item["key"]: item for item in obsolete_roles}
        ordered = []
        while remaining:
            ready = [
                item
                for key, item in remaining.items()
                if not any(
                    any(
                        ref.get("db") == target_db and _key(target_db, ref.get("role", "")) == key
                        for ref in other["ownership"].get("target_definition", {}).get("roles", [])
                    )
                    for other_key, other in remaining.items()
                    if other_key != key
                )
            ]
            if not ready:
                raise CheckFailed(
                    "Obsolete role deletion dependencies contain a cycle; deletion is blocked."
                )
            for item in sorted(ready, key=lambda value: value["key"]):
                ordered.append(item)
                remaining.pop(item["key"])
        obsolete_roles = ordered
        deletion_plan_validated = True
    obsolete_role_names = {item["source_name"] for item in obsolete_roles}
    target._security_target_users = target_users
    target._security_target_roles = target_roles
    selected_target_users = {_key(target_db, name) for name in user_plans}
    selected_target_roles = {_key(target_db, name) for name in role_plans}
    for role_name, plan in role_plans.items():
        existing = plan["target_definition"]
        if existing is None:
            continue
        desired = (
            plan["effective_privileges"],
            sorted(plan["effective_roles"], key=repr),
            plan["restrictions"],
        )
        actual = (
            _privileges(existing.get("privileges", []), target_db, target_db),
            sorted(existing.get("roles", []), key=repr),
            _restrictions(existing.get("authenticationRestrictions", [])),
        )
        if desired != actual:
            for user in target_users:
                if _key(
                    user.get("db", ""), user.get("user", "")
                ) not in selected_target_users and any(
                    ref.get("role") == role_name and ref.get("db") == target_db
                    for ref in user.get("roles", [])
                ):
                    raise CheckFailed(
                        f"Managed role {role_name!r} is used by independent TARGET user {user['user']!r}; refusing privilege changes."
                    )
            for other in target_roles:
                if _key(
                    other.get("db", ""), other.get("role", "")
                ) not in selected_target_roles and any(
                    ref.get("role") == role_name and ref.get("db") == target_db
                    for ref in other.get("roles", [])
                ):
                    raise CheckFailed(
                        f"Managed role {role_name!r} is inherited by independent TARGET role {other['role']!r}; refusing privilege changes."
                    )

    target._security_plan = {
        "enabled": True,
        "source_db": source_db,
        "target_db": target_db,
        "roles": role_plans,
        "users": user_plans,
        "source_discovery_complete": True,
        "source_inventory": {
            "users": sorted(name for db, name in source_users if db == source_db),
            "roles": sorted(name for db, name in source_roles if db == source_db),
        },
        "obsolete_users": obsolete_users,
        "obsolete_roles": obsolete_roles,
        "deletion_plan_validated": deletion_plan_validated,
        "dependency_target_users": dependency_target_users,
        "dependency_target_roles": dependency_target_roles,
        "target_users": target_users,
        "target_roles": target_roles,
        "preserved_target_users": sorted(
            user.get("user", "")
            for user in target_users
            if _key(target_db, user.get("user", "")) not in selected_target_users
        ),
        "preserved_target_roles": sorted(
            role.get("role", "")
            for role in target_roles
            if _key(target_db, role.get("role", "")) not in selected_target_roles
        ),
    }
    return target._security_plan


def _get_ledger(target):
    coll = _collection(target._db)
    lock = coll.find_one({"_id": LOCK_ID})
    if (
        not isinstance(lock, dict)
        or lock.get("scope") != target._ownership_scope
        or lock.get("state") != "ACTIVE"
        or lock.get("run_id") != target._ownership_run_id
    ):
        raise CheckFailed("Security changes require the matching active ownership lock.")
    record = coll.find_one({"_id": SECURITY_LEDGER_ID})
    if record is None:
        record = {
            "_id": SECURITY_LEDGER_ID,
            "schema_version": 1,
            "scope": target._ownership_scope,
            "managed_users": {},
            "managed_roles": {},
            "operations": [],
            "run_id": target._ownership_run_id,
            "updated_at": _now(),
        }
        try:
            coll.insert_one(record)
        except DuplicateKeyError:
            raise CheckFailed(
                "Security ownership ledger appeared concurrently; inspect the target before retrying."
            ) from None
    if record.get("scope") != target._ownership_scope or record.get("schema_version") != 1:
        raise CheckFailed("Security ownership ledger is not scoped to the active migration lock.")
    if record.get("run_id") != target._ownership_run_id:
        previous_run = record.get("run_id")
        result = coll.update_one(
            {"_id": SECURITY_LEDGER_ID, "scope": target._ownership_scope, "run_id": previous_run},
            {"$set": {"run_id": target._ownership_run_id, "updated_at": _now()}},
        )
        if result.modified_count != 1:
            raise CheckFailed(
                "Security ledger could not be conditionally acquired for the active migration."
            )
        record["run_id"] = target._ownership_run_id
    return coll, record


def _save_ledger(target, coll, record):
    lock = coll.find_one({"_id": LOCK_ID})
    if (
        not isinstance(lock, dict)
        or lock.get("state") != "ACTIVE"
        or lock.get("run_id") != target._ownership_run_id
    ):
        raise CheckFailed(
            "Security operation lost the active ownership lock; refusing further changes."
        )
    record["run_id"] = target._ownership_run_id
    record["updated_at"] = _now()
    result = coll.replace_one(
        {
            "_id": SECURITY_LEDGER_ID,
            "scope": target._ownership_scope,
            "run_id": target._ownership_run_id,
        },
        record,
    )
    if result.modified_count != 1:
        raise CheckFailed(
            "Security ownership ledger changed concurrently; refusing further changes."
        )


def _journal(target, coll, ledger, object_key, operation, state):
    ledger["operations"].append(
        {
            "object": object_key,
            "operation": operation,
            "state": state,
            "run_id": target._ownership_run_id,
            "updated_at": _now(),
        }
    )
    # Retain a bounded, durable history without growing the framework ledger forever.
    ledger["operations"] = ledger["operations"][-500:]
    _save_ledger(target, coll, ledger)


def _latest_journal_state(ledger, object_key, operation):
    history = ledger.get("operations")
    if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
        raise CheckFailed(
            "Security operation journal is missing or malformed; deletion recovery is blocked."
        )
    return next(
        (
            item.get("state")
            for item in reversed(ledger.get("operations", []))
            if isinstance(item, dict)
            and item.get("object") == object_key
            and item.get("operation") == operation
        ),
        None,
    )


def _verify_deletion_identity(source, target):
    from core.connectors.mongodb.objects.identity import verify_pair

    ownership_plan = getattr(target, "_ownership_plan", None) or {}
    expected_scope = ownership_plan.get("scope")
    active_scope = getattr(target, "_ownership_scope", None)
    if not isinstance(expected_scope, dict) or active_scope != expected_scope:
        raise CheckFailed("Registered identity differs from the active ownership scope.")

    with operation(
        target._config,
        "target",
        "Security deletion preflight",
        "reverify registered SOURCE and TARGET identity",
        preflight=True,
        peer_database=source._config.get("database"),
    ):
        if verify_pair(source, target) != expected_scope:
            raise CheckFailed("Registered identity differs from the active ownership scope.")


def _target_user(target, database, name):
    rows = _native_command(
        target,
        {
            "usersInfo": {"user": name, "db": database},
            "showCredentials": False,
            "showAuthenticationRestrictions": True,
        },
        name,
    ).get("users")
    if not isinstance(rows, list) or len(rows) > 1:
        raise CheckFailed(f"TARGET user {name!r} could not be uniquely inspected before deletion.")
    return rows[0] if rows else None


def _target_role(target, database, name):
    rows = _native_command(
        target,
        {
            "rolesInfo": {"role": name, "db": database},
            "showPrivileges": True,
            "showAuthenticationRestrictions": True,
        },
        name,
    ).get("roles")
    if not isinstance(rows, list) or len(rows) > 1:
        raise CheckFailed(f"TARGET role {name!r} could not be uniquely inspected before deletion.")
    return rows[0] if rows else None


def _all_target_principals(target):
    with operation(
        target._config,
        "target",
        "Security deletion preflight",
        "usersInfo for all authentication databases",
        preflight=True,
    ):
        users = target._client.admin.command({"usersInfo": {"forAllDBs": True}}).get("users")
    try:
        with operation(
            target._config,
            "target",
            "Security deletion preflight",
            "read deployment-wide custom role catalog",
            "system.roles",
            preflight=True,
        ):
            rows = list(
                target._client.admin.get_collection("system.roles").find(
                    {}, {"_id": 0, "role": 1, "db": 1, "privileges": 1, "roles": 1}
                )
            )
    except Exception as exc:
        raise CheckFailed(
            "Deployment-wide custom role catalog could not be read completely before deletion."
        ) from exc
    if not isinstance(users, list):
        raise CheckFailed(
            "Cross-database principal dependency discovery is incomplete before deletion."
        )
    if any(not isinstance(item, dict) for item in users):
        raise CheckFailed(
            "Cross-database principal dependency discovery is malformed before deletion."
        )
    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("role"), str)
        or not item["role"]
        or not isinstance(item.get("db"), str)
        or not item["db"]
        or not isinstance(item.get("privileges"), list)
        or not isinstance(item.get("roles"), list)
        or any(
            not isinstance(ref, dict)
            or set(ref) != {"role", "db"}
            or not isinstance(ref.get("role"), str)
            or not ref["role"]
            or not isinstance(ref.get("db"), str)
            or not ref["db"]
            for ref in item["roles"]
        )
        for item in rows
    ):
        raise CheckFailed(
            "Deployment-wide custom role catalog is incomplete or malformed before deletion."
        )
    roles = [
        {
            "role": item["role"],
            "db": item["db"],
            "isBuiltin": False,
            "privileges": deepcopy(item["privileges"]),
            "roles": deepcopy(item["roles"]),
            "authenticationRestrictions": [],
        }
        for item in rows
    ]
    return users, roles


def _assert_deletable_user(target, source, candidate, database):
    actual = _target_user(target, database, candidate["target_name"])
    if actual is None:
        return False
    evidence = candidate["ownership"]
    if (
        evidence.get("user_id") is None
        or actual.get("db") != database
        or actual.get("user") != candidate["target_name"]
        or actual.get("userId") != evidence.get("user_id")
        or (actual.get("customData") or {}).get(_OWNER_FIELD) != evidence.get("token")
        or (database, candidate["target_name"])
        == (target._config.get("auth_source", database), target._config.get("username"))
        or (
            source._config.get("auth_source", source._config["database"]),
            source._config.get("username"),
        )
        == (source._config["database"], candidate["source_name"])
    ):
        raise CheckFailed(
            f"Managed user {candidate['target_name']!r} identity or protection check failed before deletion."
        )
    return True


def _assert_deletable_role(target, candidate, database):
    actual = _target_role(target, database, candidate["target_name"])
    if actual is None:
        return False
    if actual.get("db") != database or actual.get("role") != candidate["target_name"]:
        raise CheckFailed(
            f"Managed role {candidate['target_name']!r} identity changed before deletion."
        )
    if actual.get("isBuiltin") is True:
        raise CheckFailed(f"Built-in TARGET role {candidate['target_name']!r} is protected.")
    expected = candidate["ownership"].get("target_definition")
    observed = {
        "privileges": _privileges(actual.get("privileges", []), database, database),
        "roles": sorted(actual.get("roles", []), key=repr),
        "authenticationRestrictions": _restrictions(actual.get("authenticationRestrictions", [])),
    }
    if not isinstance(expected, dict) or observed != expected:
        raise CheckFailed(
            f"Managed TARGET role {candidate['target_name']!r} definition changed before deletion."
        )
    return True


def _assert_role_has_no_dependencies(
    target, candidate, database, allowed_user_keys, allowed_role_keys
):
    name = candidate["target_name"]
    users, roles = _all_target_principals(target)
    for user in users:
        if any(
            ref.get("role") == name and ref.get("db") == database for ref in user.get("roles", [])
        ):
            if _key(user.get("db", ""), user.get("user", "")) not in allowed_user_keys:
                raise CheckFailed(
                    f"Managed role {name!r} is referenced by an independent user; deletion is blocked."
                )
            raise CheckFailed(
                f"Managed role {name!r} is still referenced by a user awaiting deletion."
            )
    for role in roles:
        if any(
            ref.get("role") == name and ref.get("db") == database for ref in role.get("roles", [])
        ):
            if _key(role.get("db", ""), role.get("role", "")) not in allowed_role_keys:
                raise CheckFailed(
                    f"Managed role {name!r} is referenced by an independent role; deletion is blocked."
                )
            raise CheckFailed(
                f"Managed role {name!r} is still referenced by a role awaiting deletion."
            )


def _delete_managed_principal(target, coll, ledger, candidate, kind):
    database = target._security_plan["target_db"]
    name = candidate["target_name"]
    key = candidate["key"]
    entry = ledger[f"managed_{kind}s"].get(key)
    if not isinstance(entry, dict) or entry != candidate["ownership"]:
        raise CheckFailed(f"Managed {kind} {name!r} ownership evidence changed after preflight.")
    operation_name = "dropUser" if kind == "user" else "dropRole"
    latest_state = _latest_journal_state(ledger, key, operation_name)
    source = getattr(target, "_ownership_source", None)
    if source is None:
        raise CheckFailed("SOURCE endpoint is unavailable for deletion identity verification.")
    _verify_deletion_identity(source, target)
    with operation(
        source._config,
        "source",
        "Security deletion preflight",
        "rediscover SOURCE users and roles",
        preflight=True,
        peer_database=database,
    ):
        source_users, source_roles = _source_catalog(source, source._config["database"])
    source_key = (source._config["database"], candidate["source_name"])
    if (kind == "user" and source_key in source_users) or (
        kind == "role" and source_key in source_roles
    ):
        raise CheckFailed(
            f"SOURCE {kind} {candidate['source_name']!r} reappeared after preflight; deletion is blocked."
        )
    from core.connectors.mongodb.preflight import _privileges as effective_privileges
    from core.connectors.mongodb.preflight import _require

    with operation(
        target._config,
        "target",
        "Security deletion preflight",
        "inspect deletion privileges",
        preflight=True,
    ):
        grants = effective_privileges(target, "target")
    deletion_actions = {"viewUser", "viewRole", operation_name}
    for action in sorted(deletion_actions):
        _require(grants, database, "", action)
    _require(grants, "", "", "viewUser")
    _require(grants, "admin", "system.roles", "find")
    present = (
        _assert_deletable_user(target, source, candidate, database)
        if kind == "user"
        else _assert_deletable_role(target, candidate, database)
    )
    if not present:
        if latest_state not in {"PENDING", "UNCERTAIN", "APPLIED"}:
            raise CheckFailed(
                f"Managed {kind} {name!r} disappeared without deletion journal evidence."
            )
        if latest_state != "APPLIED":
            _journal(target, coll, ledger, key, operation_name, "APPLIED")
        target._security_report["deletion_outcomes"].append(
            {"kind": kind, "name": name, "state": "APPLIED", "reconciled": True}
        )
        audit_log(
            phase="mongodb_security_deletion",
            status="reconciled",
            details={
                "kind": kind,
                "principal": name,
                "database": database,
                "journal_state": "APPLIED",
            },
        )
        return "already_absent"
    if latest_state == "APPLIED":
        raise CheckFailed(
            f"TARGET {kind} {name!r} exists after a journaled successful deletion; "
            "it may have been independently recreated. Review before retrying."
        )
    if latest_state in {"PENDING", "UNCERTAIN"} and kind == "role":
        raise CheckFailed(
            f"TARGET role {name!r} exists after an interrupted deletion; its identity is ambiguous. "
            "Review the role and ownership journal before retrying."
        )
    if kind == "role":
        _assert_role_has_no_dependencies(
            target,
            candidate,
            database,
            {item["key"] for item in target._security_plan["obsolete_users"]},
            {item["key"] for item in target._security_plan["obsolete_roles"]},
        )
    _journal(target, coll, ledger, key, operation_name, "PENDING")
    command = {operation_name: name, "writeConcern": {"w": "majority"}}
    try:
        _native_command(target, command, name)
    except MongoMigrationError as exc:
        state = "FAILED" if exc.code is not None else "UNCERTAIN"
        _journal(target, coll, ledger, key, operation_name, state)
        outcome = {"kind": kind, "name": name, "state": state}
        target._security_report["deletion_outcomes"].append(outcome)
        target._security_report[
            "failed_deletions" if state == "FAILED" else "uncertain_deletions"
        ].append(outcome)
        audit_log(
            phase="mongodb_security_deletion",
            status=state.casefold(),
            details={
                "kind": kind,
                "principal": name,
                "database": database,
                "journal_state": state,
                "error_type": exc.driver_exception_class,
                "driver_code": exc.code,
            },
        )
        raise
    _journal(target, coll, ledger, key, operation_name, "APPLIED")
    target._security_report["deletion_outcomes"].append(
        {"kind": kind, "name": name, "state": "APPLIED"}
    )
    audit_log(
        phase="mongodb_security_deletion",
        status="success",
        details={
            "kind": kind,
            "principal": name,
            "database": database,
            "journal_state": "APPLIED",
        },
    )
    return "deleted"


def _custom_data(source_data, token):
    result = deepcopy(source_data or {})
    if not isinstance(result, dict):
        raise CheckFailed("Security customData is malformed.")
    existing = result.get(_OWNER_FIELD)
    if existing is not None and existing != token:
        raise CheckFailed("Source customData collides with the reserved ownership marker.")
    result[_OWNER_FIELD] = token
    return result


def _user_preservation_state(user):
    return {
        "userId": user.get("userId"),
        "customData": deepcopy(user.get("customData", {})),
        "mechanisms": sorted(user.get("mechanisms", [])),
        "authenticationRestrictions": _restrictions(user.get("authenticationRestrictions", [])),
        "roles": sorted(user.get("roles", []), key=repr),
    }


def _role_preservation_state(role):
    return {
        "isBuiltin": role.get("isBuiltin", False),
        "privileges": sorted(deepcopy(role.get("privileges", [])), key=repr),
        "roles": sorted(role.get("roles", []), key=repr),
        "authenticationRestrictions": _restrictions(role.get("authenticationRestrictions", [])),
    }


def _principal_fingerprints(users, roles, excluded_users=(), excluded_roles=()):
    """Return hashes of independent principal state without retaining its contents."""

    def fingerprints(entries, key_field, excluded, state_fn):
        result = {}
        for entry in entries:
            key = _key(entry.get("db", ""), entry.get(key_field, ""))
            if key in excluded:
                continue
            state = state_fn(entry)
            result[key] = hashlib.sha256(BSON.encode({"state": state})).hexdigest()
        return result

    return {
        "users": fingerprints(users, "user", excluded_users, _user_preservation_state),
        "roles": fingerprints(roles, "role", excluded_roles, _role_preservation_state),
    }


def _independent_fingerprints(plan, users, roles):
    use_global_inventory = bool(plan.get("deletion_plan_validated"))
    expected_users = users if use_global_inventory else plan.get("target_users", [])
    expected_roles = roles if use_global_inventory else plan.get("target_roles", [])
    excluded_users = {_key(plan["target_db"], name) for name in plan.get("users", {})}
    excluded_users.update(item["key"] for item in plan.get("obsolete_users", []))
    excluded_roles = {_key(plan["target_db"], name) for name in plan.get("roles", {})}
    excluded_roles.update(item["key"] for item in plan.get("obsolete_roles", []))
    return _principal_fingerprints(expected_users, expected_roles, excluded_users, excluded_roles)


def _validate_applied_security(target, plan, ledger):
    checks = {
        "users": {},
        "roles": {},
        "deleted_users": [],
        "deleted_roles": [],
        "independent_principals": {"users": 0, "roles": 0, "status": "matched"},
        "passwords_compared": False,
    }
    for name, role_plan in plan["roles"].items():
        actual_rows = _native_command(
            target,
            {
                "rolesInfo": {"role": name, "db": plan["target_db"]},
                "showPrivileges": True,
                "showAuthenticationRestrictions": True,
            },
            name,
        ).get("roles", [])
        if len(actual_rows) != 1:
            raise CheckFailed(
                f"TARGET role {name!r} was not uniquely visible after synchronization."
            )
        actual = actual_rows[0]
        expected_roles = sorted(role_plan["effective_roles"], key=repr)
        if (
            _privileges(actual.get("privileges", []), plan["target_db"], plan["target_db"])
            != role_plan["effective_privileges"]
            or sorted(actual.get("roles", []), key=repr) != expected_roles
            or _restrictions(actual.get("authenticationRestrictions", []))
            != role_plan["restrictions"]
            or not _privilege_atoms(role_plan["source_effective_privileges"]).issubset(
                _privilege_atoms(actual.get("inheritedPrivileges", []))
            )
        ):
            raise CheckFailed(
                f"TARGET role {name!r} failed direct or effective privilege validation."
            )
        checks["roles"][name] = "direct and effective role metadata matched"
    for name, user_plan in plan["users"].items():
        actual_rows = _native_command(
            target,
            {
                "usersInfo": {"user": name, "db": plan["target_db"]},
                "showCredentials": False,
                "showPrivileges": True,
                "showAuthenticationRestrictions": True,
            },
            name,
        ).get("users", [])
        if len(actual_rows) != 1:
            raise CheckFailed(
                f"TARGET user {name!r} was not uniquely visible after synchronization."
            )
        actual = actual_rows[0]
        entry = ledger["managed_users"].get(_key(plan["target_db"], name), {})
        expected_roles = {
            repr(item): item for item in user_plan["roles"] + user_plan["independent_roles"]
        }
        if (
            actual.get("userId") != entry.get("user_id")
            or (actual.get("customData") or {}).get(_OWNER_FIELD) != entry.get("token")
            or sorted(actual.get("mechanisms", [])) != user_plan["mechanisms"]
            or _restrictions(actual.get("authenticationRestrictions", []))
            != user_plan["restrictions"]
            or {repr(item) for item in actual.get("roles", [])} != set(expected_roles)
            or not _privilege_atoms(user_plan["source_effective_privileges"]).issubset(
                _privilege_atoms(actual.get("inheritedPrivileges", []))
            )
        ):
            raise CheckFailed(
                f"TARGET user {name!r} failed identity, role, or effective privilege validation."
            )
        checks["users"][name] = (
            "identity, direct roles, mechanisms and effective privileges matched"
        )
    for candidate in plan.get("obsolete_users", []):
        if _target_user(target, plan["target_db"], candidate["target_name"]) is not None:
            target._security_report["removed_users"] = [
                name
                for name in target._security_report["removed_users"]
                if name != candidate["target_name"]
            ]
            target._security_report["conflicts"].append(
                f"Obsolete managed TARGET user {candidate['target_name']!r} remains after deletion."
            )
            raise CheckFailed(
                f"Obsolete managed TARGET user {candidate['target_name']!r} remains after security synchronization."
            )
        checks["deleted_users"].append(candidate["target_name"])
    for candidate in plan.get("obsolete_roles", []):
        if _target_role(target, plan["target_db"], candidate["target_name"]) is not None:
            target._security_report["removed_roles"] = [
                name
                for name in target._security_report["removed_roles"]
                if name != candidate["target_name"]
            ]
            target._security_report["conflicts"].append(
                f"Obsolete managed TARGET role {candidate['target_name']!r} remains after deletion."
            )
            raise CheckFailed(
                f"Obsolete managed TARGET role {candidate['target_name']!r} remains after security synchronization."
            )
        checks["deleted_roles"].append(candidate["target_name"])

    use_global_inventory = bool(plan.get("deletion_plan_validated"))
    expected_users = (
        plan.get("dependency_target_users")
        if use_global_inventory
        else plan.get("target_users", [])
    )
    expected_roles = (
        plan.get("dependency_target_roles")
        if use_global_inventory
        else plan.get("target_roles", [])
    )
    excluded_user_keys = {_key(plan["target_db"], name) for name in plan.get("users", {})}
    excluded_user_keys.update(item["key"] for item in plan.get("obsolete_users", []))
    excluded_role_keys = {_key(plan["target_db"], name) for name in plan.get("roles", {})}
    excluded_role_keys.update(item["key"] for item in plan.get("obsolete_roles", []))
    expected_users = {
        _key(item.get("db", ""), item.get("user", "")): _user_preservation_state(item)
        for item in expected_users
        if _key(item.get("db", ""), item.get("user", "")) not in excluded_user_keys
    }
    expected_roles = {
        _key(item.get("db", ""), item.get("role", "")): _role_preservation_state(item)
        for item in expected_roles
        if _key(item.get("db", ""), item.get("role", "")) not in excluded_role_keys
    }
    if use_global_inventory:
        actual_users, actual_roles = _all_target_principals(target)
    else:
        actual_users = _native_command(
            target, {"usersInfo": 1, "showCredentials": False}, "all users"
        ).get("users", [])
        actual_roles = _native_command(
            target,
            {
                "rolesInfo": 1,
                "showBuiltinRoles": True,
                "showPrivileges": True,
                "showAuthenticationRestrictions": True,
            },
            "all roles",
        ).get("roles", [])
    selected_after_users = {
        _key(item.get("db", ""), item.get("user", "")): _user_preservation_state(item)
        for item in actual_users
        if _key(item.get("db", ""), item.get("user", "")) not in excluded_user_keys
    }
    selected_after_roles = {
        _key(item.get("db", ""), item.get("role", "")): _role_preservation_state(item)
        for item in actual_roles
        if _key(item.get("db", ""), item.get("role", "")) not in excluded_role_keys
    }
    if expected_users != selected_after_users or expected_roles != selected_after_roles:
        checks["independent_principals"]["status"] = "mismatch"
        raise CheckFailed(
            "Independent TARGET users, roles, grants, or memberships changed during FULL security synchronization."
        )
    checks["independent_principals"]["users"] = len(expected_users)
    checks["independent_principals"]["roles"] = len(expected_roles)
    return checks


def apply_security(target):
    """Apply the preflight-approved security plan after data, metadata and views."""
    plan = getattr(target, "_security_plan", None)
    report = {
        "status": "skipped",
        "created_users": [],
        "updated_users": [],
        "created_roles": [],
        "updated_roles": [],
        "unchanged": [],
        "removed_users": [],
        "removed_roles": [],
        "preserved": [],
        "conflicts": [],
        "unsupported": [],
        "failed": [],
        "deletion_outcomes": [],
        "failed_deletions": [],
        "uncertain_deletions": [],
        "partial_target_state": "none",
    }
    target._security_report = report
    if not isinstance(plan, dict) or not plan.get("enabled"):
        return report
    if not target._ownership_started:
        raise CheckFailed("MongoDB security operations require the active ownership lock.")
    coll, ledger = _get_ledger(target)
    baselines = ledger.get("recovery_baselines", {})
    if not isinstance(baselines, dict):
        raise CheckFailed(
            "Security recovery evidence is malformed; refusing security synchronization."
        )
    # Persist a content-free baseline before the first security mutation. The
    # hashes let a later recovery prove independent-principal equality without
    # retaining credentials, customData, role definitions, or owner tokens.
    baseline_users = plan.get("dependency_target_users", plan.get("target_users", []))
    baseline_roles = plan.get("dependency_target_roles", plan.get("target_roles", []))
    baseline = _independent_fingerprints(plan, baseline_users, baseline_roles)
    excluded_user_keys = {_key(plan["target_db"], name) for name in plan.get("users", {})}
    excluded_user_keys.update(item["key"] for item in plan.get("obsolete_users", []))
    excluded_role_keys = {_key(plan["target_db"], name) for name in plan.get("roles", {})}
    excluded_role_keys.update(item["key"] for item in plan.get("obsolete_roles", []))
    baselines[target._ownership_run_id] = {
        "scope": target._ownership_scope,
        "run_id": target._ownership_run_id,
        "target_database": plan["target_db"],
        "global_inventory": bool(plan.get("deletion_plan_validated")),
        "created_at": _now(),
        "fingerprints": baseline,
        "excluded_users": sorted(excluded_user_keys),
        "excluded_roles": sorted(excluded_role_keys),
    }
    ledger["recovery_baselines"] = baselines
    _save_ledger(target, coll, ledger)
    report["preserved"].extend(
        {"user": name, "reason": "outside the approved migration selection"}
        for name in plan.get("preserved_target_users", [])
        if name not in {item.get("target_name") for item in plan.get("obsolete_users", [])}
    )
    report["preserved"].extend(
        {"role": name, "reason": "outside the approved migration selection"}
        for name in plan.get("preserved_target_roles", [])
        if name not in {item.get("target_name") for item in plan.get("obsolete_roles", [])}
    )
    users = ledger["managed_users"]
    roles = ledger["managed_roles"]
    try:
        for name, role_plan in plan["roles"].items():
            key = _key(plan["target_db"], name)
            entry = roles.get(key)
            target_role = _native_command(
                target,
                {
                    "rolesInfo": {"role": name, "db": plan["target_db"]},
                    "showPrivileges": True,
                    "showAuthenticationRestrictions": True,
                },
                name,
            ).get("roles", [])
            actual = target_role[0] if target_role else None
            if entry is None:
                entry = {"source_db": role_plan["source_db"], "source_role": name}
                roles[key] = entry
            if actual is None:
                _journal(target, coll, ledger, key, "createRole", "PENDING")
                _native_command(
                    target,
                    {
                        "createRole": name,
                        "privileges": role_plan["effective_privileges"],
                        "roles": role_plan["effective_roles"],
                        "authenticationRestrictions": role_plan["restrictions"],
                        "writeConcern": {"w": "majority"},
                    },
                    name,
                )
                report["created_roles"].append(name)
            else:
                expected_before = entry.get("target_definition")
                observed_before = {
                    "privileges": _privileges(
                        actual.get("privileges", []), plan["target_db"], plan["target_db"]
                    ),
                    "roles": sorted(actual.get("roles", []), key=repr),
                    "authenticationRestrictions": _restrictions(
                        actual.get("authenticationRestrictions", [])
                    ),
                }
                if not isinstance(expected_before, dict) or observed_before != expected_before:
                    raise CheckFailed(
                        f"TARGET role {name!r} identity evidence changed after preflight; preserving it."
                    )
                desired = (
                    role_plan["effective_privileges"],
                    sorted(role_plan["effective_roles"], key=repr),
                    role_plan["restrictions"],
                )
                current = (
                    _privileges(actual.get("privileges", []), plan["target_db"], plan["target_db"]),
                    sorted(actual.get("roles", []), key=repr),
                    _restrictions(actual.get("authenticationRestrictions", [])),
                )
                if desired != current:
                    _journal(target, coll, ledger, key, "updateRole", "PENDING")
                    _native_command(
                        target,
                        {
                            "updateRole": name,
                            "privileges": role_plan["effective_privileges"],
                            "roles": role_plan["effective_roles"],
                            "authenticationRestrictions": role_plan["restrictions"],
                            "writeConcern": {"w": "majority"},
                        },
                        name,
                    )
                    report["updated_roles"].append(name)
                else:
                    report["unchanged"].append(f"role:{name}")
            _journal(target, coll, ledger, key, "role_sync", "APPLIED")
            entry.update(
                {
                    "source_role": name,
                    "target_role": name,
                    "source_definition": {
                        "privileges": role_plan["privileges"],
                        "roles": role_plan["roles"],
                        "authenticationRestrictions": role_plan["restrictions"],
                    },
                    "target_definition": {
                        "privileges": role_plan["effective_privileges"],
                        "roles": sorted(role_plan["effective_roles"], key=repr),
                        "authenticationRestrictions": role_plan["restrictions"],
                    },
                }
            )
            _save_ledger(target, coll, ledger)

        for name, user_plan in plan["users"].items():
            key = _key(plan["target_db"], name)
            entry = users.get(key)
            user = _native_command(
                target,
                {
                    "usersInfo": {"user": name, "db": plan["target_db"]},
                    "showCredentials": False,
                    "showAuthenticationRestrictions": True,
                },
                name,
            ).get("users", [])
            actual = user[0] if user else None
            if entry is None:
                entry = {
                    "token": user_plan["token"],
                    "source_db": user_plan["source_db"],
                    "source_user": name,
                    "target_user": name,
                    "source_user_id": user_plan["source_user_id"],
                    "user_id": None,
                    "managed_roles": [],
                }
                users[key] = entry
            if actual is None:
                custom_data = _custom_data(user_plan["custom_data"], entry["token"])
                command = {
                    "createUser": name,
                    "roles": user_plan["roles"],
                    "mechanisms": user_plan["mechanisms"],
                    "authenticationRestrictions": user_plan["restrictions"],
                    "customData": custom_data,
                    "writeConcern": {"w": "majority"},
                }
                if user_plan["password"] is not None:
                    command["pwd"] = user_plan["password"]
                _journal(target, coll, ledger, key, "createUser", "PENDING")
                _native_command(target, command, name)
                report["created_users"].append(name)
                actual = _native_command(
                    target,
                    {
                        "usersInfo": {"user": name, "db": plan["target_db"]},
                        "showCredentials": False,
                        "showAuthenticationRestrictions": True,
                    },
                    name,
                ).get("users", [None])[0]
                if not isinstance(actual, dict) or actual.get("userId") is None:
                    raise CheckFailed(
                        f"Created TARGET user {name!r} could not be verified by userId."
                    )
                entry["user_id"] = actual["userId"]
            else:
                if (
                    entry.get("user_id") is not None
                    and actual.get("userId") != entry.get("user_id")
                ) or (actual.get("customData") or {}).get(_OWNER_FIELD) != entry.get("token"):
                    raise CheckFailed(
                        f"TARGET user {name!r} identity changed after preflight; preserving it."
                    )
                if entry.get("user_id") is None and user_plan.get("recover_pending"):
                    entry["user_id"] = actual.get("userId")
                if user_plan["independent_roles"]:
                    report["preserved"].append(
                        {
                            "user": name,
                            "independent_roles": deepcopy(user_plan["independent_roles"]),
                        }
                    )
                actual_roles = actual.get("roles", [])
                desired_roles = user_plan["roles"]
                if user_plan.get("update_restrictions"):
                    _journal(
                        target,
                        coll,
                        ledger,
                        key,
                        "updateUser.authenticationRestrictions",
                        "PENDING",
                    )
                    _native_command(
                        target,
                        {
                            "updateUser": name,
                            "authenticationRestrictions": user_plan["restrictions"],
                            "writeConcern": {"w": "majority"},
                        },
                        name,
                    )
                    if name not in report["updated_users"]:
                        report["updated_users"].append(name)
                prior_managed = entry.get("managed_roles", [])
                desired_keys = {repr(item) for item in desired_roles}
                current_keys = {repr(item) for item in actual_roles}
                revoke = [
                    item for item in prior_managed if repr(item) in current_keys - desired_keys
                ]
                grant_roles = [item for item in desired_roles if repr(item) not in current_keys]
                if revoke:
                    _journal(target, coll, ledger, key, "revokeRolesFromUser", "PENDING")
                    _native_command(
                        target,
                        {
                            "revokeRolesFromUser": name,
                            "roles": revoke,
                            "writeConcern": {"w": "majority"},
                        },
                        name,
                    )
                    if name not in report["updated_users"]:
                        report["updated_users"].append(name)
                if grant_roles:
                    _journal(target, coll, ledger, key, "grantRolesToUser", "PENDING")
                    _native_command(
                        target,
                        {
                            "grantRolesToUser": name,
                            "roles": grant_roles,
                            "writeConcern": {"w": "majority"},
                        },
                        name,
                    )
                    if name not in report["updated_users"]:
                        report["updated_users"].append(name)
                if not revoke and not grant_roles:
                    report["unchanged"].append(f"user:{name}")
                if actual.get("mechanisms") != user_plan["mechanisms"]:
                    raise CheckFailed(
                        f"Managed TARGET user {name!r} authentication mechanisms changed after preflight."
                    )
            entry["user_id"] = actual.get("userId")
            entry["source_user"] = name
            entry["target_user"] = name
            entry["managed_roles"] = deepcopy(user_plan["roles"])
            _journal(target, coll, ledger, key, "user_sync", "APPLIED")
            _save_ledger(target, coll, ledger)
        reconciled_deletions = []
        if plan.get("obsolete_users") or plan.get("obsolete_roles"):
            if not plan.get("deletion_plan_validated"):
                raise CheckFailed("Obsolete principal deletion plan was not safety-validated.")
            for candidate in plan.get("obsolete_users", []):
                outcome = _delete_managed_principal(target, coll, ledger, candidate, "user")
                if outcome in {"deleted", "already_absent"}:
                    reconciled_deletions.append(("user", candidate))
            for candidate in plan.get("obsolete_roles", []):
                outcome = _delete_managed_principal(target, coll, ledger, candidate, "role")
                if outcome in {"deleted", "already_absent"}:
                    reconciled_deletions.append(("role", candidate))
        report["validation"] = _validate_applied_security(target, plan, ledger)
        for kind, candidate in reconciled_deletions:
            ledger[f"managed_{kind}s"][candidate["key"]]["deletion_state"] = "DELETED"
            report["removed_users" if kind == "user" else "removed_roles"].append(
                candidate["target_name"]
            )
        if reconciled_deletions:
            _save_ledger(target, coll, ledger)
        report["status"] = "success"
        target._security_report = report
        audit_log(
            phase="mongodb_security_sync",
            status="success",
            details={
                "created_users": report["created_users"],
                "updated_users": report["updated_users"],
                "created_roles": report["created_roles"],
                "updated_roles": report["updated_roles"],
                "deleted_users": report["removed_users"],
                "deleted_roles": report["removed_roles"],
                "preserved": report["preserved"],
                "validation": report["validation"],
            },
        )
    except Exception as exc:
        report["status"] = (
            "partial_failure"
            if any(
                report[key]
                for key in (
                    "created_users",
                    "updated_users",
                    "created_roles",
                    "updated_roles",
                    "removed_users",
                    "removed_roles",
                    "uncertain_deletions",
                )
            )
            or any(item.get("state") == "APPLIED" for item in report["deletion_outcomes"])
            else "failed"
        )
        safe_error = (
            str(exc)
            if isinstance(exc, (CheckFailed, MongoMigrationError))
            else (
                f"{type(exc).__name__} (driver code {getattr(exc, 'code', 'unavailable')}); "
                "sensitive command details withheld."
            )
        )
        report["failed"].append({"error": safe_error, "partial_target_state": report["status"]})
        if isinstance(exc, CheckFailed):
            report["conflicts"].append(safe_error)
        report["partial_target_state"] = (
            "Security principals or the ownership ledger may be partially changed; inspect deletion outcomes and the ownership journal before retrying."
        )
        target._ownership_uncertain = True
        target._security_report = report
        audit_log(
            phase="mongodb_security_sync",
            status="failed",
            details={
                "error_type": type(exc).__name__,
                "deleted_users": report["removed_users"],
                "deleted_roles": report["removed_roles"],
                "preserved": report["preserved"],
                "conflicts": report["conflicts"],
                "failed": report["failed"],
                "failed_deletions": report["failed_deletions"],
                "uncertain_deletions": report["uncertain_deletions"],
                "partial_target_state": report["partial_target_state"],
            },
        )
        raise
    return report
