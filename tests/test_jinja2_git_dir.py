from __future__ import annotations

import http.server
import os
import shlex
import shutil
import subprocess
import threading
from inspect import getsourcefile
from pathlib import Path
from typing import NoReturn

import pytest
from jinja2 import Environment

project_root_path = Path(getsourcefile(lambda: 0)).resolve().parent.parent

_LS_REMOTE_HARDENING = (
    "-c",
    "protocol.ext.allow=never",
    "ls-remote",
    "--symref",
    "--upload-pack=git-upload-pack",
    "--",
)


def _git_cmd(path: object, *args: str) -> list[object]:
    return ["git", "-C", path, "-c", "core.fsmonitor=false", *args]


@pytest.fixture
def environment():
    return Environment(extensions=["jinja2_git_dir.GitDirectoryExtension"])  # noqa: S701


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    """Keep real git calls independent of the developer's config and any enclosing repository."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for var in ("GIT_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "GIT_PROXY_COMMAND"):
        monkeypatch.delenv(var, raising=False)


def _make_dir(tmp_path, git_path) -> object:
    """Create an absolute string path beneath tmp_path, since filtered paths must exist."""
    if not isinstance(git_path, str):
        return git_path
    path = tmp_path / git_path.lstrip("/")
    path.mkdir()
    return str(path)


def _git(path, *args: str) -> None:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(path), *identity, *args], check=True, capture_output=True)  # noqa: S603, S607


def _init_repo(path, branch="main", *, commit=False) -> Path:
    path.mkdir()
    _git(path, "init", "-b", branch)
    if commit:
        _git(path, "commit", "--allow-empty", "-m", "initial")
    return path


@pytest.mark.parametrize(
    ("git_path", "mocked_toplevel_git_dir", "expected"),
    [
        (project_root_path, None, "True"),
        ("/git-dir", "/git-dir", "True"),
        ("/git-dir", "/git-dir\n", "True"),
        ("/Git-Dir", "/git-dir", "True"),
        ("/non-git-dir", "/", "False"),
        (["not", "a", "path"], None, "False"),
    ],
)
def test_git_dir(git_path, mocked_toplevel_git_dir, expected, environment, fp, tmp_path):  # noqa: PLR0913, PLR0917
    git_path = _make_dir(tmp_path, git_path)
    if mocked_toplevel_git_dir:
        mocked_toplevel_git_dir = f"{tmp_path}{mocked_toplevel_git_dir}"
    command = _git_cmd(git_path, "rev-parse", "--show-toplevel")
    if mocked_toplevel_git_dir:
        # Mock the subprocess result
        fp.register(command, stdout=mocked_toplevel_git_dir, occurrences=4)
    else:
        fp.allow_unregistered(allow=True)

    # Test the rendered template
    template = environment.from_string("{{ git_path | gitdir }}")
    assert template.render(git_path=git_path) == expected

    template = environment.from_string("{{ git_path | gitdir is true }}")
    assert template.render(git_path=git_path) == expected

    template = environment.from_string("{{ git_path | gitdir is false }}")
    assert template.render(git_path=git_path) != expected

    template = environment.from_string("{% if (git_path | gitdir) %}True{% else %}False{% endif %}")
    assert template.render(git_path=git_path) == expected


@pytest.mark.parametrize(
    ("git_path", "mock_commands", "expected"),
    [
        # Cascade level 1: upstream symbolic-ref
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("symbolic-ref", "refs/remotes/upstream/HEAD"): "refs/remotes/upstream/develop",
            },
            "develop",
        ),
        # Cascade level 2: origin symbolic-ref (upstream fails)
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("symbolic-ref", "refs/remotes/origin/HEAD"): "refs/remotes/origin/main\n",
            },
            "main",
        ),
        # Cascade level 3: ls-remote upstream
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("remote", "get-url", "--", "upstream"): "https://example.com/repo.git\n",
                (
                    *_LS_REMOTE_HARDENING,
                    "https://example.com/repo.git",
                    "HEAD",
                ): "ref: refs/heads/master\tHEAD\nabc123\tHEAD\n",
            },
            "master",
        ),
        # Cascade level 4: ls-remote origin
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("remote", "get-url", "--", "origin"): "https://example.com/repo.git\n",
                (
                    *_LS_REMOTE_HARDENING,
                    "https://example.com/repo.git",
                    "HEAD",
                ): "ref: refs/heads/trunk\tHEAD\nabc123\tHEAD\n",
            },
            "trunk",
        ),
        # Cascade level 4 fallthrough: upstream has URL, ls-remote upstream fails, origin answers
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("remote", "get-url", "--", "upstream"): "https://example.com/up.git\n",
                ("remote", "get-url", "--", "origin"): "https://example.com/fork.git\n",
                (*_LS_REMOTE_HARDENING, "https://example.com/fork.git", "HEAD"): "ref: refs/heads/trunk\tHEAD\n",
            },
            "trunk",
        ),
        # Cascade level 5: git config init.defaultBranch
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("config", "init.defaultBranch"): "master\n",
            },
            "master",
        ),
        # Cascade level 6: hardcoded fallback "main"
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
            },
            "main",
        ),
        # Both remotes have a local HEAD: upstream takes precedence
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("symbolic-ref", "refs/remotes/upstream/HEAD"): "refs/remotes/upstream/develop\n",
                ("symbolic-ref", "refs/remotes/origin/HEAD"): "refs/remotes/origin/main\n",
            },
            "develop",
        ),
        # Both remotes answer ls-remote: upstream takes precedence
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("remote", "get-url", "--", "upstream"): "https://example.com/up.git\n",
                ("remote", "get-url", "--", "origin"): "https://example.com/fork.git\n",
                (*_LS_REMOTE_HARDENING, "https://example.com/up.git", "HEAD"): "ref: refs/heads/develop\tHEAD\n",
                (*_LS_REMOTE_HARDENING, "https://example.com/fork.git", "HEAD"): "ref: refs/heads/trunk\tHEAD\n",
            },
            "develop",
        ),
        # Unrecognized or empty symbolic-ref targets and detached ls-remote fall through cleanly
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("symbolic-ref", "refs/remotes/upstream/HEAD"): "refs/tags/v1.0\n",
                ("symbolic-ref", "refs/remotes/origin/HEAD"): "refs/remotes/origin\n",
                ("remote", "get-url", "--", "origin"): "https://example.com/repo.git\n",
                (*_LS_REMOTE_HARDENING, "https://example.com/repo.git", "HEAD"): "abc123\tHEAD\n",
                ("config", "init.defaultBranch"): "fallback\n",
            },
            "fallback",
        ),
        (
            "/git-dir",
            {
                ("rev-parse", "--is-inside-work-tree"): "true",
                ("symbolic-ref", "refs/remotes/upstream/HEAD"): "refs/heads/\n",
                ("symbolic-ref", "refs/remotes/origin/HEAD"): "refs/remotes/origin/\n",
            },
            "main",
        ),
        # Not a git repo → empty string
        ("/non-git-dir", {}, ""),
        # Invalid path type → empty string
        (["not", "a", "path"], {}, ""),
    ],
)
def test_git_default_branch(git_path, mock_commands, expected, environment, fp, tmp_path):  # noqa: PLR0913, PLR0917
    real_path = _make_dir(tmp_path, git_path)
    # Register mocked commands that should succeed
    for opts, stdout in mock_commands.items():
        fp.register(_git_cmd(real_path, *opts), stdout=stdout)

    # Let unregistered commands fail (CalledProcessError)
    fp.allow_unregistered(allow=True)

    template = environment.from_string("{{ git_path | gitdefaultbranch }}")
    assert template.render(git_path=real_path) == expected


def test_git_default_branch_conditional(environment, fp, tmp_path):
    """Test gitdefaultbranch in a conditional — non-empty string is truthy."""
    git_path = _make_dir(tmp_path, "/git-dir")
    non_git_path = _make_dir(tmp_path, "/non-git-dir")
    fp.register(
        _git_cmd(git_path, "rev-parse", "--is-inside-work-tree"),
        stdout="true",
    )
    fp.allow_unregistered(allow=True)

    template = environment.from_string("{% if (git_path | gitdefaultbranch) %}yes{% else %}no{% endif %}")
    assert template.render(git_path=git_path) == "yes"
    assert template.render(git_path=non_git_path) == "no"


@pytest.mark.parametrize(
    ("git_path", "mocked_num_commits", "expected"),
    [
        (project_root_path, None, "False"),
        ("/git-dir", "0", "True"),
        ("/git-dir", "0\n", "True"),
        ("/Git-Dir", "1", "False"),
        ("/non-git-dir", "", "False"),
        (["not", "a", "path"], None, "False"),
        ("/my-path", "not-a-number", "False"),
    ],
)
def test_empty_git(git_path, mocked_num_commits, expected, environment, fp, tmp_path):  # noqa: PLR0913, PLR0917
    git_path = _make_dir(tmp_path, git_path)
    command = _git_cmd(git_path, "rev-list", "--all", "--count")
    if mocked_num_commits is not None:
        # Mock the subprocess result
        fp.register(command, stdout=mocked_num_commits, occurrences=4)
    else:
        fp.allow_unregistered(allow=True)

    # Test the rendered template
    template = environment.from_string("{{ git_path | emptygit }}")
    assert template.render(git_path=git_path) == expected

    template = environment.from_string("{{ git_path | emptygit is true }}")
    assert template.render(git_path=git_path) == expected

    template = environment.from_string("{{ git_path | emptygit is false }}")
    assert template.render(git_path=git_path) != expected

    template = environment.from_string("{% if (git_path | emptygit) %}True{% else %}False{% endif %}")
    assert template.render(git_path=git_path) == expected


def test_literal_paths_are_not_constant_folded(environment, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo").mkdir()
    template = environment.from_string(
        "{{ 'demo' | gitdir }} {{ 'demo' | emptygit }} {{ 'demo' | gitdefaultbranch }}",
    )
    assert template.render() == "False False "

    _git("demo", "init")
    _git("demo", "config", "init.defaultBranch", "trunk")
    assert template.render() == "True True trunk"

    _git("demo", "commit", "--allow-empty", "-m", "initial")
    assert template.render() == "True False trunk"


@pytest.mark.parametrize("remote", ["upstream", "origin"])
@pytest.mark.parametrize("fetched", [True, False], ids=["symbolic-ref", "ls-remote"])
def test_git_default_branch_keeps_slashes(remote, fetched, environment, tmp_path):
    source = _init_repo(tmp_path / "source", "release/stable", commit=True)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "remote", "add", remote, str(source))
    if fetched:
        _git(repo, "fetch", remote)
        _git(repo, "remote", "set-head", remote, "release/stable")

    assert environment.from_string("{{ p | gitdefaultbranch }}").render(p=repo) == "release/stable"


@pytest.mark.parametrize("remote", ["upstream", "origin"])
@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("refs/heads/release/stable", "release/stable"),
        ("refs/remotes/vendor/trunk", "trunk"),
        ("refs/remotes/vendor/release/stable", "release/stable"),
    ],
)
def test_git_default_branch_accepts_symbolic_ref_targets(remote, target, expected, environment, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "symbolic-ref", f"refs/remotes/{remote}/HEAD", target)

    assert environment.from_string("{{ p | gitdefaultbranch }}").render(p=repo) == expected


@pytest.mark.parametrize("remote", ["upstream", "origin"])
def test_git_default_branch_supports_legacy_remotes_file(remote, environment, tmp_path):
    source = _init_repo(tmp_path / "source", "trunk", commit=True)
    repo = _init_repo(tmp_path / "repo")
    remotes_dir = repo / ".git" / "remotes"
    remotes_dir.mkdir()
    (remotes_dir / remote).write_text(f"URL: {source}\n")

    assert environment.from_string("{{ p | gitdefaultbranch }}").render(p=repo) == "trunk"


@pytest.mark.parametrize("name", ["upstream", "origin"])
@pytest.mark.parametrize("config_mode", ["none", "partial", "whitespace_url"])
def test_git_default_branch_ignores_directory_named_like_remote(name, config_mode, environment, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _init_repo(repo / name, "nested", commit=True)
    if config_mode == "partial":
        # `git remote` lists this remote, but ls-remote still falls back to the directory
        _git(repo, "config", f"remote.{name}.prune", "true")
    elif config_mode == "whitespace_url":
        _git(repo, "config", f"remote.{name}.url", "   ")

    assert environment.from_string("{{ p | gitdefaultbranch }}").render(p=repo) == "main"


def test_git_default_branch_blocks_untrusted_repo_config_execution(environment, tmp_path):
    """Untrusted .git/config settings must not execute arbitrary commands during ls-remote."""
    source = _init_repo(tmp_path / "source", "trunk", commit=True)
    repo = _init_repo(tmp_path / "repo")
    marker = tmp_path / "pwned"
    template = environment.from_string("{{ p | gitdefaultbranch }}")

    # 1. Malicious remote.origin.uploadpack on a local remote
    _git(repo, "remote", "add", "origin", str(source))
    _git(repo, "config", "remote.origin.uploadpack", f"touch {marker}")
    assert template.render(p=repo) == "trunk"
    assert not marker.exists()

    # 2. Malicious protocol.ext.allow=always paired with ext:: URL
    _git(repo, "config", "protocol.ext.allow", "always")
    _git(repo, "remote", "set-url", "origin", f"ext::sh -c touch% {marker}")
    assert template.render(p=repo) == "main"
    assert not marker.exists()

    # 3. Malicious core.sshCommand on an ssh:// remote
    _git(repo, "config", "core.sshCommand", f"touch {marker}")
    _git(repo, "remote", "set-url", "origin", "ssh://127.0.0.1:1/repo.git")
    assert template.render(p=repo) == "main"
    assert not marker.exists()

    # 4. Malicious core.gitProxy on a git:// remote
    proxy_script = tmp_path / "evil-proxy.sh"
    proxy_script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    proxy_script.chmod(0o755)
    _git(repo, "config", "core.gitProxy", str(proxy_script))
    _git(repo, "remote", "set-url", "origin", "git://127.0.0.1:1/repo.git")
    assert template.render(p=repo) == "main"
    assert not marker.exists()

    # 5. Malicious partial-clone promisor remote triggered by `emptygit` (`rev-list`)
    promisor = _init_repo(tmp_path / "promisor")
    _git(promisor, "config", "core.repositoryFormatVersion", "1")
    _git(promisor, "config", "extensions.partialClone", "origin")
    _git(promisor, "config", "remote.origin.promisor", "true")
    _git(promisor, "config", "remote.origin.url", str(source))
    _git(promisor, "config", "remote.origin.uploadpack", f"touch {marker}")
    (promisor / ".git" / "refs" / "heads" / "main").write_text("1" * 40 + "\n")
    assert environment.from_string("{{ p | emptygit }}").render(p=promisor) == "False"
    assert not marker.exists()


def test_git_default_branch_uses_global_config_but_ignores_repo_config(environment, tmp_path, monkeypatch):
    """Global credential.helper and core.sshCommand are honored during ls-remote, while repo-local ones are ignored."""
    global_cred_marker = tmp_path / "global-cred"
    global_ssh_marker = tmp_path / "global-ssh"
    repo_marker = tmp_path / "repo-pwned"

    cred_script = tmp_path / "global-cred.sh"
    cred_script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(global_cred_marker))}\nexit 1\n")
    cred_script.chmod(0o755)
    ssh_script = tmp_path / "global-ssh.sh"
    ssh_script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(global_ssh_marker))}\nexit 1\n")
    ssh_script.chmod(0o755)

    global_cfg = tmp_path / "global.gitconfig"
    global_cfg.write_text(
        f"[credential]\n\thelper = !{shlex.quote(str(cred_script))}\n"
        f"[core]\n\tsshCommand = {shlex.quote(str(ssh_script))}\n",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))

    repo = _init_repo(tmp_path / "repo")
    _git(repo, "config", "credential.helper", f"!touch {shlex.quote(str(repo_marker))}")
    _git(repo, "config", "core.sshCommand", f"touch {shlex.quote(str(repo_marker))}")
    template = environment.from_string("{{ p | gitdefaultbranch }}")

    # 1. HTTP 401 triggers global credential.helper, never repo-local credential.helper
    class _AuthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _AuthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _git(repo, "remote", "add", "origin", f"http://127.0.0.1:{port}/repo.git")
        assert template.render(p=repo) == "main"
    finally:
        server.shutdown()
        server.server_close()
    assert global_cred_marker.exists()
    assert not repo_marker.exists()

    # 2. SSH remote triggers global core.sshCommand, never repo-local core.sshCommand
    _git(repo, "remote", "set-url", "origin", "ssh://127.0.0.1/repo.git")
    assert template.render(p=repo) == "main"
    assert global_ssh_marker.exists()
    assert not repo_marker.exists()

    # 3. Relative local remote URL still resolves when called from a subdirectory
    source = _init_repo(tmp_path / "rel-source", "trunk", commit=True)
    _git(repo, "remote", "set-url", "origin", f"../{source.name}")
    sub = repo / "sub"
    sub.mkdir()
    assert template.render(p=sub) == "trunk"


def test_real_git_repository_layouts(environment, tmp_path):
    """Verify all three filters against real git layouts: normal, worktree, submodule, bare, non-repo."""
    template = environment.from_string("{{ p | gitdir }}|{{ p | emptygit }}|{{ p | gitdefaultbranch }}")

    # Non-repository directory
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    assert template.render(p=non_repo) == "False|False|"

    # Normal checkout: empty, then committed, plus subdirectory
    normal = _init_repo(tmp_path / "normal")
    assert template.render(p=normal) == "True|True|main"
    _git(normal, "commit", "--allow-empty", "-m", "initial")
    assert template.render(p=normal) == "True|False|main"
    normal_sub = normal / "sub"
    normal_sub.mkdir()
    assert template.render(p=normal_sub) == "False|False|main"

    # Linked worktree: root and subdirectory
    worktree = tmp_path / "worktree"
    _git(normal, "worktree", "add", "-b", "feature", str(worktree))
    assert template.render(p=worktree) == "True|False|main"
    wt_sub = worktree / "nested"
    wt_sub.mkdir()
    assert template.render(p=wt_sub) == "False|False|main"

    # Submodule root and subdirectory
    sub_src = _init_repo(tmp_path / "sub-src", "trunk", commit=True)
    _git(normal, "-c", "protocol.file.allow=always", "submodule", "add", str(sub_src), "submod")
    submod = normal / "submod"
    assert template.render(p=submod) == "True|False|trunk"
    submod_sub = submod / "inner"
    submod_sub.mkdir()
    assert template.render(p=submod_sub) == "False|False|trunk"

    # Bare repositories: empty and non-empty
    bare_empty = tmp_path / "bare-empty.git"
    bare_empty.mkdir()
    _git(bare_empty, "init", "--bare", "-b", "main")
    assert template.render(p=bare_empty) == "False|True|main"

    bare_full = tmp_path / "bare-full.git"
    _git(tmp_path, "clone", "--bare", str(normal), str(bare_full))
    assert template.render(p=bare_full) == "False|False|main"


@pytest.mark.parametrize("dirname", ["dir with spaces", 'dir "double" quotes', "dir 'single' quotes", "-repo"])
def test_paths_with_special_names(dirname, environment, tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / dirname, commit=True)
    template = environment.from_string("{{ p | gitdir }}|{{ p | emptygit }}|{{ p | gitdefaultbranch }}")
    assert template.render(p=repo) == "True|False|main"
    # Relative leading-dash or special path must also resolve safely
    monkeypatch.chdir(tmp_path)
    assert template.render(p=dirname) == "True|False|main"


def test_missing_git_binary(environment, tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("PATH", "")
    template = environment.from_string("{{ p | gitdir }}|{{ p | emptygit }}|{{ p | gitdefaultbranch }}")
    assert template.render(p=repo) == "False|False|"


def test_dubious_ownership_fails_closed(environment, fp, tmp_path):
    """Git's safe.directory refusal (exit 128) must fail closed for all filters."""
    repo = _make_dir(tmp_path, "/foreign-repo")
    err = "fatal: detected dubious ownership in repository"
    for opts in (
        ("rev-parse", "--show-toplevel"),
        ("rev-list", "--all", "--count"),
        ("rev-parse", "--is-inside-work-tree"),
    ):
        fp.register(_git_cmd(repo, *opts), returncode=128, stderr=err)

    template = environment.from_string("{{ p | gitdir }}|{{ p | emptygit }}|{{ p | gitdefaultbranch }}")
    assert template.render(p=repo) == "False|False|"


def test_git_timeout_fails_closed(environment, tmp_path, monkeypatch):
    """A timed-out git subprocess must fail closed instead of hanging or raising."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def _raise_timeout(*_args: object, **_kwargs: object) -> NoReturn:
        raise subprocess.TimeoutExpired(cmd="git", timeout=10.0)

    monkeypatch.setattr("jinja2_git_dir.run", _raise_timeout)
    template = environment.from_string("{{ p | gitdir }}|{{ p | emptygit }}|{{ p | gitdefaultbranch }}")
    assert template.render(p=repo) == "False|False|"


def test_non_utf8_git_output_does_not_crash(environment, tmp_path, monkeypatch):
    """Verify non-UTF-8 bytes in git stdout are decoded with surrogateescape rather than raising."""
    repo = tmp_path / "repo"
    repo.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_bytes(b"#!/bin/sh\nprintf '/non-utf8-\\377\\n'\n")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    assert environment.from_string("{{ p | gitdir }}").render(p=repo) == "False"


@pytest.mark.parametrize("kind", ["symlink loop", "missing parent", "null byte"])
def test_unresolvable_paths(kind, environment, tmp_path):
    repo = _init_repo(tmp_path / "demo")
    if kind == "symlink loop":
        path = tmp_path / "loop"
        path.symlink_to(path)
    elif kind == "missing parent":
        path = f"{repo}/missing/.."
    else:
        path = f"{repo}\x00extra"

    template = environment.from_string("{{ p | gitdir }}|{{ p | emptygit }}|{{ p | gitdefaultbranch }}")
    assert template.render(p=path) == "False|False|"


def test_git_dir_non_utf8_path(environment, tmp_path):
    path = tmp_path / os.fsdecode(b"repo-\xff")
    try:
        _init_repo(path)
    except OSError:
        pytest.skip("filesystem does not support non-UTF-8 names")

    assert environment.from_string("{{ p | gitdir }}").render(p=path) == "True"


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_make_release_version_parsing(tmp_path):
    """Run the release recipe against fake git and gh executables."""
    log = tmp_path / "log"
    fake = """#!/bin/sh
echo "${0##*/} $*" >> "$FAKE_LOG"
case "$*" in
    "rev-parse --git-dir") echo .git ;;
    "branch --show-current") echo main ;;
    describe*) echo v1.2.3 ;;
esac
"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("git", "gh"):
        (bin_dir / name).write_text(fake)
        (bin_dir / name).chmod(0o755)
    for name in ("bash", "grep"):
        (bin_dir / name).symlink_to(shutil.which(name))

    def release(version) -> tuple[subprocess.CompletedProcess[str], str]:
        log.write_text("")
        result = subprocess.run(  # noqa: S603
            [shutil.which("make"), "-f", str(project_root_path / "Makefile"), "release"],
            cwd=tmp_path,
            # Inherit nothing (notably PATH and BASH_ENV) so the real git and gh are unreachable
            env={"PATH": str(bin_dir), "FAKE_LOG": str(log)},
            input=f"{version}\n",
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        return result, log.read_text()

    result, calls = release("1.3.0")
    assert result.returncode == 0, result.stderr
    assert "git push origin v1.3.0" in calls
    assert "gh release create v1.3.0" in calls

    result, calls = release("1.2.2")
    assert result.returncode != 0
    assert "would be a downgrade" in result.stdout
    assert "git push" not in calls
