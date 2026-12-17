from __future__ import annotations

import pytest

from core.connectors.base import (
    Schema,
    Column,
)
from core.connectors.postgresql import PostgresSourceConnector, PostgresTargetConnector
from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector, MongoCDCEngine
from core.connectors.mysql import MySQLSourceConnector
from core.connectors.mssql import MSSQLSourceConnector, MSSQLTargetConnector
from core.validator import Validator


@pytest.mark.integration
class TestPostgresFullMigration:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.source_config = {
            "host": "localhost",
            "port": 5432,
            "database": "migration_test",
            "username": "test_user",
            "password": "test_pass",
            "ssl": False,
        }
        self.target_config = {
            "host": "localhost",
            "port": 5432,
            "database": "migration_target",
            "username": "test_user",
            "password": "test_pass",
            "ssl": False,
        }

    def test_source_connect_and_list_tables(self):
        source = PostgresSourceConnector(self.source_config)
        source.connect()
        tables = source.list_objects()
        assert isinstance(tables, list)
        source._conn.close()

    def test_source_export_full_yields_dicts(self):
        source = PostgresSourceConnector(self.source_config)
        source.connect()
        tables = source.list_objects()
        if tables:
            for row in source.export_full(tables[0]):
                assert isinstance(row, dict)
                break
        source._conn.close()

    def test_target_upsert_batch_never_drops(self):
        source = PostgresSourceConnector(self.source_config)
        target = PostgresTargetConnector(self.target_config)
        source.connect()
        target.connect()

        tables = source.list_objects()
        if tables:
            schema = source.get_schema(tables[0])
            target.create_object_if_missing(schema)

            count = source.get_object_count(tables[0])
            rows = source.export_full(tables[0])
            result = target.upsert_batch(tables[0], rows, schema)

            assert result.failure_count == 0
            assert result.success_count == count

        source._conn.close()
        target._conn.close()

    def test_upsert_batch_uses_on_conflict_pk(self):
        target = PostgresTargetConnector(self.target_config)
        target.connect()

        schema = Schema(
            name="test_pk_table",
            columns=[
                Column(name="id", source_type="integer", target_type="INT", nullable=False),
                Column(name="name", source_type="varchar", target_type="VARCHAR", nullable=True),
            ],
            primary_key=["id"],
        )
        target.create_object_if_missing(schema)

        rows = iter([{"id": 1, "name": "first"}, {"id": 2, "name": "second"}])
        result = target.upsert_batch("test_pk_table", rows, schema)
        assert result.success_count == 2

        rows2 = iter([{"id": 1, "name": "updated"}, {"id": 3, "name": "third"}])
        result2 = target.upsert_batch("test_pk_table", rows2, schema)
        assert result2.success_count == 2

        target._conn.close()


@pytest.mark.integration
class TestMongoFullMigration:
    @staticmethod
    def _connection_config(database):
        import os

        host = os.environ.get("MONGODB_TEST_HOST", "127.0.0.1").strip()
        port_text = os.environ.get("MONGODB_TEST_PORT", "27017").strip()
        if not host:
            raise ValueError("MONGODB_TEST_HOST must not be empty")
        try:
            port = int(port_text)
        except ValueError:
            raise ValueError("MONGODB_TEST_PORT must be an integer") from None
        if not 1 <= port <= 65535:
            raise ValueError("MONGODB_TEST_PORT must be between 1 and 65535")

        tls_text = os.environ.get("MONGODB_TEST_TLS", "false").strip().casefold()
        if tls_text not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("MONGODB_TEST_TLS must be true or false")
        tls = tls_text in {"1", "true", "yes", "on"}

        config = {"host": host, "port": port, "database": database, "ssl": tls}
        username = os.environ.get("MONGODB_TEST_USERNAME")
        password = os.environ.get("MONGODB_TEST_PASSWORD")
        if bool(username) != bool(password):
            raise ValueError(
                "Set both MONGODB_TEST_USERNAME and MONGODB_TEST_PASSWORD, or neither"
            )
        if username:
            config["username"] = username
            config["password"] = password
            config["auth_source"] = os.environ.get(
                "MONGODB_TEST_AUTH_SOURCE", "admin"
            ).strip() or "admin"
        ca_cert = os.environ.get("MONGODB_TEST_CA_CERT")
        if ca_cert:
            if not tls:
                raise ValueError("MONGODB_TEST_CA_CERT requires MONGODB_TEST_TLS=true")
            config["ssl_ca_cert"] = ca_cert
        return config

    @staticmethod
    def _client(config):
        from pymongo import MongoClient

        options = {
            "host": config["host"],
            "port": config["port"],
            "tls": config["ssl"],
            "serverSelectionTimeoutMS": 10_000,
        }
        if "username" in config:
            options.update(
                username=config["username"],
                password=config["password"],
                authSource=config["auth_source"],
            )
        if "ssl_ca_cert" in config:
            options["tlsCAFile"] = config["ssl_ca_cert"]
        return MongoClient(**options)

    @pytest.fixture
    def disposable_mongodb_pair(self):
        from uuid import uuid4

        from bson import Binary, Decimal128, ObjectId
        from pymongo import ASCENDING, DESCENDING

        from core.connectors.mongodb.objects import provenance
        from core.connectors.mongodb.objects.identity import IDENTITY_COLLECTION

        suffix = uuid4().hex
        source_name = f"dmt_it_src_{suffix}"
        target_name = f"dmt_it_dst_{suffix}"
        source_config = self._connection_config(source_name)
        target_config = self._connection_config(target_name)
        client = self._client(source_config)
        created = False
        owned_collections = {source_name: set(), target_name: set()}
        try:
            client.admin.command("ping")
            # Query only the two generated databases so a least-privilege test
            # user does not need the cluster-wide listDatabases privilege.
            if client[source_name].list_collection_names() or client[
                target_name
            ].list_collection_names():
                raise AssertionError("Generated MongoDB test database name already exists")
            created = True

            source_db = client[source_name]
            target_db = client[target_name]
            source_db.create_collection("documents")
            owned_collections[source_name].add("documents")
            source_ids = [ObjectId(), ObjectId()]
            source_documents = [
                {
                    "_id": source_ids[0],
                    "tenant": "alpha",
                    "payload": {
                        "amount": Decimal128("12.50"),
                        "binary": Binary(b"mongo-full-test", subtype=0),
                        "nested": {"active": True, "tags": ["one", "two"]},
                        "events": [{"sequence": 1}, {"sequence": 2}],
                    },
                },
                {
                    "_id": source_ids[1],
                    "tenant": "beta",
                    "payload": {
                        "amount": Decimal128("7.25"),
                        "nested": {"active": False, "tags": []},
                        "events": [{"sequence": 3}],
                    },
                },
            ]
            source_db.documents.insert_many(source_documents)
            source_db.documents.create_index(
                [("tenant", ASCENDING), ("payload.amount", DESCENDING)],
                name="tenant_amount_idx",
            )
            target_db.create_collection("independent_target")
            owned_collections[target_name].add("independent_target")
            target_db.independent_target.insert_one(
                {"_id": "preserve-this", "owner": "target"}
            )
            yield {
                "client": client,
                "source": source_config,
                "target": target_config,
                "source_ids": source_ids,
                "source_documents": source_documents,
                "owned_collections": owned_collections,
            }
        finally:
            if created:
                # The generated names were confirmed absent before setup. Drop
                # only allow-listed collections in those run-owned databases;
                # never issue drop_database or remove unknown collections.
                allowed = {
                    source_name: {"documents", IDENTITY_COLLECTION},
                    target_name: {
                        "documents",
                        "independent_target",
                        IDENTITY_COLLECTION,
                        provenance.METADATA_COLLECTION,
                    },
                }
                for database_name, allowed_collections in allowed.items():
                    if not database_name.startswith(("dmt_it_src_", "dmt_it_dst_")):
                        raise AssertionError("Refusing cleanup outside generated test databases")
                    database = client[database_name]
                    present = set(database.list_collection_names())
                    unexpected = present - allowed_collections
                    if unexpected:
                        raise AssertionError(
                            f"Refusing cleanup of unexpected test collections: {sorted(unexpected)}"
                        )
                    if database_name == target_name and provenance.METADATA_COLLECTION in present:
                        lock = database[provenance.METADATA_COLLECTION].find_one(
                            {"_id": provenance.LOCK_ID}
                        )
                        if lock and lock.get("state") != "RELEASED":
                            raise AssertionError(
                                "Refusing cleanup while MongoDB ownership lock is not released"
                            )
                    for collection_name in sorted(
                        owned_collections[database_name] & allowed_collections
                    ):
                        database.drop_collection(collection_name)
            client.close()

    @staticmethod
    def _run_full(source_config, target_config):
        from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
        from core.orchestrator import MigrationOrchestrator

        config = {
            "source": {"engine": "mongodb", "connection": source_config},
            "target": {"engine": "mongodb", "connection": target_config},
            "migration": {"mode": "full", "batch_size": 2, "stop_on_error": True},
            "validation": {"mode": "count"},
            "alerting": {"notifier": "none"},
        }
        return MigrationOrchestrator(
            MongoSourceConnector(source_config), MongoTargetConnector(target_config), config
        ).run_full()

    def test_full_migration_uses_registered_ownership_and_preserves_bson(
        self, disposable_mongodb_pair
    ):
        from bson import BSON, Decimal128, ObjectId

        from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
        from core.connectors.mongodb.objects import provenance
        from core.connectors.mongodb.objects.identity import register_pair

        pair = disposable_mongodb_pair
        client = pair["client"]
        source_config, target_config = pair["source"], pair["target"]
        source_db = client[source_config["database"]]
        target_db = client[target_config["database"]]

        source = MongoSourceConnector(source_config)
        target = MongoTargetConnector(target_config)
        try:
            source.connect()
            assert source.list_objects() == ["documents"]
            exported = list(source.export_full("documents"))
            assert len(exported) == 2
            assert {row["_id"] for row in exported} == set(pair["source_ids"])
            assert all(isinstance(row["_id"], ObjectId) for row in exported)
            binary_document = next(row for row in exported if "binary" in row["payload"])
            assert isinstance(binary_document["payload"]["amount"], Decimal128)
            assert isinstance(binary_document["payload"]["binary"], bytes)
            assert binary_document["payload"]["binary"] == b"mongo-full-test"
            assert isinstance(binary_document["payload"]["events"], list)

            target.connect()
            disposable_mongodb_pair["owned_collections"][source_config["database"]].add(
                "_dmt_migration_identity"
            )
            disposable_mongodb_pair["owned_collections"][target_config["database"]].update(
                {"_dmt_migration_identity", provenance.METADATA_COLLECTION}
            )
            registration = register_pair(source, target)
            assert registration["status"] == "registered"
        finally:
            source.close()
            target.close()

        pair["owned_collections"][target_config["database"]].add("documents")
        first_run = self._run_full(source_config, target_config)
        assert first_run["status"] == "success", first_run
        preflight = first_run["phases"]["mongodb_preflight"]
        assert preflight["status"] == "passed"
        assert preflight["ownership"]["metadata_state"] == "existing"
        assert "documents" in preflight["ownership"]["objects"]
        full_sync = first_run["phases"]["full_target_sync"]
        assert full_sync["status"] == "success"
        assert full_sync["documents_loaded"] == len(pair["source_documents"])
        assert source_db.documents.count_documents({}) == 2
        assert target_db.documents.count_documents({}) == 2

        def encoded_documents(collection):
            return sorted(
                BSON.encode(document) for document in collection.find().sort("_id", 1)
            )

        assert encoded_documents(source_db.documents) == encoded_documents(
            target_db.documents
        )
        assert "tenant_amount_idx" in {
            item["name"] for item in target_db.documents.list_indexes()
        }
        assert target_db.independent_target.find_one({"_id": "preserve-this"}) == {
            "_id": "preserve-this",
            "owner": "target",
        }

        # A second FULL removes source-deleted and stale target documents,
        # copies the current source set and preserves the independent target.
        source_db.documents.delete_one({"_id": pair["source_ids"][1]})
        source_db.documents.insert_one(
            {
                "_id": ObjectId(),
                "tenant": "gamma",
                "payload": {
                    "amount": Decimal128("1.00"),
                    "nested": {"active": True, "tags": ["repeat"]},
                    "events": [],
                },
            }
        )
        target_db.documents.insert_one(
            {
                "_id": ObjectId(),
                "tenant": "stale-target-only",
                "payload": {"amount": Decimal128("99.00")},
            }
        )
        second_run = self._run_full(source_config, target_config)
        assert second_run["status"] == "success", second_run
        assert source_db.documents.count_documents({}) == 2
        assert target_db.documents.count_documents({}) == 2
        assert target_db.documents.count_documents(
            {"_id": pair["source_ids"][1]}
        ) == 0
        assert encoded_documents(source_db.documents) == encoded_documents(
            target_db.documents
        )
        assert target_db.independent_target.find_one({"_id": "preserve-this"}) == {
            "_id": "preserve-this",
            "owner": "target",
        }

        lock = target_db[provenance.METADATA_COLLECTION].find_one(
            {"_id": provenance.LOCK_ID}
        )
        assert lock["state"] == "RELEASED"

    def test_cdc_is_explicitly_disabled(self):
        from uuid import uuid4

        cdc = MongoCDCEngine(
            self._connection_config(f"dmt_it_cdc_{uuid4().hex}")
        )
        with pytest.raises(RuntimeError, match="FULL migration only"):
            cdc.connect()


@pytest.mark.integration
class TestMSSQLFullMigration:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.source_config = {
            "host": "localhost",
            "port": 1433,
            "database": "migration_test",
            "username": "sa",
            "password": "test_pass",
            "ssl": False,
        }
        self.target_config = {
            "host": "localhost",
            "port": 1433,
            "database": "migration_target",
            "username": "sa",
            "password": "test_pass",
            "ssl": False,
        }

    def test_source_connect_and_list_tables(self):
        source = MSSQLSourceConnector(self.source_config)
        source.connect()
        tables = source.list_objects()
        assert isinstance(tables, list)
        source._conn.close()

    def test_source_export_full_yields_dicts(self):
        source = MSSQLSourceConnector(self.source_config)
        source.connect()
        tables = source.list_objects()
        if tables:
            for row in source.export_full(tables[0]):
                assert isinstance(row, dict)
                break
        source._conn.close()

    def test_target_upsert_batch_never_drops(self):
        source = MSSQLSourceConnector(self.source_config)
        target = MSSQLTargetConnector(self.target_config)
        source.connect()
        target.connect()

        tables = source.list_objects()
        if tables:
            schema = source.get_schema(tables[0])
            target.create_object_if_missing(schema)

            count = source.get_object_count(tables[0])
            rows = source.export_full(tables[0])
            result = target.upsert_batch(tables[0], rows, schema)

            assert result.failure_count == 0
            assert result.success_count == count

        source._conn.close()
        target._conn.close()


@pytest.mark.integration
class TestCrossEngineMigration:
    def test_mysql_to_postgres_count_validation(self):
        mysql_config = {
            "host": "localhost",
            "port": 3306,
            "database": "migration_test",
            "username": "test_user",
            "password": "test_pass",
            "ssl": False,
        }
        pg_config = {
            "host": "localhost",
            "port": 5432,
            "database": "migration_target",
            "username": "test_user",
            "password": "test_pass",
            "ssl": False,
        }

        source = MySQLSourceConnector(mysql_config)
        target = PostgresTargetConnector(pg_config)
        source.connect()
        target.connect()

        tables = source.list_objects()
        for table in tables[:1]:
            schema = source.get_schema(table)
            target.create_object_if_missing(schema)

            source.get_object_count(table)
            rows = source.export_full(table)
            result = target.upsert_batch(table, rows, schema)

            assert result.failure_count == 0

        source._conn.close()
        target._conn.close()


@pytest.mark.integration
class TestValidatorWithRealConnectors:
    def test_validator_count_match(self):
        pg_config = {
            "host": "localhost",
            "port": 5432,
            "database": "migration_test",
            "username": "test_user",
            "password": "test_pass",
            "ssl": False,
        }

        source = PostgresSourceConnector(pg_config)
        target = PostgresTargetConnector(pg_config)
        source.connect()
        target.connect()

        tables = source.list_objects()
        if tables:
            table = tables[0]
            schema = source.get_schema(table)
            target.create_object_if_missing(schema)

            source.get_object_count(table)
            rows = source.export_full(table)
            target.upsert_batch(table, rows, schema)

            validator = Validator(source, target)
            result = validator.validate_count(table)

            assert result["match"] is True
            assert result["source_count"] == result["target_count"]

        source._conn.close()
        target._conn.close()

    def test_validator_checksum_uses_sha256(self):
        pg_config = {
            "host": "localhost",
            "port": 5432,
            "database": "migration_test",
            "username": "test_user",
            "password": "test_pass",
            "ssl": False,
        }

        source = PostgresSourceConnector(pg_config)
        target = PostgresTargetConnector(pg_config)
        source.connect()
        target.connect()

        tables = source.list_objects()
        if tables:
            table = tables[0]
            schema = source.get_schema(table)
            target.create_object_if_missing(schema)

            source.get_object_count(table)
            rows = source.export_full(table)
            target.upsert_batch(table, rows, schema)

            validator = Validator(source, target)
            result = validator.validate_checksum(table, sample_size=10)

            assert result["match"] is True
            assert len(result["source_sample_hash"]) == 64
            assert len(result["target_sample_hash"]) == 64

        source._conn.close()
        target._conn.close()
