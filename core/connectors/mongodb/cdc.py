from __future__ import annotations

from typing import Any

from core.connectors.base import ApplyResult, CDCEngine, ChangeEvent, TargetConnector
from core.connectors.mongodb._models import MongoDBCDCUnsupportedError


class MongoCDCEngine(CDCEngine):
    """Legacy compatibility surface; native MongoDB CDC is intentionally disabled."""

    _MESSAGE = "MongoDB CDC is disabled because MongoDB currently supports FULL migration only."

    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config

    def _unsupported(self) -> None:
        raise MongoDBCDCUnsupportedError(self._MESSAGE)

    def connect(self) -> None:
        self._unsupported()

    def start(self) -> None:
        self._unsupported()

    def poll_changes(self) -> list[ChangeEvent]:
        self._unsupported()

    def apply(self, events: list[ChangeEvent], target: TargetConnector) -> ApplyResult:
        self._unsupported()

    def checkpoint(self, result: ApplyResult) -> None:
        self._unsupported()
