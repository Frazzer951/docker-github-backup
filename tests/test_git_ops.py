import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from github_backup import git_ops
from github_backup.git_ops import GitError, git_credentials_env, mirror_repo

TOKEN = "ghp_exampletoken"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")
    with git_credentials_env(TOKEN) as git_env:
        yield git_env


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_remote(path: Path, object_format: str = "sha1") -> str:
    path.mkdir()
    git("init", "-q", "-b", "main", f"--object-format={object_format}", cwd=path)
    commit(path)
    return path.as_uri()


def commit(path: Path) -> None:
    git("commit", "-q", "--allow-empty", "-m", "change", cwd=path)


def sync(url: str, tmp_path: Path, env: dict[str, str]):
    return mirror_repo("repo", "owner", url, tmp_path / "backups", env=env)


def test_clone_then_unchanged_then_updated(tmp_path, env):
    remote = tmp_path / "remote"
    url = make_remote(remote)
    mirror = tmp_path / "backups/owner/repo"

    first = sync(url, tmp_path, env)
    assert (first.created, first.changed) == (True, True)

    second = sync(url, tmp_path, env)
    assert (second.created, second.changed) == (False, False)

    commit(remote)
    third = sync(url, tmp_path, env)
    assert (third.created, third.changed) == (False, True)
    assert git("rev-parse", "main", cwd=mirror) == git("rev-parse", "main", cwd=remote)


@pytest.mark.skipif(sys.platform != "linux", reason="needs PR_SET_CHILD_SUBREAPER")
def test_sync_leaves_no_orphaned_processes(tmp_path, env):
    url = make_remote(tmp_path / "remote")
    script = textwrap.dedent(
        """
        import ctypes, os, sys, time
        from pathlib import Path
        from github_backup.git_ops import mirror_repo

        PR_SET_CHILD_SUBREAPER = 36
        assert ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
        for _ in range(3):
            mirror_repo("repo", "owner", sys.argv[1], Path(sys.argv[2]), env=dict(os.environ))
        time.sleep(0.5)
        try:
            os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            sys.exit(0)
        sys.exit("orphaned child processes were left behind")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script, url, str(tmp_path / "backups")], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_maintenance_failure_does_not_fail_the_sync(tmp_path, env, monkeypatch, caplog):
    url = make_remote(tmp_path / "remote")
    sync(url, tmp_path, env)
    real_git = git_ops._git

    def fail_maintenance(args, **kwargs):
        if args[0] == "maintenance":
            raise GitError("git maintenance exited with status 1: boom")
        return real_git(args, **kwargs)

    monkeypatch.setattr(git_ops, "_git", fail_maintenance)
    assert sync(url, tmp_path, env).changed is False
    assert "boom" in caplog.text


@pytest.mark.parametrize(("old", "new"), [("sha256", "sha1"), ("sha1", "sha256")])
def test_object_format_change_keeps_old_mirror_and_clones_again(tmp_path, env, caplog, old, new):
    old_remote = tmp_path / "old"
    old_url = make_remote(old_remote, old)
    new_url = make_remote(tmp_path / "new", new)
    owner = tmp_path / "backups/owner"
    sync(old_url, tmp_path, env)

    result = sync(new_url, tmp_path, env)

    assert (result.created, result.changed) == (True, True)
    assert git("rev-parse", "--show-object-format", cwd=owner / "repo") == new
    [archived] = [path for path in owner.iterdir() if path.name != "repo"]
    assert archived.name.startswith(f"repo@{old}-")
    assert git("rev-parse", "main", cwd=archived) == git("rev-parse", "main", cwd=old_remote)
    assert str(archived) in caplog.text

    assert sync(new_url, tmp_path, env).changed is False


def test_failed_reclone_leaves_old_mirror_in_place(tmp_path, env, monkeypatch):
    sync(make_remote(tmp_path / "old", "sha256"), tmp_path, env)
    new_url = make_remote(tmp_path / "new", "sha1")

    def fail_clone(*args, **kwargs):
        raise GitError("git clone exited with status 128: network down")

    monkeypatch.setattr(git_ops, "_clone", fail_clone)
    with pytest.raises(GitError, match="network down"):
        sync(new_url, tmp_path, env)

    owner = tmp_path / "backups/owner"
    assert [path.name for path in owner.iterdir()] == ["repo"]
    assert git("rev-parse", "--show-object-format", cwd=owner / "repo") == "sha256"


def test_generic_fetch_failure_reports_stderr_and_keeps_mirror(tmp_path, env):
    sync(make_remote(tmp_path / "remote"), tmp_path, env)
    missing = (tmp_path / "missing").as_uri()

    with pytest.raises(GitError, match=r"git fetch exited with status 128: .*missing"):
        sync(missing, tmp_path, env)

    assert [path.name for path in (tmp_path / "backups/owner").iterdir()] == ["repo"]


def test_empty_remote_is_not_an_object_format_change(tmp_path, env):
    sync(make_remote(tmp_path / "old", "sha256"), tmp_path, env)
    empty = tmp_path / "empty"
    empty.mkdir()
    git("init", "-q", "--object-format=sha1", cwd=empty)

    mirror = tmp_path / "backups/owner/repo"
    assert git_ops._object_format_change(mirror, empty.as_uri(), env=env) is None


def test_errors_never_contain_credentials(tmp_path, env):
    url = f"file://user:{TOKEN}@{tmp_path}/missing"
    with pytest.raises(GitError) as error:
        sync(url, tmp_path, env)
    assert TOKEN not in str(error.value)

    text = f"fatal: {TOKEN} rejected by https://someone:other-secret@github.com/o/r.git"
    assert git_ops._redact(text, env) == "fatal: *** rejected by https://***@github.com/o/r.git"
