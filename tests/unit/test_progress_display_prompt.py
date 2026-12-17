import builtins
import io

import pytest

from core.progress_display import (
    NoopProgressDisplay,
    RichProgressDisplay,
    _object_column_label,
    _stats_column_labels,
)


class _TTY(io.StringIO):
    def isatty(self):
        return True


class _Console:
    def __init__(self):
        self.messages = []

    def print(self, message, **_kwargs):
        self.messages.append(message)


class _Live:
    is_started = True

    def __init__(self):
        self.events = []

    def stop(self):
        self.events.append("stop")
        self.is_started = False

    def start(self, refresh=False):
        self.events.append(("start", refresh))
        self.is_started = True


def _tty(monkeypatch):
    monkeypatch.setattr("sys.stdin", _TTY())
    monkeypatch.setattr("sys.stdout", _TTY())


def test_live_prompt_suspends_display_and_restores_it(monkeypatch):
    _tty(monkeypatch)
    display = RichProgressDisplay("run", "full")
    display._live = _Live()
    display._console = _Console()
    monkeypatch.setattr(builtins, "input", lambda: "APPROVE 1 LEGACY PERMISSIONS")

    answer = display.prompt("Type exact approval: ")

    assert answer == "APPROVE 1 LEGACY PERMISSIONS"
    assert display._live.events == ["stop", ("start", True)]
    assert display._live.is_started
    assert display._console.messages == ["Type exact approval: "]


@pytest.mark.parametrize("exception", [EOFError(), KeyboardInterrupt()])
def test_live_prompt_restores_display_after_eof_or_interrupt(monkeypatch, exception):
    _tty(monkeypatch)
    display = RichProgressDisplay("run", "full")
    display._live = _Live()
    display._console = _Console()

    def abort():
        raise exception

    monkeypatch.setattr(builtins, "input", abort)
    with pytest.raises(type(exception)):
        display.prompt("Type exact approval: ")
    assert display._live.events == ["stop", ("start", True)]
    assert display._live.is_started


def test_noop_prompt_supports_no_live_ui_and_rejects_noninteractive(monkeypatch):
    _tty(monkeypatch)
    monkeypatch.setattr(builtins, "input", lambda prompt: "typed")
    assert NoopProgressDisplay().prompt("approval: ") == "typed"

    class Pipe:
        def isatty(self):
            return False

    monkeypatch.setattr("sys.stdin", Pipe())
    with pytest.raises(RuntimeError, match="requires an interactive terminal"):
        NoopProgressDisplay().prompt("approval: ")


def test_terminal_dashboard_object_label_is_engine_specific():
    assert _object_column_label(mongodb=True) == "Collection"
    assert _object_column_label(mongodb=False) == "Table"
    assert _stats_column_labels(True) == (
        "Collection",
        "SOURCE documents read",
        "TARGET acknowledged",
        "Failed operations",
        "Rate",
    )
    assert _stats_column_labels(False) == ("Table", "Source", "Migrated", "Failed", "Rate")


def test_mongodb_terminal_summary_uses_result_statistics_and_phase_outcomes():
    display = RichProgressDisplay("run", "full", mongodb=True)
    display.apply_mongodb_result(
        {
            "status": "success",
            "phases": {
                "connect": "success",
                "mongodb_preflight": {"status": "passed", "security": {"status": "disabled"}},
                "discover": {"objects": ["billing", "patients"]},
                "mongodb_objects": {
                    "billing": {"documents_read": 5, "success": 5, "failure": 0},
                    "patients": {"documents_read": 3, "success": 3, "failure": 0},
                },
                "full_target_sync": {
                    "status": "success",
                    "collections_discovered": ["billing", "patients"],
                },
                "data": {
                    "status": "SUCCESS",
                    "tables": {
                        "billing": {"status": "SUCCESS", "documents_read": 5},
                        "patients": {"status": "SUCCESS", "documents_read": 3},
                    },
                },
                "mongodb_metadata_sync": {"status": "success"},
                "mongodb_view_sync": {"status": "not_applicable"},
                "mongodb_content_validation": {"status": "success"},
            },
        }
    )

    assert sum(item["source"] for item in display._table_stats.values()) == 8
    assert sum(item["success"] for item in display._table_stats.values()) == 8
    assert sum(item["status"] == "completed" for item in display._table_stats.values()) == 2
    assert display._progress == 100
    assert display._phase_states == {
        "connect": "completed",
        "mongodb_preflight": "completed",
        "full_target_sync": "completed",
        "data": "completed",
        "mongodb_metadata_sync": "completed",
        "mongodb_view_sync": "not applicable",
        "mongodb_security_sync": "not applicable",
        "mongodb_content_validation": "completed",
    }


def test_mongodb_phase_checklist_distinguishes_skipped_and_failed():
    display = RichProgressDisplay("run", "full", mongodb=True)
    display.apply_mongodb_result(
        {
            "status": "failed",
            "phases": {
                "connect": "success",
                "mongodb_preflight": {"status": "passed", "security": {"status": "disabled"}},
                "full_target_sync": {"status": "skipped"},
                "data": {"status": "SKIPPED", "tables": {}},
                "mongodb_metadata_sync": {"status": "failed"},
                "mongodb_view_sync": {"status": "skipped"},
                "mongodb_content_validation": {"status": "failed"},
            },
        }
    )
    assert display._phase_states["full_target_sync"] == "skipped"
    assert display._phase_states["data"] == "skipped"
    assert display._phase_states["mongodb_metadata_sync"] == "failed"
    assert display._phase_states["mongodb_view_sync"] == "skipped"
    assert display._phase_states["mongodb_security_sync"] == "not applicable"


def test_mongodb_compound_reporter_forwards_stats_to_terminal_and_web(monkeypatch):
    from migration_platform.__main__ import _CompoundReporter

    class Recorder:
        def __init__(self):
            self.records = []

        def record_table_stats(self, *values):
            self.records.append(values)

    web = Recorder()
    terminal = Recorder()
    messages = []
    monkeypatch.setattr("builtins.print", lambda message: messages.append(message))
    reporter = _CompoundReporter([web, terminal], mongodb=True)

    reporter.record_table_stats("billing", 8, 8, 0)

    assert web.records == [("billing", 8, 8, 0)]
    assert terminal.records == [("billing", 8, 8, 0)]
    assert len(messages) == 1 and "MongoDB documents acknowledged" in messages[0]
