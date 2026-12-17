"""Read-only database catalog. Keep native driver documents out of audit/report payloads."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from core.connectors.mongodb.preflight import CheckFailed, operation

FRAMEWORK_RESERVED_COLLECTION = "_dmt_migration_ownership"
INTERNAL_COLLECTIONS = frozenset({FRAMEWORK_RESERVED_COLLECTION, "_dmt_migration_identity"})


def collection_name(value: str) -> str:
    # PyMongo handles server-specific namespace rules. Never SQL-quote or normalize.
    if not isinstance(value, str) or not value or "\x00" in value:
        raise CheckFailed("Expected a non-empty MongoDB collection name without NUL")
    return value


@dataclass
class IndexMetadata:
    definition: dict[str, Any]

    @property
    def keys(self):
        return tuple(self.definition["key"].items())

    @property
    def default_id(self):
        return self.definition["name"] == "_id_" and self.keys == (("_id", 1),)

    @property
    def server_metadata(self):
        return {k: v for k, v in self.definition.items() if k in {"ns", "v", "buildUUID"}}

    @property
    def options(self):
        return {
            k: v
            for k, v in self.definition.items()
            if k not in {"name", "key", "ns", "v", "buildUUID"}
        }


@dataclass
class CollectionMetadata:
    # Includes info.uuid/readOnly, idIndex, options and future server fields verbatim.
    definition: dict[str, Any]
    kind: str
    indexes: dict[str, IndexMetadata] = field(default_factory=dict)
    dependencies: tuple[str, ...] = ()

    @property
    def options(self):
        return self.definition["options"]

    @property
    def blockers(self) -> list[str]:
        if self.kind == "system":
            return []
        reasons = []
        if self.kind != "ordinary":
            reasons.append(f"Only ordinary collections can be copied (discovered {self.kind})")
        if self.definition["info"]["readOnly"]:
            reasons.append("read-only object")
        return reasons


def require_copy_support(name: str, item: CollectionMetadata | None) -> None:
    collection_name(name)
    if name in INTERNAL_COLLECTIONS:
        raise CheckFailed(
            "The framework ownership collection is reserved metadata, not application data."
        )
    if name.startswith("system."):
        raise CheckFailed("System namespaces are outside the application migration scope.")
    if item is not None and item.blockers:
        raise CheckFailed(". ".join(item.blockers))


def _pipeline_dependencies(pipeline):
    # Walk only documented pipeline positions. A $literal can contain stage-shaped data.
    if not isinstance(pipeline, list):
        raise CheckFailed("Incomplete view metadata: expected a pipeline array.")
    for stage in pipeline:
        if not isinstance(stage, dict) or len(stage) != 1:
            raise CheckFailed("Incomplete view metadata: invalid pipeline stage.")
        operator, spec = next(iter(stage.items()))
        if operator in ("$lookup", "$graphLookup", "$unionWith"):
            if operator == "$unionWith" and isinstance(spec, str):
                yield spec
            elif isinstance(spec, dict):
                name = spec.get("coll" if operator == "$unionWith" else "from")
                if isinstance(name, str):
                    yield name
                if "pipeline" in spec:
                    yield from _pipeline_dependencies(spec["pipeline"])
        elif operator == "$facet" and isinstance(spec, dict):
            for branch in spec.values():
                yield from _pipeline_dependencies(branch)


def _describe(name, row):
    kind, options, info = row.get("type"), row.get("options"), row.get("info")
    if (
        not isinstance(kind, str)
        or not kind
        or not isinstance(options, dict)
        or not isinstance(info, dict)
        or type(info.get("readOnly")) is not bool
    ):
        raise CheckFailed(
            "Incomplete listCollections record: expected type, options and info.readOnly."
        )
    if name.startswith("system."):
        return CollectionMetadata(row, "system")
    if kind == "view":
        base, pipeline = options.get("viewOn"), options.get("pipeline")
        if not isinstance(base, str) or not base or not isinstance(pipeline, list):
            raise CheckFailed("Incomplete view metadata: expected viewOn and pipeline.")
        deps = tuple(dict.fromkeys((base, *_pipeline_dependencies(pipeline))))
        return CollectionMetadata(row, "view", dependencies=deps)
    if kind == "timeseries" or "timeseries" in options:
        return CollectionMetadata(row, "time-series")
    if kind != "collection":
        return CollectionMetadata(row, f"unknown type {kind}")
    if options.get("capped"):
        return CollectionMetadata(row, "capped")
    if "clusteredIndex" in options:
        return CollectionMetadata(row, "clustered")
    if "encryptedFields" in options:
        return CollectionMetadata(row, "encrypted")
    if options.keys() - {
        "validator",
        "validationLevel",
        "validationAction",
        "collation",
        "indexOptionDefaults",
    }:
        return CollectionMetadata(row, "unsupported options")
    return CollectionMetadata(row, "ordinary")


def _indexes(rows, item):
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]:
            raise CheckFailed("Incomplete listIndexes record: missing index name.")
        if not isinstance(row.get("key"), dict) or not row["key"]:
            raise CheckFailed("Incomplete listIndexes record: missing ordered index keys.")
        name = row["name"]
        if name in item.indexes:
            raise CheckFailed("Inconsistent inventory: duplicate index name.")
        item.indexes[name] = IndexMetadata(row)
    if item.kind == "ordinary" and not any(index.default_id for index in item.indexes.values()):
        raise CheckFailed("Incomplete ordinary collection inventory: default _id index missing.")
    if "idIndex" in item.definition:
        expected = item.definition["idIndex"]
        if not isinstance(expected, dict) or not isinstance(expected.get("key"), dict):
            raise CheckFailed("Incomplete listCollections idIndex.")
        found = item.indexes.get(expected.get("name"))
        if (
            found is None
            or found.keys != tuple(expected["key"].items())
            or any(
                k not in found.definition
                or not _id_index_metadata_matches(k, found.definition[k], value)
                for k, value in expected.items()
                if k not in {"v", "ns", "buildUUID"}
            )
        ):
            raise CheckFailed("Inconsistent idIndex between listCollections and listIndexes.")


def _id_index_metadata_matches(key, actual, expected):
    if key != "collation":
        return actual == expected
    if not isinstance(actual, Mapping) or not isinstance(expected, Mapping):
        return actual == expected
    defaults = {
        "caseLevel": False,
        "caseFirst": "off",
        "strength": 3,
        "numericOrdering": False,
        "alternate": "non-ignorable",
        "maxVariable": "punct",
        "normalization": False,
        "backwards": False,
    }

    def signature(value):
        if value.get("locale") == "simple":
            return None
        result = {k: v for k, v in value.items() if k != "version"}
        for name, default in defaults.items():
            if result.get(name, default) == default:
                result.pop(name, None)
        return result

    return signature(actual) == signature(expected)


def _classify_gridfs(items):
    # Both bucket members and both canonical index shapes are required.
    for name, chunks in items.items():
        if not name.endswith(".chunks") or chunks.kind != "ordinary":
            continue
        files = items.get(name.removesuffix(".chunks") + ".files")
        if files is None or files.kind != "ordinary":
            continue
        if any(
            i.keys == (("files_id", 1), ("n", 1)) and i.options.get("unique") is True
            for i in chunks.indexes.values()
        ) and any(i.keys == (("filename", 1), ("uploadDate", 1)) for i in files.indexes.values()):
            chunks.kind = files.kind = "GridFS"


def discover(db, config, role, require_indexes: Callable[[str], None] | None = None):
    items: dict[str, CollectionMetadata] = {}
    with operation(config, role, "Discovery preflight", "listCollections", preflight=True):
        for row in db.list_collections():
            if not isinstance(row, dict):
                raise CheckFailed("Incomplete listCollections record.")
            name = collection_name(row.get("name"))
            with operation(
                config, role, "Discovery preflight", "listCollections", name, preflight=True
            ):
                if name in items:
                    raise CheckFailed("Inconsistent inventory: duplicate collection name.")
                items[name] = _describe(name, row)
    for name, item in items.items():
        if item.kind == "system" or item.definition["type"] not in {"collection", "timeseries"}:
            continue
        with operation(config, role, "Discovery preflight", "listIndexes", name, preflight=True):
            if require_indexes is not None:
                require_indexes(name)
            _indexes(db[name].list_indexes(), item)
    _classify_gridfs(items)
    return items


def summary(items):
    """Report names and counts only. Pipelines, filters and validators may contain literals."""
    return {
        name: {"kind": item.kind, "indexes": len(item.indexes), "copy_blockers": item.blockers}
        for name, item in items.items()
        if name not in INTERNAL_COLLECTIONS
    }
