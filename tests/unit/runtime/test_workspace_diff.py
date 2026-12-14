"""Focused tests for runtime workspace git diff capture.

These tests use a real Git binary on purpose: the regression they guard
against (``git add -A -- . ':(exclude)recipes/**' ...`` exiting non-zero when
the excluded directory is gitignored, which produced no ``final.diff``) only
reproduces against real Git.
"""

import subprocess
from pathlib import Path

from nichebench.execution.runtime.workspace import diff as diff_module

HARNESS_FILES = (
    "AGENTS.md",
    "AGENTS.mut.md",
    "TASK.md",
    "HINTS.md",
    "opencode.json",
    ".nichebench-runtime-task.txt",
    ".ddev/config.yaml",
    ".ddev/share-providers/local.yaml",
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main", ".")
    _git(repo, "config", "user.email", "diff-test@localhost")
    _git(repo, "config", "user.name", "Test")


def _commit(repo: Path, message: str = "init") -> None:
    _git(repo, "add", "-A", "--", ".")
    _git(repo, "commit", "-qm", message)


def _staged_paths(repo: Path) -> set[str]:
    """Return the staged paths, unquoted and NUL-separated."""
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return {entry.decode() for entry in result.stdout.split(b"\0") if entry}


def _index_paths(repo: Path) -> set[str]:
    """Return every path present in the git index."""
    result = subprocess.run(
        ["git", "ls-files", "-c", "-z"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return {entry.decode() for entry in result.stdout.split(b"\0") if entry}


def test_capture_final_diff_survives_gitignored_excluded_directories(tmp_path: Path):
    """Ignored excluded directories must not break diff capture."""
    repo = tmp_path / "workspace"
    _init_repo(repo)
    (repo / ".gitignore").write_text("recipes/\nresults/\n")
    (repo / "module").mkdir()
    (repo / "module" / "module.php").write_text("<?php\n")
    _commit(repo)

    # Gitignored directories that are also excluded from staging.
    (repo / "recipes").mkdir()
    (repo / "recipes" / "custom.php").write_text("<?php // ignored\n")
    (repo / "results" / "run").mkdir(parents=True)
    (repo / "results" / "run" / "output.log").write_text("log line\n")

    # Harness-generated files, not gitignored.
    for relative in HARNESS_FILES:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("harness generated\n")

    # Real agent work.
    (repo / "module" / "module.php").write_text("<?php\n// changed\n")
    (repo / "module" / "new_file.txt").write_text("new content\n")

    diff = diff_module.capture_final_diff(repo, None, [])

    assert "module/module.php" in diff
    assert "module/new_file.txt" in diff
    staged = _staged_paths(repo)
    assert staged == {"module/module.php", "module/new_file.txt"}
    for relative in HARNESS_FILES:
        assert relative not in staged
    assert "recipes/custom.php" not in staged
    assert "results/run/output.log" not in staged


def test_capture_final_diff_keeps_exclusions_when_directories_are_not_ignored(tmp_path: Path):
    """Excluded directories stay excluded even when they are not gitignored."""
    repo = tmp_path / "workspace"
    _init_repo(repo)
    (repo / "module").mkdir()
    (repo / "module" / "module.php").write_text("<?php\n")
    _commit(repo)

    (repo / "recipes").mkdir()
    (repo / "recipes" / "custom.php").write_text("<?php\n")
    (repo / "results" / "run").mkdir(parents=True)
    (repo / "results" / "run" / "output.log").write_text("log line\n")
    (repo / "module" / "module.php").write_text("<?php\n// changed\n")

    diff_module.capture_final_diff(repo, None, [])

    staged = _staged_paths(repo)
    assert staged == {"module/module.php"}
    assert "recipes/custom.php" not in _index_paths(repo)
    assert "results/run/output.log" not in _index_paths(repo)


def test_capture_final_diff_handles_additions_deletions_and_special_characters(tmp_path: Path):
    """Additions, deletions and odd filenames are staged verbatim."""
    repo = tmp_path / "workspace"
    _init_repo(repo)
    (repo / "keep.txt").write_text("keep\n")
    (repo / "removed.txt").write_text("remove me\n")
    (repo / "space name.txt").write_text("spaces\n")
    _commit(repo)

    (repo / "removed.txt").unlink()
    (repo / "keep.txt").write_text("keep\n// changed\n")
    (repo / "weird'\"$name.txt").write_text("weird\n")
    (repo / "dash -name.txt").write_text("dash\n")
    (repo / "nested dir").mkdir()
    (repo / "nested dir" / "ünïcode.txt").write_text("unicode\n")

    diff = diff_module.capture_final_diff(repo, None, [])

    staged = _staged_paths(repo)
    assert staged == {
        "removed.txt",
        "keep.txt",
        "weird'\"$name.txt",
        "dash -name.txt",
        "nested dir/ünïcode.txt",
    }
    assert "keep.txt" in diff


def test_capture_final_diff_without_changes_returns_empty_diff(tmp_path: Path):
    """A clean workspace yields an empty diff instead of a git failure."""
    repo = tmp_path / "workspace"
    _init_repo(repo)
    (repo / "keep.txt").write_text("keep\n")
    _commit(repo)

    diff = diff_module.capture_final_diff(repo, None, [])

    assert diff == ""
    assert _staged_paths(repo) == set()
