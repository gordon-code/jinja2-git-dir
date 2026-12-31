from __future__ import annotations

from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, run
from typing import TYPE_CHECKING

from jinja2 import pass_context
from jinja2.ext import Extension

if TYPE_CHECKING:
    from jinja2.environment import Environment
    from jinja2.runtime import Context


def _normalize_str(str_output: str) -> str:
    return str_output.strip().lower()


# Filters use pass_context because Jinja evaluates other filters on literal values once,
# at compile time, which would freeze the repository state into the template.
@pass_context
def _git_dir(_context: Context, git_path: str) -> bool:
    opts: list[str] = ["rev-parse", "--show-toplevel"]
    git_root_dir: str | None = _run_git_command_at_path(git_path, opts)
    if git_root_dir:
        return _normalize_str(git_root_dir) == _normalize_str(str(Path(git_path).resolve()))

    return False


def _parse_symbolic_ref(output: str) -> str:
    stripped = output.strip()
    if stripped.startswith("refs/heads/"):
        return stripped[len("refs/heads/") :]
    if stripped.startswith("refs/remotes/"):
        rest = stripped[len("refs/remotes/") :]
        if "/" in rest:
            return rest.split("/", 1)[1]
    return ""


def _parse_ls_remote_symref(output: str) -> str:
    prefix = "ref: refs/heads/"
    for line in output.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].split("\t")[0]
    return ""


@pass_context
def _git_default_branch(_context: Context, git_path: str) -> str:
    # Not a git repo → empty string
    if _run_git_command_at_path(git_path, ["rev-parse", "--is-inside-work-tree"]) is None:
        return ""

    # Try symbolic-ref for upstream, then origin (local, fast)
    for remote in ("upstream", "origin"):
        result = _run_git_command_at_path(git_path, ["symbolic-ref", f"refs/remotes/{remote}/HEAD"])
        if result:
            branch = _parse_symbolic_ref(result)
            if branch:
                return branch

    # Try ls-remote for upstream, then origin (network, read-only)
    for remote in ("upstream", "origin"):
        # Without a configured URL, ls-remote would treat the name as a local directory.
        # `git remote get-url` handles both config and legacy `.git/remotes/<name>`,
        # but echoes the remote name verbatim when only non-URL remote config exists.
        url = _run_git_command_at_path(git_path, ["remote", "get-url", remote])
        if not url or not url.strip() or url.strip() == remote:
            continue
        result = _run_git_command_at_path(git_path, ["ls-remote", "--symref", remote, "HEAD"])
        if result:
            branch = _parse_ls_remote_symref(result)
            if branch:
                return branch

    # Try git config init.defaultBranch
    result = _run_git_command_at_path(git_path, ["config", "init.defaultBranch"])
    if result and result.strip():
        return result.strip()

    # Ultimate fallback
    return "main"


@pass_context
def _empty_git(_context: Context, git_path: str) -> bool:
    opts: list[str] = ["rev-list", "--all", "--count"]
    num_commits: str | None = _run_git_command_at_path(git_path, opts)

    try:
        num_commits = int(num_commits)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return False
    else:
        return num_commits == 0


def _run_git_command_at_path(git_path: str, git_opts: list[str]) -> str | None:
    # Utilize Path() to sanitize the input and resolve to an absolute path.
    # Missing paths raise OSError; symlink loops raise RuntimeError before Python 3.13.
    try:
        git_path = str(Path(git_path).resolve(strict=True))
    except (TypeError, OSError, RuntimeError):
        return None

    try:
        result: CompletedProcess[str] = run(  # noqa: S603
            ["git", "-C", git_path, *git_opts],  # noqa: S607
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
        )
    except (CalledProcessError, OSError):
        return None
    else:
        return result.stdout


class GitDirectoryExtension(Extension):
    def __init__(self, environment: Environment) -> None:
        super().__init__(environment)
        environment.filters["gitdir"] = _git_dir
        environment.filters["emptygit"] = _empty_git
        environment.filters["gitdefaultbranch"] = _git_default_branch
