#!/usr/bin/env python3
"""Dispatch and verify a dry-run release rehearsal from an immutable plan."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
import zipfile


API_VERSION = "2026-03-10"
STANDARD_RELEASE_WORKFLOW = "ci-release.yaml"
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
MAX_ARCHIVE_FILES = 1_000
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024


class DispatchError(RuntimeError):
    """Raised when a planned rehearsal cannot be dispatched or verified."""


def utc_now() -> str:
    """Return a stable UTC timestamp for status evidence."""
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path, description: str) -> dict[str, Any]:
    """Load a JSON object from disk."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise DispatchError(f"cannot read {description} {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise DispatchError(f"cannot parse {description} {path}: {error}") from error
    if not isinstance(value, dict):
        raise DispatchError(f"{description} must be a JSON object")
    return value


def validate_plan(plan: dict[str, Any], repository: str) -> dict[str, Any]:
    """Verify the immutable plan identity and return one planned repository."""
    if plan.get("schema_version") != 1 or plan.get("mode") != "dry-run":
        raise DispatchError("release plan must be a schema-version 1 dry run")

    plan_sha256 = plan.get("plan_sha256")
    if not isinstance(plan_sha256, str) or not SHA256_PATTERN.fullmatch(
        plan_sha256
    ):
        raise DispatchError("release plan has an invalid plan_sha256")
    unsigned_plan = dict(plan)
    del unsigned_plan["plan_sha256"]
    canonical = json.dumps(unsigned_plan, separators=(",", ":"), sort_keys=True)
    calculated = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if calculated != plan_sha256:
        raise DispatchError(
            "release plan content does not match its plan_sha256 identity"
        )

    version = plan.get("version")
    if not isinstance(version, str) or not version:
        raise DispatchError("release plan has no version")
    repos = plan.get("repos")
    if not isinstance(repos, list):
        raise DispatchError("release plan repos must be a list")
    matches = [
        repo
        for repo in repos
        if isinstance(repo, dict) and repo.get("name") == repository
    ]
    if len(matches) != 1:
        raise DispatchError(
            f"release plan must contain exactly one entry for {repository}"
        )
    planned_repo = matches[0]
    source_sha = planned_repo.get("source_sha")
    if not isinstance(source_sha, str) or not SHA_PATTERN.fullmatch(source_sha):
        raise DispatchError(f"{repository} has an invalid source SHA in the plan")
    return planned_repo


class _NoRedirect(HTTPRedirectHandler):
    """Expose the API's signed artifact redirect without forwarding credentials."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        return None


class GitHubActionsClient:
    """Minimal GitHub Actions REST client for one release rehearsal."""

    def __init__(
        self,
        token: str,
        api_url: str = "https://api.github.com",
    ) -> None:
        if not token:
            raise DispatchError("a GitHub token is required")
        self.token = token
        self.api_url = api_url.rstrip("/")

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "llm-d-release-dispatcher",
            "X-GitHub-Api-Version": API_VERSION,
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.api_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=30) as response:  # nosec B310
                body = response.read()
        except HTTPError as error:
            detail = _http_error_detail(error)
            raise DispatchError(
                f"GitHub API returned HTTP {error.code} for {path}{detail}"
            ) from error
        except (URLError, TimeoutError) as error:
            raise DispatchError(f"GitHub API request failed for {path}: {error}") from error
        try:
            result = json.loads(body)
        except json.JSONDecodeError as error:
            raise DispatchError(
                f"GitHub API returned invalid JSON for {path}"
            ) from error
        if not isinstance(result, dict):
            raise DispatchError(f"GitHub API returned an unexpected response for {path}")
        return result

    def dispatch_workflow(
        self,
        repository: str,
        workflow: str,
        ref: str,
        inputs: dict[str, Any],
    ) -> dict[str, Any]:
        """Dispatch a workflow and return the exact run identity."""
        encoded_repo = quote(repository, safe="/")
        encoded_workflow = quote(workflow, safe="")
        result = self._request(
            "POST",
            f"/repos/{encoded_repo}/actions/workflows/"
            f"{encoded_workflow}/dispatches",
            payload={"ref": ref, "inputs": inputs},
        )
        if not isinstance(result.get("workflow_run_id"), int):
            raise DispatchError("workflow dispatch response has no workflow_run_id")
        if not isinstance(result.get("html_url"), str):
            raise DispatchError("workflow dispatch response has no html_url")
        return result

    def get_workflow_run(self, repository: str, run_id: int) -> dict[str, Any]:
        """Return the current state of one exact workflow run."""
        encoded_repo = quote(repository, safe="/")
        return self._request(
            "GET", f"/repos/{encoded_repo}/actions/runs/{run_id}"
        )

    def list_run_artifacts(
        self, repository: str, run_id: int
    ) -> list[dict[str, Any]]:
        """Return artifacts produced by one exact workflow run."""
        encoded_repo = quote(repository, safe="/")
        result = self._request(
            "GET",
            f"/repos/{encoded_repo}/actions/runs/{run_id}/artifacts?per_page=100",
        )
        artifacts = result.get("artifacts")
        if not isinstance(artifacts, list) or not all(
            isinstance(artifact, dict) for artifact in artifacts
        ):
            raise DispatchError("GitHub returned an invalid artifact list")
        return artifacts

    def download_artifact(
        self,
        repository: str,
        artifact_id: int,
        destination: Path,
    ) -> None:
        """Download an artifact ZIP without forwarding the token to its redirect."""
        encoded_repo = quote(repository, safe="/")
        path = f"/repos/{encoded_repo}/actions/artifacts/{artifact_id}/zip"
        request = Request(
            f"{self.api_url}{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "llm-d-release-dispatcher",
                "X-GitHub-Api-Version": API_VERSION,
            },
        )
        response = None
        try:
            response = build_opener(_NoRedirect()).open(request, timeout=30)
        except HTTPError as error:
            if error.code != 302:
                detail = _http_error_detail(error)
                raise DispatchError(
                    f"GitHub API returned HTTP {error.code} for {path}{detail}"
                ) from error
            location = error.headers.get("Location")
            error.close()
            if not location or urlparse(location).scheme != "https":
                raise DispatchError("GitHub returned an unsafe artifact redirect")
            try:
                response = urlopen(  # nosec B310 - signed HTTPS URL from GitHub
                    Request(
                        location,
                        headers={"User-Agent": "llm-d-release-dispatcher"},
                    ),
                    timeout=30,
                )
            except (HTTPError, URLError, TimeoutError) as download_error:
                raise DispatchError(
                    f"artifact download failed: {download_error}"
                ) from download_error
        except (URLError, TimeoutError) as error:
            raise DispatchError(f"artifact request failed: {error}") from error

        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".part")
        try:
            with response, temporary.open("wb") as output:
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
            temporary.replace(destination)
        except OSError as error:
            raise DispatchError(f"cannot save artifact: {error}") from error


def _http_error_detail(error: HTTPError) -> str:
    """Return a short API error message without exposing request headers."""
    try:
        body = error.read(4096)
        value = json.loads(body)
    except (OSError, json.JSONDecodeError):
        return ""
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        return f": {value['message']}"
    return ""


def wait_for_completion(
    client: GitHubActionsClient,
    repository: str,
    run_id: int,
    *,
    timeout_seconds: int,
    poll_interval: int,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll one exact run until it completes successfully."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        run = client.get_workflow_run(repository, run_id)
        status = run.get("status")
        if not isinstance(status, str):
            raise DispatchError("workflow run response has no status")
        if status == "completed":
            conclusion = run.get("conclusion")
            if conclusion != "success":
                raise DispatchError(
                    f"workflow run {run_id} completed with conclusion {conclusion!r}"
                )
            return run
        if time.monotonic() >= deadline:
            raise DispatchError(
                f"workflow run {run_id} did not complete within {timeout_seconds} seconds"
            )
        sleep(poll_interval)


def select_artifact(
    artifacts: list[dict[str, Any]], expected_name: str
) -> dict[str, Any]:
    """Return the one non-expired rehearsal artifact with the expected name."""
    matches = [artifact for artifact in artifacts if artifact.get("name") == expected_name]
    if len(matches) != 1:
        raise DispatchError(
            f"workflow run must produce exactly one {expected_name!r} artifact"
        )
    artifact = matches[0]
    if artifact.get("expired") is True:
        raise DispatchError(f"workflow artifact {expected_name!r} has expired")
    if not isinstance(artifact.get("id"), int):
        raise DispatchError(f"workflow artifact {expected_name!r} has no numeric ID")
    return artifact


def extract_zip_safely(archive: Path, destination: Path) -> None:
    """Extract a bounded artifact ZIP while rejecting links and traversal."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) > MAX_ARCHIVE_FILES:
                raise DispatchError("rehearsal artifact contains too many files")
            if sum(member.file_size for member in members) > MAX_UNCOMPRESSED_BYTES:
                raise DispatchError("rehearsal artifact is too large when extracted")

            destination.mkdir(parents=True, exist_ok=True)
            seen: set[PurePosixPath] = set()
            for member in members:
                member_path = PurePosixPath(member.filename)
                if (
                    member_path.is_absolute()
                    or ".." in member_path.parts
                    or member_path in seen
                ):
                    raise DispatchError(
                        f"rehearsal artifact has unsafe path {member.filename!r}"
                    )
                seen.add(member_path)
                file_type = (member.external_attr >> 16) & 0o170000
                if file_type == stat.S_IFLNK:
                    raise DispatchError(
                        f"rehearsal artifact contains link {member.filename!r}"
                    )
                output_path = destination.joinpath(*member_path.parts)
                if member.is_dir():
                    output_path.mkdir(parents=True, exist_ok=True)
                    continue
                output_path.parent.mkdir(parents=True, exist_ok=True)
                if output_path.exists():
                    raise DispatchError(
                        f"rehearsal artifact would overwrite {output_path}"
                    )
                with bundle.open(member) as source, output_path.open("xb") as output:
                    while chunk := source.read(1024 * 1024):
                        output.write(chunk)
    except (OSError, zipfile.BadZipFile) as error:
        raise DispatchError(f"cannot extract rehearsal artifact: {error}") from error


def find_evidence(bundle_dir: Path) -> Path:
    """Find the single release evidence document in an extracted bundle."""
    matches = list(bundle_dir.rglob("release-evidence.json"))
    if len(matches) != 1:
        raise DispatchError(
            "rehearsal artifact must contain exactly one release-evidence.json"
        )
    return matches[0]


def validate_evidence(
    evidence: dict[str, Any],
    *,
    repository: str,
    version: str,
    source_sha: str,
    plan_sha256: str,
    workflow_run_url: str,
) -> str:
    """Bind repository evidence to the immutable central plan and exact run."""
    expected = {
        "schema_version": 1,
        "repository": repository,
        "version": version,
        "source_sha": source_sha,
        "plan_sha256": plan_sha256,
        "mode": "dry-run",
        "published": False,
        "workflow_run_url": workflow_run_url,
    }
    for field, value in expected.items():
        if evidence.get(field) != value:
            raise DispatchError(
                f"release evidence {field!r} does not match the release plan"
            )
    evidence_status = evidence.get("evidence_status")
    if evidence_status not in {"complete", "partial"}:
        raise DispatchError("release evidence has an invalid evidence_status")
    if not isinstance(evidence.get("artifacts"), list) or not evidence["artifacts"]:
        raise DispatchError("release evidence contains no artifacts")
    if not isinstance(evidence.get("dependencies"), dict):
        raise DispatchError("release evidence contains no dependency record")
    return evidence_status


def write_status(path: Path, status: dict[str, Any]) -> None:
    """Persist central wave status as machine-readable JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(status, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def render_summary(status: dict[str, Any]) -> str:
    """Render central status for the GitHub Actions job summary."""
    lines = [
        "# llm-d release rehearsal",
        "",
        f"- Version: `{status.get('version', 'unknown')}`",
        f"- Plan SHA-256: `{status.get('plan_sha256', 'unknown')}`",
        f"- Result: **{status.get('result', 'failed')}**",
        "",
        "| Repository | State | Source SHA | Workflow run | Evidence |",
        "| --- | --- | --- | --- | --- |",
    ]
    for repo in status.get("repositories", []):
        run_url = repo.get("workflow_run_url")
        run_id = repo.get("workflow_run_id", "-")
        run = f"[{run_id}]({run_url})" if run_url else "-"
        lines.append(
            f"| `{repo.get('name', '-')}` | **{repo.get('state', 'failed')}** | "
            f"`{repo.get('source_sha', '-')}` | {run} | "
            f"{repo.get('evidence_status', '-')} |"
        )
    error = status.get("error")
    if error:
        lines.extend(["", f"> Error: {error}"])
    lines.extend(
        [
            "",
            "> Dry-run only: no tags, packages, images, charts, or releases were published.",
            "",
        ]
    )
    return "\n".join(lines)


def run_rehearsal(
    *,
    plan: dict[str, Any],
    repository: str,
    workflow: str,
    workflow_ref: str,
    client: GitHubActionsClient,
    evidence_dir: Path,
    status_path: Path,
    timeout_seconds: int,
    poll_interval: int,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Dispatch, monitor, download, and verify one planned repository rehearsal."""
    planned_repo = validate_plan(plan, repository)
    source_sha = planned_repo["source_sha"]
    version = plan["version"]
    plan_sha256 = plan["plan_sha256"]
    record: dict[str, Any] = {
        "name": repository,
        "source_sha": source_sha,
        "state": "planned",
        "workflow": workflow,
        "workflow_ref": workflow_ref,
    }
    status: dict[str, Any] = {
        "schema_version": 1,
        "mode": "dry-run",
        "version": version,
        "plan_sha256": plan_sha256,
        "started_at": utc_now(),
        "result": "running",
        "repositories": [record],
    }
    write_status(status_path, status)

    try:
        dispatched = client.dispatch_workflow(
            repository,
            workflow,
            workflow_ref,
            {
                "version": version,
                "source_sha": source_sha,
                "plan_sha256": plan_sha256,
                "dry_run": "true",
            },
        )
        run_id = dispatched["workflow_run_id"]
        record.update(
            {
                "state": "dispatched",
                "workflow_run_id": run_id,
                "workflow_run_url": dispatched["html_url"],
            }
        )
        write_status(status_path, status)

        run = wait_for_completion(
            client,
            repository,
            run_id,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
            sleep=sleep,
        )
        if run.get("event") != "workflow_dispatch":
            raise DispatchError(
                f"workflow run {run_id} was not created by workflow_dispatch"
            )
        if run.get("head_sha") != source_sha:
            raise DispatchError(
                f"workflow run {run_id} did not execute at the planned source SHA"
            )
        workflow_run_url = run.get("html_url", dispatched["html_url"])
        if not isinstance(workflow_run_url, str):
            raise DispatchError("completed workflow run has no html_url")
        record.update(
            {
                "state": "built",
                "workflow_run_url": workflow_run_url,
                "workflow_conclusion": "success",
            }
        )

        artifact_name = f"release-rehearsal-{version}"
        artifact = select_artifact(
            client.list_run_artifacts(repository, run_id), artifact_name
        )
        repo_dir = evidence_dir / repository.replace("/", "__")
        archive = repo_dir / f"{artifact_name}.zip"
        bundle_dir = repo_dir / "bundle"
        client.download_artifact(repository, artifact["id"], archive)
        extract_zip_safely(archive, bundle_dir)
        evidence_path = find_evidence(bundle_dir)
        evidence = load_json(evidence_path, "release evidence")
        evidence_status = validate_evidence(
            evidence,
            repository=repository,
            version=version,
            source_sha=source_sha,
            plan_sha256=plan_sha256,
            workflow_run_url=workflow_run_url,
        )
        record.update(
            {
                "state": (
                    "verified" if evidence_status == "complete" else "verified-with-gaps"
                ),
                "artifact_id": artifact["id"],
                "artifact_name": artifact_name,
                "evidence_path": str(evidence_path),
                "evidence_status": evidence_status,
            }
        )
        status["result"] = "succeeded"
    except Exception as error:
        record["state"] = "failed"
        record["error"] = str(error)[:1000]
        status["result"] = "failed"
        status["error"] = str(error)[:1000]
        raise
    finally:
        status["completed_at"] = utc_now()
        write_status(status_path, status)
    return status


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", default=STANDARD_RELEASE_WORKFLOW)
    parser.add_argument("--workflow-ref", default="main")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--status-output", type=Path, required=True)
    parser.add_argument("--github-summary", type=Path)
    parser.add_argument("--timeout-seconds", type=int, default=3_000)
    parser.add_argument("--poll-interval", type=int, default=15)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    status: dict[str, Any] | None = None
    try:
        if args.timeout_seconds <= 0 or args.poll_interval < 0:
            raise DispatchError("timeout must be positive and poll interval non-negative")
        plan = load_json(args.plan, "release plan")
        token = os.environ.get("GITHUB_TOKEN", "")
        client = GitHubActionsClient(
            token=token,
            api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        )
        status = run_rehearsal(
            plan=plan,
            repository=args.repository,
            workflow=args.workflow,
            workflow_ref=args.workflow_ref,
            client=client,
            evidence_dir=args.evidence_dir,
            status_path=args.status_output,
            timeout_seconds=args.timeout_seconds,
            poll_interval=args.poll_interval,
        )
    except (DispatchError, OSError, zipfile.BadZipFile) as error:
        print(f"release rehearsal error: {error}", file=sys.stderr)
        if status is None and args.status_output.is_file():
            try:
                status = load_json(args.status_output, "release status")
            except DispatchError:
                status = None
        if status is None:
            status = {
                "schema_version": 1,
                "mode": "dry-run",
                "result": "failed",
                "completed_at": utc_now(),
                "error": str(error)[:1000],
                "repositories": [],
            }
            write_status(args.status_output, status)
        result = 1
    else:
        result = 0

    if args.github_summary and status is not None:
        args.github_summary.write_text(render_summary(status), encoding="utf-8")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
