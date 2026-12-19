from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from requests import ReadTimeout

from theory_daily.fetch_arxiv import ArxivClient, parse_atom

FIXTURES = Path(__file__).parent / "fixtures"


def test_arxiv_atom_normal_parse() -> None:
    records = parse_atom((FIXTURES / "arxiv.xml").read_bytes())
    assert len(records) == 1
    record = records[0]
    assert record.arxiv_id == "2607.00001v2"
    assert record.version == 2
    assert record.primary_category == "gr-qc"
    assert str(record.pdf_url).endswith("2607.00001v2")


def test_arxiv_missing_fields_are_rejected() -> None:
    assert parse_atom((FIXTURES / "arxiv_missing.xml").read_bytes()) == []


class Response:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        return None


class Session:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.pages = [
            (FIXTURES / "arxiv.xml").read_bytes(),
            b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>',
        ]

    def get(self, *_args: object, **kwargs: Any) -> Response:
        self.calls.append(kwargs)
        return Response(self.pages[len(self.calls) - 1])


def test_arxiv_paginates_until_an_empty_page(settings, topics) -> None:
    settings.pipeline.arxiv_page_size = 1
    settings.pipeline.arxiv_max_pages = 3
    settings.pipeline.arxiv_request_interval_seconds = 0
    topics.arxiv_focus_queries = []
    session = Session()
    client = ArxivClient(
        settings,
        session=session,  # type: ignore[arg-type]
        sleeper=lambda _seconds: None,
    )
    records, raw_pages = client.fetch(topics, datetime(2026, 7, 10, tzinfo=UTC))
    assert len(records) == 1
    assert len(raw_pages) == 2
    assert len(session.calls) == 2
    assert session.calls[0]["params"]["start"] == 0
    assert session.calls[1]["params"]["start"] == 1
    assert session.calls[0]["timeout"] == (10, settings.pipeline.request_timeout_seconds)


class LaterPageTimeoutSession:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, *_args: object, **_kwargs: Any) -> Response:
        self.calls += 1
        if self.calls == 1:
            return Response((FIXTURES / "arxiv.xml").read_bytes())
        raise ReadTimeout("arXiv timed out")


def test_arxiv_keeps_completed_pages_when_a_later_page_times_out(settings, topics) -> None:
    settings.pipeline.arxiv_page_size = 1
    settings.pipeline.arxiv_max_pages = 3
    settings.pipeline.arxiv_request_interval_seconds = 0
    topics.arxiv_focus_queries = []
    session = LaterPageTimeoutSession()
    client = ArxivClient(
        settings,
        session=session,  # type: ignore[arg-type]
        sleeper=lambda _seconds: None,
    )

    records, raw_pages = client.fetch(topics, datetime(2026, 7, 10, tzinfo=UTC))

    assert len(records) == 1
    assert len(raw_pages) == 1
    assert session.calls == 2
    assert any("incomplete" in warning for warning in client.warnings)


class FirstPageTimeoutSession:
    def get(self, *_args: object, **_kwargs: Any) -> Response:
        raise ReadTimeout("arXiv timed out")


def test_arxiv_first_page_timeout_is_reported_to_pipeline(settings, topics) -> None:
    client = ArxivClient(
        settings,
        session=FirstPageTimeoutSession(),  # type: ignore[arg-type]
        sleeper=lambda _seconds: None,
    )

    with pytest.raises(ReadTimeout, match="arXiv timed out"):
        client.fetch(topics, datetime(2026, 7, 10, tzinfo=UTC))


class FocusedSearchSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def get(self, *_args: object, **kwargs: Any) -> Response:
        self.calls.append(kwargs["params"])
        query = kwargs["params"]["search_query"]
        if "AND" in query and 'all:"Palatini"' in query:
            return Response((FIXTURES / "arxiv.xml").read_bytes())
        return Response(b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>')


def test_focused_search_can_find_a_paper_missing_from_category_first_page(
    settings, topics
) -> None:
    settings.pipeline.arxiv_request_interval_seconds = 0
    session = FocusedSearchSession()
    records, raw_pages = ArxivClient(
        settings, session=session, sleeper=lambda _seconds: None  # type: ignore[arg-type]
    ).fetch(topics, datetime(2026, 7, 10, tzinfo=UTC))
    assert len(records) == 1
    assert len(raw_pages) == 1 + len(topics.arxiv_focus_queries)
    assert any("AND" in call["search_query"] for call in session.calls)


class DuplicateFocusedSearchSession(FocusedSearchSession):
    def get(self, *_args: object, **kwargs: Any) -> Response:
        self.calls.append(kwargs["params"])
        return Response((FIXTURES / "arxiv.xml").read_bytes())


def test_focused_search_deduplicates_records(settings, topics) -> None:
    settings.pipeline.arxiv_request_interval_seconds = 0
    records, _raw_pages = ArxivClient(
        settings,
        session=DuplicateFocusedSearchSession(),  # type: ignore[arg-type]
        sleeper=lambda _seconds: None,
    ).fetch(topics, datetime(2026, 7, 10, tzinfo=UTC))
    assert len(records) == 1


def test_saturated_arxiv_query_splits_categories(settings, topics) -> None:
    class SplitSession(FocusedSearchSession):
        def get(self, *_args: object, **kwargs: Any) -> Response:
            self.calls.append(kwargs["params"])
            query = kwargs["params"]["search_query"]
            if " OR " in query:
                return Response((FIXTURES / "arxiv.xml").read_bytes())
            return Response(b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>')

    settings.pipeline.arxiv_page_size = 1
    settings.pipeline.arxiv_max_pages = 1
    settings.pipeline.arxiv_request_interval_seconds = 0
    topics.allowed_categories = ["gr-qc", "hep-th"]
    topics.arxiv_focus_queries = []
    session = SplitSession()
    client = ArxivClient(
        settings, session=session, sleeper=lambda _: None  # type: ignore[arg-type]
    )
    records, pages = client.fetch(topics, datetime(2026, 7, 10, tzinfo=UTC))
    assert len(records) == 1
    assert len(pages) == 3
    assert client.warnings == []


def test_arxiv_legacy_identifier_retains_category() -> None:
    fixture = (FIXTURES / "arxiv.xml").read_text().replace("2607.00001v2", "hep-th/9901001v2")
    assert parse_atom(fixture)[0].arxiv_id == "hep-th/9901001v2"
