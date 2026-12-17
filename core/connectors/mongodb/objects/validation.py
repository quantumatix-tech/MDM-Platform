"""Bounded-memory, BSON-aware verification for MongoDB FULL migrations."""

from __future__ import annotations

import hashlib
from typing import Any

from bson import BSON
from bson.codec_options import CodecOptions, UuidRepresentation
from bson.raw_bson import RawBSONDocument

from core.connectors.mongodb.preflight import operation


def _digest(raw_document: Any) -> bytes:
    raw = raw_document.raw if hasattr(raw_document, "raw") else BSON.encode(raw_document)
    return hashlib.sha256(raw).digest()


def compare_collections(source, target, name: str) -> dict[str, Any]:
    """Compare the _id keyed BSON content without retaining collection contents.

    Comparison uses each endpoint's canonical BSON encoding. It is exact for BSON
    values and types while ignoring only storage-level wire differences removed
    by PyMongo decoding/re-encoding. Application writes must be paused so the two
    scans observe a stable migration snapshot. TTL collections are explicitly
    uncertain because expiration can occur independently during either scan.
    """
    codec = CodecOptions(
        document_class=RawBSONDocument, uuid_representation=UuidRepresentation.UNSPECIFIED
    )
    source_collection = source._db.get_collection(name, codec_options=codec)
    target_collection = target._db.get_collection(name, codec_options=codec)
    ttl_present = bool(target._metadata_plan.get(name, {}).get("ttl_present"))
    result: dict[str, Any] = {
        "collection": name,
        "status": "uncertain" if ttl_present else "running",
        "source_documents_read": 0,
        "target_documents_read": 0,
        "source_unique_documents": 0,
        "target_unique_documents": 0,
        "matched": 0,
        "missing": 0,
        "extra": 0,
        "mismatched": 0,
        "bson_types_and_values_compared": True,
        "ttl_limited": ttl_present,
        "mismatches": [],
    }

    def id_key(document):
        return BSON.encode({"_id": document["_id"]})

    def batches(cursor, size, *, config, role, operation_name, peer_database):
        chunk = []
        with operation(
            config,
            role,
            "Content validation",
            operation_name,
            name,
            peer_database=peer_database,
        ):
            try:
                for document in cursor:
                    chunk.append(document)
                    if len(chunk) == size:
                        yield chunk
                        chunk = []
                if chunk:
                    yield chunk
            finally:
                cursor.close()

    def scan_cursor(endpoint, collection, role, operation_name, peer_database):
        with operation(
            endpoint._config,
            role,
            "Content validation",
            operation_name,
            name,
            peer_database=peer_database,
        ):
            return collection.find().batch_size(source._batch_size)

    for source_batch in batches(
        scan_cursor(
            source,
            source_collection,
            "source",
            "find/getMore BSON validation scan",
            target._config.get("database"),
        ),
        source._batch_size,
        config=source._config,
        role="source",
        operation_name="find/getMore BSON validation scan",
        peer_database=target._config.get("database"),
    ):
        result["source_documents_read"] += len(source_batch)
        result["source_unique_documents"] += len(source_batch)
        with operation(
            target._config,
            "target",
            "Content validation",
            "find target documents by source _id batch",
            name,
            peer_database=source._config.get("database"),
        ):
            target_batch = list(
                target_collection.find({"_id": {"$in": [doc["_id"] for doc in source_batch]}})
            )
        result["target_documents_read"] += len(target_batch)
        target_by_id = {id_key(doc): doc for doc in target_batch}
        for source_doc in source_batch:
            key = id_key(source_doc)
            target_doc = target_by_id.get(key)
            if target_doc is None:
                target_doc = next(
                    (doc for doc in target_batch if doc["_id"] == source_doc["_id"]),
                    None,
                )
            if target_doc is None:
                result["missing"] += 1
            elif _digest(source_doc) == _digest(target_doc):
                result["matched"] += 1
            else:
                result["mismatched"] += 1
                if len(result["mismatches"]) < 10:
                    result["mismatches"].append({"id_digest": hashlib.sha256(key).hexdigest()})

    for target_batch in batches(
        scan_cursor(
            target,
            target_collection,
            "target",
            "find/getMore BSON validation scan",
            source._config.get("database"),
        ),
        source._batch_size,
        config=target._config,
        role="target",
        operation_name="find/getMore BSON validation scan",
        peer_database=source._config.get("database"),
    ):
        result["target_unique_documents"] += len(target_batch)
        with operation(
            source._config,
            "source",
            "Content validation",
            "find source documents by target _id batch",
            name,
            peer_database=target._config.get("database"),
        ):
            source_batch = list(
                source_collection.find({"_id": {"$in": [doc["_id"] for doc in target_batch]}})
            )
        result["source_documents_read"] += len(source_batch)
        result["target_documents_read"] += len(target_batch)
        result["extra"] += sum(
            not any(source_doc["_id"] == target_doc["_id"] for source_doc in source_batch)
            for target_doc in target_batch
        )

    if ttl_present:
        result["status"] = "uncertain"
        result["reason"] = (
            "TTL expiration may change membership during validation; document equality is not asserted."
        )
    else:
        result["status"] = (
            "success"
            if not (result["missing"] or result["extra"] or result["mismatched"])
            else "failed"
        )
    return result
