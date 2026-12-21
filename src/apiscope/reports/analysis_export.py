"""Safe bounded JSON and Markdown exports for deterministic analysis."""

from __future__ import annotations

import html
import json
import re
from typing import Any

from apiscope.analysis.analysis_context import AnalysisContext
from apiscope.analysis.assistant_service import answer
from apiscope.analysis.quality_gate import GatePolicy

JSON_LIMIT = 2 * 1024 * 1024
MARKDOWN_LIMIT = 1024 * 1024


def analysis_document(context: AnalysisContext, policy: GatePolicy) -> dict[str, Any]:
    question_ids = (
        "run_overview",
        "tested_scope",
        "run_failures",
        "comparison_regressions",
        "coverage_gaps",
        "mutation_survivors",
        "quality_gate",
        "next_actions",
    )
    return {
        "run_id": context.run.run_id,
        "baseline_run_id": context.baseline.run_id if context.baseline else None,
        "answers": [
            answer(context, question_id, policy) for question_id in question_ids
        ],
    }


def render_json(document: dict[str, Any]) -> str:
    try:
        content = json.dumps(
            document, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid_export_data") from exc
    if len(content.encode("utf-8")) > JSON_LIMIT:
        raise ValueError("export_too_large")
    return content


def _safe_text(value: Any) -> str:
    text = str(value)
    text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))", "", text)
    text = "".join(
        char if ord(char) >= 32 and ord(char) != 127 else " " for char in text
    )
    text = html.escape(text, quote=True)
    return re.sub(r"([\\`*_{}\[\]()#+.!|>-])", r"\\\1", text)


def _safe_json(value: Any) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError, OverflowError):
        raw = "unavailable"
    return _safe_text(raw)


def render_markdown(document: dict[str, Any]) -> str:
    by_id = {item.get("question_id"): item for item in document.get("answers", [])}
    sections = [
        "# ApiScope Analysis",
        "",
        f"Run: {_safe_text(document.get('run_id', 'unknown'))}",
        "",
    ]

    def section(
        question_id: str, heading: str, evidence_keys: tuple[str, ...] = ()
    ) -> None:
        item = by_id.get(question_id, {})
        sections.extend(
            [
                f"## {_safe_text(heading)}",
                "",
                _safe_text(item.get("answer_summary", "Evidence unavailable.")),
                "",
            ]
        )
        details = item.get("evidence", {})
        for key in evidence_keys:
            if key in details and details[key] is not None:
                sections.extend(
                    [
                        f"### {_safe_text(key.replace('_', ' ').title())}",
                        "",
                        f"- {_safe_json(details[key])}",
                        "",
                    ]
                )
        if item.get("limitations"):
            sections.extend(
                [
                    "Limitations:",
                    *[f"- {_safe_text(x)}" for x in item["limitations"]],
                    "",
                ]
            )

    section("run_overview", "Run overview")
    section("tested_scope", "Tested scope")
    section("quality_gate", "Quality gate", ("gate",))
    section("run_failures", "Failure analysis", ("failures",))
    section("comparison_regressions", "Comparison and latency", ("comparison",))
    section("coverage_gaps", "Documented coverage", ("coverage",))
    section("mutation_survivors", "Mutation strength", ("mutation",))
    next_actions = by_id.get("next_actions", {})
    recommendations = next_actions.get("recommendations", [])
    sections.extend(["## Prioritized recommendations", ""])
    if recommendations:
        seen = set()
        for rec in recommendations:
            identity = (rec.get("code"), rec.get("summary"))
            if identity in seen:
                continue
            seen.add(identity)
            sections.append(
                f"- **{_safe_text(rec.get('priority', 'INFO'))}** {_safe_text(rec.get('summary', ''))}"
            )
    else:
        sections.append(
            "- No additional recommendations were generated from available evidence."
        )
    sections.append("")
    sections.append("## Limitations")
    sections.append("")
    limitations = sorted(
        {str(x) for item in by_id.values() for x in item.get("limitations", [])}
    )
    sections.extend(
        [
            *[f"- {_safe_text(x)}" for x in limitations],
            "- The report summarizes persisted evidence and does not infer application root causes.",
            "",
        ]
    )
    result = "\n".join(sections)
    if len(result.encode("utf-8")) > MARKDOWN_LIMIT:
        raise ValueError("export_too_large")
    return result
