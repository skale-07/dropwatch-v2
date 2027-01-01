"""The Markdown aggregator: what lands in JOBS.md."""

from __future__ import annotations

from dropwatch.markdown_export import build_markdown, write_markdown
from dropwatch.models import JobStatus, Term

from .conftest import make_job


def _store(storage, jobs):
    for job in jobs:
        storage.save_job(job)
    return storage


def test_jobs_md_groups_by_cycle_and_marks_priority(storage):
    _store(storage, [
        make_job(company="Anthropic", title="SWE Intern", term=Term.FALL_2027,
                 priority=True, apply_url="https://example.com/a",
                 canonical_apply_url="https://example.com/a"),
        make_job(company="Zoox", title="Intern", term=Term.SUMMER_2027,
                 apply_url="https://example.com/z",
                 canonical_apply_url="https://example.com/z"),
    ])
    targets, everything, count, total = build_markdown(storage)
    assert "## Fall 2027 (1)" in targets
    assert "## Summer 2027 (1)" in targets
    assert "**Anthropic**" in targets        # priority employers are bold
    assert "| Zoox |" in targets             # others are not
    assert "[Apply](https://example.com/a)" in targets
    assert count == 2 and total == 2


def test_jobs_md_leaves_out_closed_listings(storage):
    _store(storage, [
        make_job(company="Stripe", title="Open", term=Term.FALL_2027,
                 canonical_apply_url="https://example.com/open"),
        make_job(company="Stripe", title="Gone", term=Term.FALL_2027,
                 status=JobStatus.CLOSED,
                 canonical_apply_url="https://example.com/gone"),
    ])
    targets, _, _, total = build_markdown(storage)
    assert "| Open |" in targets
    assert "Gone" not in targets
    assert total == 1


def test_jobs_md_escapes_cells_that_would_break_the_table(storage):
    _store(storage, [
        make_job(company="Pipe | Corp", title="Intern [2027]", term=Term.FALL_2027,
                 canonical_apply_url="https://example.com/p"),
    ])
    targets, _, _, _ = build_markdown(storage)
    row = [l for l in targets.splitlines() if "Pipe" in l][0]
    # Six columns: seven unescaped delimiters, and the literal pipe escaped.
    assert row.count("|") - row.count("\\|") == 7
    assert "\\[2027\\]" in row           # not read as a broken link


def test_jobs_md_is_newest_first(storage):
    _store(storage, [
        make_job(company="Old Co", title="A", term=Term.FALL_2027,
                 employer_posted_at="2026-12-01",
                 canonical_apply_url="https://example.com/1"),
        make_job(company="New Co", title="B", term=Term.FALL_2027,
                 employer_posted_at="2027-01-01",
                 canonical_apply_url="https://example.com/2"),
    ])
    targets, _, _, _ = build_markdown(storage)
    assert targets.index("New Co") < targets.index("Old Co")


def test_write_markdown_produces_both_documents(storage, tmp_path):
    _store(storage, [make_job(company="Figma", term=Term.FALL_2027,
                              canonical_apply_url="https://example.com/f")])
    export = write_markdown(storage, directory=tmp_path)
    assert export.path.name == "JOBS.md"
    assert (tmp_path / "JOBS-ALL.md").is_file()
    assert "JOBS-ALL.md" in export.path.read_text()   # they link to each other
