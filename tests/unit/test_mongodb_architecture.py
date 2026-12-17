from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from core.connectors import (
    CosmosMongoCDCEngine,
    MongoCDCEngine,
    MongoSourceConnector,
    MongoTargetConnector,
    create_cdc_engine,
)
from core.connectors.base import CDCEngine, SourceConnector, TargetConnector
from core.connectors.mongodb import MongoDBCDCUnsupportedError
from core.orchestrator import MigrationOrchestrator
from migration_platform import __main__ as cli


def test_public_imports_and_connector_contracts():
    assert issubclass(MongoSourceConnector, SourceConnector)
    assert issubclass(MongoTargetConnector, TargetConnector)
    assert issubclass(MongoCDCEngine, CDCEngine)
    assert cli.SOURCE_CONNECTORS["mongodb"] is MongoSourceConnector
    assert cli.TARGET_CONNECTORS["mongodb"] is MongoTargetConnector


def test_native_mongodb_removed_from_cdc_registry_but_cosmos_unchanged():
    with pytest.raises(ValueError, match="Unknown CDC source type"):
        create_cdc_engine("mongodb", {})
    assert isinstance(create_cdc_engine("cosmos_mongo", {}), CosmosMongoCDCEngine)


@pytest.mark.parametrize(
    "method,args",
    [
        ("connect", ()),
        ("start", ()),
        ("poll_changes", ()),
        ("apply", ([], Mock())),
        ("checkpoint", (Mock(),)),
    ],
)
def test_legacy_cdc_operations_cannot_execute(method, args):
    engine = MongoCDCEngine({})
    with pytest.raises(MongoDBCDCUnsupportedError, match="FULL migration only"):
        getattr(engine, method)(*args)


@pytest.mark.parametrize("mode", ["cdc-incremental", "cdc-continuous"])
@pytest.mark.parametrize("role", ["source", "target"])
def test_direct_orchestration_rejects_before_connector_operations(mode, role):
    orchestrator = MigrationOrchestrator.__new__(MigrationOrchestrator)
    other = "postgresql"
    orchestrator._config = {
        "source": {"engine": "mongodb" if role == "source" else other},
        "target": {"engine": "mongodb" if role == "target" else other},
        "migration": {"mode": mode},
    }
    orchestrator._source = Mock()
    orchestrator._target = Mock()
    with pytest.raises(MongoDBCDCUnsupportedError) as caught:
        orchestrator.run_cdc(max_iterations=1 if mode == "cdc-incremental" else None)
    assert f"Requested mode: {mode}" in str(caught.value)
    assert f"Endpoint role: {role}" in str(caught.value)
    orchestrator._source.connect.assert_not_called()
    orchestrator._target.connect.assert_not_called()


@pytest.mark.parametrize("mode", ["cdc-incremental", "cdc-continuous"])
@pytest.mark.parametrize("role", ["source", "target"])
def test_cli_rejects_before_connector_instantiation(tmp_path, monkeypatch, capsys, mode, role):
    config = {
        "source": {"engine": "mongodb" if role == "source" else "postgresql"},
        "target": {"engine": "mongodb" if role == "target" else "postgresql"},
    }
    config_path = tmp_path / "migration.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    instantiate = Mock(side_effect=AssertionError("connector must not be instantiated"))
    monkeypatch.setattr(cli, "instantiate_connector", instantiate)
    monkeypatch.setattr(
        sys, "argv", ["migration-platform", "--config", str(config_path), "--mode", mode]
    )
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 2
    output = capsys.readouterr().err
    assert "[FAILED] Migration Mode Validation" in output
    assert f"Requested mode: {mode}" in output
    assert f"Endpoint role: {role}" in output
    assert "No database changes were performed." in output
    instantiate.assert_not_called()


def test_collection_operations_are_delegated(monkeypatch):
    source = MongoSourceConnector({"database": "example"})
    delegated = Mock(return_value={"one": Mock(kind="ordinary")})
    monkeypatch.setattr("core.connectors.mongodb.source.discover", delegated)
    source._db = Mock()
    assert source.list_objects() == ["one"]
    delegated.assert_called_once_with(source._db, source._config, "source", None)


def test_no_duplicate_monolithic_mongodb_module():
    connector_root = Path(__file__).parents[2] / "core" / "connectors"
    assert not (connector_root / "mongodb.py").exists()
    assert (connector_root / "mongodb" / "source.py").is_file()
    assert (connector_root / "mongodb" / "target.py").is_file()
    assert (connector_root / "mongodb" / "cdc.py").is_file()
