"""Assemble the LLM-facing context bundle for daemon triage.

Bundle composition is fixed and reproducible:
1. Raw issue (number, title, body) — what we're triaging.
2. Triage template — the instructions verbatim.
3. Dedup candidates — top ~10 from `gh search issues`.
4. Roadmap excerpt — first ~2 KB of a project vision/roadmap doc (if any).
5. Archive index — filenames + first paragraphs of recent docs/archive/ entries.

Kept in its own module so we can swap out the bundle composition without
touching the daemon tick loop.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _first_paragraph(text: str) -> str:
    for para in text.split("\n\n"):
        clean = para.strip()
        if clean:
            return clean[:300]
    return ""


def assemble(
    *,
    raw_issue: dict[str, Any],
    triage_template_path: Path,
    dedup_candidates: list[dict],
    roadmap_path: Path,
    archive_dir: Path,
    archive_limit: int = 20,
) -> dict[str, Any]:
    """Return a dict suitable for serializing into a single LLM prompt."""
    triage_template = (
        triage_template_path.read_text() if triage_template_path.exists() else ""
    )
    roadmap_excerpt = roadmap_path.read_text()[:2000] if roadmap_path.exists() else ""

    archive_index: list[dict] = []
    if archive_dir.exists() and archive_dir.is_dir():
        archive_files = sorted(
            (p for p in archive_dir.glob("*.md") if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )[:archive_limit]
        archive_index = [
            {"filename": p.name, "first_paragraph": _first_paragraph(p.read_text())}
            for p in archive_files
        ]

    return {
        "raw_issue": raw_issue,
        "triage_template": triage_template,
        "dedup_candidates": dedup_candidates,
        "roadmap_excerpt": roadmap_excerpt,
        "archive_index": archive_index,
    }
