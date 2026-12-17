"""MongoDB-native view definitions, dependency resolution, and safe sync planning."""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from typing import Any

from bson import BSON
from bson.errors import BSONError

from core.connectors.mongodb.objects.catalog import INTERNAL_COLLECTIONS, collection_name
from core.connectors.mongodb.preflight import CheckFailed


def normalized_collation(value):
    if not value or value == {"locale": "simple"}:
        return None
    return value


def view_definition(item) -> dict[str, Any]:
    name = item.definition.get("name")
    options = item.options
    view_on, pipeline = options.get("viewOn"), options.get("pipeline")
    if not isinstance(name, str) or not name:
        raise CheckFailed("Incomplete MongoDB view metadata: missing name.")
    collection_name(name)
    if not isinstance(view_on, str) or not view_on:
        raise CheckFailed(f"View {name!r} has an invalid viewOn reference.")
    collection_name(view_on)
    if not isinstance(pipeline, list):
        raise CheckFailed(f"View {name!r} has an invalid aggregation pipeline.")
    definition = {"viewOn": view_on, "pipeline": deepcopy(pipeline)}
    collation = normalized_collation(options.get("collation"))
    if collation is not None:
        if not isinstance(collation, Mapping):
            raise CheckFailed(f"View {name!r} has an invalid collation definition.")
        definition["collation"] = deepcopy(collation)
    try:
        BSON.encode(definition)
    except (BSONError, TypeError, ValueError, OverflowError):
        raise CheckFailed(
            f"View {name!r} contains pipeline or collation values that cannot be represented as BSON."
        ) from None
    _validate_pipeline(name, pipeline)
    return definition


def _validate_pipeline(view_name, pipeline):
    if not isinstance(pipeline, list):
        raise CheckFailed(f"View {view_name!r} contains an invalid nested pipeline.")
    for stage in pipeline:
        if not isinstance(stage, Mapping) or len(stage) != 1:
            raise CheckFailed(f"View {view_name!r} contains an invalid pipeline stage.")
        operator, spec = next(iter(stage.items()))
        if operator in {"$out", "$merge"}:
            raise CheckFailed(
                f"View {view_name!r} contains unsupported output stage {operator}; "
                "view definitions cannot write aggregation results."
            )
        if operator == "$lookup":
            if not isinstance(spec, Mapping):
                raise CheckFailed(f"View {view_name!r} has an invalid $lookup stage.")
            if "from" in spec:
                _reference(view_name, "$lookup.from", spec["from"])
            elif "pipeline" not in spec:
                raise CheckFailed(f"View {view_name!r} has an unresolved $lookup source.")
            if "pipeline" in spec:
                _validate_pipeline(view_name, spec["pipeline"])
        elif operator == "$graphLookup":
            if not isinstance(spec, Mapping) or "from" not in spec:
                raise CheckFailed(f"View {view_name!r} has an invalid $graphLookup source.")
            _reference(view_name, "$graphLookup.from", spec["from"])
        elif operator == "$unionWith":
            if isinstance(spec, str):
                _reference(view_name, "$unionWith", spec)
            elif isinstance(spec, Mapping) and "coll" in spec:
                _reference(view_name, "$unionWith.coll", spec["coll"])
                if "pipeline" in spec:
                    _validate_pipeline(view_name, spec["pipeline"])
            else:
                raise CheckFailed(f"View {view_name!r} has an unresolved $unionWith source.")
        elif operator == "$facet":
            if not isinstance(spec, Mapping):
                raise CheckFailed(f"View {view_name!r} has an invalid $facet stage.")
            for branch in spec.values():
                _validate_pipeline(view_name, branch)


def _reference(view_name, location, value):
    if not isinstance(value, str) or not value:
        raise CheckFailed(
            f"View {view_name!r} has an unsupported or unresolved reference at {location}."
        )
    try:
        collection_name(value)
    except CheckFailed:
        raise CheckFailed(
            f"View {view_name!r} has an unsupported or unresolved reference at {location}."
        ) from None


def _pipeline_dependencies(pipeline):
    result = []
    for stage in pipeline:
        operator, spec = next(iter(stage.items()))
        if operator == "$lookup" and isinstance(spec, Mapping):
            if isinstance(spec.get("from"), str):
                result.append(spec["from"])
            if "pipeline" in spec:
                result.extend(_pipeline_dependencies(spec["pipeline"]))
        elif operator == "$graphLookup" and isinstance(spec, Mapping):
            result.append(spec["from"])
        elif operator == "$unionWith":
            if isinstance(spec, str):
                result.append(spec)
            elif isinstance(spec, Mapping):
                result.append(spec["coll"])
                if "pipeline" in spec:
                    result.extend(_pipeline_dependencies(spec["pipeline"]))
        elif operator == "$facet" and isinstance(spec, Mapping):
            for branch in spec.values():
                result.extend(_pipeline_dependencies(branch))
    return result


def _signature(definition):
    value = {
        "viewOn": definition["viewOn"],
        "pipeline": definition["pipeline"],
    }
    collation = normalized_collation(definition.get("collation"))
    if collation is not None:
        value["collation"] = {key: collation[key] for key in sorted(collation)}
    return BSON.encode(value)


def definitions_match(left, right):
    return _signature(left) == _signature(right)


def validate_target_version(source_version, target_version):
    """Require target version evidence at least as new as SOURCE for native pipelines."""

    def version_tuple(value):
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", str(value))
        return tuple(int(part) for part in match.groups()) if match else None

    source = version_tuple(source_version)
    target = version_tuple(target_version)
    if source is None or target is None or target < source:
        raise CheckFailed(
            "MongoDB view pipeline compatibility cannot be established because TARGET version is older "
            "than SOURCE or either version is unavailable. Verify compatible MongoDB versions before FULL; "
            "no application collection data was cleared."
        )


def plan_views(source_inventory, target_inventory, view_ledger, collection_plan):
    """Resolve all view references and ownership before any target application write."""
    source_views = {
        name: view_definition(item)
        for name, item in source_inventory.items()
        if item.kind == "view"
    }
    target_views = {
        name: view_definition(item)
        for name, item in target_inventory.items()
        if item.kind == "view"
    }
    target_objects = {
        name: item for name, item in target_inventory.items() if item.kind != "system"
    }
    ledger = view_ledger.get("managed_views", {}) if isinstance(view_ledger, Mapping) else {}
    if not isinstance(ledger, Mapping):
        raise CheckFailed(
            "MongoDB managed-view ownership history is malformed; refusing reconciliation."
        )
    for name, entry in ledger.items():
        if not isinstance(name, str) or not isinstance(entry, Mapping):
            raise CheckFailed("MongoDB managed-view ownership history contains a malformed entry.")
        collection_name(name)
        state = entry.get("state")
        if state not in {"ACTIVE", "PENDING_CREATE", "PENDING_UPDATE", "PENDING_DROP", "REMOVED"}:
            raise CheckFailed(f"Managed view {name!r} has an unsupported ownership state.")
        if not isinstance(entry.get("run_id"), str) or not entry.get("run_id"):
            raise CheckFailed(f"Managed view {name!r} has no migration history identifier.")
        if not isinstance(entry.get("updated_at"), datetime):
            raise CheckFailed(f"Managed view {name!r} has malformed ownership history.")
        try:
            recorded = entry.get("definition")
            if (
                not isinstance(recorded, Mapping)
                or not isinstance(recorded.get("viewOn"), str)
                or not isinstance(recorded.get("pipeline"), list)
            ):
                raise TypeError
            _validate_pipeline(name, recorded["pipeline"])
            BSON.encode(recorded)
            if state == "PENDING_UPDATE":
                desired_pending = entry.get("desired")
                if not isinstance(desired_pending, Mapping):
                    raise ValueError
                _validate_pipeline(name, desired_pending.get("pipeline"))
                BSON.encode(desired_pending)
        except (BSONError, TypeError, ValueError, KeyError):
            raise CheckFailed(f"Managed view {name!r} has malformed definition history.") from None

    dependencies = {}
    for name, definition in source_views.items():
        deps = [definition["viewOn"], *_pipeline_dependencies(definition["pipeline"])]
        dependencies[name] = tuple(dict.fromkeys(deps))
        for dependency in dependencies[name]:
            if dependency in INTERNAL_COLLECTIONS:
                raise CheckFailed("Views cannot reference framework-reserved internal metadata.")
            item = source_inventory.get(dependency)
            if item is None or item.kind not in {"ordinary", "view"}:
                raise CheckFailed(
                    f"View {name!r} references missing or unsupported source object {dependency!r}."
                )
        base = source_inventory[definition["viewOn"]]
        if base.kind == "view" and normalized_collation(
            definition.get("collation")
        ) != normalized_collation(view_definition(base).get("collation")):
            raise CheckFailed(
                f"View {name!r} has a collation incompatible with its source view {definition['viewOn']!r}."
            )
        for dependency in dependencies[name]:
            dep_item = source_inventory[dependency]
            if dep_item.kind == "view" and normalized_collation(
                definition.get("collation")
            ) != normalized_collation(view_definition(dep_item).get("collation")):
                raise CheckFailed(
                    f"View {name!r} combines views with incompatible collations through {dependency!r}."
                )

    order, visiting, visited = [], set(), set()

    def visit(name):
        if name in visiting:
            raise CheckFailed(f"MongoDB view dependency cycle includes {name!r}.")
        if name in visited:
            return
        visiting.add(name)
        for dependency in dependencies[name]:
            if dependency in source_views:
                visit(dependency)
        visiting.remove(name)
        visited.add(name)
        order.append(name)

    for name in sorted(source_views):
        visit(name)

    source_collection_names = {
        name for name, item in source_inventory.items() if item.kind == "ordinary"
    }
    for name in source_views:
        if name in source_collection_names:
            raise CheckFailed(f"Source namespace {name!r} is both a collection and a view.")

    actions = {}
    desired_names = set(source_views)
    removed_names = set()
    for name, desired in source_views.items():
        target_item = target_objects.get(name)
        live = target_views.get(name)
        prior = ledger.get(name)
        if target_item is not None and target_item.kind != "view":
            raise CheckFailed(
                f"View/collection name conflict for {name!r}; automatic replacement is blocked."
            )
        if prior is None:
            if live is not None:
                raise CheckFailed(
                    f"Untracked target view {name!r} conflicts with SOURCE; existing views are never adopted."
                )
            actions[name] = {"action": "create", "desired": desired}
            continue
        if not isinstance(prior, Mapping) or prior.get("state") not in {
            "ACTIVE",
            "PENDING_CREATE",
            "PENDING_UPDATE",
            "PENDING_DROP",
            "REMOVED",
        }:
            raise CheckFailed(
                f"Managed view {name!r} has malformed or ambiguous ownership history."
            )
        state = prior["state"]
        previous = prior.get("definition")
        if state == "REMOVED":
            if live is not None:
                raise CheckFailed(
                    f"Previously removed view {name!r} reappeared without new ownership intent."
                )
            actions[name] = {"action": "create", "desired": desired}
        elif state == "PENDING_CREATE":
            if live is not None:
                raise CheckFailed(
                    f"View {name!r} exists with interrupted creation state; ownership is ambiguous."
                )
            actions[name] = {"action": "create", "desired": desired}
        elif state == "PENDING_UPDATE":
            desired_pending = prior.get("desired")
            if live is None:
                actions[name] = {"action": "update", "previous": previous, "desired": desired}
            elif definitions_match(live, desired_pending):
                if definitions_match(desired_pending, desired):
                    actions[name] = {"action": "finalize_update", "desired": desired}
                else:
                    actions[name] = {
                        "action": "update",
                        "previous": desired_pending,
                        "desired": desired,
                    }
            elif definitions_match(live, previous):
                actions[name] = {"action": "update", "previous": previous, "desired": desired}
            else:
                raise CheckFailed(
                    f"View {name!r} changed during an interrupted update; refusing overwrite."
                )
        elif state == "PENDING_DROP":
            if live is None:
                actions[name] = {"action": "create", "desired": desired}
            elif previous is not None and definitions_match(live, previous):
                if definitions_match(live, desired):
                    actions[name] = {"action": "unchanged", "desired": desired}
                else:
                    actions[name] = {"action": "update", "previous": live, "desired": desired}
            else:
                raise CheckFailed(
                    f"View {name!r} changed during an interrupted removal; refusing drop."
                )
        else:  # ACTIVE
            if previous is None:
                raise CheckFailed(f"Managed view {name!r} has no verified definition history.")
            if live is None:
                actions[name] = {"action": "create", "desired": desired}
            elif not definitions_match(live, previous):
                raise CheckFailed(
                    f"Managed view {name!r} no longer matches its recorded definition; "
                    "an independent replacement cannot be ruled out."
                )
            elif definitions_match(live, desired):
                actions[name] = {"action": "unchanged", "desired": desired}
            else:
                actions[name] = {"action": "update", "previous": previous, "desired": desired}

    for name, prior in ledger.items():
        if name in desired_names:
            continue
        if not isinstance(prior, Mapping) or prior.get("state") not in {
            "ACTIVE",
            "PENDING_DROP",
            "REMOVED",
        }:
            raise CheckFailed(f"Removed managed view {name!r} has ambiguous ownership history.")
        state = prior["state"]
        previous = prior.get("definition")
        live = target_views.get(name)
        if state == "REMOVED":
            if live is not None:
                raise CheckFailed(f"Previously removed view {name!r} reappeared; refusing removal.")
            continue
        if live is None:
            actions[name] = {"action": "finalize_remove", "previous": previous}
        elif previous is not None and definitions_match(live, previous):
            actions[name] = {"action": "remove", "previous": previous}
            removed_names.add(name)
        else:
            raise CheckFailed(
                f"Obsolete managed view {name!r} no longer matches its recorded definition; "
                "an independent replacement cannot be ruled out."
            )

    collection_removals = {
        name for name, action in collection_plan.items() if action == "remove_obsolete"
    }
    view_updates = {name for name, action in actions.items() if action["action"] == "update"}
    destructive_names = removed_names | collection_removals | view_updates
    for name, definition in target_views.items():
        action = actions.get(name, {}).get("action")
        if action in {"remove", "finalize_remove"}:
            continue
        if name in source_views:
            # Source-managed dependents are synchronized against the same source
            # dependency graph; only target-owned dependents need protection.
            continue
        refs = {definition["viewOn"], *_pipeline_dependencies(definition["pipeline"])}
        affected = sorted(refs & destructive_names)
        if affected:
            ownership = "managed" if name in ledger else "independent"
            raise CheckFailed(
                f"{ownership.capitalize()} target view {name!r} depends on managed object(s) planned for "
                "removal or update: "
                + ", ".join(affected)
                + ". Remove or safely update the dependent view first; no collection data was cleared."
            )

    for name, action in actions.items():
        if action["action"] == "remove":
            continue
        live_item = target_objects.get(name)
        if live_item is not None and live_item.kind != "view":
            raise CheckFailed(f"Target namespace {name!r} conflicts with a source view.")

    return {
        "source_views": source_views,
        "target_views": target_views,
        "dependencies": dependencies,
        "order": order,
        "actions": actions,
        "removals_order": _removal_order(target_views, actions),
        "target_only_preserved": sorted(
            name for name in target_views if name not in ledger and name not in source_views
        ),
    }


def _removal_order(target_views, actions):
    removing = {name for name, action in actions.items() if action["action"] == "remove"}
    deps = {}
    for name in removing:
        definition = target_views.get(name)
        if definition is None:
            continue
        deps[name] = {
            definition["viewOn"],
            *_pipeline_dependencies(definition["pipeline"]),
        } & removing
    result, visited = [], set()

    def visit(name):
        if name in visited:
            return
        visited.add(name)
        for dependency in sorted(deps.get(name, ())):
            visit(dependency)
        result.append(name)

    for name in sorted(removing):
        visit(name)
    return list(reversed(result))


def metadata_validation(source_definition, target_definition, source_name=None, target_name=None):
    name_matches = source_name is None or target_name is None or source_name == target_name
    pipeline_matches = BSON.encode({"pipeline": source_definition["pipeline"]}) == BSON.encode(
        {"pipeline": target_definition["pipeline"]}
    )
    collation_matches = normalized_collation(
        source_definition.get("collation")
    ) == normalized_collation(target_definition.get("collation"))
    return {
        "status": "success"
        if name_matches and definitions_match(source_definition, target_definition)
        else "failed",
        "name_matches": name_matches,
        "viewOn_matches": source_definition["viewOn"] == target_definition["viewOn"],
        "pipeline_matches": pipeline_matches,
        "collation_matches": collation_matches,
        "dependency_availability": "validated from source catalog and target operation order",
        "query_result_validation": "not performed; metadata-only",
    }
