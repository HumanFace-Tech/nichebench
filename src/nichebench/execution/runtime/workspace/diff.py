"""Git diff capture for runtime workspace artifacts.

Ownership
--------
This module is owned by the workspace package.  It contains diff and git log
capture functions that are called from ``Workspace`` methods.

Side-effect boundaries
---------------------
- Runs ``git diff`` and ``git log`` commands in the workspace.
- Runs ``git add`` to stage working-tree changes before diffing.
- Logs all operations to the provided ``command_log`` list.
- Does NOT own workspace creation or DDEV operations.
"""

import subprocess
from pathlib import Path
from typing import Optional

# Pathspec exclusions for harness-generated files that must never be staged.
# They are applied while enumerating candidates, so ignored and excluded
# paths are never handed to ``git add``.
EXCLUDED_PATHSPECS: tuple[str, ...] = (
    ":(exclude)AGENTS.md",
    ":(exclude)AGENTS.mut.md",
    ":(exclude)TASK.md",
    ":(exclude)HINTS.md",
    ":(exclude)opencode.json",
    ":(exclude).nichebench-runtime-task.txt",
    ":(exclude).ddev/config.yaml",
    ":(exclude).ddev/share-providers/**",
    ":(exclude)recipes/**",
    ":(exclude)results/run/**",
)


def _list_candidates(path: Path, *flags: str) -> bytes:
    """List workspace paths matching ``flags`` as NUL-separated bytes.

    Uses ``--exclude-standard`` so ignored files are never returned, and the
    harness exclusions so harness-generated files are never returned.

    Args:
        path: Workspace path (used as CWD for git commands).
        flags: ``git ls-files`` selection flags (e.g. ``-m``, ``-d``, ``-o``).

    Returns:
        NUL-separated path bytes (deduplicated, sorted).
    """
    cmd = [
        "git",
        "ls-files",
        *flags,
        "--exclude-standard",
        "-z",
        "--",
        ".",
        *EXCLUDED_PATHSPECS,
    ]
    result = subprocess.run(cmd, cwd=path, check=True, capture_output=True)
    entries = {entry for entry in result.stdout.split(b"\0") if entry}
    return b"".join(entry + b"\0" for entry in sorted(entries))


def _stage_candidates(path: Path, candidates: bytes, *flags: str) -> None:
    """Stage the given NUL-separated candidate paths.

    Paths are read from stdin with literal pathspec semantics so filenames
    containing spaces, quotes or other special characters are staged verbatim.

    Args:
        path: Workspace path (used as CWD for git commands).
        candidates: NUL-separated path bytes.
        flags: Extra ``git add`` flags (e.g. ``-u`` to update tracked files).
    """
    if not candidates:
        return
    cmd = [
        "git",
        "--literal-pathspecs",
        "add",
        *flags,
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
    ]
    subprocess.run(cmd, cwd=path, check=True, input=candidates, capture_output=True)


def capture_diff(path: Path) -> str:
    """Capture current git diff for workspace artifacts.

    Args:
        path: Workspace path (used as CWD for git commands).

    Returns:
        Git diff output string.

    Raises:
        WorkspaceError: If the git command fails.
    """
    from nichebench.execution.runtime.workspace.model import WorkspaceError

    try:
        result = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout
    except subprocess.CalledProcessError as exc:
        raise WorkspaceError(f"Failed to capture diff: {exc.stderr}") from exc


def capture_final_diff(path: Path, base_sha: Optional[str], command_log: list[dict[str, object]]) -> str:
    """Capture baseline-to-final diff for runtime artifacts.

    Stages task-relevant working-tree changes before diffing so that new files
    written by the agent (which are untracked in git) are included in the
    output.  Candidate paths are enumerated first and staged individually:
    a blanket ``git add -A -- .`` with exclusion pathspecs fails (rc 1) as
    soon as an excluded directory is gitignored, and it would transiently
    stage ignored or harness-generated artifacts.

    Args:
        path: Workspace path (used as CWD for git commands).
        base_sha: Base SHA to diff against (or None for HEAD).
        command_log: Shared command log list to append entries to.

    Returns:
        Git diff output string.

    Raises:
        WorkspaceError: If the git command fails.
    """
    from nichebench.execution.runtime.workspace.model import WorkspaceError

    try:
        # Stage tracked modifications and deletions (``-u`` never touches
        # ignored paths), then stage non-ignored untracked files.
        _stage_candidates(path, _list_candidates(path, "-m", "-d"), "-u")
        _stage_candidates(path, _list_candidates(path, "-o"))
        cmd = ["git", "diff", "--cached", base_sha] if base_sha else ["git", "diff", "--cached", "HEAD"]
        result = subprocess.run(
            cmd,
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        raise WorkspaceError(f"Failed to capture final diff: {stderr}") from exc


def capture_git_log(path: Path, base_sha: Optional[str], command_log: list[dict[str, object]]) -> str:
    """Capture commit history for runtime artifact bundles.

    Args:
        path: Workspace path (used as CWD for git commands).
        base_sha: Base SHA to diff against (defaults to HEAD~1 if None).
        command_log: Shared command log list to append entries to.

    Returns:
        Git log output string.

    Raises:
        WorkspaceError: If the git command fails.
    """
    from nichebench.execution.runtime.workspace.model import WorkspaceError

    if not base_sha:
        base_sha = "HEAD~1"

    try:
        result = subprocess.run(
            ["git", "log", "--oneline", f"{base_sha}...HEAD"],
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout
    except subprocess.CalledProcessError as exc:
        raise WorkspaceError(f"Failed to capture git log: {exc.stderr}") from exc
