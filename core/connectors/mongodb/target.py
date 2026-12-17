from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from pymongo.write_concern import WriteConcern

from core.audit_logger import audit_log
from core.connectors.base import Schema, TargetConnector, UpsertResult
from core.connectors.mongodb._models import close_client, connect_database
from core.connectors.mongodb.objects import provenance
from core.connectors.mongodb.objects.catalog import (
    INTERNAL_COLLECTIONS,
    discover,
    require_copy_support,
)
from core.connectors.mongodb.objects.collection import (
    delete_collection_document,
    export_collection,
    get_collection_count,
    upsert_collection_batch,
)
from core.connectors.mongodb.objects.metadata import (
    index_definition,
    index_definitions_match,
    make_index_model,
    metadata_validation,
    normalized_validator,
)
from core.connectors.mongodb.objects.views import (
    definitions_match as view_definitions_match,
)
from core.connectors.mongodb.objects.views import metadata_validation as view_metadata_validation
from core.connectors.mongodb.objects.views import view_definition
from core.connectors.mongodb.preflight import capabilities, operation


class MongoTargetConnector(TargetConnector):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config
        self._client: Any = None
        self._db: Any = None
        self._inventory = None
        self._created: set[str] = set()
        self.target_modifications = "NONE"
        self._ownership_plan = None
        self._ownership_scope = None
        self._ownership_run_id = None
        self._ownership_started = False
        self._ownership_uncertain = False
        self._full_sync_report = None
        self._metadata_plan = {}
        self._view_plan = None
        self._security_plan = None
        self._security_report = None

    def connect(self) -> None:
        self.close()
        self.target_modifications = "NONE"
        self._client, self._db = connect_database(self._config, "target")
        audit_log(
            phase="connect", status="success", details={"engine": "mongodb", "role": "target"}
        )

    def close(self) -> None:
        self._inventory = None
        self._created.clear()
        self._ownership_plan = None
        self._ownership_scope = None
        self._ownership_run_id = None
        self._ownership_source = None
        self._ownership_started = False
        self._ownership_uncertain = False
        self._full_sync_report = None
        self._metadata_plan = {}
        self._view_plan = None
        self._security_plan = None
        self._security_report = None
        client = self._client
        self._client = self._db = None
        close_client(client, "target")

    def ensure_database_exists(self) -> None:
        """Database preparation is manual. connect() already verified reachability."""

    def create_object_if_missing(self, schema: Schema) -> None:
        items = self._inventory if self._inventory is not None else self.discover_inventory()
        with operation(
            self._config,
            "target",
            "Target preparation",
            "create_collection_if_missing",
            schema.name,
            peer_database=getattr(self, "_ownership_source", None)
            and self._ownership_source._config.get("database"),
        ):
            require_copy_support(schema.name, items.get(schema.name))
            if schema.name in items or schema.name in self._created:
                return
            try:
                if self._ownership_started:
                    source_items = getattr(self._ownership_source, "_inventory", {}) or {}
                    source_item = source_items.get(schema.name)
                    if self._ownership_plan["plan"].get(schema.name) not in {
                        "eligible_create",
                        "missing_managed",
                        "pending_create_retry",
                        "recreate_managed",
                    }:
                        raise RuntimeError(
                            f"Collection {schema.name!r} was not approved for managed creation by ownership preflight."
                        )
                    provenance.register_created(
                        self,
                        schema.name,
                        schema.name,
                        source_item.definition.get("info", {}).get("uuid") if source_item else None,
                        self._ownership_run_id,
                        creation_options=self._metadata_plan.get(schema.name, {}).get(
                            "immutable_options", {}
                        ),
                    )
                else:
                    raise RuntimeError(
                        "MongoDB ownership preflight must complete before collection creation."
                    )
                self._created.add(schema.name)
                self.target_modifications = "CONFIRMED"
            except Exception:
                if self.target_modifications == "NONE":
                    self.target_modifications = "POSSIBLE (collection creation outcome unknown)"
                self._ownership_uncertain = True
                raise

    def begin_ownership(self, run_id: str) -> None:
        if self._ownership_plan is None:
            raise RuntimeError(
                "MongoDB ownership plan is unavailable; refusing target modification."
            )
        self._ownership_run_id = run_id
        self._ownership_scope = self._ownership_plan["scope"]
        self._verify_registered_identity()
        try:
            with operation(
                self._config,
                "target",
                "Ownership initialization",
                "initialize ownership metadata",
                provenance.METADATA_COLLECTION,
                peer_database=self._ownership_source._config.get("database"),
            ):
                if self._ownership_plan["new"]:
                    self._db.create_collection(provenance.METADATA_COLLECTION, check_exists=False)
                    self.target_modifications = "CONFIRMED"
                    provenance.initialize(self, self._ownership_plan, run_id)
                else:
                    provenance.acquire_lock(self, run_id)
                    self._verify_registered_identity()
                    provenance.upgrade_metadata_records(self)
            self._ownership_started = True
        except Exception:
            if self.target_modifications == "NONE":
                self.target_modifications = "POSSIBLE (ownership metadata write outcome unknown)"
            self._ownership_uncertain = self.target_modifications.startswith("POSSIBLE")
            raise

    def _verify_registered_identity(self):
        marker = (self._ownership_plan.get("records") or {}).get(provenance.MARKER_ID, {})
        if "identity_binding" in marker:
            from core.connectors.mongodb.objects.identity import verify_pair
            from core.connectors.mongodb.preflight import CheckFailed

            if verify_pair(self._ownership_source, self) != self._ownership_plan["scope"]:
                raise CheckFailed(
                    "Registered scope changed after preflight; refusing target modification."
                )

    def prepare_full_sync(self) -> dict[str, Any]:
        """Execute the preflight-approved, UUID-verified MongoDB FULL plan."""
        if not self._ownership_started or self._ownership_plan is None:
            raise RuntimeError(
                "MongoDB ownership preflight and lock are required before FULL preparation."
            )
        plan = self._ownership_plan["plan"]
        if INTERNAL_COLLECTIONS.intersection(plan):
            raise RuntimeError(
                "The reserved ownership collection cannot be included in a FULL data plan."
            )
        report: dict[str, Any] = {
            "strategy": "collection-scoped-clear-and-reload",
            "status": "running",
            "collections_discovered": list(self._ownership_plan.get("source_objects", [])),
            "created": sorted(self._created),
            "managed_collections_cleared": [],
            "documents_removed": 0,
            "documents_loaded": 0,
            "documents_failed": 0,
            "documents_uncertain": 0,
            "batches_processed": 0,
            "retry_attempts": "PyMongo internal attempts are not exposed by the driver",
            "obsolete_managed_collections_removed": [],
            "independent_collections_preserved": sorted(
                name
                for name, state in plan.items()
                if state == "independent"
                and name not in (self._view_plan or {}).get("target_views", {})
            ),
            "ownership_conflicts": [],
            "failed_operations": [],
            "partial_target_state": "none",
            "application_writes_and_competing_ddl": "must be paused for the duration of FULL migration",
            "metadata": {
                "status": "pending",
                "indexes_removed_before_load": [],
                "indexes_created_after_load": [],
                "validators_applied": [],
                "validation": {},
                "ttl_validation_limited": [],
                "failed_operations": [],
            },
            "views": {
                "status": "pending",
                "created": [],
                "updated": [],
                "unchanged": [],
                "removed": [],
                "preserved": list((self._view_plan or {}).get("target_only_preserved", [])),
                "conflicting": [],
                "failed": [],
                "validation": {},
            },
        }
        self._full_sync_report = report
        self._prepare_managed_view_removals(report["views"])
        for name in self._ownership_plan.get("source_objects", []):
            metadata = self._metadata_plan.get(name)
            if metadata:
                if metadata["ttl_present"]:
                    report["metadata"]["ttl_validation_limited"].append(name)
                try:
                    self._prepare_metadata_index_drops(name, metadata, report)
                except Exception as exc:
                    if self.target_modifications == "NONE":
                        self.target_modifications = (
                            "POSSIBLE (metadata operation outcome requires retry)"
                        )
                    report["metadata"]["status"] = "failed"
                    report["metadata"]["failed_operations"].append(
                        {
                            "collection": name,
                            "operation": "prepare indexes before load",
                            "error": str(exc),
                        }
                    )
                    report["status"] = "failed"
                    report["partial_target_state"] = (
                        "Index metadata may be partially reconciled; no application collection clearing "
                        "has started. Rerun only after reviewing the ownership journal."
                    )
                    raise
        for name, state in plan.items():
            if state == "clear_and_reload":
                self._prepare_clear_and_reload(name, report)
            elif state in {
                "eligible_create",
                "missing_managed",
                "pending_create_retry",
                "recreate_managed",
            }:
                self._prepare_new_or_recreated_collection(name)
            elif state == "remove_obsolete":
                self._remove_obsolete_collection(name, report)
            elif state == "obsolete_already_absent":
                self._finalize_absent_obsolete_collection(name)
        report["status"] = "success"
        self._full_sync_report = report
        audit_log(phase="mongodb_full_target_sync", status="success", details=report)
        return report

    def _managed_metadata(self, name):
        record = (self._ownership_plan.get("records") or {}).get(name)
        if not isinstance(record, dict):
            raise RuntimeError(  # noqa: TRY004 - absent ownership is an unsafe runtime state, not bad caller input
                f"Collection {name!r} has no verified metadata ownership record."
            )
        metadata = record.get("managed_metadata")
        if not isinstance(metadata, dict):
            raise RuntimeError(  # noqa: TRY004 - malformed durable journal must stop the migration
                f"Collection {name!r} has malformed metadata ownership state."
            )
        return metadata

    def _save_managed_metadata(self, name, metadata):
        provenance.verify_active(
            self,
            name,
            allowed_states={
                provenance.ACTIVE,
                provenance.PENDING_CLEAR,
                provenance.PENDING_LOAD,
                provenance.FAILED,
            },
        )
        with operation(
            self._config,
            "target",
            "Metadata ownership",
            "persist managed metadata state",
            name,
            peer_database=self._ownership_source._config.get("database"),
        ):
            provenance.set_managed_metadata(self, name, deepcopy(metadata))
            self.target_modifications = "CONFIRMED"

    def _prepare_metadata_index_drops(self, collection, metadata_plan, report):
        index_plan = metadata_plan["indexes"]
        for operation_kind, entries in (
            ("drop", index_plan["drop"]),
            ("replace", index_plan["replace"]),
        ):
            for entry in entries:
                name = entry["name"]
                state = "PENDING_DROP" if operation_kind == "drop" else "PENDING_REPLACE"
                managed = deepcopy(self._managed_metadata(collection))
                indexes = managed.setdefault("indexes", {})
                current = indexes.get(name)
                if current and current.get("state") not in {"ACTIVE", state}:
                    raise RuntimeError(
                        f"Index {name!r} has an unresolved metadata operation state."
                    )
                with operation(
                    self._config,
                    "target",
                    "Metadata preparation",
                    "list_indexes",
                    collection,
                    preflight=True,
                ):
                    live = {
                        row["name"]: index_definition(
                            row, default_collation=metadata_plan.get("target_default_collation")
                        )
                        for row in self._db[collection].list_indexes()
                    }
                target_collation = metadata_plan.get("target_default_collation")
                if name in live and not index_definitions_match(
                    live[name],
                    entry["previous"],
                    left_default_collation=target_collation,
                    right_default_collation=target_collation,
                ):
                    raise RuntimeError(
                        f"Index {name!r} changed after preflight; refusing to remove an unverified definition."
                    )
                indexes[name] = {
                    "state": state,
                    "definition": entry["previous"],
                    "desired": entry.get("desired"),
                }
                self._save_managed_metadata(collection, managed)
                if name in live:
                    provenance.verify_active(
                        self,
                        collection,
                        allowed_states={
                            provenance.ACTIVE,
                            provenance.PENDING_CLEAR,
                            provenance.PENDING_LOAD,
                            provenance.FAILED,
                        },
                    )
                    with operation(
                        self._config,
                        "target",
                        "Metadata preparation",
                        "drop_index",
                        collection,
                        peer_database=self._ownership_source._config.get("database"),
                    ):
                        self._db[collection].drop_index(name)
                report["metadata"]["indexes_removed_before_load"].append(
                    {"collection": collection, "index": name, "reason": operation_kind}
                )
                if operation_kind == "drop":
                    indexes[name] = {"state": "REMOVED", "definition": entry["previous"]}
                    self._save_managed_metadata(collection, managed)

    def apply_full_sync_metadata(self) -> dict[str, Any]:
        """Create source indexes, apply validators, and compare final metadata."""
        report = self._full_sync_report["metadata"]
        for collection in self._ownership_plan.get("source_objects", []):
            plan = self._metadata_plan.get(collection)
            if not plan:
                continue
            try:
                self._apply_collection_indexes(collection, plan, report)
                self._apply_collection_validator(collection, plan, report)
                self._inventory = discover(self._db, self._config, "target")
                source_item = self._ownership_source._inventory[collection]
                target_item = self._inventory[collection]
                validation = metadata_validation(source_item, target_item)
                report["validation"][collection] = validation
                if validation["status"] != "success":
                    raise RuntimeError(
                        f"MongoDB metadata validation failed for collection {collection!r}: "
                        f"missing indexes={validation['indexes_missing']}, "
                        f"changed indexes={validation['indexes_changed']}, "
                        f"validator_matches={validation['validator_matches']}, "
                        f"collection_options_changed={validation['collection_options_changed']}."
                    )
                audit_log(
                    phase="mongodb_metadata_validation",
                    status="success",
                    details={"collection": collection, **validation},
                )
            except Exception as exc:  # noqa: BLE001 - isolate metadata failures by collection
                safe_error = str(exc)
                report["failed_operations"].append(
                    {
                        "collection": collection,
                        "operation": "metadata synchronization",
                        "error": safe_error,
                    }
                )
                audit_log(
                    phase="mongodb_metadata_sync",
                    status="failed",
                    details={"collection": collection, "error_type": type(exc).__name__},
                )
        report["status"] = "failed" if report["failed_operations"] else "success"
        self._full_sync_report["metadata_status"] = report["status"]
        if report["failed_operations"]:
            self._full_sync_report["status"] = "failed"
            self._full_sync_report["partial_target_state"] = (
                "Documents may be loaded while one or more index or validator operations remain incomplete; "
                "ownership intent is retained for a safe rerun."
            )
        return report

    def apply_full_security(self) -> dict[str, Any]:
        """Apply preflighted MongoDB users and custom roles after data and views."""
        from core.connectors.mongodb.objects.security import apply_security

        return apply_security(self)

    def _managed_views(self):
        record = (self._ownership_plan.get("records") or {}).get(provenance.VIEW_LEDGER_ID)
        if not isinstance(record, dict) or not isinstance(record.get("managed_views"), dict):
            raise RuntimeError(  # noqa: TRY004 - a missing durable ledger is an unsafe runtime state
                "MongoDB managed-view ownership ledger is unavailable."
            )
        return deepcopy(record["managed_views"])

    def _save_managed_views(self, managed):
        provenance.set_managed_views(self, managed)
        self.target_modifications = "CONFIRMED"

    def _live_view_definition(self, name):
        rows = list(self._db.list_collections(filter={"name": name}))
        if not rows:
            return None
        if len(rows) != 1 or rows[0].get("name") != name or rows[0].get("type") != "view":
            raise RuntimeError(f"Target namespace {name!r} is no longer the expected view.")
        from core.connectors.mongodb.objects.catalog import CollectionMetadata

        return view_definition(CollectionMetadata(rows[0], "view"))

    def _drop_managed_view(self, name, previous):
        live = self._live_view_definition(name)
        if live is None:
            return
        if not view_definitions_match(live, previous):
            raise RuntimeError(
                f"Target view {name!r} no longer matches its recorded definition; refusing removal."
            )
        self.target_modifications = "POSSIBLE (view removal outcome unknown)"
        with operation(
            self._config,
            "target",
            "View synchronization",
            "drop view",
            name,
            peer_database=self._ownership_source._config.get("database"),
        ):
            response = self._db.command(
                {
                    "drop": name,
                    "writeConcern": {"w": "majority", "j": True},
                }
            )
        if not response.get("ok") or self._live_view_definition(name) is not None:
            raise RuntimeError(f"MongoDB did not confirm removal of managed view {name!r}.")
        self.target_modifications = "CONFIRMED"

    def _prepare_managed_view_removals(self, report):
        if not self._view_plan:
            report["status"] = "success"
            return
        managed = self._managed_views()
        actions = self._view_plan["actions"]
        names = [
            *self._view_plan["removals_order"],
            *sorted(
                name for name, action in actions.items() if action["action"] == "finalize_remove"
            ),
        ]
        for name in names:
            action = actions[name]
            try:
                prior = managed.get(name)
                if action["action"] == "remove":
                    if not isinstance(prior, dict):
                        raise RuntimeError(f"Managed view {name!r} has no durable ownership entry.")
                    managed[name] = {
                        "state": "PENDING_DROP",
                        "definition": deepcopy(action["previous"]),
                        "run_id": self._ownership_run_id,
                        "updated_at": datetime.now(UTC),
                    }
                    self._save_managed_views(managed)
                    self._drop_managed_view(name, action["previous"])
                managed[name] = {
                    "state": "REMOVED",
                    "definition": deepcopy(
                        action.get("previous") or (prior or {}).get("definition")
                    ),
                    "run_id": self._ownership_run_id,
                    "updated_at": datetime.now(UTC),
                }
                self._save_managed_views(managed)
                report["removed"].append(name)
                audit_log(phase="mongodb_view_sync", status="removed", details={"view": name})
            except Exception as exc:
                report["failed"].append(
                    {
                        "view": name,
                        "operation": "remove managed view",
                        "error": str(exc),
                        "error_code": getattr(exc, "code", None)
                        if isinstance(getattr(exc, "code", None), int)
                        else None,
                        "root_cause": type(exc).__name__,
                        "source_location": (
                            f"SOURCE {self._ownership_source._config['database']}.{name} -> "
                            f"TARGET {self._config['database']}.{name}"
                        ),
                        "suggested_resolution": "Inspect the view definition and ownership ledger; resolve ambiguity before retrying.",
                        "partial_target_state": "Removal may be complete; ownership intent remains journaled.",
                    }
                )
                report["status"] = "failed"
                self._full_sync_report["status"] = "failed"
                self._full_sync_report["partial_target_state"] = (
                    "One or more managed view removals may be incomplete; collection clearing was stopped."
                )
                raise

    def apply_full_sync_views(self, *, failed_dependencies=()):
        """Create/update views after collection data and native metadata are ready."""
        report = self._full_sync_report["views"]
        if not self._view_plan:
            report["status"] = "success"
            return report
        managed = self._managed_views()
        failed_names = set(failed_dependencies)
        for name in self._view_plan["order"]:
            action = self._view_plan["actions"].get(name, {"action": "unchanged"})
            if action["action"] in {"remove", "finalize_remove"}:
                continue
            failed_dependencies = sorted(set(self._view_plan["dependencies"][name]) & failed_names)
            if failed_dependencies:
                report["failed"].append(
                    {
                        "view": name,
                        "operation": "dependency validation",
                        "error": "A dependent source view failed: "
                        + ", ".join(failed_dependencies),
                        "partial_target_state": "View was not created or modified.",
                    }
                )
                failed_names.add(name)
                continue
            desired = action.get("desired") or self._view_plan["source_views"][name]
            try:
                live = self._live_view_definition(name)
                if action["action"] == "unchanged":
                    if live is None or not view_definitions_match(live, desired):
                        raise RuntimeError(f"Target view {name!r} changed after preflight.")
                    report["unchanged"].append(name)
                elif action["action"] == "create":
                    managed[name] = {
                        "state": "PENDING_CREATE",
                        "definition": deepcopy(desired),
                        "run_id": self._ownership_run_id,
                        "updated_at": datetime.now(UTC),
                    }
                    self._save_managed_views(managed)
                    self._create_managed_view(name, desired)
                    managed[name] = {
                        "state": "ACTIVE",
                        "definition": deepcopy(desired),
                        "run_id": self._ownership_run_id,
                        "updated_at": datetime.now(UTC),
                    }
                    self._save_managed_views(managed)
                    report["created"].append(name)
                elif action["action"] in {"update", "finalize_update"}:
                    previous = action.get("previous") or (managed.get(name) or {}).get("definition")
                    if action["action"] == "finalize_update":
                        if live is None or not view_definitions_match(live, desired):
                            raise RuntimeError(
                                f"Interrupted update of view {name!r} is not verifiable."
                            )
                    else:
                        if live is None:
                            managed[name] = {
                                "state": "PENDING_CREATE",
                                "definition": deepcopy(desired),
                                "run_id": self._ownership_run_id,
                                "updated_at": datetime.now(UTC),
                            }
                            self._save_managed_views(managed)
                            self._create_managed_view(name, desired)
                        elif not view_definitions_match(live, previous):
                            raise RuntimeError(f"Target view {name!r} changed after preflight.")
                        else:
                            managed[name] = {
                                "state": "PENDING_UPDATE",
                                "definition": deepcopy(previous),
                                "desired": deepcopy(desired),
                                "run_id": self._ownership_run_id,
                                "updated_at": datetime.now(UTC),
                            }
                            self._save_managed_views(managed)
                            if live.get("collation") != desired.get("collation"):
                                self._drop_managed_view(name, previous)
                                self._create_managed_view(name, desired)
                            else:
                                self.target_modifications = "POSSIBLE (view update outcome unknown)"
                                with operation(
                                    self._config,
                                    "target",
                                    "View synchronization",
                                    "collMod view",
                                    name,
                                    peer_database=self._ownership_source._config.get("database"),
                                ):
                                    response = self._db.command(
                                        {
                                            "collMod": name,
                                            "viewOn": desired["viewOn"],
                                            "pipeline": desired["pipeline"],
                                            "writeConcern": {"w": "majority", "j": True},
                                        }
                                    )
                                if not response.get("ok"):
                                    raise RuntimeError(
                                        f"MongoDB did not confirm view update for {name!r}."
                                    )
                                self.target_modifications = "CONFIRMED"
                    verified = self._live_view_definition(name)
                    if verified is None or not view_definitions_match(verified, desired):
                        raise RuntimeError(f"Post-update view validation failed for {name!r}.")
                    managed[name] = {
                        "state": "ACTIVE",
                        "definition": deepcopy(desired),
                        "run_id": self._ownership_run_id,
                        "updated_at": datetime.now(UTC),
                    }
                    self._save_managed_views(managed)
                    report["updated"].append(name)
                else:
                    raise RuntimeError(f"Unsupported planned view action {action['action']!r}.")
                verified = self._live_view_definition(name)
                validation = (
                    view_metadata_validation(desired, verified, name, name)
                    if verified
                    else {
                        "status": "failed",
                        "viewOn_matches": False,
                        "pipeline_matches": False,
                        "collation_matches": False,
                    }
                )
                report["validation"][name] = validation
                if validation["status"] != "success":
                    raise RuntimeError(f"View metadata validation failed for {name!r}.")
                audit_log(
                    phase="mongodb_view_validation",
                    status="success",
                    details={"view": name, **validation},
                )
            except Exception as exc:  # noqa: BLE001 - retain durable view intent on partial failure
                failed_names.add(name)
                report["failed"].append(
                    {
                        "view": name,
                        "operation": action["action"],
                        "error": str(exc),
                        "error_code": getattr(exc, "code", None)
                        if isinstance(getattr(exc, "code", None), int)
                        else None,
                        "root_cause": type(exc).__name__,
                        "source_location": (
                            f"SOURCE {self._ownership_source._config['database']}.{name} -> "
                            f"TARGET {self._config['database']}.{name}"
                        ),
                        "suggested_resolution": "Inspect the reported operation and durable view ownership state before retrying.",
                        "partial_target_state": "View may be partially modified; ownership intent is retained for review and recovery.",
                    }
                )
                audit_log(
                    phase="mongodb_view_sync",
                    status="failed",
                    details={
                        "view": name,
                        "operation": action["action"],
                        "error_type": type(exc).__name__,
                    },
                )
        report["status"] = "failed" if report["failed"] else "success"
        if report["failed"]:
            self._full_sync_report["status"] = "failed"
            self._full_sync_report["partial_target_state"] = (
                "Collections may be loaded while one or more view operations remain incomplete; "
                "managed view intent remains in the ownership ledger."
            )
        return report

    def _create_managed_view(self, name, definition):
        command = {
            "create": name,
            "viewOn": definition["viewOn"],
            "pipeline": definition["pipeline"],
            "writeConcern": {"w": "majority", "j": True},
        }
        if definition.get("collation") is not None:
            command["collation"] = definition["collation"]
        self.target_modifications = "POSSIBLE (view creation outcome unknown)"
        with operation(
            self._config,
            "target",
            "View synchronization",
            "create view",
            name,
            peer_database=self._ownership_source._config.get("database"),
        ):
            response = self._db.command(command)
        if not response.get("ok"):
            raise RuntimeError(f"MongoDB did not confirm creation of view {name!r}.")
        actual = self._live_view_definition(name)
        if actual is None or not view_definitions_match(actual, definition):
            raise RuntimeError(f"Created view {name!r} does not match its source definition.")
        self.target_modifications = "CONFIRMED"

    def _apply_collection_indexes(self, collection, plan, report):
        desired = plan["indexes"]["desired"]
        with operation(
            self._config,
            "target",
            "Metadata synchronization",
            "list_indexes",
            collection,
            peer_database=self._ownership_source._config.get("database"),
        ):
            live = {
                row["name"]: index_definition(
                    row, default_collation=plan.get("target_default_collation")
                )
                for row in self._db[collection].list_indexes()
            }
        managed = deepcopy(self._managed_metadata(collection))
        indexes = managed.setdefault("indexes", {})
        for name, definition in desired.items():
            current = live.get(name)
            previous = indexes.get(name)
            if current is not None and index_definitions_match(
                current,
                definition,
                left_default_collation=plan.get("target_default_collation"),
                right_default_collation=plan.get("source_default_collation"),
            ):
                if previous and previous.get("state") in {
                    "PENDING_CREATE",
                    "PENDING_REPLACE",
                    "PENDING_DROP",
                }:
                    indexes[name] = {"state": "ACTIVE", "definition": definition}
                    self._save_managed_metadata(collection, managed)
                continue
            if current is not None:
                raise RuntimeError(
                    f"Index {name!r} conflicts with the preflight-approved definition."
                )
            indexes[name] = {"state": "PENDING_CREATE", "definition": definition}
            self._save_managed_metadata(collection, managed)
            provenance.verify_active(
                self,
                collection,
                allowed_states={provenance.ACTIVE, provenance.PENDING_LOAD, provenance.FAILED},
            )
            with operation(
                self._config,
                "target",
                "Metadata synchronization",
                "create_indexes",
                collection,
                peer_database=self._ownership_source._config.get("database"),
            ):
                self._db[collection].create_indexes([make_index_model(definition)])
            indexes[name] = {"state": "ACTIVE", "definition": definition}
            self._save_managed_metadata(collection, managed)
            report["indexes_created_after_load"].append({"collection": collection, "index": name})

        for entry in plan["indexes"]["drop"]:
            name = entry["name"]
            indexes[name] = {"state": "REMOVED", "definition": entry["previous"]}
            self._save_managed_metadata(collection, managed)
        for entry in plan["indexes"].get("finalize_drop", []):
            name = entry["name"]
            indexes[name] = {"state": "REMOVED", "definition": entry.get("previous")}
            self._save_managed_metadata(collection, managed)

    def _apply_collection_validator(self, collection, plan, report):
        desired = plan["validator"]
        action = plan["validator_action"]
        managed = deepcopy(self._managed_metadata(collection))
        previous = managed.get("validator", {})
        if action == "apply":
            managed["validator"] = {
                "state": "PENDING",
                "previous": plan["target_validator"],
                "definition": desired,
            }
            self._save_managed_metadata(collection, managed)
            command = {
                "collMod": collection,
                "validator": desired.get("validator", {}),
                "validationLevel": desired.get("validationLevel", "strict"),
                "validationAction": desired.get("validationAction", "error"),
            }
            provenance.verify_active(
                self,
                collection,
                allowed_states={provenance.ACTIVE, provenance.PENDING_LOAD, provenance.FAILED},
            )
            with operation(
                self._config,
                "target",
                "Metadata synchronization",
                "collMod",
                collection,
                peer_database=self._ownership_source._config.get("database"),
            ):
                response = self._db.command(command)
            if not response.get("ok"):
                raise RuntimeError(
                    f"MongoDB did not acknowledge validator update for {collection!r}."
                )
            managed["validator"] = {"state": "ACTIVE", "definition": desired}
            self._save_managed_metadata(collection, managed)
            report["validators_applied"].append(collection)
        elif action == "finalize":
            managed["validator"] = {"state": "ACTIVE", "definition": desired}
            self._save_managed_metadata(collection, managed)
        elif (
            isinstance(previous, dict)
            and previous.get("state") == "ACTIVE"
            and normalized_validator(self._inventory[collection].options) != desired
        ):
            raise RuntimeError(
                f"Managed validator for {collection!r} no longer matches its recorded definition."
            )

    def _prepare_clear_and_reload(self, name: str, report: dict[str, Any]) -> None:
        from core.connectors.mongodb.objects import provenance

        if name in INTERNAL_COLLECTIONS:
            raise RuntimeError(
                "The reserved ownership collection cannot be cleared by FULL migration."
            )
        try:
            provenance.set_operation_state(
                self,
                name,
                provenance.PENDING_CLEAR,
                expected_states={
                    provenance.ACTIVE,
                    provenance.PENDING_CLEAR,
                    provenance.PENDING_LOAD,
                    provenance.FAILED,
                },
            )
            self.target_modifications = "CONFIRMED"
            provenance.verify_active(self, name, allowed_states={provenance.PENDING_CLEAR})
            with operation(
                self._config,
                "target",
                "FULL preparation",
                "delete_many({})",
                name,
                peer_database=self._ownership_source._config.get("database"),
            ):
                result = (
                    self._db[name]
                    .with_options(write_concern=WriteConcern(w="majority", j=True))
                    .delete_many({})
                )
                if not getattr(result, "acknowledged", True):
                    raise RuntimeError("MongoDB did not acknowledge collection clearing.")
                deleted = int(result.deleted_count)
            report["managed_collections_cleared"].append(
                {"collection": name, "documents_removed": deleted}
            )
            report["documents_removed"] += deleted
            provenance.set_operation_state(
                self, name, provenance.PENDING_LOAD, expected_states={provenance.PENDING_CLEAR}
            )
        except Exception as exc:
            record = (self._ownership_plan.get("records") or {}).get(name, {})
            state = record.get("state")
            if state in {provenance.PENDING_CLEAR, provenance.PENDING_LOAD}:
                provenance.mark_operation_failed(self, name, state)
            self.target_modifications = "POSSIBLE (collection clear outcome requires retry)"
            self._record_full_sync_failure(report, name, "delete_many({})", exc)
            raise

    def _prepare_new_or_recreated_collection(self, name: str) -> None:
        from core.connectors.mongodb.objects import provenance

        provenance.verify_active(self, name)
        provenance.set_operation_state(
            self,
            name,
            provenance.PENDING_LOAD,
            expected_states={provenance.ACTIVE, provenance.PENDING_LOAD},
        )
        self.target_modifications = "CONFIRMED"

    def complete_full_sync_object(self, name: str) -> None:
        from core.connectors.mongodb.objects import provenance

        provenance.set_operation_state(
            self, name, provenance.ACTIVE, expected_states={provenance.PENDING_LOAD}
        )

    def record_full_sync_load_failure(self, name: str, error: str) -> None:
        if self._full_sync_report is None:
            return
        self._full_sync_report["status"] = "failed"
        self._full_sync_report["partial_target_state"] = (
            "Some managed collections were cleared or loaded only partially; rerun FULL after reviewing the report."
        )
        self._full_sync_report["failed_operations"].append(
            {"collection": name, "operation": "load_source_documents", "error": error}
        )

    def record_full_sync_batch(self, *, attempted: int, result: UpsertResult) -> None:
        if self._full_sync_report is None:
            return
        self._full_sync_report["batches_processed"] += 1
        self._full_sync_report["documents_loaded"] += result.success_count
        self._full_sync_report["documents_failed"] += result.failure_count
        self._full_sync_report["documents_uncertain"] += result.uncertain_count
        self._full_sync_report["documents_attempted"] = (
            self._full_sync_report.get("documents_attempted", 0) + attempted
        )

    def _remove_obsolete_collection(self, name: str, report: dict[str, Any]) -> None:
        from core.connectors.mongodb.objects import provenance

        if name in INTERNAL_COLLECTIONS:
            raise RuntimeError(
                "The reserved ownership collection cannot be removed by FULL migration."
            )
        current = (self._ownership_plan.get("records") or {}).get(name, {})
        allowed = {
            provenance.ACTIVE,
            provenance.PENDING_CLEAR,
            provenance.PENDING_LOAD,
            provenance.PENDING_DROP,
            provenance.FAILED,
        }
        try:
            if current.get("state") != provenance.PENDING_DROP:
                provenance.set_operation_state(
                    self, name, provenance.PENDING_DROP, expected_states=allowed
                )
                self.target_modifications = "CONFIRMED"
            provenance.verify_active(self, name, allowed_states={provenance.PENDING_DROP})
            with operation(
                self._config,
                "target",
                "FULL preparation",
                "drop_collection",
                name,
                peer_database=self._ownership_source._config.get("database"),
            ):
                response = self._db.command(
                    "drop",
                    name,
                    writeConcern=WriteConcern(w="majority", j=True).document,
                )
                if not response.get("ok"):
                    raise RuntimeError("MongoDB did not acknowledge obsolete collection removal.")
            self.target_modifications = "CONFIRMED"
            report["obsolete_managed_collections_removed"].append(name)
            provenance.set_operation_state(
                self, name, provenance.REMOVED, expected_states={provenance.PENDING_DROP}
            )
        except Exception as exc:
            record = (self._ownership_plan.get("records") or {}).get(name, {})
            if record.get("state") == provenance.PENDING_DROP:
                provenance.mark_operation_failed(self, name, provenance.PENDING_DROP)
            self.target_modifications = "POSSIBLE (obsolete collection removal requires retry)"
            self._record_full_sync_failure(report, name, "drop_collection", exc)
            raise

    def _finalize_absent_obsolete_collection(self, name: str) -> None:
        from core.connectors.mongodb.objects import provenance

        rows = list(self._db.list_collections(filter={"name": name}))
        if rows:
            raise RuntimeError(
                f"Obsolete managed collection {name!r} reappeared after preflight; refusing deletion."
            )
        current = (self._ownership_plan.get("records") or {}).get(name, {})
        if current.get("state") != provenance.REMOVED:
            provenance.set_operation_state(
                self,
                name,
                provenance.REMOVED,
                expected_states={
                    provenance.ACTIVE,
                    provenance.PENDING_CLEAR,
                    provenance.PENDING_LOAD,
                    provenance.PENDING_DROP,
                    provenance.FAILED,
                },
            )
            self.target_modifications = "CONFIRMED"

    def _record_full_sync_failure(self, report, name, op, exc) -> None:
        report["status"] = "failed"
        report["partial_target_state"] = (
            "Target may be partially modified. Ownership intent is retained for a UUID-verified safe retry."
        )
        report["failed_operations"].append({"collection": name, "operation": op, "error": str(exc)})
        self._full_sync_report = report
        audit_log(
            phase="mongodb_full_target_sync",
            status="failed",
            details={"collection": name, "operation": op, "error_type": type(exc).__name__},
        )

    def finalize_full_sync(self, *, success: bool) -> None:
        if self._full_sync_report is None:
            return
        if success:
            if not self._full_sync_report.get("failed_operations"):
                self._full_sync_report["status"] = "success"
                self._full_sync_report["partial_target_state"] = "none"
        elif self._full_sync_report.get("status") != "failed":
            self._full_sync_report["status"] = "failed"
            self._full_sync_report["partial_target_state"] = (
                "Target preparation or loading was incomplete. Ownership intent remains for a safe UUID-verified retry."
            )
        audit_log(
            phase="mongodb_full_target_sync",
            status=self._full_sync_report["status"],
            details=self._full_sync_report,
        )

    def finish_ownership(self, *, uncertain: bool = False) -> None:
        if self._ownership_started and self._ownership_run_id:
            try:
                provenance.release_lock(self, self._ownership_run_id, uncertain=uncertain)
            except Exception as exc:  # noqa: BLE001 - leave the durable lock in place on uncertainty
                # A still-active durable lock blocks later runs, which is safer
                # than guessing whether a failed release took effect.
                audit_log(
                    phase="mongodb_ownership_lock_release",
                    status="failed",
                    details={"error_type": type(exc).__name__},
                )
            self._ownership_started = False

    def discover_inventory(self, require_indexes=None):
        self._created.clear()
        self._inventory = None
        self._inventory = discover(self._db, self._config, "target", require_indexes)
        return self._inventory

    def get_capabilities(self) -> dict[str, dict[str, Any]]:
        return capabilities("target")

    def upsert_batch(
        self, object_name: str, rows: Iterator[dict[str, Any]], schema: Schema | None = None
    ) -> UpsertResult:
        items = self._inventory if self._inventory is not None else self.discover_inventory()
        with operation(self._config, "target", "Data load", "bulk_write", object_name):
            require_copy_support(object_name, items.get(object_name))
            allowed_states = {provenance.ACTIVE}
            if self._full_sync_report is not None and self._ownership_started:
                allowed_states.add(provenance.PENDING_LOAD)
            provenance.verify_active(self, object_name, allowed_states=allowed_states)
            metadata = self._metadata_plan.get(object_name, {})
            result = upsert_collection_batch(
                self._db,
                object_name,
                rows,
                self._config,
                bypass_document_validation=bool(metadata.get("bypass_document_validation")),
            )
            if result.uncertain_count:
                self.target_modifications = "POSSIBLE (bulk write outcome uncertain)"
            elif result.success_count or result.failure_count:
                self.target_modifications = "CONFIRMED"
            return result

    def get_object_count(self, object_name: str, schema_name: str | None = None) -> int:
        with operation(self._config, "target", "Validation", "count_documents", object_name):
            items = self._inventory if self._inventory is not None else self.discover_inventory()
            require_copy_support(object_name, items.get(object_name))
            provenance.verify_active(self, object_name)
            return get_collection_count(self._db, object_name)

    def delete(
        self, object_name: str, document: dict[str, Any], schema: Schema | None = None
    ) -> None:
        with operation(
            self._config,
            "target",
            "Ownership protection",
            "delete document",
            object_name,
            peer_database=getattr(self, "_ownership_source", None)
            and self._ownership_source._config.get("database"),
        ):
            items = self._inventory if self._inventory is not None else self.discover_inventory()
            require_copy_support(object_name, items.get(object_name))
            provenance.verify_active(self, object_name)
            delete_collection_document(self._db, object_name, document, schema)

    def export_full(
        self, object_name: str, schema_name: str | None = None
    ) -> Iterator[dict[str, Any]]:
        with operation(self._config, "target", "Validation", "find/getMore", object_name):
            items = self._inventory if self._inventory is not None else self.discover_inventory()
            require_copy_support(object_name, items.get(object_name))
            provenance.verify_active(self, object_name)
            yield from export_collection(self._db, object_name)

    def validate_mongodb_full(self, source) -> dict[str, Any]:
        """Compare every source collection and its BSON contents after FULL sync."""
        from core.connectors.mongodb.objects.validation import compare_collections

        self._verify_registered_identity()

        source_inventory = source.discover_inventory()
        target_inventory = self.discover_inventory()
        source_names = {
            name
            for name, item in source_inventory.items()
            if item.kind == "ordinary" and name not in INTERNAL_COLLECTIONS
        }
        target_names = {
            name
            for name, item in target_inventory.items()
            if item.kind == "ordinary" and name not in INTERNAL_COLLECTIONS
        }
        independent_inventory = self._ownership_plan.get("independent_target_inventory", {})
        independent = set(independent_inventory)
        independent_missing = sorted(independent - set(target_inventory))
        independent_changed = sorted(
            name
            for name, expected in independent_inventory.items()
            if name in target_inventory and target_inventory[name].kind != expected.get("kind")
        )
        expected_target = source_names | independent
        result: dict[str, Any] = {
            "status": "running",
            "method": "bounded-memory sorted _id merge with raw BSON SHA-256 comparison",
            "source_collection_count": len(source_names),
            "target_collection_count": len(target_names),
            "collection_inventory_matches": (
                source_names <= target_names and not independent_missing and not independent_changed
            ),
            "independent_target_collections_preserved": sorted(independent & target_names),
            "independent_target_objects_preserved": sorted(
                independent - set(independent_missing) - set(independent_changed)
            ),
            "independent_target_objects_missing": independent_missing,
            "independent_target_object_kinds_changed": independent_changed,
            "collections": {},
            "mismatches": [],
        }
        if not source_names <= target_names:
            result["mismatches"].append(
                {
                    "kind": "missing_source_collection",
                    "collections": sorted(source_names - target_names),
                }
            )
        if independent_missing:
            result["mismatches"].append(
                {
                    "kind": "missing_independent_target_object",
                    "objects": independent_missing,
                }
            )
        if independent_changed:
            result["mismatches"].append(
                {
                    "kind": "changed_independent_target_object_kind",
                    "objects": [
                        {
                            "name": name,
                            "expected_kind": independent_inventory[name].get("kind"),
                            "actual_kind": target_inventory[name].kind,
                        }
                        for name in independent_changed
                    ],
                }
            )
        unexpected = target_names - expected_target
        if unexpected:
            result["mismatches"].append(
                {"kind": "unexpected_target_collection", "collections": sorted(unexpected)}
            )
        for name in sorted(source_names & target_names):
            provenance.verify_active(self, name)
            check = compare_collections(source, self, name)
            result["collections"][name] = check
            if check["status"] == "failed":
                result["mismatches"].append({"kind": "document_content", "collection": name})
        ttl_uncertain = any(check.get("ttl_limited") for check in result["collections"].values())
        checks_passed = result["collection_inventory_matches"] and all(
            check["status"] == "success" for check in result["collections"].values()
        )
        result["status"] = (
            "success"
            if checks_passed
            else "uncertain"
            if ttl_uncertain and not result["mismatches"]
            else "failed"
        )
        audit_log(
            phase="mongodb_content_validation",
            status=result["status"],
            details={
                "source_collection_count": len(source_names),
                "target_collection_count": len(target_names),
                "collections": {
                    name: {key: value for key, value in check.items() if key != "mismatches"}
                    for name, check in result["collections"].items()
                },
                "mismatches": result["mismatches"],
            },
        )
        return result
