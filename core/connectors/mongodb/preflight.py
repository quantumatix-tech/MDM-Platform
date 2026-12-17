"""Read-only checks for the operations performed by native MongoDB FULL."""

from __future__ import annotations

import traceback
from contextlib import contextmanager
from functools import partial
from typing import Any

from pymongo.errors import PyMongoError

from core.audit_logger import audit_log
from core.connectors.mongodb._models import connection_error


class MongoMigrationError(RuntimeError):
    """A diagnostic safe to expose in the terminal and reports."""


class CheckFailed(ValueError):
    """A local rejection with a reason safe to display."""


@contextmanager
def operation(config, role, phase, name, collection=None, *, preflight=False, peer_database=None):
    try:
        yield
        return
    except MongoMigrationError:
        raise
    except Exception as exc:  # noqa: BLE001 - sanitize before audit, traceback or reporting
        # Driver write/decoding exceptions can embed entire document values, even
        # in errmsg. Preserve class, code and location, never stringify that payload.
        code = getattr(exc, "code", None)
        reason = None
        advice = "Review the endpoint and the failed operation before rerunning FULL."
        if isinstance(exc, CheckFailed):
            reason = str(exc)
            if phase == "Metadata preflight":
                advice = (
                    "Use a migration path that supports the reported metadata before running FULL."
                )
            elif phase.startswith("Ownership"):
                advice = (
                    "Resolve the ownership conflict or verify the durable ledger and collection UUIDs; "
                    "do not adopt or remove target objects automatically."
                )
            elif phase == "Discovery preflight":
                advice = (
                    "Verify catalog access and repeat discovery with a complete, stable catalog."
                )
        elif code == 13:
            reason = (
                "Server denied the inspection command; required access is unverifiable."
                if preflight
                else "Server denied the requested operation."
            )
            advice = "Check the authorized account's effective access to this resource."
        elif phase == "Discovery preflight":
            # Driver messages can include command documents and filter literals.
            details = getattr(exc, "details", None)
            label = details.get("codeName") if isinstance(details, dict) else None
            reason = (
                label
                if isinstance(label, str) and label.isascii() and label.isalnum()
                else "Catalog inspection failed."
            )
            advice = "Verify catalog access and server compatibility, then rediscover the database."
        elif not preflight:
            from pymongo.errors import ConnectionFailure

            codes = {code}
            if isinstance(getattr(exc, "details", None), dict):
                codes.update(
                    item.get("code")
                    for item in exc.details.get("writeErrors", [])
                    if isinstance(item, dict)
                )
            causes = {
                11000: "Duplicate key rejected by the server.",
                121: "Document failed server-side validation.",
                66: "Server rejected an immutable field change.",
            }
            reason = " ".join(f"{c}: {causes[c]}" for c in causes if c in codes)
            if not reason:
                reason = (
                    str(exc)
                    if isinstance(exc, ConnectionFailure)
                    else "Driver operation failed; document-bearing exception text withheld."
                )
        diagnostic = connection_error(
            config,
            role,
            name,
            exc,
            reason=reason,
            resolution=advice,
            phase=phase,
            collection=collection,
            modifications="NONE"
            if preflight
            else "POSSIBLE (migration has entered target preparation)",
            peer_database=peer_database,
        )
        error = MongoMigrationError(str(diagnostic))
        error.code = code if isinstance(code, int) else None
        error.driver_exception_class = type(exc).__name__
        error.endpoint_role = role.upper()
        error.database = config.get("database")
        error.collection = collection
        error.operation = name
        frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
        frame = frames[-1] if frames else None
        error.location = (
            {"file": frame.filename, "function": frame.name, "line": frame.lineno}
            if frame
            else None
        )
    raise error from None  # contextlib rethrows while the caller's raw exception is active


def capabilities(role: str) -> dict[str, dict[str, Any]]:
    direct = (
        "collection_discovery",
        "index_discovery",
        "view_discovery",
        "validator_discovery",
        "collection_options_discovery",
        "collection_uuid_discovery",
        "document_read",
        "count_validation",
    )
    if role == "target":
        direct += ("collection_creation", "document_upsert")
    result = {
        key: {"supported": True, "mode": "direct", "verification": "live verification pending"}
        for key in direct
    }
    result["full"] = {
        "supported": True,
        "mode": "partial",
        "reason": "Collection-scoped BSON FULL replacement with ownership-verified native indexes, validators, collection options, and supported native views; special collections remain deferred.",
    }
    result["views"] = {
        "supported": role in {"source", "target"},
        "mode": "native_read_only_definition_sync"
        if role in {"source", "target"}
        else "unsupported",
        "reason": "MongoDB view definitions are dependency-planned and synced through create/collMod/drop with a target-scoped ledger; views have no collection UUID, so mismatched or ambiguous definitions block.",
    }
    result["security"] = {
        "supported": True,
        "mode": "opt_in_scoped_native_commands",
        "reason": "MongoDB users and custom roles are synchronized only from migration.mongodb_security selections with TLS and ownership-ledger evidence.",
    }
    result["recovery"] = {
        "supported": True,
        "mode": "journaled_diagnose_and_rerun",
        "reason": "Pending collection, metadata, view and security operations retain ownership intent for UUID/definition-verified reruns; active or uncertain locks require operator inspection and are never auto-taken over.",
    }
    for key in ("indexes", "validators", "collection_options"):
        result[key] = {
            "supported": True,
            "mode": "partial",
            "reason": "Native metadata is synchronized only for verified migration-managed ordinary collections.",
        }
    result["metadata"] = {"supported": True, "mode": "partial"}
    result["bson_preservation"] = {
        "supported": True,
        "mode": "raw_bson",
        "reason": "Source BSON bytes are copied as complete replacement documents without JSON or schema projection.",
    }
    result["full_overwrite"] = {
        "supported": role == "target",
        "mode": "partial" if role == "target" else "unsupported",
        "reason": "Collection-scoped replacement of verified managed collections only.",
    }
    result["ownership"] = {
        "supported": role == "target",
        "mode": "partial" if role == "target" else "unsupported",
        "reason": (
            "Durable ownership tracking with UUID-verified collection-scoped FULL clearing and obsolete managed collection removal."
            if role == "target"
            else "TARGET-only metadata."
        ),
    }
    for key in ("cdc", "special_collections", "sharded_migration", "relational_ddl"):
        result[key] = {"supported": False, "mode": "unsupported"}
    return result


def validation_failure(source, target, name, mode, check, target_engine):
    """Describe a comparison outcome without putting documents in the report."""
    role = "target" if target_engine == "mongodb" else "source"
    config = target._config if role == "target" else source._config
    peer = source if role == "target" else target
    peer_role = "SOURCE" if role == "target" else "TARGET"
    try:
        if name is None:
            raise CheckFailed("No source objects were available for validation.")
        reason = f"{mode} comparison found different data."
        if mode == "count":
            reason += f" SOURCE count: {check.get('source_count')}; TARGET count: {check.get('target_count')}."
        raise CheckFailed(reason)
    except CheckFailed as exc:
        return str(
            connection_error(
                config,
                role,
                f"{mode} comparison with {peer_role} database {peer._config.get('database')}",
                exc,
                phase="Validation",
                collection=name,
                resolution="Inspect collection counts and data-load results before rerunning FULL.",
                modifications=getattr(target, "target_modifications", "POSSIBLE"),
            )
        )


def _hello(endpoint):
    try:
        return endpoint._client.admin.command("hello")
    except Exception as exc:
        if getattr(exc, "code", None) != 59:  # CommandNotFound on older driver-compatible servers
            raise
        return endpoint._client.admin.command("isMaster")


def _topology(hello):
    if hello.get("msg") == "isdbgrid" or "serviceId" in hello or hello.get("configsvr"):
        raise CheckFailed("Sharded, config-server and load-balanced endpoints are unsupported.")
    if hello.get("isWritablePrimary", hello.get("ismaster")) is not True or hello.get(
        "isreplicaset"
    ):
        raise CheckFailed(
            "The current primary-read/write connection requires a writable primary or standalone."
        )
    return "replica set" if hello.get("setName") else "standalone"


def _identity(source, target, hellos):
    from bson import ObjectId

    # Capture stable replica-set IDs for ownership scope even when database
    # names already prove that the endpoints are distinct for this run.
    for role, endpoint in (("source", source), ("target", target)):
        if hellos[role].get("setName"):
            with operation(
                endpoint._config, role, "Identity preflight", "replSetGetConfig", preflight=True
            ):
                cfg = endpoint._client.admin.command("replSetGetConfig")["config"]
                rid = cfg.get("settings", {}).get("replicaSetId")
                if not isinstance(rid, ObjectId) or cfg.get("_id") != hellos[role]["setName"]:
                    raise CheckFailed("Replica-set identity unavailable or inconsistent.")
                endpoint._ownership_replica_set_id = rid
    if source._config["database"].casefold() != target._config["database"].casefold():
        return "different database names"

    src, dst = hellos["source"], hellos["target"]
    # processId is transient evidence used only to compare these live
    # connections. Persistent ownership uses replicaSetId in provenance.py.
    process = (src.get("topologyVersion") or {}).get("processId")
    peer = (dst.get("topologyVersion") or {}).get("processId")
    if isinstance(process, ObjectId) and process == peer:
        raise CheckFailed("Same database on the same running MongoDB server.")
    if src.get("setName") and dst.get("setName"):
        ids = []
        for role, endpoint in (("source", source), ("target", target)):
            rid = endpoint._ownership_replica_set_id
            ids.append(rid)
        if ids[0] == ids[1]:
            raise CheckFailed("Same database on the same replica set.")
        return "distinct replica-set IDs"
    if (
        _topology(src) == _topology(dst) == "standalone"
        and all(
            ep._client.topology_description.topology_type_name == "Single"
            for ep in (source, target)
        )
        and all(isinstance(pid, ObjectId) for pid in (process, peer))
    ):
        # Bracket the TARGET observation with two SOURCE observations. A single
        # mongod restart between two samples must never prove separate deployments.
        again = _hello(source)
        if (
            _topology(again) == "standalone"
            and source._client.topology_description.topology_type_name == "Single"
            and (again.get("topologyVersion") or {}).get("processId") == process
        ):
            return "distinct simultaneously observed standalone processes"
    raise CheckFailed(
        "Ambiguous deployment identity for matching database names; use distinct database names or verifiable deployment identities."
    )


def _privileges(endpoint, role):
    info = endpoint._db.command("connectionStatus", showPrivileges=True).get("authInfo", {})
    users = info.get("authenticatedUsers")
    if users == [] and "username" not in endpoint._config:
        # An empty privilege array alone says nothing about authorization.
        with operation(
            endpoint._config,
            role,
            "Permission preflight",
            "getCmdLineOpts (verify anonymous access)",
            preflight=True,
        ):
            opts = endpoint._client.admin.command("getCmdLineOpts").get("parsed")
        if isinstance(opts, dict):
            security = opts.get("security", {})
            if (
                isinstance(security, dict)
                and security.get("authorization", "disabled") == "disabled"
                and not any(
                    key in security for key in ("keyFile", "clusterAuthMode", "transitionToAuth")
                )
            ):
                return None
        raise CheckFailed(
            "Unverifiable anonymous access: authorization-disabled state was not established."
        )
    grants = info.get("authenticatedUserPrivileges")
    if not isinstance(users, list) or not users or not isinstance(grants, list):
        raise CheckFailed(
            "Unverifiable effective privileges: connectionStatus did not identify an authenticated principal and its privileges."
        )
    for grant in grants:
        if (
            not isinstance(grant, dict)
            or not isinstance(grant.get("resource"), dict)
            or not isinstance(grant.get("actions"), list)
            or not all(isinstance(action, str) for action in grant["actions"])
        ):
            raise CheckFailed("Unverifiable effective privileges: malformed privilege record.")
    return grants


def _allows(grants, database, collection, action):
    if grants is None:
        return True  # authorization disabled, verified from server configuration
    for grant in grants:
        resource = grant["resource"]
        if action not in grant["actions"] and "anyAction" not in grant["actions"]:
            continue
        if resource == {"anyResource": True}:
            return True
        if (
            set(resource) == {"db", "collection"}
            and resource["db"] in ("", database)
            and resource["collection"] in ("", collection)
        ):
            return True
    return False


def _require(grants, db, coll, action):
    if not _allows(grants, db, coll, action):
        raise CheckFailed(
            f"Missing privilege: {action}. Provide this action on the applicable resource."
        )


def run_preflight(
    source,
    target,
    source_engine,
    target_engine,
    report=None,
    *,
    security_policy=None,
    target_secret_resolver=None,
    redaction_secrets=None,
):
    """Return the report and the exact source inventory authorized for this run."""
    endpoints = {
        role: endpoint
        for role, engine, endpoint in (
            ("source", source_engine, source),
            ("target", target_engine, target),
        )
        if engine == "mongodb"
    }
    from core.connectors.mongodb.objects.catalog import require_copy_support, summary

    if report is None:
        report = {}
    report.update(status="checking", endpoints={}, identity="different engine families")
    hellos = {}
    for role, endpoint in endpoints.items():
        with operation(
            endpoint._config, role, "Identity preflight", "Read topology (hello)", preflight=True
        ):
            if endpoint._config["database"].casefold() in {"admin", "config", "local"}:
                raise CheckFailed(
                    "MongoDB internal databases are outside the ordinary collection migration scope."
                )
            hellos[role] = _hello(endpoint)
    if len(endpoints) == 2:
        with operation(
            source._config,
            "source",
            "Identity preflight",
            "Compare SOURCE and TARGET databases",
            preflight=True,
        ):
            report["identity"] = _identity(source, target, hellos)
    elif target_engine == "cosmos_mongo":
        with operation(
            source._config,
            "source",
            "Identity preflight",
            "Compare Mongo-compatible endpoints",
            preflight=True,
        ):
            if source._config["database"].casefold() == target._config["database"].casefold():
                raise CheckFailed(
                    "Cannot establish distinct native and Cosmos deployments for matching database names."
                )
            report["identity"] = "different database names"

    inventory = {}
    permissions = {}
    for role, endpoint in endpoints.items():
        config = endpoint._config
        with operation(
            config,
            role,
            "Topology preflight",
            "Assess server and driver compatibility",
            preflight=True,
        ):
            topology = _topology(hellos[role])
            driver_topology = endpoint._client.topology_description.topology_type_name
            if driver_topology not in ("Single", "ReplicaSetWithPrimary"):
                raise CheckFailed(
                    f"Unsupported or unknown PyMongo deployment topology: {driver_topology}."
                )
            endpoint._client.topology_description.check_compatible()
            version = "unavailable"
            endpoint._mongodb_storage_engines = None
            try:
                server_info = endpoint._client.server_info()
                version = server_info["version"]
                endpoint._mongodb_storage_engines = server_info.get("storageEngines")
            except Exception as exc:
                if getattr(exc, "code", None) != 13:
                    raise
                version = "unavailable (buildInfo denied)"
            report["endpoints"][role] = {
                "database": config["database"],
                "topology": topology,
                "driver_topology": driver_topology,
                "version": version,
                "capabilities": endpoint.get_capabilities(),
            }

    for role, endpoint in endpoints.items():
        config = endpoint._config
        with operation(
            config,
            role,
            "Permission preflight",
            "Inspect effective access (connectionStatus)",
            preflight=True,
        ):
            grants = permissions[role] = _privileges(endpoint, role)
            report["endpoints"][role]["authorization"] = (
                "authorization disabled" if grants is None else "effective privileges"
            )
        with operation(config, role, "Discovery preflight", "listCollections", preflight=True):
            _require(grants, config["database"], "", "listCollections")
        inventory[role] = endpoint.discover_inventory(
            partial(_require, grants, config["database"], action="listIndexes")
        )
        report["endpoints"][role]["inventory"] = summary(inventory[role])

    report["unsupported_collections"] = {"status": "passed", "objects": []}
    if source_engine == "mongodb" and target_engine == "mongodb":
        from core.connectors.mongodb.objects.catalog import INTERNAL_COLLECTIONS

        unsupported = []
        for name, item in inventory["source"].items():
            if name in INTERNAL_COLLECTIONS or item.kind == "system":
                continue
            if item.kind not in {"ordinary", "view"}:
                unsupported.append(
                    {
                        "name": name,
                        "kind": item.kind,
                        "reason": ". ".join(item.blockers)
                        or f"Unsupported collection kind {item.kind!r}.",
                    }
                )
        if unsupported:
            report["unsupported_collections"] = {
                "status": "blocked",
                "objects": unsupported,
            }
            audit_log(
                "mongodb_unsupported_collections",
                "blocked",
                {
                    "objects": unsupported,
                    "target_modifications": "NONE",
                },
            )
            first = unsupported[0]
            with operation(
                source._config,
                "source",
                "Discovery preflight",
                "Validate FULL collection support",
                first["name"],
                preflight=True,
                peer_database=target._config.get("database"),
            ):
                raise CheckFailed(
                    f"Unsupported SOURCE application collection {first['name']!r} "
                    f"({first['kind']}): {first['reason']}"
                )

    if "source" in endpoints:
        if source_engine == "mongodb" and target_engine == "mongodb":
            objects = [
                name
                for name, item in inventory["source"].items()
                if item.kind == "ordinary" and name != "_dmt_migration_identity"
            ]
        else:
            objects = [name for name, item in inventory["source"].items() if item.kind != "system"]
    elif source_engine == "db2":
        objects = [f"{s}.{t}" for s, t in source.list_objects_with_schema()]
    else:
        objects = source.list_objects()

    ownership_plan = None
    if target_engine == "mongodb":
        from core.connectors.mongodb.objects import provenance
        from core.connectors.mongodb.objects.metadata import (
            build_metadata_plan,
            validate_target_index_compatibility,
        )
        from core.connectors.mongodb.objects.views import plan_views, validate_target_version

        # The reserved ledger is never a source object and a source-side collision
        # must be rejected before it can be hidden from the application inventory.
        target._ownership_source = source
        try:
            with operation(
                target._config,
                "target",
                "Ownership preflight",
                "classify managed collections",
                preflight=True,
                peer_database=source._config.get("database"),
            ):
                ownership_plan = provenance.validate_and_plan(
                    target,
                    inventory.get("source", {}),
                    inventory["target"],
                    objects,
                    hellos,
                    source_engine=source_engine,
                    target_engine=target_engine,
                    require_registration=True,
                )
        except MongoMigrationError as exc:
            report["ownership"] = {
                "metadata_collection": provenance.METADATA_COLLECTION,
                "status": "blocked",
                "ownership_conflicts": [str(exc)],
            }
            raise
        target._ownership_plan = ownership_plan
        ownership_plan["source_objects"] = list(objects)
        ownership_plan["independent_target_inventory"] = {
            name: {"kind": item.kind}
            for name, item in inventory["target"].items()
            if ownership_plan["plan"].get(name) == "independent"
        }
        metadata_plans = {}
        needs_hidden_index_fcv = any(
            source_item is not None
            and source_item.kind == "ordinary"
            and any(
                index.definition.get("hidden") is True for index in source_item.indexes.values()
            )
            for source_item in inventory.get("source", {}).values()
        )
        target_fcv = None
        if needs_hidden_index_fcv:
            try:
                with operation(
                    target._config,
                    "target",
                    "Metadata preflight",
                    "Read feature compatibility version",
                    preflight=True,
                    peer_database=source._config.get("database"),
                ):
                    target_fcv = target._client.admin.command(
                        {"getParameter": 1, "featureCompatibilityVersion": 1}
                    )["featureCompatibilityVersion"]["version"]
            except (PyMongoError, KeyError, TypeError):
                raise CheckFailed(
                    "Cannot verify TARGET featureCompatibilityVersion required by a SOURCE hidden index. "
                    "Grant permission to read featureCompatibilityVersion or resolve the index manually; "
                    "no application collection data was cleared."
                ) from None
        for name in objects:
            source_item = inventory["source"].get(name)
            target_item = inventory["target"].get(name)
            if (
                source_item is None
                or source_item.kind != "ordinary"
                or (target_item is not None and target_item.kind != "ordinary")
            ):
                continue
            ownership_record = (ownership_plan.get("records") or {}).get(name)
            try:
                with operation(
                    target._config,
                    "target",
                    "Metadata preflight",
                    "Validate source and target metadata plan",
                    name,
                    preflight=True,
                    peer_database=source._config.get("database"),
                ):
                    validate_target_index_compatibility(
                        source_item,
                        report["endpoints"]["target"]["version"],
                        hellos["target"],
                        target_fcv,
                        target._mongodb_storage_engines,
                    )
                    metadata_plans[name] = build_metadata_plan(
                        source_item,
                        target_item,
                        ownership_record,
                        target_is_new=target_item is None,
                    )
            except MongoMigrationError as exc:
                report.update(status="failed", error=str(exc))
                raise
            validator = metadata_plans[name]["validator"].get("validator")
            violations = None
            if validator:
                with operation(
                    source._config,
                    "source",
                    "Metadata preflight",
                    "count documents outside source validator",
                    name,
                    preflight=True,
                ):
                    violations = source._db[name].count_documents({"$nor": [validator]})
            metadata_plans[name]["source_documents_violating_validator"] = violations
        target._metadata_plan = metadata_plans
        if source_engine == "mongodb":
            source_view_names = [
                name for name, item in inventory["source"].items() if item.kind == "view"
            ]
            if provenance.METADATA_COLLECTION in source_view_names:
                raise CheckFailed(
                    "Source view conflicts with the framework-reserved ownership collection name."
                )
            if source_view_names:
                with operation(
                    target._config,
                    "target",
                    "View preflight",
                    "Check source/target server versions",
                    preflight=True,
                    peer_database=source._config.get("database"),
                ):
                    validate_target_version(
                        report["endpoints"]["source"]["version"],
                        report["endpoints"]["target"]["version"],
                    )
            try:
                with operation(
                    target._config,
                    "target",
                    "View preflight",
                    "Resolve view dependency and ownership plan",
                    preflight=True,
                    peer_database=source._config.get("database"),
                ):
                    target._view_plan = plan_views(
                        inventory["source"],
                        inventory["target"],
                        (ownership_plan.get("records") or {}).get(provenance.VIEW_LEDGER_ID),
                        ownership_plan["plan"],
                    )
            except MongoMigrationError as exc:
                report["views"] = {
                    "status": "blocked",
                    "error": str(exc),
                    "conflicting": [str(exc)],
                }
                raise
            ownership_plan["source_views"] = source_view_names
            report["views"] = {
                "status": "planned",
                "source_views": source_view_names,
                "dependency_order": target._view_plan["order"],
                "planned_actions": {
                    name: plan["action"] for name, plan in target._view_plan["actions"].items()
                },
                "target_only_preserved": target._view_plan["target_only_preserved"],
            }
        report["ownership"] = {
            "metadata_collection": provenance.METADATA_COLLECTION,
            "metadata_state": "existing"
            if not ownership_plan["new"]
            else "will_initialize_after_preflight",
            "objects": dict(ownership_plan["plan"]),
            "removed_from_source": sorted(
                name
                for name, state in ownership_plan["plan"].items()
                if state
                in {
                    "remove_obsolete",
                    "obsolete_already_absent",
                    "already_removed",
                    "pending_create_orphan",
                }
            ),
        }
        report["metadata_preflight"] = {
            name: {
                "indexes_to_create": [item["name"] for item in plan["indexes"].get("create", [])],
                "indexes_to_replace": [item["name"] for item in plan["indexes"].get("replace", [])],
                "indexes_to_remove": [item["name"] for item in plan["indexes"].get("drop", [])],
                "equivalent_or_independent_indexes_preserved": plan["indexes"].get("preserved", []),
                "validator_action": plan["validator_action"],
                "scoped_validation_bypass": plan["bypass_document_validation"],
                "immutable_collection_options": sorted(plan["immutable_options"]),
                "ttl_validation_limited": plan["ttl_present"],
                "source_documents_violating_validator": plan[
                    "source_documents_violating_validator"
                ],
            }
            for name, plan in metadata_plans.items()
        }
    for role, endpoint in endpoints.items():
        db = endpoint._config["database"]
        grants = permissions[role]
        for name in objects:
            with operation(
                endpoint._config,
                role,
                "Metadata preflight",
                "Check copy support",
                name,
                preflight=True,
            ):
                item = inventory[role].get(name)
                require_copy_support(name, item)
                if role == "source" and target_engine in {
                    "mysql",
                    "postgresql",
                    "mssql",
                    "db2",
                    "oracle",
                }:
                    raise CheckFailed(
                        "MongoDB collections require an explicit relational column mapping for this target."
                    )
            with operation(
                endpoint._config,
                role,
                "Permission preflight",
                "Check collection access",
                name,
                preflight=True,
            ):
                _require(grants, db, name, "find")
                if role == "target":
                    create_allowed = _allows(grants, db, "", "createCollection") or _allows(
                        grants, db, name, "createCollection"
                    )
                    if (
                        item is None
                        and not create_allowed
                        and not _allows(grants, db, name, "insert")
                    ):
                        raise CheckFailed(
                            "Missing privilege: createCollection on the database or target collection."
                        )
                    _require(grants, db, name, "update")
                    if item is None and not create_allowed:
                        raise CheckFailed(
                            "Missing privilege: createCollection on the database or target collection."
                        )
                    _require(grants, db, name, "insert")
        if role == "target" and target_engine == "mongodb":
            from core.connectors.mongodb.objects.provenance import METADATA_COLLECTION

            with operation(
                config,
                role,
                "Ownership permission preflight",
                "Check ownership metadata access",
                METADATA_COLLECTION,
                preflight=True,
                peer_database=source._config.get("database"),
            ):
                ledger_present = METADATA_COLLECTION in inventory["target"]
                if not ledger_present:
                    _require(grants, db, "", "createCollection")
                for action in ("find", "insert", "update"):
                    _require(grants, db, METADATA_COLLECTION, action)
            for name, action in ownership_plan["plan"].items():
                required_action = {
                    "clear_and_reload": "remove",
                    "remove_obsolete": "dropCollection",
                }.get(action)
                if required_action:
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check destructive FULL permission",
                        name,
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, name, required_action)
            view_plan = getattr(target, "_view_plan", None)
            if view_plan:
                source_views = view_plan["source_views"]
                view_actions = view_plan["actions"]
                actions = {item["action"] for item in view_actions.values()}
                create_required = any(
                    item["action"] == "create"
                    or item["action"] == "update"
                    and item.get("previous", {}).get("collation")
                    != item.get("desired", {}).get("collation")
                    for item in view_actions.values()
                )
                if create_required:
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check view creation privilege",
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, "", "createCollection")
                if any(
                    item["action"] == "update"
                    and item.get("previous", {}).get("collation")
                    == item.get("desired", {}).get("collation")
                    for item in view_actions.values()
                ):
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check view modification privilege",
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, "", "collMod")
                drop_names = set(view_plan["removals_order"])
                drop_names.update(
                    name
                    for name, item in view_actions.items()
                    if item["action"] == "update"
                    and item.get("previous", {}).get("collation")
                    != item.get("desired", {}).get("collation")
                )
                if drop_names:
                    for view_name in sorted(drop_names):
                        with operation(
                            config,
                            role,
                            "Permission preflight",
                            "Check view removal privilege",
                            view_name,
                            preflight=True,
                            peer_database=source._config.get("database"),
                        ):
                            _require(grants, db, view_name, "dropCollection")
                if create_required or "update" in actions:
                    required_names = {
                        dependency
                        for name in source_views
                        for dependency in view_plan["dependencies"][name]
                    }
                    required_names.update(source_views)
                    for dependency in sorted(required_names):
                        with operation(
                            config,
                            role,
                            "Permission preflight",
                            "Check view dependency access",
                            dependency,
                            preflight=True,
                            peer_database=source._config.get("database"),
                        ):
                            _require(grants, db, dependency, "find")
            for name, metadata in target._metadata_plan.items():
                index_plan = metadata["indexes"]
                if index_plan["create"] or index_plan["replace"]:
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check index creation permission",
                        name,
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, name, "createIndex")
                if index_plan["drop"] or index_plan["replace"]:
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check index removal permission",
                        name,
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, name, "dropIndex")
                if metadata["validator_action"] == "apply":
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check validator update permission",
                        name,
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, name, "collMod")
                if metadata["bypass_document_validation"]:
                    with operation(
                        config,
                        role,
                        "Permission preflight",
                        "Check scoped validator bypass permission",
                        name,
                        preflight=True,
                        peer_database=source._config.get("database"),
                    ):
                        _require(grants, db, name, "bypassDocumentValidation")
    if source_engine == target_engine == "mongodb" and security_policy is not None:
        from core.connectors.mongodb.objects.security import prepare_security

        try:
            source_db = source._config["database"]
            target_db = target._config["database"]
            source_grants = permissions["source"]
            target_grants = permissions["target"]
            selected_users = (
                security_policy.get("users", []) if isinstance(security_policy, dict) else []
            )
            selected_roles = (
                security_policy.get("roles", []) if isinstance(security_policy, dict) else []
            )
            if selected_users or selected_roles:
                for action in ("viewUser", "viewRole"):
                    with operation(
                        source._config, "source", "Security preflight", action, preflight=True
                    ):
                        _require(source_grants, source_db, "", action)
                    with operation(
                        target._config, "target", "Security preflight", action, preflight=True
                    ):
                        _require(target_grants, target_db, "", action)
                connected_user = target._config.get("username")
                connected_auth_db = target._config.get("auth_source", target_db)
                if any(
                    isinstance(item, dict)
                    and item.get("user") == connected_user
                    and item.get("db", source_db) == connected_auth_db
                    for item in selected_users
                ):
                    raise CheckFailed(
                        "The TARGET migration connection account cannot be selected for ownership-managed migration."
                    )
            with operation(
                target._config,
                "target",
                "Security preflight",
                "discover and validate security plan",
                preflight=True,
            ):
                plan = prepare_security(
                    source,
                    target,
                    security_policy,
                    target_secret_resolver,
                    redaction_secrets,
                    report.get("endpoints", {}).get("target", {}).get("version"),
                    report.get("endpoints", {}).get("source", {}).get("version"),
                )
            required_actions = set()
            for name, role_plan in plan.get("roles", {}).items():
                existing = role_plan.get("target_definition")
                if existing is None:
                    required_actions.update({"createRole", "grantRole"})
                    if role_plan.get("restrictions"):
                        required_actions.add("setAuthenticationRestriction")
                else:
                    direct_changed = role_plan["privileges"] != role_plan.get(
                        "target_privileges", []
                    ) or sorted(role_plan["roles"], key=repr) != role_plan.get("target_roles", [])
                    restrictions_changed = role_plan["restrictions"] != role_plan.get(
                        "target_restrictions", []
                    )
                    if direct_changed:
                        required_actions.update({"grantRole", "revokeRole"})
                    if restrictions_changed:
                        required_actions.add("setAuthenticationRestriction")
            for user_plan in plan.get("users", {}).values():
                if not user_plan.get("existing"):
                    required_actions.add("createUser")
                    if user_plan.get("roles"):
                        required_actions.add("grantRole")
                    if user_plan.get("restrictions"):
                        required_actions.add("setAuthenticationRestriction")
                    continue
                current = {repr(item) for item in user_plan.get("target_roles", [])}
                desired = {repr(item) for item in user_plan.get("roles", [])}
                previous = {repr(item) for item in user_plan.get("managed_roles", [])}
                if desired - current:
                    required_actions.add("grantRole")
                if previous & current - desired:
                    required_actions.add("revokeRole")
                if user_plan.get("update_restrictions"):
                    required_actions.add("setAuthenticationRestriction")
            if plan.get("obsolete_users"):
                required_actions.add("dropUser")
            if plan.get("obsolete_roles"):
                required_actions.add("dropRole")
            for action in sorted(required_actions):
                with operation(
                    target._config, "target", "Security preflight", action, preflight=True
                ):
                    _require(target_grants, target_db, "", action)
            report["security"] = {
                "status": "planned" if plan.get("enabled") else "disabled",
                "selected_users": sorted(plan.get("users", {})),
                "selected_custom_roles": list(plan.get("roles", {})),
                "obsolete_users": [item["target_name"] for item in plan.get("obsolete_users", [])],
                "obsolete_roles": [item["target_name"] for item in plan.get("obsolete_roles", [])],
                "deletion_plan_validated": plan.get("deletion_plan_validated", False),
                "passwords_requested_from_source": False,
                "source_changes": False,
                "operational_change_freeze_required": [
                    "application writes",
                    "competing DDL",
                    "administrative security changes",
                ],
            }
        except MongoMigrationError as exc:
            report["security"] = {
                "status": "blocked",
                "error": str(exc),
                "conflicts": [str(exc)],
                "unsupported": [],
            }
            raise
        except CheckFailed as exc:
            message = str(exc)
            report["security"] = {
                "status": "blocked",
                "error": message,
                "conflicts": [message],
                "unsupported": [message] if "unsupported" in message.casefold() else [],
            }
            raise
    report["collection_count"] = len(objects)
    report["view_count"] = (
        len([item for item in inventory.get("source", {}).values() if item.kind == "view"])
        if source_engine == "mongodb" and target_engine == "mongodb"
        else 0
    )
    report["status"] = "passed"
    return report, objects
