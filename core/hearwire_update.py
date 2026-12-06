"""Explicit, fast-forward-only updates of an existing Git checkout."""
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

import install_paths

# Git's regular expression syntax is POSIX ERE.
_COMMAND_CONFIG = (r"^(filter\..*\.(process|smudge|clean)|credential(\..*)?\.helper|"
                   r"core\.(askpass|gitproxy)|remote\..*\.vcs)$")


def _git(root, *args, allowed=(0,), fetching=False):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
               GIT_ASKPASS="", SSH_ASKPASS_REQUIRE="never", GIT_LFS_SKIP_SMUDGE="1",
               GIT_ALLOW_PROTOCOL="file:https:ssh", GIT_NO_LAZY_FETCH="1",
               GIT_SSH_COMMAND="ssh -oBatchMode=yes -oStrictHostKeyChecking=yes",
               GIT_CEILING_DIRECTORIES=str(root.parent))
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        env.pop(name, None)
    try:
        result = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}",
                                 "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false", *args],
                                cwd=root, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                env=env, timeout=55)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git timed out") from exc
    if result.returncode not in allowed:
        if fetching:
            # A configured URL or credential helper can put credentials into its diagnostics.
            raise ValueError("git fetch failed; check remote access on this machine")
        raise ValueError(result.stderr.strip() or f"git {args[0]} failed")
    return result


def _state(root):
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1)).stdout.strip()
    if not branch:
        raise ValueError("check out a branch before updating")
    head = _git(root, "rev-parse", "--verify", "HEAD").stdout.strip()
    if _git(root, "status", "--porcelain", "--untracked-files=normal").stdout:
        raise ValueError("save or commit checkout changes before updating")
    return branch, head


def _check_git_paths(root):
    """Git owns its writes; reject links in the metadata it can modify."""
    install_paths.inspect(root, "dir")
    marker = root / ".git"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return  # Git will report the missing repository.
    install_paths.inspect(marker, "dir" if stat.S_ISDIR(info.st_mode) else "file")
    # A regular gitfile is supported for a linked worktree. Git identifies both directories.
    directories = _git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").stdout
    for directory in set(map(Path, directories.splitlines())):
        install_paths.inspect(directory, "dir")
        for name in ("HEAD", "ORIG_HEAD", "index", "index.lock", "packed-refs", "packed-refs.lock",
                     "config", "config.worktree", "shallow", "shallow.lock"):
            install_paths.inspect(directory / name)
        for name in ("refs", "logs", "objects"):
            folder = directory / name
            if install_paths.inspect(folder, "dir"):
                for parent, children, files in os.walk(folder):
                    for child in children:
                        install_paths.inspect(Path(parent) / child, "dir")
                    for file in files:
                        path = Path(parent) / file
                        # Object files from a local clone can legitimately be hard linked.
                        if name != "objects" or path.is_symlink():
                            install_paths.inspect(path)


def _restart_notes(settings, remote_hub):
    from hook.routing import hub_speaker

    names = []
    if settings.get("local_speaker") is not False:
        names.append("speaker")
        if remote_hub or hub_speaker(settings):
            names.append("relay")
        if settings.get("bgfx") is True and sys.platform == "win32":
            names.append("background fx")
    if settings.get("hub_serve"):
        names.append("hub")
        if settings.get("phone_render", True):
            names.append("phone")
    if names:
        print("Restart the services you run from this checkout when convenient:")
        for name in names:
            print("  " + ("Hearwire " if sys.platform == "win32" else "hearwire-") + name)
    print("Reload running agent sessions to pick up changed hooks.")


def update(root, settings, *, remote_hub=False):
    _check_git_paths(root)
    for scope in ("--local", "--worktree"):
        command_config = _git(root, "config", scope, "--includes", "--name-only",
                              "--get-regexp", _COMMAND_CONFIG, allowed=(0, 1)).stdout.strip()
        if command_config:
            raise ValueError("Review the checkout's Git filters, credentials and transport settings, "
                             "then run Git directly to update this checkout.")
    branch, head = _state(root)
    remote = _git(root, "config", "--get", f"branch.{branch}.remote", allowed=(0, 1)).stdout.strip()
    source = _git(root, "config", "--get", f"branch.{branch}.merge", allowed=(0, 1)).stdout.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", remote) or not source.startswith("refs/heads/"):
        raise ValueError("configure a Git remote upstream for this branch before updating")
    upstream_url = _git(root, "remote", "get-url", "--", remote).stdout.strip()
    _git(root, "check-ref-format", source)
    pending = "refs/hearwire/update/" + uuid.uuid4().hex
    print(f"Checking {remote} {source} for updates.")
    try:
        try:
            _git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--",
                 upstream_url, f"{source}:{pending}", fetching=True)
        except ValueError as exc:
            raise ValueError(f"{exc}. To check access, run: git fetch -- {remote} {source}") from None
        target = _git(root, "rev-parse", "--verify", pending + "^{commit}").stdout.strip()
        if target == head:
            print("Already up to date.")
            return 0
        if _git(root, "merge-base", "--is-ancestor", head, target, allowed=(0, 1)).returncode:
            if not _git(root, "merge-base", "--is-ancestor", target, head, allowed=(0, 1)).returncode:
                print("This checkout is ahead of its upstream.")
                return 0
            raise ValueError("the local and upstream histories diverged; a fast-forward is unavailable")
        changes = _git(root, "log", "--format=%h %s", f"{head}..{target}").stdout.rstrip()
        if _state(root) != (branch, head):
            raise ValueError("the checkout changed during the update check")
        _check_git_paths(root)
        _git(root, "merge", "--ff-only", "--no-edit", "--", target)
    finally:
        _git(root, "update-ref", "-d", pending)
    print(f"Updated {branch}: {head[:12]} -> {target[:12]}")
    print(changes)
    _restart_notes(settings, remote_hub)
    return 0
