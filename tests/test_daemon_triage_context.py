"""Tests for the LLM triage context bundle assembler."""
from otto.daemon import triage_context


def test_assemble_returns_dict_with_expected_keys(tmp_path):
    triage_template = tmp_path / "triage.md"
    triage_template.write_text("# Triage template body\n")
    docs_dir = tmp_path / "docs" / "archive"
    docs_dir.mkdir(parents=True)
    (docs_dir / "2026-01-01-foo.md").write_text("# Foo\nFirst paragraph here.\n\nSecond paragraph.")
    (docs_dir / "2026-01-02-bar.md").write_text("# Bar\nBar para.")
    roadmap = tmp_path / "docs" / "HYPOTHESIS-VALIDATION-ROADMAP.md"
    roadmap.write_text("# Roadmap")

    bundle = triage_context.assemble(
        raw_issue={"number": 100, "title": "Fix X", "body": "## Brief\nThe bug"},
        triage_template_path=triage_template,
        dedup_candidates=[{"number": 99, "title": "older bug", "url": "..."}],
        roadmap_path=roadmap,
        archive_dir=docs_dir,
        archive_limit=10,
    )
    assert "raw_issue" in bundle
    assert bundle["raw_issue"]["number"] == 100
    assert "triage_template" in bundle
    assert "Triage template body" in bundle["triage_template"]
    assert "dedup_candidates" in bundle
    assert bundle["dedup_candidates"][0]["number"] == 99
    assert "roadmap_excerpt" in bundle
    assert "archive_index" in bundle
    assert len(bundle["archive_index"]) == 2
    assert any("2026-01-02-bar" in entry["filename"] for entry in bundle["archive_index"])


def test_archive_limit_truncates(tmp_path):
    triage_template = tmp_path / "triage.md"
    triage_template.write_text("t")
    docs_dir = tmp_path / "docs" / "archive"
    docs_dir.mkdir(parents=True)
    for i in range(25):
        (docs_dir / f"2026-{i:02d}-doc.md").write_text(f"# Doc {i}")
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text("r")

    bundle = triage_context.assemble(
        raw_issue={"number": 1, "title": "t", "body": "b"},
        triage_template_path=triage_template,
        dedup_candidates=[],
        roadmap_path=roadmap,
        archive_dir=docs_dir,
        archive_limit=20,
    )
    assert len(bundle["archive_index"]) == 20  # most recent 20


def test_assemble_handles_missing_files_gracefully(tmp_path):
    """Should not raise when triage template, roadmap, or archive dir don't exist."""
    bundle = triage_context.assemble(
        raw_issue={"number": 1, "title": "t", "body": "b"},
        triage_template_path=tmp_path / "missing.md",
        dedup_candidates=[],
        roadmap_path=tmp_path / "missing-roadmap.md",
        archive_dir=tmp_path / "missing-dir",
        archive_limit=10,
    )
    assert bundle["triage_template"] == ""
    assert bundle["roadmap_excerpt"] == ""
    assert bundle["archive_index"] == []
