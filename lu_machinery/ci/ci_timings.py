"""Shared PR-number, GitHub CLI environment, and repository-resolution helpers."""

from __future__ import annotations

import os
import re
import subprocess

from lu_machinery.orchestration.fleet_repos import parse_ascii_positive_int, registered_repo

QUEUE_BRANCH_RE = re.compile(r"gh-readonly-queue/[^/]+/pr-([0-9]+)-([0-9a-fA-F]+)")
PR_NUM_RE = re.compile(r"(?:pr[-/]|issue/|pull/|#|^)([0-9]+)(?!\d)")


def extract_pr_number(head_branch: str | None) -> int | None:
    """Extract PR number from a queue or feature branch name."""
    if not head_branch:
        return None
    queue_m = QUEUE_BRANCH_RE.search(head_branch)
    if queue_m:
        return parse_ascii_positive_int(queue_m.group(1))
    pr_m = PR_NUM_RE.search(head_branch)
    if pr_m:
        return parse_ascii_positive_int(pr_m.group(1))
    return None


def _gh_env(token: str | None = None) -> dict[str, str]:
    """Prepare environment for gh subprocess calls."""
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
        env["GITHUB_TOKEN"] = token
    elif "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env:
        # Check standard user config directory
        config_dir = os.path.expanduser("~/.config/gh")
        if os.path.isdir(config_dir):
            env["GH_CONFIG_DIR"] = config_dir
    return env


def resolve_repository(repo_arg: str | None = None) -> str:
    """Resolve owner/repo string from CLI arg, environment, or git remote."""
    if repo_arg is not None:
        if not isinstance(repo_arg, str) or not repo_arg.isascii():
            raise ValueError(f"Repository must be ASCII owner/name: {repo_arg!r}")
        if repo_arg.strip():
            return repo_arg.strip()

    env_repo = os.environ.get("GITHUB_REPOSITORY")
    if env_repo and env_repo.isascii() and "/" in env_repo:
        return env_repo.strip()

    try:
        completed = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.isascii() and completed.stdout.strip():
            url = completed.stdout.strip()
            # Parse git remote url: git@github.com:owner/repo.git or https://github.com/owner/repo.git
            m = re.search(r"(?ai:github\.com)[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", url)
            if m:
                return m.group(1)
    except Exception:
        pass

    return registered_repo().github
