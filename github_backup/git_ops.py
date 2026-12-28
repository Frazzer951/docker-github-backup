from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import tempfile
import textwrap
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

logger = logging.getLogger("github_backup")

FETCH_REFSPEC = "+refs/heads/*:refs/heads/*"
# Detached maintenance is reparented to PID 1 and escapes the worker pool's concurrency limit.
GIT_BASE_ARGS = ["-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false"]
MAX_ERROR_LINES = 10
OBJECT_FORMAT_BY_ID_LENGTH = {40: "sha1", 64: "sha256"}


class GitError(RuntimeError):
    """A git command failed. The message includes git's own output, with credentials removed."""


@dataclass(frozen=True, slots=True)
class MirrorResult:
    repo: str
    owner: str
    created: bool
    changed: bool
    duration_seconds: float
    details: str = ""


def _git(args: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[str, str]:
    result = subprocess.run(
        ["git", *GIT_BASE_ARGS, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
    )
    stdout = _redact(result.stdout, env)
    stderr = _redact(result.stderr, env)
    if result.returncode != 0:
        lines = _normalize_git_output(stdout, stderr).splitlines()[-MAX_ERROR_LINES:]
        reason = " | ".join(lines) or "no output"
        raise GitError(f"git {args[0]} exited with status {result.returncode}: {reason}")
    return stdout, stderr


def _run_git(args: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    return _normalize_git_output(*_git(args, cwd=cwd, env=env))


def _redact(text: str, env: dict[str, str]) -> str:
    token = env.get("GITHUB_BACKUP_GIT_PASSWORD")
    if token:
        text = text.replace(token, "***")
    return re.sub(r"(?<=://)[^/\s@]+@", "***@", text)


def _normalize_git_output(stdout: str, stderr: str) -> str:
    lines = [line.rstrip() for line in f"{stdout}\n{stderr}".splitlines() if line.strip()]
    return "\n".join(lines)


def _has_remote(repo_path: Path, remote_name: str, *, env: dict[str, str]) -> bool:
    result = subprocess.run(
        ["git", "remote", "get-url", remote_name],
        cwd=repo_path,
        env=env,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


@contextmanager
def git_credentials_env(token: str) -> Iterator[dict[str, str]]:
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as handle:
        handle.write(
            textwrap.dedent(
                """\
                #!/bin/sh
                case "$1" in
                    *Username*) printf '%s\n' "$GITHUB_BACKUP_GIT_USERNAME" ;;
                    *Password*) printf '%s\n' "$GITHUB_BACKUP_GIT_PASSWORD" ;;
                    *) exit 1 ;;
                esac
                """
            )
        )
        helper_path = Path(handle.name)

    helper_path.chmod(helper_path.stat().st_mode | stat.S_IEXEC)

    env = os.environ.copy()
    env.update(
        {
            "GIT_ASKPASS": str(helper_path),
            "GIT_TERMINAL_PROMPT": "0",
            "GITHUB_BACKUP_GIT_USERNAME": "x-access-token",
            "GITHUB_BACKUP_GIT_PASSWORD": token,
        }
    )

    try:
        yield env
    finally:
        helper_path.unlink(missing_ok=True)


def _object_format_change(repo_path: Path, clone_url: str, *, env: dict[str, str]) -> tuple[str, str] | None:
    """Return (local, remote) object formats if they are known to differ, otherwise None."""
    try:
        local = _git(["rev-parse", "--show-object-format"], cwd=repo_path, env=env)[0].strip()
        refs = _git(["ls-remote", clone_url], cwd=repo_path.parent, env=env)[0]
    except GitError:
        return None

    match = re.match(r"([0-9a-f]+)\t", refs)
    remote = OBJECT_FORMAT_BY_ID_LENGTH.get(len(match[1])) if match else None
    if remote is None or remote == local:
        return None
    return local, remote


def _replace_mirror(repo_path: Path, clone_url: str, *, old_format: str, env: dict[str, str]) -> Path:
    """Clone afresh and keep the old mirror beside it. The old mirror stays in place if the clone fails."""
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    # GitHub names cannot contain "@", so this never collides with another repository's mirror.
    archived_path = repo_path.with_name(f"{repo_path.name}@{old_format}-{timestamp}")

    with tempfile.TemporaryDirectory(prefix=f"{repo_path.name}@incoming-", dir=repo_path.parent) as incoming:
        _clone(clone_url, repo_path.name, cwd=Path(incoming), env=env)
        repo_path.rename(archived_path)
        try:
            (Path(incoming) / repo_path.name).rename(repo_path)
        except OSError:
            archived_path.rename(repo_path)
            raise
    return archived_path


def _clone(clone_url: str, repo_name: str, *, cwd: Path, env: dict[str, str]) -> None:
    _run_git(["clone", "--bare", "--origin", "origin", clone_url, repo_name], cwd=cwd, env=env)


def _run_maintenance(repo_path: Path, *, env: dict[str, str]) -> None:
    try:
        _run_git(["maintenance", "run", "--auto", "--quiet"], cwd=repo_path, env=env)
    except GitError as exc:
        logger.warning("Maintenance failed for %s, its backup is still up to date: %s", repo_path, exc)


def mirror_repo(repo_name: str, owner: str, clone_url: str, destination: Path, *, env: dict[str, str]) -> MirrorResult:
    owner_path = destination / owner
    owner_path.mkdir(parents=True, exist_ok=True)
    repo_path = owner_path / repo_name

    created = not (repo_path / "config").exists()
    started = monotonic()

    if created:
        _clone(clone_url, repo_name, cwd=owner_path, env=env)
        changed = True
        details = ""
    else:
        if _has_remote(repo_path, "origin", env=env):
            _run_git(["remote", "set-url", "origin", clone_url], cwd=repo_path, env=env)
        else:
            _run_git(["remote", "add", "origin", clone_url], cwd=repo_path, env=env)
        try:
            details = _run_git(
                ["fetch", "--force", "--prune", "--tags", "--no-auto-maintenance", "origin", FETCH_REFSPEC],
                cwd=repo_path,
                env=env,
            )
        except GitError:
            formats = _object_format_change(repo_path, clone_url, env=env)
            if formats is None:
                raise
            old_format, new_format = formats
            archived_path = _replace_mirror(repo_path, clone_url, old_format=old_format, env=env)
            logger.warning(
                "%s/%s changed object format from %s to %s. Cloned it again and kept the old mirror at %s",
                owner,
                repo_name,
                old_format,
                new_format,
                archived_path,
            )
            created = True
            details = ""
        else:
            _run_maintenance(repo_path, env=env)
        changed = created or bool(details)

    return MirrorResult(
        repo=repo_name,
        owner=owner,
        created=created,
        changed=changed,
        duration_seconds=monotonic() - started,
        details=details,
    )
