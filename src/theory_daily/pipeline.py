"""End-to-end update orchestration with failure-safe deployment staging."""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from theory_daily.config import (
    Settings,
    TopicsConfig,
    configuration_fingerprint,
    runtime_config,
)
from theory_daily.deduplicate import deduplicate
from theory_daily.deterministic_filter import filter_paper
from theory_daily.fetch_arxiv import ArxivClient, save_raw_responses
from theory_daily.fetch_inspire import InspireClient, save_raw_pages
from theory_daily.health import validate_dist
from theory_daily.llm_curation import (
    CurationClient,
    build_curation_client,
    curate_with_cache,
)
from theory_daily.models import (
    FilterResult,
    NormalizedPaper,
    PublishedPaper,
    RawArxivRecord,
    RawInspireRecord,
    RunReport,
    TopicId,
)
from theory_daily.normalize import from_arxiv, from_inspire
from theory_daily.render import build_site, load_published_papers
from theory_daily.retention import maintain_retention, paper_path, read_published
from theory_daily.storage import ensure_directories, load_state, write_json

LOGGER = logging.getLogger(__name__)


def _filename(canonical_key: str) -> str:
    return canonical_key.replace(":", "_").replace("/", "_") + ".json"


def _publish_staging(root: Path, staging: Path) -> None:
    dist = root / "dist"
    backup = root / "work" / "dist-previous"
    if backup.exists():
        shutil.rmtree(backup)
    if dist.exists():
        shutil.move(str(dist), str(backup))
    try:
        shutil.move(str(staging), str(dist))
    except Exception:
        if backup.exists() and not dist.exists():
            shutil.move(str(backup), str(dist))
        raise
    if backup.exists():
        shutil.rmtree(backup)


def _prioritize_candidates(
    candidates: list[tuple[NormalizedPaper, FilterResult]],
    topics: TopicsConfig,
    *,
    per_topic: int = 4,
) -> list[tuple[NormalizedPaper, FilterResult]]:
    """Reserve a few recent candidates per topic without raising the LLM budget."""
    ordered = sorted(candidates, key=lambda pair: pair[0].updated_at, reverse=True)
    prioritized: list[tuple[NormalizedPaper, FilterResult]] = []
    selected: set[str] = set()
    topic_ids: list[TopicId] = list(topics.topics)
    for topic_id in topic_ids:
        count = 0
        for candidate in ordered:
            paper, result = candidate
            if paper.canonical_key in selected or topic_id not in result.candidate_topics:
                continue
            prioritized.append(candidate)
            selected.add(paper.canonical_key)
            count += 1
            if count >= per_topic:
                break
    return prioritized + [
        candidate for candidate in ordered if candidate[0].canonical_key not in selected
    ]


def _pending_candidate(root: Path, paper: NormalizedPaper) -> bool:
    """Do not spend the daily model budget on unchanged old results."""
    filename = _filename(paper.canonical_key)
    existing = paper_path(root, filename)
    if existing is None:
        existing = root / "data" / "review_queue" / filename
    if not existing.exists():
        return True
    try:
        previous = read_published(existing)
    except (ValidationError, OSError, ValueError):
        # Unscored review-queue records are intentionally retried.
        return True
    if paper.arxiv_version is not None and (
        previous.paper.arxiv_version is None
        or paper.arxiv_version > previous.paper.arxiv_version
    ):
        return True
    return paper.updated_at > previous.paper.updated_at


def _load_pending_queue(root: Path, report: RunReport) -> list[NormalizedPaper]:
    pending: list[NormalizedPaper] = []
    for path in sorted((root / "data" / "review_queue").glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and "queue_reason" in payload:
                pending.append(NormalizedPaper.model_validate(payload["paper"]))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            report.errors.append(f"Invalid pending queue record {path.name}: {exc}")
    return pending


def _queue_pending(
    root: Path, paper: NormalizedPaper, result: FilterResult, reason: str
) -> None:
    write_json(
        root / "data" / "review_queue" / _filename(paper.canonical_key),
        {
            "paper": paper.model_dump(mode="json"),
            "filter_result": result.model_dump(mode="json"),
            "queue_reason": reason,
        },
    )


def update(
    root: Path,
    settings: Settings,
    topics: TopicsConfig,
    *,
    since_days: int | None = None,
    curation_client: CurationClient | None = None,
) -> RunReport:
    runtime = runtime_config(settings)
    if curation_client is None:
        api_key = os.getenv(runtime.api_key_env)
        if not api_key:
            raise RuntimeError(
                f"{runtime.provider} 正式更新需要 {runtime.api_key_env}。"
                "请设置环境变量；无密钥预览请运行 demo --fixtures。"
            )
        curation_client = build_curation_client(runtime, api_key)
    ensure_directories(root)
    started = datetime.now(UTC)
    report = RunReport(started_at=started)
    state = load_state(root)
    days = since_days or settings.pipeline.since_days
    rolling_since = started - timedelta(days=days)
    if state.last_successful_run:
        since = min(rolling_since, state.last_successful_run - timedelta(hours=6))
    else:
        since = rolling_since
    # Keep recovery bounded after a long source outage or repeated page limits.
    # An unresolved queue is independent of this time window.
    oldest_supported = started - timedelta(days=max(days, 30))
    if since < oldest_supported:
        report.errors.append("Incomplete-source recovery window exceeds 30 days; bounded fetch")
        since = oldest_supported
    try:
        available_sources = 0
        arxiv_records: list[RawArxivRecord] = []
        try:
            arxiv_client = ArxivClient(settings)
            arxiv_records, arxiv_raw_pages = arxiv_client.fetch(topics, since)
            report.errors.extend(arxiv_client.warnings)
            save_raw_responses(root, arxiv_raw_pages, started)
            report.fetched_arxiv = len(arxiv_records)
            available_sources += 1
        except Exception as exc:  # source degradation is intentional
            message = f"arXiv data source temporarily unavailable: {exc}"
            LOGGER.warning(message)
            report.errors.append(message)

        inspire_records: list[RawInspireRecord] = []
        try:
            inspire_client = InspireClient(settings)
            inspire_records, inspire_pages = inspire_client.fetch(since)
            report.errors.extend(inspire_client.warnings)
            save_raw_pages(root, inspire_pages, started)
            report.fetched_inspire = len(inspire_records)
            available_sources += 1
        except Exception as exc:  # source degradation is intentional
            message = f"INSPIRE 数据源暂时不可用：{exc}"
            LOGGER.warning(message)
            report.errors.append(message)

        if available_sources == 0:
            raise RuntimeError(
                "arXiv and INSPIRE data sources are both unavailable; preserving previous site"
            )

        normalized: list[NormalizedPaper] = []
        for arxiv_item in arxiv_records:
            try:
                normalized.append(from_arxiv(arxiv_item, started))
            except (TypeError, ValueError) as exc:
                message = f"Skipping invalid arXiv record {arxiv_item.arxiv_id}: {exc}"
                LOGGER.warning(message)
                report.errors.append(message)
        for item in inspire_records:
            try:
                normalized.append(from_inspire(item, started))
            except ValidationError as exc:
                message = f"Skipping invalid INSPIRE record id={item.inspire_id}: {exc}"
                LOGGER.warning(message)
                report.errors.append(message)
            except (TypeError, ValueError) as exc:
                message = f"Skipping malformed INSPIRE record id={item.inspire_id}: {exc}"
                LOGGER.warning(message)
                report.errors.append(message)
        report.normalized = len(normalized)
        # Retry unresolved candidates even after they fall outside the fetch window.
        normalized.extend(_load_pending_queue(root, report))
        merged = deduplicate(normalized)
        report.deduplicated = len(merged)
        write_json(
            root / "data" / "normalized" / f"{started:%Y%m%dT%H%M%SZ}.json",
            {
                "generated_at": started.isoformat(),
                "papers": [item.model_dump(mode="json") for item in merged],
            },
        )

        # Diagnostics from the previous run are not a permanent archive.
        rejected_dir = root / "data" / "rejected"
        if rejected_dir.exists():
            shutil.rmtree(rejected_dir)
        rejected_dir.mkdir(parents=True, exist_ok=True)

        candidates = []
        for paper in merged:
            result = filter_paper(paper, topics, settings)
            if result.passed:
                candidates.append((paper, result))
                continue
            report.rejected += 1
            write_json(
                root / "data" / "rejected" / _filename(paper.canonical_key),
                {
                    "paper": paper.model_dump(mode="json"),
                    "filter_result": result.model_dump(mode="json"),
                },
            )
        report.candidates = len(candidates)
        candidates = _prioritize_candidates(
            [pair for pair in candidates if _pending_candidate(root, pair[0])], topics
        )
        report.pending_candidates = len(candidates)

        client = curation_client
        fingerprint = configuration_fingerprint(settings, topics)
        failures = 0
        for paper, result in candidates[: runtime.max_llm_papers]:
            try:
                decision, cached = curate_with_cache(
                    root, paper, result, client, runtime, settings, fingerprint
                )
            except Exception as exc:
                failures += 1
                report.errors.append(f"{paper.canonical_key}: 评分或翻译失败：{exc}")
                _queue_pending(root, paper, result, "评分或翻译失败；后续自动重试")
                report.review_queue += 1
                continue
            if cached:
                report.cached_decisions += 1
            else:
                report.llm_calls += 1
            filename = _filename(paper.canonical_key)
            current = paper_path(root, filename)
            first_published = read_published(current).published_at if current else datetime.now(UTC)
            published = PublishedPaper(
                paper=paper,
                filter_result=result,
                decision=decision,
                published_at=first_published,
            )
            if decision.relevant and decision.total_score >= settings.pipeline.selection_threshold:
                write_json(root / "data" / "papers" / filename, published)
                if current is not None and current.suffix == ".gz":
                    current.unlink()
                (root / "data" / "review_queue" / filename).unlink(missing_ok=True)
                report.selected += 1
                if current is None:
                    report.new_selected += 1
            elif decision.total_score >= settings.pipeline.review_min_score:
                write_json(root / "data" / "review_queue" / filename, published)
                report.review_queue += 1
            else:
                write_json(root / "data" / "rejected" / filename, published)
                (root / "data" / "review_queue" / filename).unlink(missing_ok=True)
                report.rejected += 1

        for paper, result in candidates[runtime.max_llm_papers :]:
            report.review_queue += 1
            _queue_pending(root, paper, result, "超过本次 MAX_LLM_PAPERS_PER_RUN，留待下次处理")
        if candidates and failures == min(len(candidates), runtime.max_llm_papers):
            raise RuntimeError("本次所有模型评分均失败；为保护上一版站点，本次不构建或部署")

        staging = root / "work" / "dist-staging"
        report.status = "degraded" if report.errors else "success"
        build_site(
            root, load_published_papers(root), settings, topics,
            output=staging, update_status=report.status,
        )
        validation_errors = validate_dist(staging, expected_base_url=settings.site.base_url)
        if validation_errors:
            raise RuntimeError("静态输出验证失败：" + "; ".join(validation_errors))
        _publish_staging(root, staging)
        maintain_retention(root, started)
        completed = datetime.now(UTC)
        # The rolling overlap remains active even if a source was incomplete.
        # Do not misrepresent a degraded run as a fully successful checkpoint.
        if not report.errors:
            state.last_successful_run = completed
        state.latest_site_build = completed
        write_json(root / "data" / "state.json", state)
        report.completed_at = completed
        report.status = "degraded" if report.errors else "success"
        write_json(root / "data" / "reports" / f"{started:%Y%m%dT%H%M%SZ}.json", report)
        return report
    except Exception as exc:
        report.completed_at = datetime.now(UTC)
        report.status = "failed"
        report.errors.append(str(exc))
        write_json(root / "data" / "reports" / f"{started:%Y%m%dT%H%M%SZ}.json", report)
        raise
