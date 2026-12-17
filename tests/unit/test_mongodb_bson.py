"""BSON-level tests for raw native MongoDB document copy."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from bson import (
    BSON,
    Binary,
    Decimal128,
    Int64,
    MaxKey,
    MinKey,
    ObjectId,
    Regex,
    Timestamp,
)
from bson.codec_options import CodecOptions, UuidRepresentation
from bson.raw_bson import RawBSONDocument
from pymongo.errors import BulkWriteError, OperationFailure

from core.connectors.mongodb.objects.collection import (
    RAW_BSON_CODEC_OPTIONS,
    export_collection,
    upsert_collection_batch,
)
from core.connectors.mongodb.preflight import MongoMigrationError


def encoded_document():
    return {
        "_id": ObjectId("656565656565656565656565"),
        "int32": 17,
        "int64": Int64(17),
        "double": 2.5,
        "decimal": Decimal128("12345678901234567890.123456789"),
        "boolean": True,
        "datetime": datetime(2025, 2, 3, 4, 5, 6, 789000, tzinfo=UTC),
        "timestamp": Timestamp(123456, 654321),
        "binary_generic": Binary(b"\x00\x01\xff", 0),
        "binary_custom": Binary(b"custom", 128),
        "uuid_standard": UUID("00112233-4455-6677-8899-aabbccddeeff"),
        "regex": Regex("^café", "im"),
        "minimum": MinKey(),
        "maximum": MaxKey(),
        "nested": {"first": 1, "second": [None, [], {}, {"unicode": "客户 ☕"}]},
        "null": None,
        "empty_array": [],
        "empty_document": {},
    }


class LazyCursor:
    def __init__(self, rows):
        self.rows = iter(rows)
        self.requested_batch_size = None
        self.closed = False
        self.seen = 0

    def batch_size(self, value):
        self.requested_batch_size = value
        return self

    def __iter__(self):
        for row in self.rows:
            self.seen += 1
            yield row

    def close(self):
        self.closed = True


def source_db(raw_rows):
    db = MagicMock()
    collection = MagicMock()
    cursor = LazyCursor(raw_rows)
    collection.find.return_value = cursor
    db.get_collection.return_value = collection
    return db, collection, cursor


def test_raw_bson_cursor_preserves_supported_types_and_is_lazy_and_closed():
    options = CodecOptions(uuid_representation=UuidRepresentation.STANDARD)
    encoded = BSON.encode(encoded_document(), codec_options=options)
    expected = RawBSONDocument(encoded)
    second = RawBSONDocument(BSON.encode({"_id": "second", "different_shape": [1, {"x": 2}]}))
    db, collection, cursor = source_db([expected, second])

    rows = export_collection(db, "records", batch_size=2, config={"database": "source"})
    first = next(rows)
    assert isinstance(first, RawBSONDocument)
    assert first.raw == encoded
    decoded = BSON(first.raw).decode(codec_options=RAW_BSON_CODEC_OPTIONS)
    assert type(decoded["int32"]) is int
    assert isinstance(decoded["int64"], Int64)
    assert isinstance(decoded["decimal"], Decimal128)
    assert isinstance(decoded["timestamp"], Timestamp)
    assert isinstance(decoded["binary_custom"], Binary)
    assert decoded["binary_custom"].subtype == 128
    assert isinstance(decoded["uuid_standard"], Binary)
    assert decoded["uuid_standard"].subtype == 4
    assert list(decoded) == list(encoded_document())
    assert cursor.seen == 1
    assert cursor.requested_batch_size == 2
    assert collection.find.call_count == 1
    assert collection.find.call_args.kwargs == {}
    assert db.get_collection.call_args.kwargs["codec_options"].document_class is RawBSONDocument
    assert RAW_BSON_CODEC_OPTIONS.uuid_representation == UuidRepresentation.UNSPECIFIED

    assert list(rows) == [second]
    rows.close()
    assert cursor.closed


def test_raw_bson_replacement_keeps_original_id_and_exact_encoded_document():
    encoded = BSON.encode(
        encoded_document(),
        codec_options=CodecOptions(uuid_representation=UuidRepresentation.STANDARD),
    )
    raw = RawBSONDocument(encoded)
    db = MagicMock()
    db["records"].bulk_write.return_value.upserted_count = 0
    db["records"].bulk_write.return_value.matched_count = 1
    db["records"].bulk_write.return_value.modified_count = 0

    result = upsert_collection_batch(db, "records", iter([raw]), {"database": "target"})

    assert result.success_count == 1
    assert result.failure_count == result.uncertain_count == 0
    operation = db["records"].bulk_write.call_args.args[0][0]
    assert operation._upsert is True
    assert operation._filter == {"_id": raw["_id"]}
    assert operation._doc.raw == encoded
    assert BSON.encode(operation._doc) == encoded
    assert "_id" in raw


def test_unmodified_documents_count_as_success_and_empty_batch_is_noop():
    db = MagicMock()
    db["records"].bulk_write.return_value.upserted_count = 0
    db["records"].bulk_write.return_value.matched_count = 2
    db["records"].bulk_write.return_value.modified_count = 0
    raw_a = RawBSONDocument(BSON.encode({"_id": 1, "value": "same"}))
    raw_b = RawBSONDocument(BSON.encode({"_id": 2, "value": "same"}))

    result = upsert_collection_batch(db, "records", iter([raw_a, raw_b]), {})
    assert result.success_count == 2
    assert result.failure_count == 0

    empty = upsert_collection_batch(db, "empty", iter(()), {})
    assert empty.success_count == empty.failure_count == 0
    assert db["records"].bulk_write.call_count == 1


def test_documents_without_id_are_rejected_without_generating_identifiers():
    db = MagicMock()
    with pytest.raises(ValueError, match="missing its required _id"):
        upsert_collection_batch(db, "records", iter([{"value": 1}]), {"database": "target"})
    db["records"].bulk_write.assert_not_called()


def test_plain_document_replacement_does_not_mutate_input_or_filter_out_fields():
    db = MagicMock()
    db["records"].bulk_write.return_value.upserted_count = 1
    db["records"].bulk_write.return_value.matched_count = 0
    document = {"_id": Binary(b"uuid-value", 4), "first": "客户", "last": {"items": [None]}}
    before = BSON.encode(document)

    result = upsert_collection_batch(db, "records", iter([document]), {})

    replacement = db["records"].bulk_write.call_args.args[0][0]._doc
    assert result.success_count == 1
    assert BSON.encode(document) == before
    assert BSON.encode(replacement) == before


def test_existing_target_validator_uses_explicit_scoped_bypass_only_when_requested():
    db = MagicMock()
    db["records"].bulk_write.return_value.upserted_count = 1
    db["records"].bulk_write.return_value.matched_count = 0

    result = upsert_collection_batch(
        db,
        "records",
        iter([{"_id": 2, "value": "source-legacy"}]),
        {},
        bypass_document_validation=True,
    )

    assert result.success_count == 1
    assert db["records"].bulk_write.call_args.kwargs["bypass_document_validation"] is True


def test_partial_bulk_error_reports_success_and_failure_counts_without_document_values():
    secret_value = "private-document-value"
    db = MagicMock()
    db["records"].bulk_write.side_effect = BulkWriteError(
        {
            "nMatched": 1,
            "nUpserted": 0,
            "writeErrors": [
                {
                    "index": 1,
                    "code": 11000,
                    "errmsg": "duplicate key",
                    "op": {"_id": 2, "secret": secret_value},
                }
            ],
        }
    )
    rows = [
        RawBSONDocument(BSON.encode({"_id": 1, "secret": secret_value})),
        RawBSONDocument(BSON.encode({"_id": 2, "secret": secret_value})),
    ]

    result = upsert_collection_batch(db, "records", iter(rows), {"database": "target"})

    assert result.success_count == 1
    assert result.failure_count == 1
    assert result.uncertain_count == 0
    assert "11000" in result.errors[0]
    assert "duplicate key" not in result.errors[0]
    assert secret_value not in result.errors[0]
    assert result.failed_items == []


def test_write_concern_and_network_failures_are_reported_as_uncertain():
    rows = [RawBSONDocument(BSON.encode({"_id": idx, "v": idx})) for idx in (1, 2)]
    db = MagicMock()
    db["records"].bulk_write.side_effect = BulkWriteError(
        {
            "nMatched": 1,
            "nUpserted": 0,
            "writeErrors": [],
            "writeConcernErrors": [{"code": 64, "errmsg": "write concern failed"}],
        }
    )
    concern = upsert_collection_batch(db, "records", iter(rows), {"database": "target"})
    assert concern.success_count == 0
    assert concern.uncertain_count == 2
    assert concern.failure_count == 0

    db["records"].bulk_write.side_effect = OperationFailure("transport failed", code=89)
    network = upsert_collection_batch(db, "records", iter(rows), {"database": "target"})
    assert network.success_count == network.failure_count == 0
    assert network.uncertain_count == 2
    assert "Operation: bulk_write" in network.errors[0]
    assert "transport failed" not in network.errors[0]


def test_cursor_failure_is_sanitized_and_cursor_still_closes():
    class FailingCursor(LazyCursor):
        def __iter__(self):
            raise OperationFailure("secret payload", code=91)
            yield  # pragma: no cover

    db, collection, _ = source_db([])
    cursor = FailingCursor([])
    collection.find.return_value = cursor
    rows = export_collection(db, "records", config={"database": "source"})
    with pytest.raises(MongoMigrationError) as caught:
        list(rows)
    assert "secret payload" not in str(caught.value)
    assert "Error code: 91" in str(caught.value)
    assert cursor.closed
