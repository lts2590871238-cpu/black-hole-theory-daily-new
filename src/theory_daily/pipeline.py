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


def _newer(paper: NormalizedPaper, previous: NormalizedPaper) -> bool:
    if paper.arxiv_version is not None and previous.arxiv_version is not None:
        if paper.arxiv_version != previous.arxiv_version:
            return paper.arxiv_version > previous.arxiv_version
    elif paper.arxiv_version is not None:
        return True
    return paper.updated_at > previous.updated_at


def _pending_candidate(root: Path, paper: NormalizedPaper) -> bool:
    """Skip unchanged terminal results; a pending revision remains eligible."""
    filename = _filename(paper.canonical_key)
    queue = root / "data" / "review_queue" / filename
    if queue.exists():
        try:
            value = json.loads(queue.read_text(encoding="utf-8"))
            if "queue_reason" in value:
                queued = NormalizedPaper.model_validate(value["paper"])
                # A failed item waits before retrying, but a new version bypasses delay.
                retry_after = value.get("retry_after")
                if not _newer(paper, queued) and retry_after:
                    return datetime.now(UTC) >= datetime.fromisoformat(retry_after)
                return True
        except (OSError, ValueError, TypeError, KeyError):
            return True
    terminal = root / "data" / "cache" / "terminal" / filename
    for existing in (paper_path(root, filename), queue, terminal):
        if existing is None or not existing.exists():
            continue
        try:
            previous = read_published(existing)
        except (ValidationError, OSError, ValueError, EOFError):
            continue
        if not _newer(paper, previous.paper):
            return False
    return True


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
    root: Path, paper: NormalizedPaper, result: FilterResult, reason: str,
    *, failed: bool = False,
) -> None:
    path = root / "data" / "review_queue" / _filename(paper.canonical_key)
    attempts = 0
    retry_after = None
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            if "queue_reason" in old and not _newer(
                paper, NormalizedPaper.model_validate(old["paper"])
            ):
                attempts = int(old.get("attempts", 0))
                retry_after = old.get("retry_after")
        except (OSError, ValueError, TypeError, KeyError):
            pass
    if failed:
        attempts += 1
        # Bounded exponential cooldown: one permanently hard abstract cannot
        # block all fresh papers, but it is never silently discarded.
        delay = timedelta(hours=min(24, 2**min(attempts, 5)))
        retry_after = (datetime.now(UTC) + delay).isoformat()
    write_json(
        path,
        {
            "paper": paper.model_dump(mode="json"),
            "filter_result": result.model_dump(mode="json"),
            "queue_reason": reason,
            "attempts": attempts,
            "retry_after": retry_after,
        },
    )


def _source_since(
    started: datetime, days: int, checkpoint: datetime | None, report: RunReport
) -> datetime:
    rolling = started - timedelta(days=days)
    since = min(rolling, checkpoint - timedelta(hours=6)) if checkpoint else rolling
    oldest = started - timedelta(days=max(days, 30))
    if since < oldest:
        report.errors.append("Incomplete-source recovery window exceeds 30 days; bounded fetch")
    return max(since, oldest)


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
    arxiv_since = _source_since(
        started, days, state.last_arxiv_fetch or state.last_successful_run, report
    )
    inspire_since = _source_since(
        started, days, state.last_inspire_fetch or state.last_successful_run, report
    )
    arxiv_complete = inspire_complete = False
    candidates: list[tuple[NormalizedPaper, FilterResult]] = []
    try:
        available_sources = 0
        arxiv_records: list[RawArxivRecord] = []
        try:
            arxiv_client = ArxivClient(settings)
            arxiv_records, arxiv_raw_pages = arxiv_client.fetch(topics, arxiv_since)
            report.errors.extend(arxiv_client.warnings)
            save_raw_responses(root, arxiv_raw_pages, started)
            arxiv_complete = not arxiv_client.warnings
            report.fetched_arxiv = len(arxiv_records)
            available_sources += 1
        except Exception as exc:  # source degradation is intentional
            message = f"arXiv data source temporarily unavailable: {exc}"
            LOGGER.warning(message)
            report.errors.append(message)

        inspire_records: list[RawInspireRecord] = []
        try:
            inspire_client = InspireClient(settings)
            inspire_records, inspire_pages = inspire_client.fetch(inspire_since)
            report.errors.extend(inspire_client.warnings)
            save_raw_pages(root, inspire_pages, started)
            inspire_complete = not inspire_client.warnings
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

        for paper in merged:
            result = filter_paper(paper, topics, settings)
            if result.passed:
                candidates.append((paper, result))
                continue
            report.rejected += 1
            pending = root / "data" / "review_queue" / _filename(paper.canonical_key)
            if pending.exists():
                try:
                    if "queue_reason" in json.loads(pending.read_text(encoding="utf-8")):
                        pending.unlink()
                except (OSError, ValueError, EOFError):
                    pass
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
                _queue_pending(root, paper, result, "评分或翻译失败；后续自动重试", failed=True)
                report.review_queue += 1
                continue
            if cached:
                report.cached_decisions += 1
            else:
                report.llm_calls += 1
            filename = _filename(paper.canonical_key)
            current = paper_path(root, filename)
            first_published = datetime.now(UTC)
            if current:
                try:
                    first_published = read_published(current).published_at
                except (OSError, ValueError, EOFError):
                    report.errors.append(f"Repairing unreadable paper {filename} from source")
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
                write_json(root / "data" / "cache" / "terminal" / filename, published)
                (root / "data" / "review_queue" / filename).unlink(missing_ok=True)
                report.rejected += 1

        for paper, result in candidates[runtime.max_llm_papers :]:
            report.review_queue += 1
            _queue_pending(root, paper, result, "超过本次 MAX_LLM_PAPERS_PER_RUN，留待下次处理")
        papers = load_published_papers(root, errors=report.errors)
        if candidates and failures == min(len(candidates), runtime.max_llm_papers) and not papers:
            raise RuntimeError("本次所有模型评分均失败且没有可发布的历史数据")
        # Keep valid published history accessible during per-paper / provider failures.
        # A fresh build is explicitly degraded, never presented as a complete refresh.
        maintain_retention(root, started, errors=report.errors)
        staging = root / "work" / "dist-staging"
        report.status = "degraded" if report.errors else "success"
        build_site(
            root, papers, settings, topics,
            output=staging, update_status=report.status,
        )
        validation_errors = validate_dist(staging, expected_base_url=settings.site.base_url)
        if validation_errors:
            raise RuntimeError("静态输出验证失败：" + "; ".join(validation_errors))
        _publish_staging(root, staging)
        completed = datetime.now(UTC)
        # The rolling overlap remains active even if a source was incomplete.
        # Do not misrepresent a degraded run as a fully successful checkpoint.
        if arxiv_complete:
            state.last_arxiv_fetch = started
        if inspire_complete:
            state.last_inspire_fetch = started
        if not report.errors:
            state.last_successful_run = completed
        state.latest_site_build = completed
        write_json(root / "data" / "state.json", state)
        report.completed_at = completed
        report.status = "degraded" if report.errors else "success"
        write_json(root / "data" / "reports" / f"{started:%Y%m%dT%H%M%SZ}.json", report)
        return report
    except Exception as exc:
        # The failed-run Git recovery deliberately does not publish changed papers.
        # Preserve their original inputs as pending work even if no longer fetched.
        for paper, result in candidates:
            try:
                _queue_pending(root, paper, result, "发布失败；保留候选等待重试")
            except (OSError, ValueError, EOFError) as queue_exc:
                report.errors.append(f"Could not preserve {paper.canonical_key}: {queue_exc}")
        report.completed_at = datetime.now(UTC)
        report.status = "failed"
        report.errors.append(str(exc))
        write_json(root / "data" / "reports" / f"{started:%Y%m%dT%H%M%SZ}.json", report)
        raise
