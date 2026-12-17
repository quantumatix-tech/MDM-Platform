from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from core.audit_logger import audit_log
from core.connectors.base import Schema, SourceConnector
from core.connectors.mongodb._models import close_client, connect_database
from core.connectors.mongodb.objects.catalog import (
    INTERNAL_COLLECTIONS,
    CollectionMetadata,
    discover,
    require_copy_support,
)
from core.connectors.mongodb.objects.collection import (
    export_collection,
    get_collection_count,
)
from core.connectors.mongodb.objects.views import view_definition
from core.connectors.mongodb.preflight import CheckFailed, capabilities, operation


class MongoSourceConnector(SourceConnector):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config
        self._client: Any = None
        self._db: Any = None
        self._inventory = None
        self._batch_size = 1000

    def connect(self) -> None:
        self.close()
        self._client, self._db = connect_database(self._config, "source")
        audit_log(
            phase="connect", status="success", details={"engine": "mongodb", "role": "source"}
        )

    def close(self) -> None:
        self._inventory = None
        client = self._client
        self._client = self._db = None
        close_client(client, "source")

    def list_objects(self) -> list[str]:
        items = self._inventory if self._inventory is not None else self.discover_inventory()
        return [
            name
            for name, item in items.items()
            if item.kind == "ordinary" and name not in INTERNAL_COLLECTIONS
        ]

    def list_views(self) -> dict[str, dict[str, Any]]:
        """Return native view definitions from the read-only discovered catalog."""
        items = self._inventory if self._inventory is not None else self.discover_inventory()
        return {name: view_definition(item) for name, item in items.items() if item.kind == "view"}

    def discover_inventory(self, require_indexes=None):
        self._inventory = None
        self._inventory = discover(self._db, self._config, "source", require_indexes)
        return self._inventory

    def get_capabilities(self) -> dict[str, dict[str, Any]]:
        return capabilities("source")

    def configure_batch_size(self, batch_size: int) -> None:
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("MongoDB cursor batch size must be a positive integer.")
        self._batch_size = batch_size

    def get_object_count(self, object_name: str, schema_name: str | None = None) -> int:
        with operation(self._config, "source", "Count", "count_documents", object_name):
            return get_collection_count(self._db, object_name)

    def export_full(
        self, object_name: str, schema_name: str | None = None
    ) -> Iterator[dict[str, Any]]:
        item = self._ordinary_collection(object_name)
        with operation(self._config, "source", "Export", "find/getMore", object_name):
            require_copy_support(object_name, item)
            yield from export_collection(
                self._db, object_name, batch_size=self._batch_size, config=self._config
            )

    def _ordinary_collection(self, object_name: str) -> CollectionMetadata:
        items = self._inventory if self._inventory is not None else self.discover_inventory()
        with operation(
            self._config, "source", "Discovery", "Inspect collection", object_name, preflight=True
        ):
            item = items.get(object_name)
            if item is None:
                raise CheckFailed("Collection is absent from the discovered database inventory.")
            if item.kind != "ordinary":
                raise CheckFailed("Only ordinary collections support document copy.")
            return item

    def get_schema(self, object_name: str) -> Schema:
        self._ordinary_collection(object_name)
        # The shared FULL interface needs an object name and key, not a column projection.
        return Schema(name=object_name, schema_name=self._config["database"], primary_key=["_id"])
