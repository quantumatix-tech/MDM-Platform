"""
Rich terminal progress display for the Migration Platform.

Auto-installs `rich` on first run via the driver_installer.
Falls back to plain text output if rich cannot be installed.
"""
from __future__ import annotations

import sys
import time
from typing import Any

from core.driver_installer import ensure_driver

# ---------------------------------------------------------------------------
# Attempt to install and import rich
# ---------------------------------------------------------------------------
try:
    ensure_driver("rich", "rich")
    from rich.console import Console
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    _RICH_AVAILABLE = True
except Exception:
    _RICH_AVAILABLE = False


# ---------------------------------------------------------------------------
# Phase definitions (display order)
# ---------------------------------------------------------------------------
_PHASE_LABELS: list[tuple[str, str]] = [
    ("connect",            "Connect"),
    ("ensure_database",    "Ensure Database"),
    ("extensions",         "Extensions"),
    ("schemas",            "Schemas"),
    ("custom_types",       "Custom Types"),
    ("create_sequences",   "Create Sequences"),
    ("create_tables",      "Create Tables"),
    ("create_partitions",  "Create Partitions"),
    ("data",               "Migrate Data"),
    ("apply_constraints",  "Indexes + Constraints"),
    ("row_level_security", "Row-Level Security"),
    ("advance_sequences",  "Advance Sequences"),
    ("views",              "Views"),
    ("materialized_views", "Materialized Views"),
    ("functions",          "Functions & Procs"),
    ("triggers",           "Triggers"),
    ("comments",           "Comments"),
    ("grants",             "Grants"),
    ("validation",         "Validation"),
]
_PHASE_KEYS = [k for k, _ in _PHASE_LABELS]
_MONGODB_PHASE_LABELS = [
    ("connect", "Connect"), ("mongodb_preflight", "MongoDB Preflight"),
    ("full_target_sync", "MongoDB FULL Preparation"), ("data", "Load BSON Documents"),
    ("mongodb_metadata_sync", "Indexes and Validators"),
    ("mongodb_view_sync", "MongoDB Views"), ("mongodb_security_sync", "MongoDB Security"),
    ("mongodb_content_validation", "BSON Validation"),
]


def _object_column_label(mongodb: bool) -> str:
    """Use the engine's object terminology in the shared terminal summary."""
    return "Collection" if mongodb else "Table"


def _stats_column_labels(mongodb: bool) -> tuple[str, str, str, str, str]:
    if mongodb:
        return (
            "Collection", "SOURCE documents read", "TARGET acknowledged",
            "Failed operations", "Rate",
        )
    return "Table", "Source", "Migrated", "Failed", "Rate"


def _phase_result_state(value: Any) -> str:
    """Normalize persisted phase results into the terminal checklist states."""
    if isinstance(value, dict):
        raw = value.get("status")
    else:
        raw = value
    status = str(raw or "").strip().casefold().replace("-", "_").replace(" ", "_")
    if status in {"success", "passed", "completed", "complete"}:
        return "completed"
    if status in {"disabled", "not_applicable", "notapplicable", "n/a"}:
        return "not applicable"
    if status in {"skipped", "skip"}:
        return "skipped"
    if status in {"failed", "failure", "error", "blocked", "uncertain", "partial_success", "mismatch"}:
        return "failed"
    return "pending"


class RichProgressDisplay:
    """
    Live terminal display that integrates with the orchestrator via
    update_status() / record_table_stats() — same interface as StatusServer.
    """

    def __init__(self, run_id: str, mode: str, *, mongodb: bool = False) -> None:
        self._run_id = run_id
        self._mode = mode
        self._mongodb = mongodb
        self._start_time = time.time()
        self._current_phase = "idle"
        self._progress = 0
        self._errors: list[str] = []
        self._table_stats: dict[str, dict[str, Any]] = {}
        self._phases_done: list[str] = []
        self._phase_states: dict[str, str] = {}
        self._live: Any = None
        self._console: Any = None

    # ------------------------------------------------------------------ public API
    def update_status(self, phase: str, progress: int, errors: list[str] | None = None) -> None:
        prev = self._current_phase
        if prev and prev != "idle" and prev != phase:
            base = prev.split(":")[0].strip().replace(" ", "_").lower()
            if base not in self._phases_done:
                self._phases_done.append(base)
        self._current_phase = phase
        self._progress = progress
        if errors:
            self._errors = list(errors)
        if self._live and _RICH_AVAILABLE:
            self._live.update(self._render())

    def record_table_stats(self, table: str, source_rows: int, success: int, failure: int) -> None:
        self._table_stats[table] = {"source": source_rows, "success": success, "failure": failure}
        if self._live and _RICH_AVAILABLE:
            self._live.update(self._render())

    def apply_mongodb_result(self, result: dict[str, Any]) -> None:
        """Populate terminal MongoDB totals and phase states from the run result."""
        phases = result.get("phases", {})
        if not isinstance(phases, dict):
            return
        full_sync = phases.get("full_target_sync", {})
        if not isinstance(full_sync, dict):
            full_sync = {}
        data_phase = phases.get("data", {})
        data_tables = data_phase.get("tables", {}) if isinstance(data_phase, dict) else {}
        object_stats = phases.get("mongodb_objects", {})
        if not isinstance(object_stats, dict):
            object_stats = {}
        objects = phases.get("discover", {}).get("objects", [])
        if not objects:
            objects = full_sync.get("collections_discovered", [])
        for name in objects:
            item = object_stats.get(name, {})
            outcome = data_tables.get(name, {}) if isinstance(data_tables, dict) else {}
            if not isinstance(item, dict):
                item = {}
            if not isinstance(outcome, dict):
                outcome = {}
            source = item.get("documents_read", outcome.get("documents_read", 0)) or 0
            success = item.get("success", 0) or 0
            failure = item.get("failure", 0) or 0
            if str(outcome.get("status", "")).upper() == "FAILED" and not failure:
                failure = 1
            self._table_stats[name] = {
                "source": int(source), "success": int(success), "failure": int(failure),
                "status": _phase_result_state(outcome),
            }

        preflight = phases.get("mongodb_preflight", {})
        preflight_security = preflight.get("security", {}) if isinstance(preflight, dict) else {}
        security_result = phases.get("mongodb_security_sync")
        if security_result is None and isinstance(preflight_security, dict):
            security_result = preflight_security.get("status")
        security_state = (
            "not applicable" if security_result is None
            else _phase_result_state(security_result)
        )
        phase_results = {
            "connect": phases.get("connect"),
            "mongodb_preflight": preflight,
            "full_target_sync": full_sync,
            "data": data_phase,
            "mongodb_metadata_sync": phases.get("mongodb_metadata_sync"),
            "mongodb_view_sync": phases.get("mongodb_view_sync"),
            "mongodb_security_sync": security_result,
            "mongodb_content_validation": phases.get("mongodb_content_validation"),
        }
        self._phase_states = {}
        run_status = str(result.get("status", "")).casefold()
        for key, value in phase_results.items():
            if key == "mongodb_security_sync":
                self._phase_states[key] = security_state
            elif value is None:
                self._phase_states[key] = "pending" if key in {"connect", "mongodb_preflight"} else "skipped"
            else:
                self._phase_states[key] = _phase_result_state(value)
        if run_status in {"success", "completed"}:
            self._progress = 100
        if self._live and _RICH_AVAILABLE:
            self._live.update(self._render())

    def prompt(self, message: str) -> str:
        """Pause Rich Live so interactive approval is visible and usable."""
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RuntimeError(
                "Oracle legacy permission approval requires an interactive terminal; "
                "rerun from a terminal and confirm the exact displayed permission set"
            )
        live = self._live
        was_started = bool(live and getattr(live, "is_started", False))
        if was_started:
            live.stop()
        try:
            if self._console:
                self._console.print(message, markup=False)
            return input()
        finally:
            if was_started:
                live.start(refresh=True)

    # ------------------------------------------------------------------ context manager
    def __enter__(self) -> "RichProgressDisplay":
        if _RICH_AVAILABLE:
            # force_terminal + legacy_windows=False avoids the cp1252 Win32 renderer
            # that cannot encode Unicode/emoji characters.
            self._console = Console(force_terminal=True, legacy_windows=False)
            self._live = Live(
                self._render(),
                console=self._console,
                refresh_per_second=4,
                screen=False,
            )
            self._live.__enter__()
        else:
            print(f"[Migration Platform] Run ID: {self._run_id}  Mode: {self._mode}")
        return self

    def __exit__(self, *args: Any) -> None:
        if self._live:
            try:
                self._live.__exit__(*args)
            except Exception:
                pass
        if _RICH_AVAILABLE and self._console:
            try:
                self._print_final_summary()
            except Exception:
                pass

    # ------------------------------------------------------------------ rendering
    def _elapsed(self) -> str:
        s = int(time.time() - self._start_time)
        return f"{s // 60:02d}:{s % 60:02d}"

    def _render(self) -> Any:
        if not _RICH_AVAILABLE:
            return ""

        # ---- Header (ASCII-safe, no emoji for Windows cp1252 compat) ----
        elapsed = self._elapsed()
        pct = self._progress
        header_text = Text()
        header_text.append("  >> Migration Platform", style="bold bright_white")
        header_text.append(f"     Run: {self._run_id[:16]}...  ", style="dim")
        header_text.append(f"Mode: {self._mode.upper()}  ", style="cyan bold")
        header_text.append(f"Elapsed: {elapsed}", style="yellow")
        header = Panel(header_text, style="bright_black", padding=(0, 1))

        # ---- Progress bar ----
        pct_color = "green" if pct == 100 else ("yellow" if pct > 50 else "cyan")
        bar_filled = int(pct * 40 / 100)
        bar = "#" * bar_filled + "-" * (40 - bar_filled)
        progress_text = Text()
        progress_text.append(f"  |{bar}|  ", style=pct_color)
        progress_text.append(f"{pct}%  ", style=f"bold {pct_color}")
        progress_text.append("  Current: ", style="dim")
        progress_text.append(self._current_phase, style="bold white")
        err_count = len(self._errors)
        err_str = f"  ! {err_count} error{'s' if err_count != 1 else ''}" if err_count else "  OK No errors"
        err_style = "bold red" if err_count else "dim green"
        progress_text.append(f"    {err_str}", style=err_style)
        progress_panel = Panel(progress_text, title="[bold]Overall Progress[/bold]",
                               border_style="bright_black", padding=(0, 1))

        # ---- Phase checklist ----
        phase_table = Table.grid(padding=(0, 1))
        phase_table.add_column(width=1, no_wrap=True)   # icon col — must be 1 char wide
        phase_table.add_column(no_wrap=True)
        for key, label in (_MONGODB_PHASE_LABELS if self._mongodb else _PHASE_LABELS):
            state = self._phase_states.get(key)
            done = state == "completed" if state is not None else key in self._phases_done
            active = self._current_phase.lower().startswith(key) or self._current_phase.lower() == key
            if state == "completed" or (state is None and done):
                icon, style = "v", "bold green"
                lbl_style = "white"
            elif state == "failed":
                icon, style, lbl_style = "x", "bold red", "bold red"
            elif state == "skipped":
                icon, style, lbl_style = "-", "yellow", "yellow"
            elif state == "not applicable":
                icon, style, lbl_style = "○", "dim", "dim"
            elif state == "pending":
                icon, style, lbl_style = "…", "dim", "dim"
            elif active:
                icon, style = ">", "bold cyan"
                lbl_style = "bold cyan"
            else:
                icon, style = "-", "dim"
                lbl_style = "dim"
            status_label = f"  {state.upper()}" if state is not None else ""
            phase_table.add_row(Text(icon, style=style), Text(label + status_label, style=lbl_style))
        phase_panel = Panel(phase_table, title="[bold]Phases[/bold]",
                            border_style="bright_black", padding=(0, 1))

        # ---- Table stats ----
        stats_table = Table(show_header=True, header_style="bold dim", box=None,
                            padding=(0, 1), show_edge=False)
        labels = _stats_column_labels(self._mongodb)
        stats_table.add_column(labels[0], style="white", no_wrap=True)
        stats_table.add_column(labels[1], justify="right", style="dim")
        stats_table.add_column(labels[2], justify="right", style="green")
        stats_table.add_column(labels[3], justify="right")
        stats_table.add_column(labels[4], justify="right")

        if self._table_stats:
            for tname, s in self._table_stats.items():
                src = s.get("source", 0)
                suc = s.get("success", 0)
                fail = s.get("failure", 0)
                rate = f"{int(suc/src*100)}%" if src > 0 else "—"
                fail_style = "bold red" if fail > 0 else "dim"
                stats_table.add_row(
                    tname[:24],
                    f"{src:,}",
                    f"{suc:,}",
                    Text(str(fail), style=fail_style),
                    rate,
                )
        else:
            stats_table.add_row("—", "—", "—", "—", "—")

        stats_panel = Panel(stats_table, title="[bold]Collection Statistics[/bold]" if self._mongodb else "[bold]Table Statistics[/bold]",
                            border_style="bright_black", padding=(0, 1))

        # ---- Bottom row (two columns) ----
        from rich.columns import Columns as RColumns
        bottom = RColumns([phase_panel, stats_panel], equal=False, expand=True)

        from rich.console import Group
        return Group(header, progress_panel, bottom)

    def _print_final_summary(self) -> None:
        if not _RICH_AVAILABLE or not self._console:
            return
        total_src = sum(s.get("source", 0) for s in self._table_stats.values())
        total_suc = sum(s.get("success", 0) for s in self._table_stats.values())
        total_fail = sum(s.get("failure", 0) for s in self._table_stats.values())
        rate = f"{int(total_suc/total_src*100)}%" if total_src > 0 else "—"
        status_icon = "✓" if not self._errors else "⚠"
        status_style = "bold green" if not self._errors else "bold yellow"
        elapsed = self._elapsed()

        summary = Table.grid(padding=(0, 2))
        summary.add_column(style="dim", min_width=20)
        summary.add_column(style="bold white")
        summary.add_row("Run ID", self._run_id)
        summary.add_row("Mode", self._mode.upper())
        summary.add_row("Duration", elapsed)
        migrated_count = (
            sum(item.get("status") == "completed" for item in self._table_stats.values())
            if self._mongodb else len(self._table_stats)
        )
        summary.add_row("Collections migrated" if self._mongodb else "Tables migrated", str(migrated_count))
        summary.add_row("BSON documents read" if self._mongodb else "Total rows", f"{total_src:,}")
        summary.add_row("Documents acknowledged" if self._mongodb else "Migrated", f"{total_suc:,}")
        summary.add_row("Failed", f"{total_fail:,}")
        summary.add_row("Success rate", rate)
        summary.add_row("Errors", str(len(self._errors)))
        self._console.print(
            Panel(summary, title=f"[{status_style}]{status_icon} Migration Complete[/{status_style}]",
                  border_style="green" if not self._errors else "yellow", padding=(1, 2))
        )


# ---------------------------------------------------------------------------
# Fallback: no-op display (when rich is unavailable)
# ---------------------------------------------------------------------------
class NoopProgressDisplay:
    def __init__(self, *, mongodb: bool = False) -> None:
        self._mongodb = mongodb

    def update_status(self, phase: str, progress: int, errors: list[str] | None = None) -> None:
        print(f"[{progress:3d}%] {phase}" + (f" ({len(errors)} errors)" if errors else ""))

    def record_table_stats(self, table: str, source_rows: int, success: int, failure: int) -> None:
        unit = "MongoDB documents acknowledged" if self._mongodb else "rows migrated"
        print(f"  → {table}: {success}/{source_rows} {unit}, {failure} failed")

    def prompt(self, message: str) -> str:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RuntimeError(
                "Oracle legacy permission approval requires an interactive terminal; "
                "rerun from a terminal and confirm the exact displayed permission set"
            )
        return input(message)

    def __enter__(self) -> "NoopProgressDisplay":
        return self

    def __exit__(self, *args: Any) -> None:
        pass


def create_progress_display(run_id: str, mode: str, *, mongodb: bool = False) -> RichProgressDisplay | NoopProgressDisplay:
    """Factory that returns the best available progress display."""
    if _RICH_AVAILABLE:
        return RichProgressDisplay(run_id, mode, mongodb=mongodb)
    return NoopProgressDisplay(mongodb=mongodb)
