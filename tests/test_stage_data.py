"""Exercise the actual CI staging script against real Git indexes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stage_data.sh"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def _stage(root: Path) -> None:
    subprocess.run(["bash", str(SCRIPT)], cwd=root, check=True, capture_output=True)


@pytest.mark.skipif(not shutil.which("git") or not shutil.which("bash"), reason="Git/Bash needed")
def test_final_legacy_cleanup_and_next_run(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test")
    for name in ("data/raw/arxiv/old.xml", "data/normalized/old.json"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("legacy", encoding="utf-8")
        _git(tmp_path, "add", name)
    _git(tmp_path, "commit", "-qm", "legacy")
    for name in ("data/raw/arxiv/old.xml", "data/normalized/old.json"):
        (tmp_path / name).unlink()
    _stage(tmp_path)
    assert "data/raw/arxiv/old.xml" in _git(tmp_path, "diff", "--cached", "--name-only")
    _git(tmp_path, "commit", "-qm", "last cleanup")

    # Both paths have now disappeared from Git. New raw data must stay untracked.
    raw = tmp_path / "data/raw/arxiv/new.xml"
    raw.write_text("temporary", encoding="utf-8")
    state = tmp_path / "data/state.json"
    state.write_text("{}", encoding="utf-8")
    report = tmp_path / "data/reports/20261214T000000Z.json"
    report.parent.mkdir()
    report.write_text("{}", encoding="utf-8")
    _stage(tmp_path)
    assert set(_git(tmp_path, "diff", "--cached", "--name-only").splitlines()) == {
        "data/state.json", "data/reports/20261214T000000Z.json"
    }


@pytest.mark.skipif(not shutil.which("git") or not shutil.which("bash"), reason="Git/Bash needed")
def test_empty_optional_folders_do_not_fail(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _stage(tmp_path)
    assert _git(tmp_path, "diff", "--cached", "--name-only") == ""



@pytest.mark.skipif(not shutil.which("git") or not shutil.which("bash"), reason="Git/Bash needed")
def test_recovery_mode_does_not_advance_state(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    names = (
        "data/state.json",
        "data/papers/new.json",
        "data/review_queue/pending.json",
        "data/cache/llm/cache.json",
        "data/reports/report.json",
    )
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    subprocess.run(
        ["bash", str(SCRIPT), "--recovery-only"],
        cwd=tmp_path, check=True, capture_output=True,
    )
    assert set(_git(tmp_path, "diff", "--cached", "--name-only").splitlines()) == {
        "data/review_queue/pending.json", "data/cache/llm/cache.json",
        "data/reports/report.json",
    }
