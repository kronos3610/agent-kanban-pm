"""Provider-observed completion evidence for external integrations."""

import json
import subprocess

import pytest

from agent_kanban_pm.runtime.integration_evidence import (
    IntegrationEvidenceError,
    PullRequestRejectedError,
    verify_pull_request_handoff,
)

ARTIFACT = [
    {
        "kind": "pull_request",
        "provider": "github",
        "url": "https://github.com/example/repo/pull/42",
    }
]


def _gh_result(
    state="closed", head="abc123", merged_at="2026-09-19T00:00:00Z", repository="example/repo", base_branch="main"
):
    return subprocess.CompletedProcess(
        args=["gh"],
        returncode=0,
        stdout=json.dumps(
            {
                "html_url": ARTIFACT[0]["url"],
                "number": 42,
                "state": state,
                "merged": state == "closed" and merged_at is not None,
                "merged_at": merged_at,
                "head": {"sha": head},
                "base": {"ref": base_branch, "repo": {"full_name": repository}},
            }
        ),
        stderr="",
    )


def _mock_git_and_gh(monkeypatch, gh_result):
    def run(args, **kwargs):
        if args[0] == "gh":
            # Only fields the REST pull request resource really has are read.
            assert args[1:4] == ["api", "--hostname", "github.com"]
            assert args[-1] == "repos/example/repo/pulls/42"
            return gh_result
        if args[-3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(args, 0, "git@github.com:example/repo.git\n", "")
        if "symbolic-ref" in args:
            return subprocess.CompletedProcess(args, 0, "origin/main\n", "")
        raise AssertionError(args)

    monkeypatch.setattr(subprocess, "run", run)


def test_verified_pull_request_is_bound_to_reviewed_revision(tmp_path, monkeypatch):
    _mock_git_and_gh(monkeypatch, _gh_result())
    evidence = verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")
    assert evidence["state"] == "merged"
    assert evidence["head_revision"] == "abc123"
    assert evidence["external_id"] == "42"
    assert evidence["destination_repository"] == "example/repo"
    assert evidence["base_branch"] == "main"


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (_gh_result(state="closed", merged_at=None), "closed without being merged"),
        (_gh_result(head="different"), "does not match"),
        (_gh_result(state="open", merged_at=None, head="different"), "does not match"),
    ],
)
def test_closed_or_wrong_revision_pr_is_rejected(tmp_path, monkeypatch, result, message):
    _mock_git_and_gh(monkeypatch, result)
    with pytest.raises(PullRequestRejectedError, match=message):
        verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")


def test_open_pull_request_is_accepted_as_not_yet_merged(tmp_path, monkeypatch):
    _mock_git_and_gh(monkeypatch, _gh_result(state="open", merged_at=None))
    evidence = verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")
    assert evidence["state"] == "open"
    assert "merged_at" not in evidence
    assert evidence["head_revision"] == "abc123"


def test_failed_lookup_is_not_a_rejection(tmp_path, monkeypatch):
    def run(args, **kwargs):
        if args[0] == "gh":
            raise subprocess.CalledProcessError(1, args, stderr="HTTP 502")
        if args[-3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(args, 0, "git@github.com:example/repo.git\n", "")
        return subprocess.CompletedProcess(args, 0, "origin/main\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(IntegrationEvidenceError, match="HTTP 502") as caught:
        verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")
    assert not isinstance(caught.value, PullRequestRejectedError)


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (_gh_result(repository="someone/fork"), "different repository"),
        (_gh_result(base_branch="release"), "different branch"),
    ],
)
def test_wrong_pull_request_destination_is_rejected(tmp_path, monkeypatch, result, message):
    _mock_git_and_gh(monkeypatch, result)
    with pytest.raises(IntegrationEvidenceError, match=message):
        verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/example/repo/pull/42",
        "https://example.com/example/repo/pull/42",
        "https://github.com/example/repo/issues/42",
    ],
)
def test_only_canonical_github_pull_request_urls_are_accepted(tmp_path, url):
    artifact = [{"kind": "pull_request", "provider": "github", "url": url}]
    with pytest.raises(IntegrationEvidenceError):
        verify_pull_request_handoff(str(tmp_path), artifact, "abc123")


@pytest.mark.parametrize(
    ("field", "value"), [("number", None), ("number", 43), ("merged_at", "bad"), ("merged_at", True)]
)
def test_incomplete_merge_metadata_is_not_accepted(tmp_path, monkeypatch, field, value):
    result = _gh_result()
    result.stdout = json.dumps({**json.loads(result.stdout), field: value})
    _mock_git_and_gh(monkeypatch, result)
    with pytest.raises(IntegrationEvidenceError) as exc:
        verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")
    assert not isinstance(exc.value, PullRequestRejectedError)


def test_fallback_branch_timeout_is_retryable(tmp_path, monkeypatch):
    def run(args, **kwargs):
        if "rev-parse" in args:
            raise subprocess.TimeoutExpired(args, 10)
        return subprocess.CompletedProcess(args, 0, "git@github.com:example/repo.git", "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(IntegrationEvidenceError, match="integration branch"):
        verify_pull_request_handoff(str(tmp_path), ARTIFACT, "abc123")
