"""Fetching the repository and checking out the commit a run builds.

The worker keeps one mirror of the repository and exports each run's commit
into a fresh directory, so runs never share a working tree.
"""

import base64
import hashlib
import json
import re
import subprocess
import tarfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

from duckbuild.worker.errors import RunError

GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"}
GITHUB_REPO = re.compile(r"^(?:https://github\.com/|git@github\.com:)([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")

# (repo_url, include_prereleases, token) -> tag name
type ReleaseLookup = Callable[[str, bool, str | None], str]


def is_github_https(repo_url: str) -> bool:
    """Whether the GitHub App's token works for this URL: it's only ever sent to github.com over HTTPS."""
    return repo_url.startswith("https://github.com/") and GITHUB_REPO.match(repo_url) is not None


def auth_env(token: str | None) -> dict[str, str]:
    """The environment for git, with the token as an HTTP header for github.com only.

    It travels in the process's environment, so it's never written to the mirror's config, a URL or a command line.
    """
    env = dict(GIT_ENV)
    if token:
        n = int(env.get("GIT_CONFIG_COUNT", "0"))
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": str(n + 1),
            f"GIT_CONFIG_KEY_{n}": "http.https://github.com/.extraheader",
            f"GIT_CONFIG_VALUE_{n}": f"AUTHORIZATION: basic {basic}",
        }
    return env


def _git(*args: str, cwd: Path | None = None, token: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=auth_env(token), capture_output=True, text=True, timeout=600, check=False
    )
    if result.returncode != 0:
        raise RunError(f"git {args[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def mirror_path(work_dir: Path, repo_url: str) -> Path:
    return work_dir / "git" / hashlib.sha256(repo_url.encode()).hexdigest()[:16]


def update_mirror(work_dir: Path, repo_url: str, token: str | None = None) -> Path:
    path = mirror_path(work_dir, repo_url)
    if (path / "HEAD").exists():
        _git("remote", "update", "--prune", cwd=path, token=token)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--mirror", "--quiet", repo_url, str(path), token=token)
    return path


def github_release_tag(repo_url: str, include_prereleases: bool, token: str | None = None) -> str:
    """The tag of the latest published GitHub release, optionally counting prereleases."""
    match = GITHUB_REPO.match(repo_url)
    if not match:
        raise RunError("Following releases needs a GitHub repository.")
    owner, repo = match.groups()
    url = f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=30"
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            releases = json.load(response)
    except OSError as e:
        raise RunError(f"Couldn't list releases on GitHub: {e}") from e
    for release in releases:
        if release.get("draft") or (release.get("prerelease") and not include_prereleases):
            continue
        return release["tag_name"]
    raise RunError("The repository has no published releases.")


def resolve(
    mirror: Path,
    repo_url: str,
    ref_kind: str,
    ref_name: str | None,
    release_lookup: ReleaseLookup = github_release_tag,
    token: str | None = None,
) -> tuple[str, str]:
    """Resolve what an environment follows to (ref label, commit SHA)."""
    if ref_kind in ("release", "prerelease"):
        ref_name = release_lookup(repo_url, ref_kind == "prerelease", token)
        ref = f"refs/tags/{ref_name}"
    elif ref_kind == "tag":
        ref = f"refs/tags/{ref_name}"
    else:
        ref = f"refs/heads/{ref_name}"
    try:
        sha = _git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=mirror)
    except RunError:
        raise RunError(f"{ref} doesn't exist in the repository.") from None
    return ref.removeprefix("refs/heads/").removeprefix("refs/"), sha


def verify_commit(mirror: Path, sha: str) -> str:
    """The full SHA of a commit the mirror has. A run for a pull request builds exactly the commit it was queued for."""
    try:
        return _git("rev-parse", "--verify", f"{sha}^{{commit}}", cwd=mirror)
    except RunError:
        raise RunError(
            f"The commit {sha[:12]} isn't in the repository any more. "
            "The branch was probably rewritten, and a newer run replaces this one."
        ) from None


def export(mirror: Path, sha: str, dest: Path) -> None:
    """Write the tree at `sha` into `dest`, without a .git directory."""
    dest.mkdir(parents=True, exist_ok=True)
    with subprocess.Popen(
        ["git", "archive", "--format=tar", sha], cwd=mirror, env=GIT_ENV, stdout=subprocess.PIPE
    ) as proc:
        assert proc.stdout is not None
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            archive.extractall(dest, filter="data")
    if proc.returncode != 0:
        raise RunError(f"Couldn't export commit {sha[:12]}.")
