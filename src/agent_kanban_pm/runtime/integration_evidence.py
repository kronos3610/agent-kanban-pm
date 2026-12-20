"""Server-observed evidence for external integration outcomes."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse


class IntegrationEvidenceError(RuntimeError):
    """The submitted external artifact could not prove the required outcome."""


class PullRequestRejectedError(IntegrationEvidenceError):
    """GitHub answered, and the pull request can never satisfy the handoff.

    A failed lookup raises the base class instead, so a watcher knows to ask again.
    """


def _github_pull_url(value: object) -> str:
    if not isinstance(value, str):
        raise IntegrationEvidenceError("The git_pr handoff must include a GitHub pull request URL")
    parsed = urlparse(value.strip())
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme != "https" or parsed.hostname != "github.com":
        raise IntegrationEvidenceError("The pull request URL must use https://github.com")
    if len(parts) != 4 or parts[2] != "pull" or not parts[3].isdigit():
        raise IntegrationEvidenceError("The artifact URL is not a GitHub pull request")
    return value.strip()


def _pull_request_endpoint(url: str) -> str:
    """REST path for a validated pull request URL."""
    owner, repository, _, number = [part for part in urlparse(url).path.split("/") if part]
    return f"repos/{owner}/{repository}/pulls/{number}"


def _github_repository(value: str) -> str | None:
    """Normalize a GitHub remote URL to owner/repository."""
    remote = (value or "").strip()
    if remote.startswith("git@github.com:"):
        path = remote.split(":", 1)[1]
    elif remote.startswith("ssh://git@github.com/"):
        path = urlparse(remote).path.lstrip("/")
    else:
        parsed = urlparse(remote)
        if parsed.scheme not in {"http", "https"} or parsed.hostname != "github.com":
            return None
        path = parsed.path.lstrip("/")
    path = path.removesuffix(".git").strip("/")
    parts = path.split("/")
    return "/".join(parts[:2]) if len(parts) == 2 and all(parts) else None


def _project_destination(workspace_path: str) -> tuple[str, str]:
    workspace = Path(workspace_path)
    try:
        remote = subprocess.run(
            ["git", "-C", str(workspace), "remote", "get-url", "origin"],
            check=True,
            text=True,
            capture_output=True,
            timeout=10,
        ).stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise IntegrationEvidenceError("The project must have a readable GitHub origin remote") from exc
    repository = _github_repository(remote)
    if repository is None:
        raise IntegrationEvidenceError("The project origin must identify one GitHub repository")

    try:
        symbolic = subprocess.run(
            ["git", "-C", str(workspace), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            check=False,
            text=True,
            capture_output=True,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise IntegrationEvidenceError("Could not determine the project's integration branch") from exc
    base_branch = ""
    if symbolic.returncode == 0 and symbolic.stdout.strip().startswith("origin/"):
        base_branch = symbolic.stdout.strip().removeprefix("origin/")
    if not base_branch:
        for candidate in ("main", "master"):
            try:
                result = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(workspace),
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        f"refs/remotes/origin/{candidate}",
                    ],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise IntegrationEvidenceError("Could not inspect the integration branch") from exc
            if result.returncode == 0:
                base_branch = candidate
                break
    if not base_branch:
        raise IntegrationEvidenceError("The project origin has no identifiable integration branch")
    return repository, base_branch


def verify_pull_request_handoff(workspace_path: str, artifacts: list[dict], expected_revision: str) -> dict:
    """Bind a GitHub PR to the implementation revision and report whether it has merged.

    The returned artifact's state is "merged" or "open". An open pull request is
    accepted because a human usually merges it after the agent hands off; it
    does not satisfy the completion gate until a later check sees it merged.
    """
    candidates = [
        item
        for item in artifacts
        if isinstance(item, dict) and item.get("kind") == "pull_request" and item.get("provider", "github") == "github"
    ]
    if len(candidates) != 1:
        raise IntegrationEvidenceError("The git_pr handoff must include exactly one GitHub pull_request artifact")
    url = _github_pull_url(candidates[0].get("url"))
    expected_repository, expected_base_branch = _project_destination(workspace_path)
    try:
        result = subprocess.run(
            # The REST resource, not `gh pr view --json`: that command has no
            # field naming the repository a pull request merges into.
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                "-H",
                "Accept: application/vnd.github+json",
                _pull_request_endpoint(url),
            ],
            cwd=Path(workspace_path),
            check=True,
            text=True,
            capture_output=True,
            timeout=30,
        )
        observed = json.loads(result.stdout)
    except FileNotFoundError as exc:
        raise IntegrationEvidenceError("GitHub CLI is required to verify the pull request") from exc
    except subprocess.TimeoutExpired as exc:
        raise IntegrationEvidenceError("Timed out while verifying the pull request with GitHub") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "GitHub rejected the lookup").strip()
        raise IntegrationEvidenceError(f"Could not verify the pull request: {detail}") from exc
    except (json.JSONDecodeError, TypeError) as exc:
        raise IntegrationEvidenceError("GitHub returned invalid pull request metadata") from exc
    if not isinstance(observed, dict):
        raise IntegrationEvidenceError("GitHub returned invalid pull request metadata")
    head = observed.get("head") if isinstance(observed.get("head"), dict) else {}
    base = observed.get("base") if isinstance(observed.get("base"), dict) else {}
    base_repository = base.get("repo") if isinstance(base.get("repo"), dict) else {}

    number = observed.get("number")
    if type(number) is not int or str(number) != _pull_request_endpoint(url).split("/")[-1]:
        raise IntegrationEvidenceError("GitHub returned a different pull request number")
    merged = observed.get("merged")
    if not isinstance(merged, bool):
        raise IntegrationEvidenceError("Missing GitHub merge state")
    if merged:
        try:
            timestamp = datetime.fromisoformat(observed["merged_at"])
            if timestamp.tzinfo is None:
                raise IntegrationEvidenceError("Missing GitHub merge timezone")
        except (KeyError, TypeError, ValueError) as exc:
            raise IntegrationEvidenceError("Invalid GitHub merge timestamp") from exc
    if not merged and observed.get("state") != "open":
        raise PullRequestRejectedError("The pull request was closed without being merged")
    if head.get("sha") != expected_revision:
        raise PullRequestRejectedError("The pull request head does not match the reviewed implementation revision")
    repository = base_repository.get("full_name")
    if not isinstance(repository, str) or repository.lower() != expected_repository.lower():
        raise PullRequestRejectedError("The pull request targets a different repository than the project origin")
    base_branch = base.get("ref")
    if base_branch != expected_base_branch:
        raise PullRequestRejectedError(
            "The pull request targets a different branch than the project integration branch"
        )
    observed_url = _github_pull_url(observed.get("html_url"))
    if observed_url.rstrip("/") != url.rstrip("/"):
        raise IntegrationEvidenceError("GitHub returned a different pull request")
    evidence = {
        "kind": "pull_request",
        "provider": "github",
        "url": observed_url,
        "external_id": str(number),
        "state": "merged" if merged else "open",
        "head_revision": head["sha"],
        "destination_repository": repository,
        "base_branch": base_branch,
        "verified_at": datetime.now(UTC).isoformat(),
    }
    if merged:
        evidence["merged_at"] = observed["merged_at"]
    return evidence
