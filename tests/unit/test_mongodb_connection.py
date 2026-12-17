"""Offline tests for native MongoDB FULL connectivity through the normal entry points."""

import logging
import sys
import traceback
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
import yaml
from pymongo.errors import (
    AutoReconnect,
    ConfigurationError,
    OperationFailure,
    ServerSelectionTimeoutError,
)

from core import audit_logger
from core.connectors.mongodb import MongoSourceConnector, MongoTargetConnector
from core.connectors.mongodb._models import MongoConnectionError
from core.orchestrator import MigrationOrchestrator
from migration_platform import __main__ as cli

CONFIG = Path(__file__).resolve().parents[2] / "config" / "mongodb_local_to_local.yaml"
BASE = {"host": "localhost", "database": "example"}


def test_checked_in_config_matches_schema_and_cli():
    cfg = yaml.safe_load(CONFIG.read_text())
    schema = yaml.safe_load(CONFIG.with_name("migration_config.schema.yaml").read_text())
    assert cfg["migration"] == {"mode": "full", "batch_size": 1000, "stop_on_error": True}
    assert cfg["secrets"]["provider"] == "env"
    assert cfg["source"]["connection"]["password_secret"] == "mongodb_local_source_pass"
    assert cfg["target"]["connection"]["password_secret"] == "mongodb_local_target_pass"
    for role, registry in (("source", cli.SOURCE_CONNECTORS), ("target", cli.TARGET_CONNECTORS)):
        endpoint = cfg[role]
        opts = endpoint["connection"]
        assert set(opts) <= schema[role]["connection"].keys()
        assert endpoint["engine"] in schema[role]["engine"]["enum"]
        assert registry[endpoint["engine"]](opts)._config == opts
        assert opts["username"] == "mongo_admin"
        assert "password" not in opts


@pytest.mark.parametrize("cls", [MongoSourceConnector, MongoTargetConnector])
@pytest.mark.parametrize("authenticated", [False, True])
@pytest.mark.parametrize("tls", [False, True, None])
def test_verified_options_and_idempotent_close(cls, authenticated, tls):
    config = {**BASE, "port": 28000, "connection_timeout": 2}
    if authenticated:
        config.update(username="reader", password="test-value", auth_source="identity")
    if tls is not None:
        config["ssl"] = tls
    if tls:
        config["ssl_ca_cert"] = "test-ca.pem"
    connector = cls(config)
    connector.close()
    with patch("pymongo.MongoClient") as factory:
        connector.connect()
        expected = {
            "host": "localhost",
            "port": 28000,
            "connectTimeoutMS": 2000,
            "serverSelectionTimeoutMS": 2000,
            "tls": tls is not False,
        }
        if authenticated:
            expected.update(username="reader", password="test-value", authSource="identity")
        if tls:
            expected["tlsCAFile"] = "test-ca.pem"
        factory.assert_called_once_with(**expected)
        connector._db.command.assert_called_once_with("ping")
        connector.close()
        connector.close()
        factory.return_value.close.assert_called_once()
        assert connector._db is connector._client is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"username": "only"},
        {"password": "only"},
        {"password_secret": "unresolved"},
        {"username": "reader", "password": ""},
        {"auth_source": "identity"},
        {"port": -1},
        {"port": True},
        {"port": 65536},
        {"host": "mongodb://u:never-print@host"},
        {"database": ""},
        {"ssl": "false"},
        {"ssl": False, "ssl_ca_cert": "ca.pem"},
        {"connection_timeout": 0},
        {"connection_timeout": 1.5},
        {"connection_max_retries": -1},
        {"connection_max_retries": False},
        {"connection_retry_delay": float("nan")},
        {"connection_retry_delay": -1},
        {"connection_retry_delay": True},
    ],
)
def test_invalid_configuration_never_constructs_client(overrides):
    with patch("pymongo.MongoClient") as factory, pytest.raises(MongoConnectionError) as caught:
        MongoSourceConnector({**BASE, **overrides}).connect()
    factory.assert_not_called()
    assert "Connection configuration" in str(caught.value)
    assert "never-print" not in str(caught.value)


@pytest.mark.parametrize(
    "exc",
    [
        OperationFailure("Authentication failed", code=18),
        ServerSelectionTimeoutError("SSL handshake failed: CERTIFICATE_VERIFY_FAILED"),
        ConfigurationError("invalid driver option"),
    ],
)
def test_permanent_ping_failure_closes_without_retry(exc):
    with patch("pymongo.MongoClient") as factory, patch("core.retry.time.sleep") as sleep:
        client = factory.return_value
        client.__getitem__.return_value.command.side_effect = exc
        with pytest.raises(MongoConnectionError) as caught:
            MongoTargetConnector(BASE).connect()
        assert factory.call_count == 1
        sleep.assert_not_called()
        client.close.assert_called_once()
        assert type(exc).__name__ in str(caught.value)
        assert "Connection verification (ping)" in str(caught.value)


@pytest.mark.parametrize("succeeds", [True, False])
def test_transient_retry_budget_delay_cleanup_and_redacted_audit(succeeds):
    clients = [MagicMock(), MagicMock(), MagicMock()]
    for client in clients[:2] if succeeds else clients:
        client.__getitem__.return_value.command.side_effect = AutoReconnect("reset test-secret-42")
    connector = MongoSourceConnector(
        {
            **BASE,
            "username": "u",
            "password": "test-secret-42",
            "connection_max_retries": 2,
            "connection_retry_delay": 0.5,
        }
    )

    def new_client(**kwargs):
        idx = factory.call_count - 1
        if idx:
            clients[idx - 1].close.assert_called_once()
        return clients[idx]

    with (
        patch("pymongo.MongoClient", side_effect=new_client) as factory,
        patch("core.retry.time.sleep") as sleep,
        patch("core.retry.audit_log") as audit,
    ):
        if succeeds:
            connector.connect()
        else:
            with pytest.raises(MongoConnectionError) as caught:
                connector.connect()
            assert "test-secret-42" not in "".join(traceback.format_exception(caught.value))
        assert sleep.call_args_list == [call(0.5), call(1.0)]
        assert factory.call_count == 3
        assert "test-secret-42" not in repr(audit.call_args_list)
        connector.close()
    for client in clients:
        client.close.assert_called_once()


def test_missing_target_override_secret_fails_before_any_connection(monkeypatch):
    cfg = yaml.safe_load(CONFIG.read_text())
    source_secret = cfg["source"]["connection"]["password_secret"]
    target_secret = cfg["target"]["connection"]["password_secret"]
    cfg["target"]["secret_provider"] = "azure_keyvault"
    cfg["secrets"]["azure_keyvault"] = {"url": "https://example.invalid"}
    monkeypatch.setenv(f"SECRET_{source_secret}", "source-value")
    src = MongoSourceConnector(cfg["source"]["connection"].copy())
    dst = MongoTargetConnector(cfg["target"]["connection"].copy())
    with (
        patch("core.secrets.azure_keyvault.AzureKeyVaultProvider") as provider,
        patch("pymongo.MongoClient") as factory,
    ):
        provider.return_value.get_secret.side_effect = KeyError("private-provider-response")
        result = MigrationOrchestrator(src, dst, cfg).run_full()
        provider.return_value.get_secret.assert_called_once_with(target_secret)
        factory.assert_not_called()
    assert src._config["password"] == "source-value"
    assert result["status"] == "failed"
    assert "MongoDB TARGET Connection" in result["error"]
    assert f"{target_secret} using provider azure_keyvault" in result["error"]
    assert "private-provider-response" not in repr(result)


def test_missing_env_secret_stops_before_peer_operations(monkeypatch):
    cfg = yaml.safe_load(CONFIG.read_text())
    source_secret = cfg["source"]["connection"]["password_secret"]
    cfg["target"] = {"engine": "mssql"}
    monkeypatch.delenv(f"SECRET_{source_secret}", raising=False)
    source = MongoSourceConnector(cfg["source"]["connection"].copy())
    peer = MagicMock()
    peer.close.side_effect = RuntimeError("secondary cleanup error")
    with patch("pymongo.MongoClient") as factory:
        result = MigrationOrchestrator(source, peer, cfg).run_full()
    assert result["status"] == "failed"
    assert "MongoDB SOURCE Connection" in result["error"]
    assert f"SECRET_{source_secret}" in result["error"]
    assert "secondary cleanup error" not in str(result)
    factory.assert_not_called()
    peer.connect.assert_not_called()
    peer.restore_suspended_triggers.assert_not_called()
    peer.close.assert_called_once()


@pytest.mark.parametrize("plain", [True, False])
def test_cli_failure_output_audit_and_reports_after_target_ping(
    tmp_path, monkeypatch, capsys, plain
):
    monkeypatch.chdir(tmp_path)
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    source_secret = cfg["source"]["connection"]["password_secret"]
    target_secret = cfg["target"]["connection"]["password_secret"]
    monkeypatch.setenv(f"SECRET_{source_secret}", "src-test-value")
    monkeypatch.setenv(f"SECRET_{target_secret}", "dst-test-value")
    args = ["migration-platform", "--config", str(CONFIG), "--exit-after-run"]
    monkeypatch.setattr(sys, "argv", args + (["--no-live-ui"] if plain else []))
    logger = logging.getLogger(f"test.mongodb.audit.{plain}")
    logger.setLevel(logging.INFO)
    monkeypatch.setattr(audit_logger, "_logger", logger)
    monkeypatch.setattr(audit_logger, "_stdout_enabled", True)
    source, target = MagicMock(), MagicMock()
    target.__getitem__.return_value.command.side_effect = OperationFailure(
        "Authentication failed for dst-test-value",
        code=18,
    )
    source.close.side_effect = RuntimeError("src-test-value cleanup error")
    with (
        patch("pymongo.MongoClient", side_effect=[source, target]) as factory,
        patch.object(cli, "StatusServer"),
        patch("socket.socket"),
        patch.object(MongoTargetConnector, "ensure_database_exists") as prepare,
        pytest.raises(SystemExit) as caught,
    ):
        cli.main()
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    assert caught.value.code == 1
    assert [c.kwargs["password"] for c in factory.call_args_list] == [
        "src-test-value",
        "dst-test-value",
    ]
    source.close.assert_called_once()
    target.close.assert_called_once()
    prepare.assert_not_called()
    captured = capsys.readouterr()
    logs = next((tmp_path / "logs").glob("*.jsonl")).read_text(encoding="utf-8")
    reports = list((tmp_path / "reports").iterdir())
    assert {p.suffix for p in reports} == {".json", ".html"}
    outputs = (
        captured.out + captured.err + logs + "".join(p.read_text(encoding="utf-8") for p in reports)
    )
    configured_target_database = cfg["target"]["connection"]["database"]
    for password in ("src-test-value", "dst-test-value"):
        assert password not in outputs
    for field in (
        "[FAILED] MongoDB TARGET Connection",
        "Phase: Connect",
        "Host: localhost",
        "Port: 27017",
        f"Database: {configured_target_database}",
        "Authentication database: admin",
        "Connection verification (ping)",
        "Error type: OperationFailure",
        "Error code: 18",
        "Reason: Authentication failed",
        "Suggested resolution:",
        "Location:",
    ):
        assert field in captured.out
    assert "Traceback" not in captured.err
    assert '"role": "source"' in logs
    assert (
        '"phase": "connect", "status": "success", "details": {"engine": "mongodb", "role": "target"}'
        not in logs
    )
