"""INSPIRE-HEP literature REST client with graceful source degradation."""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from dateutil.parser import isoparse
from pydantic import HttpUrl, ValidationError
from requests import RequestException, Response, Session

from theory_daily.config import Settings
from theory_daily.http_client import build_session
from theory_daily.models import RawInspireRecord
from theory_daily.storage import write_json

LOGGER = logging.getLogger(__name__)
API_URL = "https://inspirehep.net/api/literature"
_YEAR = re.compile(r"^\d{4}$")
_YEAR_MONTH = re.compile(r"^\d{4}-\d{2}$")


def _first(items: list[dict[str, Any]] | None, field: str) -> str | None:
    if not items:
        return None
    value = items[0].get(field)
    return str(value) if value else None


def parse_inspire_date(value: Any) -> date | None:
    """Parse full and reduced-precision INSPIRE dates.

    INSPIRE sometimes supplies only a year or a year and month. The first day
    is used solely as a deterministic normalization value for those records.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value).strip()
    if not text:
        return None
    if _YEAR.fullmatch(text):
        try:
            return date(int(text), 1, 1)
        except ValueError:
            return None
    if _YEAR_MONTH.fullmatch(text):
        try:
            return date.fromisoformat(f"{text}-01")
        except ValueError:
            return None
    try:
        parsed: datetime = isoparse(text)
        return parsed.date()
    except (TypeError, ValueError, OverflowError):
        return None


def extract_inspire_authors(metadata: dict[str, Any]) -> list[str]:
    """Extract people, falling back to a named collaboration when needed."""
    names: list[str] = []
    for author in metadata.get("authors") or []:
        if not isinstance(author, dict):
            continue
        value = author.get("full_name") or author.get("raw_name")
        if value and (name := str(value).strip()):
            names.append(name)

    if not names:
        for collaboration in metadata.get("collaborations") or []:
            if not isinstance(collaboration, dict):
                continue
            value = collaboration.get("value") or collaboration.get("name")
            if value and (name := str(value).strip()):
                names.append(name)

    return list(dict.fromkeys(names))


def parse_record(hit: dict[str, Any]) -> RawInspireRecord:
    metadata = hit.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("INSPIRE metadata is not an object")
    record_id = str(hit.get("id") or metadata.get("control_number") or "")
    titles = metadata.get("titles") or []
    abstracts = metadata.get("abstracts") or []
    arxiv_eprints = metadata.get("arxiv_eprints") or []
    dois = metadata.get("dois") or []
    authors = extract_inspire_authors(metadata)
    if not authors:
        raise ValueError(
            f"INSPIRE record {record_id or 'unknown'} has no authors or collaborations"
        )
    publication_info = [
        ", ".join(str(value) for value in item.values() if value)
        for item in metadata.get("publication_info", [])
    ]
    documents = [str(item.get("url")) for item in metadata.get("documents", []) if item.get("url")]
    earliest_date = parse_inspire_date(
        metadata.get("earliest_date") or metadata.get("preprint_date") or hit.get("created")
    )
    if earliest_date is None:
        raise ValueError(f"INSPIRE record {record_id or 'unknown'} has no usable date")
    updated_raw = hit.get("updated")
    links = hit.get("links") or {}
    return RawInspireRecord(
        inspire_id=record_id,
        earliest_date=earliest_date,
        updated_at=isoparse(updated_raw).astimezone(UTC) if updated_raw else None,
        title=_first(titles, "title") or "",
        abstract=_first(abstracts, "value") or "",
        authors=authors,
        document_type=[str(item) for item in metadata.get("document_type", [])],
        arxiv_id=_first(arxiv_eprints, "value"),
        doi=_first(dois, "value"),
        citation_count=metadata.get("citation_count"),
        citation_count_without_self_citations=metadata.get("citation_count_without_self_citations"),
        publication_info=publication_info,
        documents=documents,
        record_url=HttpUrl(
            str(links.get("self") or f"https://inspirehep.net/literature/{record_id}")
        ),
    )


class InspireClient:
    def __init__(
        self,
        settings: Settings,
        session: Session | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.session = session or build_session(
            settings.pipeline.user_agent,
            settings.pipeline.retry_attempts,
            settings.pipeline.backoff_seconds,
            retry_status=False,  # status retries are handled in _get
        )
        self.sleeper = sleeper
        self.warnings: list[str] = []

    def _get(self, params: dict[str, Any]) -> Response:
        attempts = self.settings.pipeline.retry_attempts
        for attempt in range(attempts):
            response = self.session.get(
                API_URL, params=params, timeout=self.settings.pipeline.request_timeout_seconds
            )
            if response.status_code not in {429, 500, 502, 503, 504}:
                response.raise_for_status()
                return response
            if attempt < attempts - 1:
                retry_after = response.headers.get("Retry-After")
                delay = self.settings.pipeline.backoff_seconds * 2**attempt
                if retry_after:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        with suppress(TypeError, ValueError, OverflowError):
                            retry_at = parsedate_to_datetime(retry_after)
                            delay = (retry_at - datetime.now(UTC)).total_seconds()
                # Do not sleep indefinitely. A long Retry-After means back off
                # until a later scheduled run rather than ignoring the limit.
                if not math.isfinite(delay) or delay > 60:
                    response.raise_for_status()
                self.sleeper(max(0, delay))
        response.raise_for_status()
        raise RuntimeError("unreachable")

    def fetch(self, since: datetime) -> tuple[list[RawInspireRecord], list[dict[str, Any]]]:
        self.warnings.clear()
        records: dict[str, RawInspireRecord] = {}
        pages: list[dict[str, Any]] = []
        cutoff = since.date()
        # Bound queries by the actual "earliest date" field. If a range
        # saturates, divide it into disjoint smaller ranges until it fits.
        # This avoids fetching only the newest 800 records forever.
        ranges = [(cutoff, max(cutoff, datetime.now(UTC).date()))]
        for lower, upper in ranges:
            query = f"de {lower.isoformat()}->{upper.isoformat()}"
            if lower == upper:
                query = f"de {lower.isoformat()}"
            for page in range(1, self.settings.pipeline.max_inspire_pages + 1):
                if len(pages) >= 60:
                    self.warnings.append("INSPIRE total page budget reached; retry next run")
                    return list(records.values()), pages
                try:
                    response = self._get(
                        {
                            "q": query,
                            "sort": "mostrecent",
                            "size": self.settings.pipeline.inspire_page_size,
                            "page": page,
                            "fields": (
                                "titles,abstracts,authors,collaborations,document_type,arxiv_eprints,"
                                "dois,citation_count,citation_count_without_self_citations,"
                                "earliest_date,publication_info,documents"
                            ),
                        }
                    )
                    payload = response.json()
                    hits = payload["hits"]["hits"]
                    if not isinstance(hits, list):
                        raise ValueError("INSPIRE hits is not a list")
                except (RequestException, KeyError, TypeError, ValueError) as exc:
                    if not pages:
                        raise
                    message = (
                        f"INSPIRE range {query}, page {page} incomplete: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    self.warnings.append(message)
                    LOGGER.warning("%s; retaining successful pages", message)
                    return list(records.values()), pages
                pages.append(payload)
                if not hits:
                    break
                for hit in hits:
                    try:
                        if not isinstance(hit, dict):
                            raise ValueError("INSPIRE hit is not an object")
                        record = parse_record(hit)
                    except (ValidationError, AttributeError, KeyError, TypeError,
                            ValueError, OverflowError) as exc:
                        LOGGER.warning("Skipping malformed INSPIRE record: %s", exc)
                        # Bad source records are isolated; the remaining page is still useful.
                        continue
                    if not lower <= record.earliest_date <= upper:
                        continue
                    records[record.inspire_id] = record
                total = payload["hits"].get("total")
                if isinstance(total, dict):
                    total = total.get("value")
                saturated = (
                    page == self.settings.pipeline.max_inspire_pages
                    or (
                        isinstance(total, int)
                        and total > self.settings.pipeline.max_inspire_pages
                        * self.settings.pipeline.inspire_page_size
                    )
                )
                if len(hits) < self.settings.pipeline.inspire_page_size or (
                    isinstance(total, int)
                    and page * self.settings.pipeline.inspire_page_size >= total
                ):
                    break
                if saturated:
                    if lower < upper:
                        midpoint = lower + (upper - lower) // 2
                        ranges.extend([(lower, midpoint), (midpoint + timedelta(days=1), upper)])
                        LOGGER.info("INSPIRE range %s saturated; splitting date ranges", query)
                    else:
                        message = f"INSPIRE reached its page limit for {query}"
                        self.warnings.append(message)
                        LOGGER.warning(message)
                    break
        return list(records.values()), pages


def save_raw_pages(
    root: Path, pages: list[dict[str, Any]], fetched_at: datetime | None = None
) -> Path:
    fetched_at = fetched_at or datetime.now(UTC)
    path = root / "data" / "raw" / "inspire" / f"{fetched_at:%Y%m%dT%H%M%SZ}.json"
    write_json(path, {"fetched_at": fetched_at.isoformat(), "pages": pages})
    return path
