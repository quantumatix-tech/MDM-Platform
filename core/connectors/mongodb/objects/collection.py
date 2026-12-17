from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from bson import BSON
from bson.codec_options import CodecOptions, UuidRepresentation
from bson.raw_bson import RawBSONDocument
from pymongo.errors import BulkWriteError

from core.audit_logger import audit_log
from core.connectors.base import Schema, UpsertResult
from core.connectors.mongodb.objects.catalog import collection_name
from core.connectors.mongodb.preflight import MongoMigrationError, operation

RAW_BSON_CODEC_OPTIONS = CodecOptions(
    document_class=RawBSONDocument,
    uuid_representation=UuidRepresentation.UNSPECIFIED,
)


def get_collection_count(db: Any, object_name: str) -> int:
    collection_name(object_name)
    return db[object_name].count_documents({})


def export_collection(
    db: Any, object_name: str, *, batch_size: int = 1000, config: dict[str, Any] | None = None
) -> Iterator[Any]:
    collection_name(object_name)
    cursor = None
    try:
        with operation(config or {}, "source", "Export", "find/getMore", object_name):
            cursor = (
                db.get_collection(object_name, codec_options=RAW_BSON_CODEC_OPTIONS)
                .find()
                .batch_size(batch_size)
            )
            for document in cursor:
                if not isinstance(document, RawBSONDocument):
                    raise TypeError("MongoDB source cursor did not return raw BSON documents.")
                yield document
    finally:
        if cursor is not None:
            with operation(config or {}, "source", "Export cleanup", "killCursors", object_name):
                cursor.close()


def create_collection(db: Any, schema: Schema) -> None:
    collection_name(schema.name)
    db.create_collection(schema.name, check_exists=False)
    audit_log(phase="create_collection", status="created", details={"collection": schema.name})


def upsert_collection_batch(
    db: Any,
    object_name: str,
    rows: Iterator[Any],
    config: dict[str, Any],
    *,
    bypass_document_validation: bool = False,
) -> UpsertResult:
    collection_name(object_name)
    result = UpsertResult()
    batch = list(rows)
    if not batch:
        return result

    from pymongo import ReplaceOne

    operations = []
    for row in batch:
        if not isinstance(row, (dict, RawBSONDocument)):
            raise TypeError("MongoDB documents must remain BSON documents or native mappings.")
        if "_id" not in row:
            raise ValueError(
                "MongoDB source document is missing its required _id; refusing to generate one."
            )
        # Validate before sending any operation so local encoding failures cannot
        # be mistaken for an ambiguous network outcome.
        BSON.encode(row)
        operations.append(ReplaceOne({"_id": row["_id"]}, row, upsert=True))
    try:
        bulk_error = None
        with operation(config, "target", "Data load", "bulk_write", object_name):
            try:
                write_result = db[object_name].bulk_write(
                    operations,
                    ordered=False,
                    **({"bypass_document_validation": True} if bypass_document_validation else {}),
                )
            except BulkWriteError as exc:
                bulk_error = exc
        if bulk_error is not None:
            exc = bulk_error
            details = exc.details if isinstance(exc.details, dict) else {}
            errors = details.get("writeErrors", [])
            write_concern_errors = details.get("writeConcernErrors", [])
            result.success_count = int(details.get("nMatched", 0)) + int(
                details.get("nUpserted", 0)
            )
            result.failure_count = len(errors)
            if write_concern_errors:
                result.uncertain_count = max(len(batch) - result.failure_count, 0)
                result.success_count = 0
            codes = sorted(
                {
                    error.get("code")
                    for error in (*errors, *write_concern_errors)
                    if isinstance(error, dict) and isinstance(error.get("code"), int)
                }
            )
            reason = (
                f"MongoDB bulk write reported {result.failure_count} rejected document(s)"
                + (f" with error code(s) {codes}" if codes else "")
                + (
                    f" and {result.uncertain_count} uncertain outcome(s)"
                    if result.uncertain_count
                    else ""
                )
                + (
                    f"; server reported {int(details.get('nMatched', 0)) + int(details.get('nUpserted', 0))} applied before the write concern error"
                    if write_concern_errors
                    else ""
                )
                + ". Document contents were withheld."
            )
            from core.connectors.mongodb._models import connection_error

            result.errors.append(
                str(
                    connection_error(
                        config,
                        "target",
                        "bulk_write",
                        exc,
                        reason=reason,
                        phase="Data load",
                        collection=object_name,
                        modifications="POSSIBLE" if result.uncertain_count else "CONFIRMED",
                    )
                )
            )
        else:
            result.success_count = write_result.upserted_count + write_result.matched_count
        audit_log(
            phase="upsert_batch",
            status="failed" if result.failure_count or result.uncertain_count else "success",
            details={
                "collection": object_name,
                "attempted": len(batch),
                "matched_or_upserted": result.success_count,
                "failed": result.failure_count,
                "uncertain": result.uncertain_count,
            },
        )
    except MongoMigrationError as exc:
        result.uncertain_count = len(batch)
        result.errors.append(str(exc))
        audit_log(
            phase="upsert_batch",
            status="uncertain",
            details={"collection": object_name, "attempted": len(batch), "uncertain": len(batch)},
        )
    return result


def delete_collection_document(
    db: Any, object_name: str, document: dict[str, Any], schema: Schema | None
) -> None:
    collection_name(object_name)
    doc_id = document.get("_id")
    if doc_id is not None:
        db[object_name].delete_one({"_id": doc_id})
    elif schema and schema.primary_key:
        db[object_name].delete_one({pk: document.get(pk) for pk in schema.primary_key})
    audit_log(phase="cdc_delete", status="deleted", details={"collection": object_name})
