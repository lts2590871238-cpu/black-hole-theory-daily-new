"""Bounded diagnostics and lossless compression of historical papers."""

from __future__ import annotations

import gzip
import os
import re
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from dateutil.tz import gettz

from theory_daily.models import PublishedPaper

ARCHIVE_AFTER_DAYS = 14
_STAMP = re.compile(r"^(\d{8}T\d{6}Z)")


def archive_cutoff_date(
    now: datetime, *, days: int = ARCHIVE_AFTER_DAYS, timezone: str = "Asia/Shanghai"
) -> date:
    """Calendar-day boundary in the site's timezone; the boundary day stays current."""
    if now.tzinfo is None:
        raise ValueError("archive timestamp must be timezone-aware")
    local_zone = gettz(timezone)
    if local_zone is None:
        raise ValueError(f"unknown archive timezone: {timezone}")
    return now.astimezone(local_zone).date() - timedelta(days=days)



def read_published(path: Path) -> PublishedPaper:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            return PublishedPaper.model_validate_json(stream.read())
    return PublishedPaper.model_validate_json(path.read_text(encoding="utf-8"))


def paper_path(root: Path, filename: str) -> Path | None:
    plain = root / "data" / "papers" / filename
    if plain.exists():
        return plain
    archive = plain.with_name(plain.name + ".gz")
    return archive if archive.exists() else None


def _compress(path: Path) -> Path:
    target = path.with_name(path.name + ".gz")
    temporary = target.with_name(target.name + ".tmp")
    try:
        with path.open("rb") as source, gzip.open(temporary, "wb", compresslevel=6) as output:
            shutil.copyfileobj(source, output)
        os.replace(temporary, target)
        path.unlink()
    finally:
        temporary.unlink(missing_ok=True)
    return target


def maintain_retention(
    root: Path,
    now: datetime,
    *,
    days: int = ARCHIVE_AFTER_DAYS,
    timezone: str = "Asia/Shanghai",
    errors: list[str] | None = None,
) -> None:
    """Prune old fetch snapshots and compress old papers by local calendar date."""
    cutoff = archive_cutoff_date(now, days=days, timezone=timezone)
    local_zone = gettz(timezone)
    if local_zone is None:
        raise ValueError(f"unknown archive timezone: {timezone}")
    for folder in ("data/raw/arxiv", "data/raw/inspire", "data/normalized"):
        location = root / folder
        if not location.exists():
            continue
        for path in location.iterdir():
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            match = _STAMP.match(path.name)
            if match is None:
                continue
            stamped = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            if stamped.astimezone(local_zone).date() < cutoff:
                path.unlink()
            elif path.suffix in {".xml", ".json"}:
                _compress(path)

    published = root / "data" / "papers"
    if published.exists():
        for path in published.glob("*.json"):
            try:
                paper = read_published(path)
                if paper.paper.submitted_at.astimezone(local_zone).date() < cutoff:
                    _compress(path)
            except (OSError, ValueError, EOFError) as exc:
                if errors is None:
                    raise
                errors.append(f"Retention skipped {path.name}; original retained: {exc}")
