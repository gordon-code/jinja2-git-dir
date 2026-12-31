from __future__ import annotations

import os
from pathlib import Path
from subprocess import DEVNULL, PIPE, CalledProcessError, CompletedProcess, TimeoutExpired, run
from typing import TYPE_CHECKING

from jinja2 import pass_context
from jinja2.ext import Extension

if TYPE_CHECKING:
    from jinja2.environment import Environment
    from jinja2.runtime import Context

_REMOTES = ("upstream", "origin")
_GIT_TIMEOUT = 10.0
_ALLOWED_GIT_PROTOCOLS = "http:https:git:ssh:file"


def _normalize_str(str_output: str) -> str:
    return str_output.strip().lower()


def _resolve_git_path(git_path: str) -> str | None:
    # Utilize Path() to sanitize the input and resolve to an absolute path.
    # Missing paths raise OSError; NUL bytes raise ValueError; symlink loops raise RuntimeError before Python 3.13.
    try:
        return str(Path(git_path).resolve(strict=True))
    except (TypeError, ValueError, OSError, RuntimeError):
        return None


# Filters use pass_context because Jinja evaluates other filters on literal values once,
# at compile time, which would freeze the repository state into the template.
@pass_context
def _git_dir(_context: Context, git_path: str) -> bool:
    resolved = _resolve_git_path(git_path)
    if resolved is None:
        return False
    git_root_dir = _run_git_command_at_path(resolved, ["rev-parse", "--show-toplevel"])
    return bool(git_root_dir and _normalize_str(git_root_dir) == _normalize_str(resolved))


def _parse_symbolic_ref(output: str) -> str:
    stripped = output.strip()
    if stripped.startswith("refs/heads/"):
        return stripped.removeprefix("refs/heads/")
    if stripped.startswith("refs/remotes/"):
        rest = stripped.removeprefix("refs/remotes/")
        if "/" in rest:
            return rest.split("/", 1)[1]
    return ""


def _parse_ls_remote_symref(output: str) -> str:
    prefix = "ref: refs/heads/"
    for line in output.splitlines():
        if line.startswith(prefix):
            return line.removeprefix(prefix).split("\t")[0]
    return ""


def _ls_remote_default_branch(resolved_path: str, remote: str) -> str:
    # Without a configured URL, ls-remote would treat the name as a local directory.
    # `git remote get-url` handles both config and legacy `.git/remotes/<name>`,
    # but echoes the remote name verbatim when only non-URL remote config exists.
    raw_url = _run_git_command_at_path(resolved_path, ["remote", "get-url", "--", remote])
    url = raw_url.rstrip("\r\n") if raw_url else ""
    if not url.strip() or url == remote:
        return ""
    # Relative remote URLs resolve from the worktree root (or bare repo dir).
    toplevel = _run_git_command_at_path(resolved_path, ["rev-parse", "--show-toplevel"])
    ls_remote_dir = toplevel.rstrip("\r\n") if toplevel else resolved_path
    # Pass the resolved URL with GIT_DIR=os.devnull so the repository's `.git/config`
    # is never read (blocking repo-controlled sshCommand, credential.helper, core.gitProxy,
    # uploadpack, etc.) while preserving the user's global and system git config.
    opts = [
        "-c",
        "protocol.ext.allow=never",
        "ls-remote",
        "--symref",
        "--upload-pack=git-upload-pack",
        "--",
        url,
        "HEAD",
    ]
    result = _run_git_command_at_path(
        ls_remote_dir,
        opts,
        env_overrides={"GIT_ALLOW_PROTOCOL": _ALLOWED_GIT_PROTOCOLS, "GIT_DIR": os.devnull},
    )
    return _parse_ls_remote_symref(result) if result else ""


@pass_context
def _git_default_branch(_context: Context, git_path: str) -> str:
    resolved = _resolve_git_path(git_path)
    # Not a git repo → empty string
    if resolved is None or _run_git_command_at_path(resolved, ["rev-parse", "--is-inside-work-tree"]) is None:
        return ""

    # Try symbolic-ref for upstream, then origin (local, fast)
    for remote in _REMOTES:
        result = _run_git_command_at_path(resolved, ["symbolic-ref", f"refs/remotes/{remote}/HEAD"])
        branch = _parse_symbolic_ref(result) if result else ""
        if branch:
            return branch

    # Try ls-remote for upstream, then origin (network, read-only)
    for remote in _REMOTES:
        branch = _ls_remote_default_branch(resolved, remote)
        if branch:
            return branch

    # Try git config init.defaultBranch
    result = _run_git_command_at_path(resolved, ["config", "init.defaultBranch"])
    default_branch = result.strip() if result else ""
    return default_branch or "main"


@pass_context
def _empty_git(_context: Context, git_path: str) -> bool:
    resolved = _resolve_git_path(git_path)
    if resolved is None:
        return False
    num_commits = _run_git_command_at_path(resolved, ["rev-list", "--all", "--count"])
    if num_commits is None:
        return False
    try:
        return int(num_commits) == 0
    except ValueError:
        return False


def _run_git_command_at_path(
    resolved_path: str,
    git_opts: list[str],
    *,
    env_overrides: dict[str, str] | None = None,
) -> str | None:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }
    if env_overrides:
        env.update(env_overrides)

    try:
        result: CompletedProcess[str] = run(  # noqa: S603
            ["git", "-C", resolved_path, "-c", "core.fsmonitor=false", *git_opts],  # noqa: S607
            check=True,
            stdout=PIPE,
            stderr=DEVNULL,
            stdin=DEVNULL,
            timeout=_GIT_TIMEOUT,
            encoding="utf-8",
            errors="surrogateescape",
            env=env,
        )
    except (CalledProcessError, OSError, TimeoutExpired):
        return None
    else:
        return result.stdout


class GitDirectoryExtension(Extension):
    def __init__(self, environment: Environment) -> None:
        super().__init__(environment)
        environment.filters["gitdir"] = _git_dir
        environment.filters["emptygit"] = _empty_git
        environment.filters["gitdefaultbranch"] = _git_default_branch
