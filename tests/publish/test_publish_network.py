import os
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.publish.controller import (
    BLOB_MODE,
    build_publish_client,
    check_repo_access,
    github_read,
    parse_base_tree,
    parse_identity,
    parse_repo_access,
    publish_branch,
    push_plan,
    repo_ref,
)
from app.publish.model import PlannedFile, PublicationRecord, PublicationStatus, PublishPlan
from app.repos.controller import repo_api_path
from app.runs.model import RunRecord, RunStatus

pytestmark = pytest.mark.network

TOKEN_ENV = "BUGPROOF_TEST_PUBLISH_TOKEN"
REPO_ENV = "BUGPROOF_TEST_PUBLISH_REPO"
TEST_FILE = b"def test_bugproof_network_smoke() -> None:\n    assert True\n"


async def noop_save(values: dict[str, Any]) -> None:
    return None


async def head_sha(client: httpx.AsyncClient, full_name: str, branch: str, settings: Settings) -> str:
    repo = repo_ref(full_name)
    data = await github_read(client, repo_api_path(repo, "commits", branch), repo, "read_head", settings, noop_sleep)
    return data["sha"]


async def noop_sleep(seconds: float) -> None:
    return None


async def test_draft_pr_on_a_throwaway_repository() -> None:
    token = os.environ.get(TOKEN_ENV)
    full_name = os.environ.get(REPO_ENV)
    if not token or not full_name:
        pytest.skip(f"{TOKEN_ENV} and {REPO_ENV} are not set")
    settings = Settings(
        _env_file=None,
        publish_enabled=True,
        publish_allowed_repos=(full_name,),
        publish_github_token=token,
        publish_approval_token="network-test-approval-token",
        publish_write_interval_s=1.0,
    )
    client = build_publish_client(settings)
    assert client is not None
    repo = repo_ref(full_name)
    run_id = uuid4()
    branch = publish_branch(run_id)
    now = datetime.now(UTC)
    pull_number: int | None = None
    try:
        access = parse_repo_access(
            await github_read(client, repo_api_path(repo), repo, "read_repo", settings, noop_sleep)
        )
        check_repo_access(access, full_name, branch)
        base_before = await head_sha(client, full_name, access.default_branch, settings)
        identity = parse_identity(await github_read(client, "/user", repo, "read_user", settings, noop_sleep))
        tree = parse_base_tree(
            await github_read(
                client,
                repo_api_path(repo, "git", "trees", base_before),
                repo,
                "read_tree",
                settings,
                noop_sleep,
                params={"recursive": "1"},
            )
        )
        run = RunRecord(
            id=run_id,
            repo_full_name=full_name,
            repo_url=f"https://github.com/{full_name}",
            ref=access.default_branch,
            commit_sha=base_before,
            status=RunStatus.PUBLISHING,
            event_seq=0,
            created_at=now,
            updated_at=now,
        )
        publication = PublicationRecord(
            run_id=run_id,
            status=PublicationStatus.RUNNING,
            repo_full_name=full_name,
            branch=branch,
            created_at=now,
            updated_at=now,
        )
        plan = PublishPlan(
            files=[
                PlannedFile(
                    path=f"tests/bugproof/test_bugproof_network_{run_id.hex[:8]}.py", mode=BLOB_MODE, content=TEST_FILE
                )
            ],
            commit_message="BugProof network smoke test\n",
            pr_title="BugProof network smoke test (closed automatically)",
            pr_body="Opened and closed by the BugProof network test.\n",
        )

        first = await push_plan(
            client,
            repo,
            run,
            publication,
            plan,
            access,
            identity,
            tree.sha,
            settings,
            noop_save,
            lambda: 0.0,
            noop_sleep,
        )
        pull_number = first.pr_number
        retried = await push_plan(
            client,
            repo,
            run,
            publication.model_copy(update={"commit_sha": first.commit_sha}),
            plan,
            access,
            identity,
            tree.sha,
            settings,
            noop_save,
            lambda: 0.0,
            noop_sleep,
        )
        pull = await github_read(
            client, repo_api_path(repo, "pulls", str(first.pr_number)), repo, "read_pull", settings, noop_sleep
        )

        assert (retried.commit_sha, retried.pr_number, retried.reused_ref, retried.reused_pr) == (
            first.commit_sha,
            first.pr_number,
            True,
            True,
        )
        assert pull["draft"] is True
        assert (pull["head"]["ref"], pull["base"]["ref"]) == (branch, access.default_branch)
        assert await head_sha(client, full_name, access.default_branch, settings) == base_before
    finally:
        if pull_number is not None:
            await client.patch(repo_api_path(repo, "pulls", str(pull_number)), json={"state": "closed"})
        await client.delete(repo_api_path(repo, "git", "refs", "heads", branch))
        await client.aclose()
