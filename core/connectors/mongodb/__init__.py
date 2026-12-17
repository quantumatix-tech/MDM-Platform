"""Native MongoDB connector package with backward-compatible public exports."""

from core.connectors.mongodb._models import (
    MongoDBCDCUnsupportedError,
    mongodb_cdc_validation_error,
    reject_mongodb_cdc,
)
from core.connectors.mongodb.cdc import MongoCDCEngine
from core.connectors.mongodb.source import MongoSourceConnector
from core.connectors.mongodb.target import MongoTargetConnector

__all__ = [
    "MongoCDCEngine",
    "MongoDBCDCUnsupportedError",
    "MongoSourceConnector",
    "MongoTargetConnector",
    "mongodb_cdc_validation_error",
    "reject_mongodb_cdc",
]
