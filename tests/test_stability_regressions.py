"""Regression coverage for the repeated December 2026 update failures."""

from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from test_pipeline_degradation import _site_root

from theory_daily.deduplicate import deduplicate
from theory_daily.demo import demo_papers
from theory_daily.health import validate_dist
from theory_daily.llm_curation import FakeCurationClient
from theory_daily.models import RunReport
from theory_daily.pipeline import _pending_candidate, _queue_pending, update
from theory_daily.render import _feed, load_published_papers
from theory_daily.storage import load_state, write_json


def test_atom_replaces_forbidden_xml_characters_but_preserves_metadata(settings) -> None:
    item = demo_papers()[0]
    item.decision.title_zh = "标题\x00\x0b & <数学> 𝛼"
    item.decision.abstract_zh = "摘要\x01\x1f\ufffe"
    item.paper.authors = ["姓\x0c名"]
    feed = ET.fromstring(_feed(settings, [item], datetime.now(UTC)))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    assert feed.findtext("a:entry/a:title", namespaces=ns) == "标题�� & <数学> 𝛼"
    assert feed.findtext("a:entry/a:summary", namespaces=ns) == "摘要���"
    assert feed.findtext("a:entry/a:author/a:name", namespaces=ns) == "姓�名"
    assert "\x00" in item.decision.title_zh


def test_validation_checks_atom_without_url(tmp_path: Path) -> None:
    (tmp_path / "feed.xml").write_text("<feed>\x0b</feed>")
    assert any("invalid Atom feed XML" in error for error in validate_dist(tmp_path))


def test_unreadable_archive_does_not_hide_other_papers(tmp_path: Path) -> None:
    item = demo_papers()[0]
    folder = tmp_path / "data" / "papers"
    write_json(folder / "valid.json", item)
    broken = folder / "broken.json.gz"
    broken.write_bytes(b"\x1f\x8b\x08")
    errors: list[str] = []
    assert load_published_papers(tmp_path, errors=errors) == [item]
    assert len(errors) == 1
    assert broken.exists()


def test_pending_failure_waits_but_new_arxiv_version_bypasses_cooldown(tmp_path: Path) -> None:
    item = demo_papers()[0]
    paper = item.paper.model_copy(update={"arxiv_version": 1})
    _queue_pending(tmp_path, paper, item.filter_result, "timeout", failed=True)
    assert not _pending_candidate(tmp_path, paper)
    revision = paper.model_copy(update={"arxiv_version": 2})
    assert _pending_candidate(tmp_path, revision)


def test_terminal_decision_skips_unchanged_input(tmp_path: Path) -> None:
    from theory_daily.pipeline import _filename

    item = demo_papers()[0]
    item.paper.arxiv_version = 1
    write_json(
        tmp_path / "data" / "cache" / "terminal" / _filename(item.paper.canonical_key),
        item,
    )
    assert not _pending_candidate(tmp_path, item.paper)
    assert _pending_candidate(
        tmp_path, item.paper.model_copy(update={"arxiv_version": 2})
    )


def test_dedup_favors_new_revision_and_does_not_grow_provenance(paper_factory) -> None:
    older = paper_factory(arxiv_version=1)
    newer = paper_factory(arxiv_version=2, abstract_en="Revised abstract")
    merged = deduplicate([older, newer, older])
    assert len(merged) == 1
    assert merged[0].arxiv_version == 2
    assert merged[0].abstract_en == "Revised abstract"
    assert len(merged[0].source_provenance) == 1


def test_source_checkpoint_independent_from_other_source(
    tmp_path, settings, topics, monkeypatch
) -> None:
    from requests import ReadTimeout

    def fail(*args, **kwargs):
        raise ReadTimeout("timeout")

    monkeypatch.setattr("theory_daily.pipeline.ArxivClient.fetch", lambda *a: ([], []))
    monkeypatch.setattr("theory_daily.pipeline.InspireClient.fetch", fail)
    root = _site_root(tmp_path)
    report = update(root, settings, topics, curation_client=FakeCurationClient([]))
    state = load_state(root)
    assert report.status == "degraded"
    assert state.last_arxiv_fetch is not None
    assert state.last_inspire_fetch is None
    assert state.last_successful_run is None


def test_release_failure_preserves_pending_input_and_previous_dist(
    tmp_path, settings, topics, monkeypatch
) -> None:
    from theory_daily.pipeline import _load_pending_queue

    item = demo_papers()[0]
    root = _site_root(tmp_path)
    (root / "dist").mkdir()
    (root / "dist" / "index.html").write_text("previous live site")
    _queue_pending(root, item.paper, item.filter_result, "pending")
    monkeypatch.setattr("theory_daily.pipeline.ArxivClient.fetch", lambda *a: ([], []))
    monkeypatch.setattr("theory_daily.pipeline.InspireClient.fetch", lambda *a: ([], []))
    monkeypatch.setattr("theory_daily.pipeline.filter_paper", lambda *a: item.filter_result)
    monkeypatch.setattr(
        "theory_daily.pipeline.curate_with_cache", lambda *a: (item.decision, False)
    )
    monkeypatch.setattr("theory_daily.pipeline.validate_dist", lambda *a, **k: ["bad XML"])
    with pytest.raises(RuntimeError, match="bad XML"):
        update(root, settings, topics, curation_client=FakeCurationClient([]))
    assert (root / "dist" / "index.html").read_text() == "previous live site"
    report = RunReport(started_at=datetime.now(UTC))
    assert _load_pending_queue(root, report)[0].canonical_key == item.paper.canonical_key
    assert load_state(root).last_arxiv_fetch is None


def test_model_failure_with_history_keeps_site_and_queue(
    tmp_path, settings, topics, monkeypatch
) -> None:
    from theory_daily.pipeline import _filename, _load_pending_queue

    previous, pending = demo_papers()[:2]
    root = _site_root(tmp_path)
    write_json(root / "data" / "papers" / _filename(previous.paper.canonical_key), previous)
    _queue_pending(root, pending.paper, pending.filter_result, "pending")
    monkeypatch.setattr("theory_daily.pipeline.ArxivClient.fetch", lambda *a: ([], []))
    monkeypatch.setattr("theory_daily.pipeline.InspireClient.fetch", lambda *a: ([], []))
    monkeypatch.setattr("theory_daily.pipeline.filter_paper", lambda *a: pending.filter_result)

    def fail(*args):
        raise RuntimeError("AI unavailable")

    monkeypatch.setattr("theory_daily.pipeline.curate_with_cache", fail)
    report = update(root, settings, topics, curation_client=FakeCurationClient([]))
    assert report.status == "degraded"
    assert report.selected == 0
    assert (root / "dist" / "index.html").exists()
    assert _load_pending_queue(root, report)[0].canonical_key == pending.paper.canonical_key
    assert not validate_dist(root / "dist", expected_base_url=settings.site.base_url)
