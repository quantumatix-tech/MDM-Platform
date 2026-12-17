"""
Premium Migration Report Builder.

Generates two shareable artifacts:
- {run_id}.html — self-contained HTML report (dark theme, SVG charts, accordion details)
- {run_id}.json — structured JSON report (machine-readable)
"""
from __future__ import annotations

import html
import json
import math
import os
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import Any
from urllib.parse import quote


def _platform_version() -> str:
    """Version of the installed migration-platform distribution.

    Reads the same installed metadata as ``migration_platform.__version__`` so
    pyproject.toml stays the single source of truth. Returns "unknown" when the
    package is not installed (for example when running from a bare source tree),
    rather than raising, so report generation never fails over a version lookup.
    """
    try:
        return _pkg_version("migration-platform")
    except PackageNotFoundError:
        return "unknown"


# ---------------------------------------------------------------------------
# Phase registry (all 19 phases, in execution order)
# ---------------------------------------------------------------------------
_PHASE_META: list[tuple[str, str, str]] = [
    ("connect",            "Connect",                "🔌"),
    ("ensure_database",    "Ensure Database",        "🗄"),
    ("extensions",         "Extensions",             "🧩"),
    ("schemas",            "Schemas",                "📐"),
    ("custom_types",       "Custom Types",           "🔷"),
    ("create_sequences",   "Create Sequences",       "🔢"),
    ("create_tables",      "Create Tables",          "📋"),
    ("create_partitions",  "Create Partitions",      "🗂"),
    ("data",               "Migrate Data",           "📦"),
    ("apply_constraints",  "Indexes + Constraints",  "🔗"),
    ("row_level_security", "Row-Level Security",     "🔒"),
    ("advance_sequences",  "Advance Sequences",      "⏭"),
    ("views",              "Views",                  "👁"),
    ("materialized_views", "Materialized Views",     "📸"),
    ("functions",          "Functions & Procs",      "⚙"),
    ("triggers",           "Triggers",               "⚡"),
    ("comments",           "Comments",               "💬"),
    ("grants",             "Grants",                 "🛡"),
    ("oracle_schema_replacement_verification", "Oracle Replacement Verification", "🔎"),
    ("validation",         "Validation",             "✅"),
]

_MONGODB_PHASE_META: list[tuple[str, str, str]] = [
    ("connect", "Connect", "🔌"),
    ("mongodb_recovery", "MongoDB Recovery", "🔄"),
    ("mongodb_preflight", "MongoDB Preflight", "🔎"),
    ("full_target_sync", "MongoDB FULL Preparation", "🧹"),
    ("data", "MongoDB Document Load", "📦"),
    ("mongodb_metadata_sync", "MongoDB Indexes and Validators", "🗂"),
    ("mongodb_view_sync", "MongoDB Views", "👁"),
    ("mongodb_security_sync", "MongoDB Users and Roles", "🔐"),
    ("mongodb_content_validation", "MongoDB BSON Validation", "✅"),
]

_MONGODB_RELATIONAL_PHASES = {
    "extensions", "schemas", "custom_types", "create_sequences", "create_tables",
    "create_partitions", "apply_constraints", "row_level_security", "views",
    "materialized_views", "apply_sequence_ownership", "advance_sequences",
    "functions", "synonyms", "triggers", "grants", "comments",
}


def _fmt_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(seconds), 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m2 = divmod(m, 60)
    return f"{h}h {m2:02d}m {s:02d}s"


def _fmt_rows(n: int | None) -> str:
    if n is None:
        return "—"
    return f"{n:,}"


def _svg_donut(success: int, failure: int, total: int) -> str:
    """Generate an SVG donut chart showing success vs failure ratio."""
    if total == 0:
        return ""
    cx, cy, r_outer, r_inner = 80, 80, 70, 45
    rate = success / total if total > 0 else 1.0
    1.0 - rate

    def arc_path(start_angle: float, end_angle: float, ro: float, ri: float) -> str:
        def pt(a: float, radius: float) -> tuple[float, float]:
            rad = math.radians(a - 90)
            return cx + radius * math.cos(rad), cy + radius * math.sin(rad)
        x1, y1 = pt(start_angle, ro)
        x2, y2 = pt(end_angle, ro)
        x3, y3 = pt(end_angle, ri)
        x4, y4 = pt(start_angle, ri)
        large = 1 if (end_angle - start_angle) > 180 else 0
        return (f"M {x1:.2f} {y1:.2f} "
                f"A {ro} {ro} 0 {large} 1 {x2:.2f} {y2:.2f} "
                f"L {x3:.2f} {y3:.2f} "
                f"A {ri} {ri} 0 {large} 0 {x4:.2f} {y4:.2f} Z")

    success_deg = rate * 360
    fail_deg = 360 - success_deg

    paths = ""
    if success > 0:
        paths += f'<path d="{arc_path(0, success_deg - 0.5 if fail_deg > 0.5 else success_deg, r_outer, r_inner)}" fill="#10b981" opacity="0.9"/>'
    if failure > 0:
        paths += f'<path d="{arc_path(success_deg + 0.5 if success > 0 else 0, 360, r_outer, r_inner)}" fill="#ef4444" opacity="0.9"/>'

    pct_label = f"{int(rate * 100)}%"
    return f"""<svg width="160" height="160" viewBox="0 0 160 160" xmlns="http://www.w3.org/2000/svg">
  <circle cx="{cx}" cy="{cy}" r="{r_outer}" fill="#1f2937"/>
  {paths}
  <circle cx="{cx}" cy="{cy}" r="{r_inner}" fill="#0a0f1e"/>
  <text x="{cx}" y="{cy}" text-anchor="middle" dominant-baseline="middle"
        font-size="18" font-weight="700" font-family="system-ui" fill="#f9fafb">{pct_label}</text>
  <text x="{cx}" y="{cy + 18}" text-anchor="middle" dominant-baseline="middle"
        font-size="10" font-family="system-ui" fill="#9ca3af">success</text>
</svg>"""


def _svg_bar_chart(table_stats: dict[str, dict], max_width: int = 420) -> str:
    """Generate a horizontal bar chart for rows per table."""
    if not table_stats:
        return ""
    max_rows = max((s.get("source", 0) for s in table_stats.values()), default=1) or 1
    bar_h = 22
    gap = 8
    label_w = 130
    padding = 20
    n = len(table_stats)
    height = padding * 2 + n * (bar_h + gap)
    bars = ""
    for i, (name, stats) in enumerate(table_stats.items()):
        src = stats.get("source", 0)
        suc = stats.get("success", 0)
        fail = stats.get("failure", 0)
        y = padding + i * (bar_h + gap)
        bar_max = max_width - label_w - 60
        success_w = int((suc / max_rows) * bar_max) if max_rows > 0 else 0
        fail_w = int((fail / max_rows) * bar_max) if max_rows > 0 else 0
        bars += f"""
  <text x="{label_w - 8}" y="{y + bar_h//2 + 4}" text-anchor="end" font-size="11"
        font-family="system-ui" fill="#9ca3af">{html.escape(name[:18])}</text>
  <rect x="{label_w}" y="{y}" width="{success_w}" height="{bar_h}" rx="4" fill="#10b981" opacity="0.85"/>
  <rect x="{label_w + success_w}" y="{y}" width="{fail_w}" height="{bar_h}" rx="4" fill="#ef4444" opacity="0.85"/>
  <text x="{label_w + success_w + fail_w + 6}" y="{y + bar_h//2 + 4}" font-size="10"
        font-family="system-ui" fill="#6b7280">{_fmt_rows(src)}</text>"""

    return f"""<svg width="{max_width}" height="{height}" xmlns="http://www.w3.org/2000/svg">
  <rect width="{max_width}" height="{height}" fill="transparent"/>
  {bars}
</svg>"""


def _count_phase(val: Any) -> int:
    """Count of discrete items reported by a phase value."""
    if isinstance(val, dict):
        return len(val)
    if isinstance(val, list):
        return len(val)
    return 0


def _phase_label(val: Any) -> str:
    """Human-readable short label for a phase value."""
    if isinstance(val, dict):
        status = val.get("status") or val.get("strategy") or "ok"
        count = _count_phase(val)
        return f"{status} ({count} item{'s' if count != 1 else ''})"
    if isinstance(val, list):
        return f"{len(val)} item{'s' if len(val) != 1 else ''}"
    if isinstance(val, str):
        return val[:90]
    return str(val)


def _is_skipped(val: Any) -> bool:
    if isinstance(val, dict):
        return str(val.get("status", "")).lower() == "skipped" or "skipped" in str(val.get("reason", "")).lower()
    if isinstance(val, str):
        return "skipped" in val.lower()
    return False


class ReportBuilder:
    def __init__(
        self,
        result: dict[str, Any],
        start_time: float,
        end_time: float,
        manifest: dict[str, Any] | None = None,
        audit_log_path: str | None = None,
    ) -> None:
        self._result = result
        self._start_time = start_time
        self._end_time = end_time
        self._manifest = manifest
        self._audit_log_path = audit_log_path
        self._output_directory = "reports"

    def _duration(self) -> float:
        return round(self._end_time - self._start_time, 2)

    def _ts(self, t: float) -> str:
        return datetime.fromtimestamp(t, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    # ------------------------------------------------------------------
    # JSON
    # ------------------------------------------------------------------
    def build_json(self) -> dict[str, Any]:
        errors = list(self._result.get("errors", []) or [])
        top_error = self._result.get("error") or self._result.get("cdc_error")
        if top_error and not errors:
            errors = [str(top_error)]
        phases = self._result.get("phases", {})
        if isinstance(phases, dict) and (
            "mongodb_preflight" in phases or "mongodb_recovery" in phases
        ):
            phases = {
                key: value for key, value in phases.items()
                if key not in _MONGODB_RELATIONAL_PHASES
            }
        report = {
            "report_version": "2.0",
            "platform_version": _platform_version(),
            "run_id": self._result.get("run_id"),
            "mode": self._result.get("mode"),
            "started_at": self._ts(self._start_time),
            "completed_at": self._ts(self._end_time),
            "duration_seconds": self._duration(),
            "status": self._result.get("status"),
            "phases": phases,
            "error": top_error or ("; ".join(str(error) for error in errors) or None),
            "errors": errors,
        }
        if self._manifest is not None:
            report["runtime_manifest"] = self._manifest
        return report

    # ------------------------------------------------------------------
    # HTML section helpers
    # ------------------------------------------------------------------
    def _kv_section(self, title: str, icon: str, items: list[tuple[str, str]]) -> str:
        if not items:
            return ""
        rows = "".join(
            f'<tr><td class="td-table">{html.escape(str(k))}</td><td class="td-num">{html.escape(str(v))}</td></tr>' for k, v in items
        )
        return f"""<section class="section">
        <h2 class="section-title">{icon} {title}</h2>
        <table class="data-table"><thead><tr><th>Object</th><th style="text-align:right">Count</th></tr></thead>
        <tbody>{rows}</tbody></table>
      </section>"""

    def _detail_section(self, title: str, icon: str, detail_html: str) -> str:
        if not detail_html:
            return ""
        return f"""<section class="section">
        <h2 class="section-title">{icon} {title}</h2>
        <div style="overflow-x:auto">{detail_html}</div>
      </section>"""

    def _phase_table(self, key: str, phases: dict[str, Any]) -> str:
        val = phases.get(key)
        if val is None:
            return ""
        rows = ""
        if isinstance(val, dict):
            for k, v in val.items():
                rows += f'<tr><td class="td-table">{k}</td><td class="td-num">{v}</td></tr>'
        elif isinstance(val, list):
            for item in val:
                rows += f'<tr><td class="td-table">{item}</td><td class="td-num">—</td></tr>'
        else:
            rows += f'<tr><td class="td-table">value</td><td class="td-num">{val}</td></tr>'
        if not rows:
            rows = '<tr><td colspan=2 style="text-align:center;color:#4b5563">None</td></tr>'
        return f"""<table class="data-table"><thead><tr><th>Object</th><th style="text-align:right">Status</th></tr></thead>
        <tbody>{rows}</tbody></table>"""

    def _schemas_section(self, phases: dict[str, Any]) -> str:
        schemas = phases.get("schemas", {})
        if not schemas:
            return ""
        items = [(str(k), str(v)) for k, v in schemas.items()]
        return self._kv_section("Schemas", "📐", items)

    def _custom_types_section(self, phases: dict[str, Any]) -> str:
        types = phases.get("custom_types", {})
        if not types:
            return ""
        items = [(str(k), str(v)) for k, v in types.items()]
        return self._kv_section("Custom Types (UDTs)", "🔷", items)

    def _views_mqts_aliases_section(self, phases: dict[str, Any]) -> str:
        blocks = []
        views = phases.get("views")
        if views:
            blocks.append(("Views", "👁", self._phase_table("views", phases)))
        mqts = phases.get("materialized_views")
        if mqts:
            blocks.append(("Materialized Query Tables", "📸", self._phase_table("materialized_views", phases)))
        aliases = phases.get("aliases")
        if aliases:
            blocks.append(("Aliases", "🔗", self._phase_table("aliases", phases)))
        if not blocks:
            return ""
        detail = ""
        for title, icon, table in blocks:
            detail += f"<h4 style='margin:1rem 0 0.4rem;color:#818cf8'>{icon} {title}</h4>{table}"
        return self._detail_section("Views, MQTs & Aliases", "👁", detail)

    def _sequences_section(self, phases: dict[str, Any]) -> str:
        blocks = []
        create_seqs = phases.get("create_sequences")
        if create_seqs:
            blocks.append(("Sequences Created", "🔢", self._phase_table("create_sequences", phases)))
        advance_seqs = phases.get("advance_sequences")
        if advance_seqs:
            blocks.append(("Sequences Advanced", "⏭", self._phase_table("advance_sequences", phases)))
        if not blocks:
            return ""
        detail = ""
        for title, icon, table in blocks:
            detail += f"<h4 style='margin:1rem 0 0.4rem;color:#818cf8'>{icon} {title}</h4>{table}"
        return self._detail_section("Sequences & Identity Columns", "🔢", detail)

    def _constraints_section(self, phases: dict[str, Any]) -> str:
        constraints = phases.get("apply_constraints")
        if not constraints:
            return ""
        items = [(str(k), str(v)) for k, v in constraints.items()]
        return self._kv_section("Indexes, PKs, FKs & Constraints", "🔗", items)

    def _partitions_section(self, phases: dict[str, Any]) -> str:
        partitions = phases.get("create_partitions")
        if not partitions:
            return ""
        items = [(str(k), str(v)) for k, v in partitions.items()]
        return self._kv_section("Partitioned Tables", "🗂", items)

    def _routines_triggers_section(self, phases: dict[str, Any]) -> str:
        blocks = []
        funcs = phases.get("functions")
        if funcs:
            blocks.append(("Functions & Procedures", "⚙", self._phase_table("functions", phases)))
        triggers = phases.get("triggers")
        if triggers:
            blocks.append(("Triggers", "⚡", self._phase_table("triggers", phases)))
        if not blocks:
            return ""
        detail = ""
        for title, icon, table in blocks:
            detail += f"<h4 style='margin:1rem 0 0.4rem;color:#818cf8'>{icon} {title}</h4>{table}"
        return self._detail_section("Functions, Procedures & Triggers", "⚙", detail)

    def _grants_section(self, phases: dict[str, Any]) -> str:
        grants = phases.get("grants")
        if not grants:
            return ""
        if isinstance(grants, dict):
            items = [(str(k), str(v)) for k, v in grants.items()]
        else:
            items = [(str(g), "—") for g in grants]
        return self._kv_section("Grants", "🛡", items)

    def _validation_section(self, phases: dict[str, Any]) -> str:
        validation = phases.get("validation", {})
        if not validation:
            return ""
        checks = validation.get("checks", {})
        v_mode = validation.get("mode", "")
        v_status = validation.get("status", "")
        rows_val = ""
        total = 0
        matched = 0
        for obj, check in checks.items():
            match = bool(check.get("match", False))
            src_c = check.get("source_count", "—")
            tgt_c = check.get("target_count", "—")
            total += 1
            if match:
                matched += 1
            rows_val += f"""<tr>
          <td class="td-table">{html.escape(obj)}</td>
          <td class="td-num">{src_c}</td>
          <td class="td-num">{tgt_c}</td>
          <td><span class="badge-small {'badge-success' if match else 'badge-error'}">{'MATCH' if match else 'MISMATCH'}</span></td>
        </tr>"""
        summary = f"{matched}/{total} checks passed"
        val_html = f"""<section class="section">
        <h2 class="section-title">✅ Validation <span class="section-sub">({v_mode})</span></h2>
        <div style="font-size:0.88rem;color:var(--muted);margin-bottom:0.5rem">Status: {v_status} &nbsp;•&nbsp; {summary}</div>
        <table class="data-table"><thead><tr><th>Table</th><th style="text-align:right">Source</th><th style="text-align:right">Target</th><th>Result</th></tr></thead>
        <tbody>{rows_val or '<tr><td colspan=4 style="text-align:center;color:#4b5563">No validation data</td></tr>'}</tbody></table>
      </section>"""
        return val_html

    def _full_sync_section(self, phases: dict[str, Any]) -> str:
        fts = phases.get("full_target_sync")
        data = phases.get("data")
        if not fts and not data:
            return ""
        lines = []
        if isinstance(fts, dict):
            lines.append(f"<div>Strategy: {html.escape(str(fts.get('strategy', '—')))}</div>")
            status = str(fts.get("status", "—"))
            lines.append(f"<div>Status: <span class='badge-{'success' if status=='success' else 'error'}'>{html.escape(status)}</span></div>")
            cleared = fts.get("cleared")
            if cleared is not None:
                lines.append(f"<div>Cleared objects: {len(cleared) if isinstance(cleared, list) else cleared}</div>")
            if "collections_discovered" in fts:
                lines.append(f"<div>Collections discovered: {len(fts['collections_discovered'])}</div>")
            if "created" in fts:
                lines.append(f"<div>Collections created: {len(fts['created'])}</div>")
            if "managed_collections_cleared" in fts:
                lines.append(f"<div>Managed collections cleared: {len(fts['managed_collections_cleared'])}</div>")
            if "documents_removed" in fts:
                lines.append(f"<div>Documents removed: {fts['documents_removed']}</div>")
            for key, label in (
                ("documents_attempted", "Documents attempted"),
                ("documents_loaded", "Documents acknowledged by TARGET (inserted or matched)"),
                ("documents_failed", "Documents failed"),
                ("documents_uncertain", "Documents with uncertain outcomes"),
                ("batches_processed", "Batches processed"),
            ):
                if key in fts:
                    lines.append(f"<div>{label}: {fts[key]}</div>")
            if fts.get("retry_attempts"):
                lines.append(f"<div>Retry attempts: {html.escape(str(fts['retry_attempts']))}</div>")
            metadata = fts.get("metadata")
            if isinstance(metadata, dict):
                lines.append(
                    f"<div>Metadata synchronization: {html.escape(str(metadata.get('status', 'pending')))}</div>"
                )
                lines.append(
                    f"<div>Indexes created: {len(metadata.get('indexes_created_after_load', []))}; "
                    f"managed indexes removed: {len(metadata.get('indexes_removed_before_load', []))}; "
                    f"validators applied: {len(metadata.get('validators_applied', []))}</div>"
                )
                if metadata.get("ttl_validation_limited"):
                    lines.append(
                        "<div>TTL indexes present: background expiration may affect exact document-count validation.</div>"
                    )
                if metadata.get("failed_operations"):
                    lines.append(
                        f"<div>Metadata failures: {len(metadata['failed_operations'])}</div>"
                    )
            views = fts.get("views")
            if isinstance(views, dict):
                lines.append(
                    f"<div>MongoDB views: {html.escape(str(views.get('status', 'pending')))}; "
                    f"{len(views.get('created', []))} created; {len(views.get('updated', []))} updated; "
                    f"{len(views.get('unchanged', []))} unchanged; {len(views.get('removed', []))} removed; "
                    f"{len(views.get('preserved', []))} independent preserved; "
                    f"{len(views.get('failed', []))} failed</div>"
                )
                if views.get("failed"):
                    lines.append(f"<div>View failures: {len(views['failed'])}</div>")
            if "obsolete_managed_collections_removed" in fts:
                lines.append(f"<div>Obsolete managed collections removed: {len(fts['obsolete_managed_collections_removed'])}</div>")
            if "independent_collections_preserved" in fts:
                lines.append(f"<div>Independent collections preserved: {len(fts['independent_collections_preserved'])}</div>")
            if fts.get("failed_operations"):
                lines.append(f"<div>Failed operations: {len(fts['failed_operations'])}</div>")
            if fts.get("partial_target_state") not in (None, "none"):
                lines.append(f"<div>Partial TARGET state: {html.escape(str(fts['partial_target_state']))}</div>")
            if fts.get("reason"):
                lines.append(f"<div>Reason: {html.escape(str(fts['reason']))}</div>")
        if isinstance(data, dict):
            if "mongodb_preflight" in phases or "mongodb_recovery" in phases:
                lines.append(f"<div>Document load status: {data.get('status', '—')}</div>")
                lines.append(f"<div>SOURCE BSON documents read: {data.get('documents_read', 0)}</div>")
                lines.append(f"<div>Documents acknowledged by TARGET: {data.get('success', '—')}</div>")
                lines.append(f"<div>Failed document operations: {data.get('failure', '—')}</div>")
            else:
                lines.append(f"<div>Data load status: {data.get('status', '—')}</div>")
                lines.append(f"<div>Total source rows: {data.get('total_rows', '—')}</div>")
                lines.append(f"<div>Loaded rows: {data.get('success', '—')}</div>")
                lines.append(f"<div>Failed rows: {data.get('failure', '—')}</div>")
        bson_validation = phases.get("mongodb_content_validation")
        if isinstance(bson_validation, dict):
            for collection, counts in bson_validation.get("collections", {}).items():
                lines.append(
                    f"<div>BSON validation {html.escape(str(collection))}: "
                    f"{counts.get('source_documents_read', 0)} SOURCE physical reads, "
                    f"{counts.get('target_documents_read', 0)} TARGET physical reads; "
                    f"{counts.get('source_unique_documents', 0)} unique SOURCE documents, "
                    f"{counts.get('target_unique_documents', 0)} unique TARGET documents</div>"
                )
        if phases.get("target_modifications") is not None:
            label = "TARGET modifications" if "mongodb_preflight" in phases else "Target modifications"
            lines.append(
                f"<div>{label}: {html.escape(str(phases['target_modifications']))}</div>"
            )
        detail = "".join(f"<div style='margin:0.25rem 0'>{line}</div>" for line in lines)
        title = "MongoDB FULL Synchronization Status" if "mongodb_preflight" in phases else "FULL Replacement Status"
        return self._detail_section(title, "📦", detail)

    def _mongodb_security_section(self, phases: dict[str, Any]) -> str:
        security = phases.get("mongodb_security_sync")
        if security is None:
            security = phases.get("mongodb_preflight", {}).get("security")
        if not isinstance(security, dict):
            return ""
        return self._detail_section(
            "MongoDB Users, Roles & Privileges", "🔐",
            "<pre>" + html.escape(json.dumps(security, indent=2, default=str)) + "</pre>",
        )

    def _skipped_section(self, phases: dict[str, Any]) -> str:
        entries: list[tuple[str, str]] = []
        for key, val in phases.items():
            if key in ("data", "validation", "full_target_sync"):
                continue
            if _is_skipped(val):
                entries.append((key, _phase_label(val)))
        if not entries:
            return ""
        rows = "".join(f'<tr><td class="td-table">{k}</td><td>{v}</td></tr>' for k, v in entries)
        return f"""<section class="section">
        <h2 class="section-title">⏭ Skipped / Unsupported Operations <span class="section-sub">(explicit reasons)</span></h2>
        <table class="data-table"><thead><tr><th>Phase</th><th>Reason</th></tr></thead>
        <tbody>{rows}</tbody></table>
      </section>"""

    # ------------------------------------------------------------------
    # HTML
    # ------------------------------------------------------------------
    def build_html(self) -> str:
        data = self.build_json()
        status = data.get("status") or "unknown"
        phases = data.get("phases", {})
        mode = data.get("mode", "full")
        is_mongodb = "mongodb_preflight" in phases or "mongodb_recovery" in phases
        run_id = data.get("run_id", "—")
        duration = _fmt_duration(self._duration())

        # ---- Collect table-level stats ----
        objects: list[str] = phases.get("discover", {}).get("objects", [])
        table_stats: dict[str, dict] = {}
        total_src = total_suc = total_fail = 0
        data_table_outcomes = phases.get("data", {}).get("tables", {})
        for obj in objects:
            stats = phases.get("mongodb_objects", phases) if "mongodb_preflight" in phases else phases
            od = stats.get(obj, {})
            src = od.get("source_rows", od.get("initial_sync_rows", 0)) or 0
            if is_mongodb:
                src = od.get("documents_read", 0) or 0
            suc = od.get("success", 0) or 0
            fail = od.get("failure", 0) or 0
            outcome = data_table_outcomes.get(obj, {})
            table_status = outcome.get("status", od.get("status", "NOT RUN"))
            table_reason = outcome.get("reason", od.get("reason", ""))
            table_stats[obj] = {
                "source": src, "success": suc, "failure": fail,
                "status": table_status, "reason": table_reason,
            }
            total_src += src
            total_suc += suc
            total_fail += fail

        # ---- Object category counts ----
        schemas_count = _count_phase(phases.get("schemas"))
        custom_types_count = _count_phase(phases.get("custom_types"))
        views_count = _count_phase(phases.get("views"))
        mqts_count = _count_phase(phases.get("materialized_views"))
        sequences_count = _count_phase(phases.get("create_sequences")) + _count_phase(
            phases.get("advance_sequences")
        )
        functions_count = _count_phase(phases.get("functions"))
        triggers_count = _count_phase(phases.get("triggers"))
        grants_count = _count_phase(phases.get("grants"))

        mongo_data = phases.get("data", {}) if is_mongodb else {}
        mongo_sync = phases.get("full_target_sync", {}) if is_mongodb else {}
        mongo_views = phases.get("mongodb_view_sync", {}) if is_mongodb else {}
        mongo_source_inventory = (
            phases.get("mongodb_preflight", {}).get("endpoints", {})
            .get("source", {}).get("inventory", {})
            if is_mongodb else {}
        )
        mongo_document_reads = (
            int(mongo_data.get("documents_read", 0)) if isinstance(mongo_data, dict) else 0
        )
        mongo_collection_count = (
            len(mongo_sync.get("collections_discovered", []))
            if isinstance(mongo_sync, dict) and "collections_discovered" in mongo_sync
            else sum(
                item.get("kind") not in {"system", "view"}
                for item in mongo_source_inventory.values()
                if isinstance(item, dict)
            )
        )
        mongo_view_count = (
            sum(len(mongo_views.get(key, [])) for key in
                ("created", "updated", "unchanged", "removed", "preserved"))
            if isinstance(mongo_views, dict) else 0
        )

        success_rate = f"{int(total_suc / total_src * 100)}%" if total_src > 0 else "—"

        # ---- Status badge ----
        if status in ("success", "completed"):
            status_label, badge_class = "COMPLETED", "badge-success"
        elif status in ("failed", "cdc_failed"):
            status_label, badge_class = "FAILED", "badge-error"
        else:
            status_label, badge_class = status.upper(), "badge-warn"

        # ---- Phase timeline rows ----
        timeline_rows = ""
        is_mongodb_report = "mongodb_preflight" in phases or "mongodb_recovery" in phases
        if is_mongodb_report:
            # Recovery is an operation-specific phase, not a normal FULL stage.
            # Keep it in the timeline only when this run actually performed it.
            timeline_phase_registry = [
                phase for phase in _MONGODB_PHASE_META
                if phase[0] != "mongodb_recovery" or "mongodb_recovery" in phases
            ]
        else:
            timeline_phase_registry = _PHASE_META
        for key, label, icon in timeline_phase_registry:
            phase_val = phases.get(key)
            if phase_val is None:
                row_status, row_class = "skipped", "phase-skip"
            elif isinstance(phase_val, str) and phase_val.startswith("error"):
                row_status, row_class = "error", "phase-error"
            elif isinstance(phase_val, dict) and (
                str(phase_val.get("status", "")).lower() in {"failed", "error"}
                or phase_val.get("error")
            ):
                row_status, row_class = "error", "phase-error"
            elif isinstance(phase_val, dict) and str(phase_val.get("status", "")).lower() in {
                "uncertain", "unsupported", "skipped", "blocked"
            }:
                row_status = str(phase_val.get("status")).lower()
                row_class = "phase-warn"
            else:
                row_status, row_class = "success", "phase-success"

            # Summarise phase detail
            detail = ""
            if isinstance(phase_val, dict):
                count = len(phase_val)
                detail = f"{count} item{'s' if count != 1 else ''}"
            elif isinstance(phase_val, list):
                detail = f"{len(phase_val)} item{'s' if len(phase_val) != 1 else ''}"
            elif isinstance(phase_val, str):
                detail = phase_val[:80]

            row_icon = "✓" if row_class == "phase-success" else ("✗" if row_class == "phase-error" else "—")
            timeline_rows += f"""
        <div class="phase-row {row_class}">
          <div class="phase-dot">{row_icon}</div>
          <div class="phase-info">
            <div class="phase-name">{icon} {label}</div>
            <div class="phase-detail">{detail or '—'}</div>
          </div>
          <div class="phase-badge">{row_status}</div>
        </div>"""

        # ---- Data table rows ----
        data_rows = ""
        for obj, stats in table_stats.items():
            src = stats["source"]
            suc = stats["success"]
            fail = stats["failure"]
            rate_pct = int(suc / src * 100) if src > 0 else 100
            rate_label = f"{rate_pct}%"
            bar_color = "#10b981" if fail == 0 else "#f59e0b"
            row_class = "" if fail == 0 else "row-warn"
            table_name = html.escape(str(obj))
            table_status = html.escape(str(stats["status"]))
            table_reason = html.escape(str(stats["reason"]))
            data_rows += f"""
        <tr class="{row_class}">
          <td class="td-table">{table_name}</td>
          <td class="td-num">{_fmt_rows(src)}</td>
          <td class="td-num" style="color:#34d399">{_fmt_rows(suc)}</td>
          <td class="td-num" style="color:{'#f87171' if fail > 0 else '#4b5563'}">{fail:,}</td>
          <td><div class="mini-bar-bg"><div class="mini-bar-fill" style="width:{rate_pct}%;background:{bar_color}"></div></div></td>
          <td class="td-num">{rate_label}</td>
          <td><span class="badge-small">{table_status}</span></td>
          <td>{table_reason or '—'}</td>
        </tr>"""

        if not data_rows:
            empty_label = "No collection data" if is_mongodb else "No table data"
            data_rows = f'<tr><td colspan="8" style="text-align:center;color:#4b5563">{empty_label}</td></tr>'

        # ---- Validation ----
        validation = phases.get("validation", {})
        val_html = ""
        validation_object_label = "Collection" if is_mongodb else "Table"
        if validation and isinstance(validation, dict):
            checks = validation.get("checks", {})
            v_mode = validation.get("mode", "")
            rows_val = ""
            for obj, check in checks.items():
                match = check.get("match", False)
                src_c = check.get("source_count", "—")
                tgt_c = check.get("target_count", "—")
                rows_val += f"""<tr>
          <td class="td-table">{html.escape(obj)}</td>
          <td class="td-num">{src_c}</td>
          <td class="td-num">{tgt_c}</td>
          <td><span class="badge-small {'badge-success' if match else 'badge-error'}">{'MATCH' if match else 'MISMATCH'}</span></td>
        </tr>"""
            val_html = f"""<section class="section">
        <h2 class="section-title">✅ Validation <span class="section-sub">({v_mode})</span></h2>
        <table class="data-table"><thead><tr><th>{validation_object_label}</th><th>Source</th><th>Target</th><th>Result</th></tr></thead>
        <tbody>{rows_val or '<tr><td colspan=4 style="text-align:center;color:#4b5563">No validation data</td></tr>'}</tbody></table>
      </section>"""

        # ---- Errors ----
        preflight_html = ""
        if mongo_report := phases.get("mongodb_preflight"):
            preflight_html = self._detail_section(
                "MongoDB preflight and capabilities", "",
                "<pre>" + html.escape(json.dumps(mongo_report, indent=2)) + "</pre>",
            )
        error_html = ""
        errors = data.get("errors", []) or []
        failures = phases.get("object_failures", []) or []
        if failures or errors or data.get("error"):
            if failures:
                error_items = "".join(
                    "<li><strong>[{}] {}</strong>: {}</li>".format(
                        html.escape(str(item.get("phase", "migration"))),
                        html.escape(str(item.get("object", "<unknown>"))),
                        html.escape(str(item.get("error", "Migration failed"))),
                    )
                    for item in failures
                )
            else:
                error_items = "".join(
                    f"<li>{html.escape(str(error))}</li>" for error in errors
                )
            if not error_items and data.get("error"):
                error_items = f"<li>{html.escape(str(data['error']))}</li>"
            error_html = f"""<section class="section error-section">
        <h2 class="section-title" style="color:#f87171">⚠ Errors</h2>
        <ul>{error_items}</ul>
      </section>"""

        # ---- Runtime Manifest ----
        manifest_html = ""
        manifest = data.get("runtime_manifest")
        if manifest:
            # Format manifest for display
            import json as _json
            manifest_json = _json.dumps(manifest, indent=2, default=str)
            manifest_html = f"""<section class="section">
        <h2 class="section-title">📋 Runtime Manifest <span class="section-sub">(schema v{manifest.get('schema_version', '1.0')})</span></h2>
        <details class="accordion-item" open>
          <summary class="accordion-summary">📋 Runtime Environment Manifest</summary>
          <pre class="accordion-body" style="max-height: 500px;">{manifest_json}</pre>
        </details>
      </section>"""

        # ---- Charts ----
        donut = _svg_donut(total_suc, total_fail, total_src)
        bar_chart = _svg_bar_chart(table_stats)
        if is_mongodb:
            summary_cards = f"""<div class="summary-card green"><div class="card-icon">🗂</div><div class="card-label">Collections discovered</div><div class="card-value">{mongo_collection_count}</div></div>
    <div class="summary-card blue"><div class="card-icon">📦</div><div class="card-label">SOURCE BSON documents read</div><div class="card-value">{_fmt_rows(mongo_document_reads)}</div></div>
    <div class="summary-card purple"><div class="card-icon">✅</div><div class="card-label">Documents acknowledged by TARGET</div><div class="card-value">{_fmt_rows(total_suc)}</div></div>
    <div class="summary-card amber"><div class="card-icon">👁</div><div class="card-label">MongoDB views synchronized</div><div class="card-value">{mongo_view_count}</div></div>
    <div class="summary-card amber"><div class="card-icon">⏱</div><div class="card-label">Duration</div><div class="card-value" style="font-size:1.5rem">{duration}</div></div>
    <div class="summary-card purple"><div class="card-icon">📈</div><div class="card-label">Document acknowledgement rate</div><div class="card-value">{success_rate}</div></div>"""
        else:
            summary_cards = f"""<div class="summary-card green"><div class="card-icon">📋</div><div class="card-label">Tables Migrated</div><div class="card-value">{len(objects)}</div></div>
    <div class="summary-card blue"><div class="card-icon">📦</div><div class="card-label">Total Rows</div><div class="card-value">{_fmt_rows(total_src)}</div></div>
    <div class="summary-card purple"><div class="card-icon">✅</div><div class="card-label">Success Rate</div><div class="card-value">{success_rate}</div></div>
    <div class="summary-card amber"><div class="card-icon">⏱</div><div class="card-label">Duration</div><div class="card-value" style="font-size:1.5rem">{duration}</div></div>
    <div class="summary-card blue"><div class="card-icon">📐</div><div class="card-label">Schemas</div><div class="card-value">{schemas_count}</div></div>
    <div class="summary-card green"><div class="card-icon">🔷</div><div class="card-label">Custom Types</div><div class="card-value">{custom_types_count}</div></div>
    <div class="summary-card purple"><div class="card-icon">👁</div><div class="card-label">Views</div><div class="card-value">{views_count}</div></div>
    <div class="summary-card amber"><div class="card-icon">📸</div><div class="card-label">MQTs</div><div class="card-value">{mqts_count}</div></div>
    <div class="summary-card blue"><div class="card-icon">🔢</div><div class="card-label">Sequences</div><div class="card-value">{sequences_count}</div></div>
    <div class="summary-card purple"><div class="card-icon">⚙</div><div class="card-label">Functions/Procs</div><div class="card-value">{functions_count}</div></div>
    <div class="summary-card amber"><div class="card-icon">⚡</div><div class="card-label">Triggers</div><div class="card-value">{triggers_count}</div></div>
    <div class="summary-card green"><div class="card-icon">🛡</div><div class="card-label">Grants</div><div class="card-value">{grants_count}</div></div>"""

        # ---- Phase accordion details ----
        accordion_items = ""
        phase_registry = (
            _MONGODB_PHASE_META
            if "mongodb_preflight" in phases or "mongodb_recovery" in phases
            else _PHASE_META
        )
        for key, label, icon in phase_registry:
            val = phases.get(key)
            if val is None:
                continue
            raw = json.dumps(val, indent=2, default=str) if not isinstance(val, str) else val
            raw = html.escape(raw[:4000])
            accordion_items += f"""
        <details class="accordion-item">
          <summary class="accordion-summary">{icon} {label}</summary>
          <pre class="accordion-body">{raw}</pre>
        </details>"""

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <meta name="description" content="Migration Platform Report — Run {run_id}"/>
  <title>Migration Report — {run_id[:12]}…</title>
  <style>
    :root {{
      --bg:#0a0f1e; --surface:#111827; --surface2:#1a2234;
      --border:#1f2937; --border2:#2d3748;
      --primary:#6366f1; --primary-glow:rgba(99,102,241,0.15);
      --success:#10b981; --error:#ef4444; --warn:#f59e0b;
      --text:#f9fafb; --muted:#9ca3af; --muted2:#6b7280;
    }}
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html {{ scroll-behavior: smooth; }}
    body {{ background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', sans-serif; line-height: 1.6; }}

    /* Hero */
    .hero {{ background: linear-gradient(135deg, #1e1b4b 0%, #0f172a 50%, #0a0f1e 100%); padding: 3rem 2rem 2.5rem; text-align: center; border-bottom: 1px solid var(--border); position: relative; overflow: hidden; }}
    .hero::before {{ content: ''; position: absolute; inset: 0; background: radial-gradient(ellipse at 50% 0%, rgba(99,102,241,0.15), transparent 60%); pointer-events: none; }}
    .hero-logo {{ font-size: 2.5rem; font-weight: 800; background: linear-gradient(90deg, #818cf8, #c084fc, #60a5fa); -webkit-background-clip: text; -webkit-text-fill-color: transparent; background-clip: text; margin-bottom: 0.5rem; }}
    .hero-subtitle {{ color: var(--muted); font-size: 0.9rem; margin-bottom: 1.5rem; }}
    .hero-badges {{ display: flex; gap: 0.75rem; justify-content: center; flex-wrap: wrap; margin-bottom: 1.5rem; }}
    .run-id-label {{ font-family: 'Menlo', 'Monaco', 'Courier New', monospace; font-size: 0.78rem; color: var(--muted2); background: var(--surface2); border: 1px solid var(--border); border-radius: 0.4rem; padding: 0.25rem 0.6rem; }}

    /* Badges */
    .badge-success {{ background: rgba(16,185,129,0.15); color: #34d399; border: 1px solid rgba(16,185,129,0.35); padding: 0.3rem 1rem; border-radius: 9999px; font-weight: 700; font-size: 0.85rem; display: inline-block; }}
    .badge-error   {{ background: rgba(239,68,68,0.15);  color: #f87171; border: 1px solid rgba(239,68,68,0.35);  padding: 0.3rem 1rem; border-radius: 9999px; font-weight: 700; font-size: 0.85rem; display: inline-block; }}
    .badge-warn    {{ background: rgba(245,158,11,0.15); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); padding: 0.3rem 1rem; border-radius: 9999px; font-weight: 700; font-size: 0.85rem; display: inline-block; }}
    .badge-small   {{ padding: 0.15rem 0.5rem; border-radius: 0.3rem; font-size: 0.75rem; font-weight: 600; }}
    .badge-mode    {{ background: var(--primary-glow); color: #818cf8; border: 1px solid rgba(99,102,241,0.35); padding: 0.3rem 1rem; border-radius: 9999px; font-weight: 600; font-size: 0.82rem; display: inline-block; }}

    /* Layout */
    .container {{ max-width: 1100px; margin: 0 auto; padding: 2.5rem 1.5rem; }}

    /* Summary cards */
    .summary-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 1rem; margin-bottom: 2.5rem; }}
    .summary-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 1rem; padding: 1.5rem; transition: border-color 0.2s, transform 0.2s; position: relative; overflow: hidden; }}
    .summary-card::before {{ content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px; border-radius: 1rem 1rem 0 0; }}
    .summary-card.green::before {{ background: linear-gradient(90deg, var(--success), #059669); }}
    .summary-card.blue::before  {{ background: linear-gradient(90deg, var(--primary), #4f46e5); }}
    .summary-card.purple::before {{ background: linear-gradient(90deg, #c084fc, #9333ea); }}
    .summary-card.amber::before {{ background: linear-gradient(90deg, var(--warn), #d97706); }}
    .summary-card:hover {{ border-color: var(--border2); transform: translateY(-2px); }}
    .card-icon {{ font-size: 1.5rem; margin-bottom: 0.5rem; }}
    .card-label {{ font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.1em; color: var(--muted); margin-bottom: 0.35rem; }}
    .card-value {{ font-size: 2rem; font-weight: 700; }}

    /* Sections */
    .section {{ margin-bottom: 2.5rem; }}
    .section-title {{ font-size: 1.1rem; font-weight: 700; margin-bottom: 1.25rem; color: var(--text); }}
    .section-sub {{ font-size: 0.8rem; font-weight: 400; color: var(--muted); margin-left: 0.5rem; }}

    /* Phase timeline */
    .phase-timeline {{ display: flex; flex-direction: column; gap: 0; }}
    .phase-row {{ display: grid; grid-template-columns: 2rem 1fr auto; align-items: center; gap: 0.75rem; padding: 0.6rem 1rem; border-left: 3px solid var(--border); background: var(--surface); margin-bottom: 2px; border-radius: 0 0.5rem 0.5rem 0; transition: background 0.15s; }}
    .phase-row:hover {{ background: var(--surface2); }}
    .phase-success {{ border-left-color: var(--success); }}
    .phase-error   {{ border-left-color: var(--error); }}
    .phase-skip    {{ border-left-color: var(--border); opacity: 0.5; }}
    .phase-dot {{ font-size: 0.9rem; text-align: center; }}
    .phase-success .phase-dot {{ color: var(--success); }}
    .phase-error   .phase-dot {{ color: var(--error); }}
    .phase-skip    .phase-dot {{ color: var(--muted2); }}
    .phase-name {{ font-size: 0.9rem; font-weight: 600; }}
    .phase-detail {{ font-size: 0.78rem; color: var(--muted); margin-top: 0.1rem; font-family: monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 400px; }}
    .phase-badge {{ font-size: 0.7rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; padding: 0.15rem 0.5rem; border-radius: 0.3rem; }}
    .phase-success .phase-badge {{ background: rgba(16,185,129,0.15); color: #34d399; }}
    .phase-error .phase-badge {{ background: rgba(239,68,68,0.15); color: #f87171; }}
    .phase-skip .phase-badge {{ background: var(--surface2); color: var(--muted2); }}

    /* Data table */
    .data-table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
    .data-table thead {{ background: var(--surface2); }}
    .data-table th {{ padding: 0.65rem 1rem; text-align: left; font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); border-bottom: 1px solid var(--border2); }}
    .data-table td {{ padding: 0.65rem 1rem; border-bottom: 1px solid var(--border); }}
    .data-table tbody tr:hover {{ background: var(--surface2); }}
    .td-table {{ font-weight: 600; font-family: 'Menlo','Monaco','Courier New',monospace; font-size: 0.82rem; }}
    .td-num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .mini-bar-bg {{ height: 8px; background: var(--border2); border-radius: 9999px; overflow: hidden; min-width: 80px; }}
    .mini-bar-fill {{ height: 100%; border-radius: 9999px; transition: width 0.3s; }}
    .row-warn td {{ background: rgba(245,158,11,0.03); }}

    /* Charts */
    .charts-grid {{ display: grid; grid-template-columns: auto 1fr; gap: 2rem; align-items: center; padding: 1.5rem; background: var(--surface); border: 1px solid var(--border); border-radius: 1rem; }}
    @media (max-width: 600px) {{ .charts-grid {{ grid-template-columns: 1fr; }} }}
    .chart-label {{ font-size: 0.78rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); margin-bottom: 0.75rem; }}
    .donut-legend {{ display: flex; flex-direction: column; gap: 0.4rem; margin-top: 0.75rem; }}
    .legend-item {{ display: flex; align-items: center; gap: 0.5rem; font-size: 0.8rem; }}
    .legend-dot {{ width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }}

    /* Accordion */
    .accordion {{ background: var(--surface); border: 1px solid var(--border); border-radius: 1rem; overflow: hidden; }}
    .accordion-item {{ border-bottom: 1px solid var(--border); }}
    .accordion-item:last-child {{ border-bottom: none; }}
    .accordion-summary {{ list-style: none; padding: 0.85rem 1.25rem; font-size: 0.88rem; font-weight: 600; cursor: pointer; display: flex; align-items: center; gap: 0.5rem; transition: background 0.15s; user-select: none; }}
    .accordion-summary:hover {{ background: var(--surface2); }}
    .accordion-summary::marker {{ display: none; }}
    details[open] .accordion-summary {{ color: var(--primary); background: var(--surface2); }}
    .accordion-body {{ padding: 1rem 1.25rem; font-family: 'Menlo','Monaco','Courier New',monospace; font-size: 0.78rem; line-height: 1.7; color: var(--muted); white-space: pre-wrap; word-break: break-word; background: var(--bg); border-top: 1px solid var(--border); max-height: 300px; overflow-y: auto; }}

    /* Error section */
    .error-section {{ background: rgba(239,68,68,0.05); border: 1px solid rgba(239,68,68,0.25); border-radius: 1rem; padding: 1.5rem; }}
    .error-pre {{ font-family: monospace; font-size: 0.82rem; color: #fca5a5; white-space: pre-wrap; word-break: break-word; }}

    /* Footer */
    footer {{ text-align: center; padding: 2.5rem 1.5rem; color: var(--muted2); font-size: 0.78rem; border-top: 1px solid var(--border); margin-top: 1rem; }}
    footer a {{ color: var(--muted); text-decoration: none; }}

    /* Print */
    @media print {{
      body {{ background: white; color: #111; }}
      .hero {{ background: #f8fafc; border-bottom: 2px solid #e2e8f0; }}
      .hero-logo {{ -webkit-text-fill-color: #4338ca; color: #4338ca; }}
      .summary-card, .section {{ break-inside: avoid; }}
    }}
  </style>
</head>
<body>

<!-- Hero -->
<header class="hero">
  <div class="hero-logo">🚀 Migration Report</div>
  <div class="hero-subtitle">Migration Platform — End-to-End Data Migration</div>
  <div class="hero-badges">
    <span class="{badge_class}">{status_label}</span>
    <span class="badge-mode">{mode.upper()}</span>
  </div>
  <div class="run-id-label">Run ID: {run_id}</div>
</header>

<div class="container">

  <!-- Summary Cards -->
  <div class="summary-grid">{summary_cards}
  </div>

  <!-- Charts -->
  {'<section class="section"><h2 class="section-title">📊 Migration Overview</h2><div class="charts-grid"><div><div class="chart-label">Success Ratio</div>' + donut + '<div class="donut-legend"><div class="legend-item"><div class="legend-dot" style="background:#10b981"></div><span>Migrated: ' + _fmt_rows(total_suc) + '</span></div><div class="legend-item"><div class="legend-dot" style="background:#ef4444"></div><span>Failed: ' + str(total_fail) + '</span></div></div></div><div><div class="chart-label">' + ('Documents per Collection' if is_mongodb else 'Rows Per Table') + '</div>' + bar_chart + '</div></div></section>' if table_stats else ''}

  <!-- Phase Timeline -->
  <section class="section">
    <h2 class="section-title">🗓 Migration Timeline <span class="section-sub">({len(timeline_phase_registry)} phases)</span></h2>
    <div class="phase-timeline">{timeline_rows}
    </div>
  </section>

  <!-- Data Migration Table -->
  {'<section class="section"><h2 class="section-title">📦 ' + ('MongoDB Document Migration' if is_mongodb else 'Data Migration') + ' <span class="section-sub">(' + str(len(objects)) + (' collections' if is_mongodb else ' tables') + ')</span></h2><div style="overflow-x:auto"><table class="data-table"><thead><tr><th>' + ('Collection' if is_mongodb else 'Table') + '</th><th style="text-align:right">' + ('SOURCE documents read' if is_mongodb else 'Source Rows') + '</th><th style="text-align:right">' + ('TARGET acknowledged' if is_mongodb else 'Migrated') + '</th><th style="text-align:right">' + ('Failed operations' if is_mongodb else 'Failed') + '</th><th>Rate</th><th style="text-align:right">%</th><th>Status</th><th>Reason</th></tr></thead><tbody>' + data_rows + '</tbody></table></div></section>' if table_stats or is_mongodb else ''}

  <!-- Validation -->
  {val_html}

  <!-- Schemas & Custom Types -->
  {'' if is_mongodb else self._schemas_section(phases)}
  {'' if is_mongodb else self._custom_types_section(phases)}

  <!-- Views, MQTs & Aliases -->
  {'' if is_mongodb else self._views_mqts_aliases_section(phases)}

  <!-- Sequences & Identity Columns -->
  {'' if is_mongodb else self._sequences_section(phases)}

  <!-- Indexes, PKs, FKs & Constraints -->
  {'' if is_mongodb else self._constraints_section(phases)}

  <!-- Partitioned Tables -->
  {'' if is_mongodb else self._partitions_section(phases)}

  <!-- Functions, Procedures & Triggers -->
  {'' if is_mongodb else self._routines_triggers_section(phases)}

  <!-- Grants -->
  {'' if is_mongodb else self._grants_section(phases)}

  <!-- FULL Replacement Status -->
  {self._full_sync_section(phases)}

  <!-- MongoDB Security -->
  {self._mongodb_security_section(phases)}

  <!-- Skipped / Unsupported Operations -->
  {self._skipped_section(phases)}

  <!-- Phase Details (accordion) -->
  <section class="section">
    <h2 class="section-title">📋 Phase Details <span class="section-sub">(click to expand)</span></h2>
    <div class="accordion">{accordion_items or '<div style="padding:1.5rem;color:var(--muted);text-align:center">No phase details available</div>'}</div>
  </section>

  <!-- Runtime Manifest -->
  {manifest_html}

  <!-- Errors -->
  {error_html}
  {preflight_html}

</div>

<!-- Footer -->
<footer>
  <div>Generated by <strong>Migration Platform</strong> &nbsp;•&nbsp; v{data.get('platform_version')} &nbsp;•&nbsp; {self._ts(self._end_time)} &nbsp;•&nbsp; Report v2.0</div>
  <div style="margin-top:0.5rem">Started: {data.get('started_at')} &nbsp;→&nbsp; Completed: {data.get('completed_at')}</div>
  <div style="margin-top:0.5rem"><a href="{self._report_link(run_id, 'json')}">JSON report</a> &nbsp;•&nbsp; <a href="{self._audit_link(run_id)}">Audit log</a></div>
</footer>

</body>
</html>"""

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------
    def save(self, directory: str = "reports") -> tuple[str, str]:
        self._output_directory = directory
        os.makedirs(directory, exist_ok=True)
        run_id = self._result.get("run_id", "unknown")
        html_path = os.path.join(directory, f"{run_id}.html")
        json_path = os.path.join(directory, f"{run_id}.json")

        with open(html_path, "w", encoding="utf-8") as f:
            f.write(self.build_html())

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(self.build_json(), f, indent=2, default=str)

        return html_path, json_path

    def _report_link(self, run_id: Any, extension: str) -> str:
        return quote(f"{run_id}.{extension}", safe="-._~")

    def _audit_link(self, run_id: Any) -> str:
        audit_path = self._audit_log_path or os.path.join("logs", f"{run_id}.jsonl")
        if not os.path.isabs(audit_path):
            audit_path = os.path.abspath(audit_path)
        report_dir = os.path.abspath(self._output_directory)
        try:
            relative_path = os.path.relpath(audit_path, report_dir)
        except ValueError:
            relative_path = audit_path
        return quote(relative_path.replace(os.sep, "/"), safe="/-._~:")
