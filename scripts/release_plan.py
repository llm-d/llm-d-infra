#!/usr/bin/env python3
"""Build an immutable, side-effect-free llm-d release plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

import yaml


VERSION_PATTERN = re.compile(
    r"^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-rc\.[1-9][0-9]*)?$"
)
REPOSITORY_PATTERN = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?/"
    r"[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$"
)
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
ALLOWED_ARTIFACTS = {
    "binary",
    "chart",
    "image",
    "provenance",
    "pypi",
    "sbom",
    "source",
    "wheels",
}


class PlanError(ValueError):
    """Raised when the train manifest or requested plan is invalid."""


def load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML mapping from disk."""
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise PlanError(f"cannot read {path}: {error}") from error
    except yaml.YAMLError as error:
        raise PlanError(f"cannot parse {path}: {error}") from error
    if not isinstance(document, dict):
        raise PlanError(f"{path}: document root must be a mapping")
    return document


def _required_string(value: Any, field: str, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{context}: {field} must be a non-empty string")
    return value


def validate_manifest(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate and normalize the contract-shaped train manifest."""
    if document.get("schema_version") != 1:
        raise PlanError("schema_version must be 1")

    raw_repos = document.get("repos")
    if not isinstance(raw_repos, list) or not raw_repos:
        raise PlanError("repos must be a non-empty list")

    repos: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, raw_repo in enumerate(raw_repos, start=1):
        context = f"repos[{index}]"
        if not isinstance(raw_repo, dict):
            raise PlanError(f"{context} must be a mapping")

        unexpected = set(raw_repo) - {"name", "artifacts", "depends_on"}
        if unexpected:
            fields = ", ".join(sorted(unexpected))
            raise PlanError(f"{context}: unsupported fields: {fields}")

        name = _required_string(raw_repo.get("name"), "name", context)
        if not REPOSITORY_PATTERN.fullmatch(name):
            raise PlanError(f"{context}: invalid owner/repository name {name!r}")
        if name in names:
            raise PlanError(f"duplicate repository {name!r}")
        names.add(name)

        artifacts = raw_repo.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            raise PlanError(f"{context}: artifacts must be a non-empty list")
        if not all(isinstance(item, str) and item for item in artifacts):
            raise PlanError(f"{context}: artifacts must contain names")
        if len(artifacts) != len(set(artifacts)):
            raise PlanError(f"{context}: artifacts contains duplicates")
        unknown_artifacts = set(artifacts) - ALLOWED_ARTIFACTS
        if unknown_artifacts:
            values = ", ".join(sorted(unknown_artifacts))
            raise PlanError(f"{context}: unsupported artifacts: {values}")

        dependencies = raw_repo.get("depends_on", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) and item for item in dependencies
        ):
            raise PlanError(f"{context}: depends_on must be a list of repositories")
        if len(dependencies) != len(set(dependencies)):
            raise PlanError(f"{context}: depends_on contains duplicates")
        if name in dependencies:
            raise PlanError(f"{context}: a repository cannot depend on itself")

        repos.append(
            {
                "name": name,
                "artifacts": list(artifacts),
                "depends_on": list(dependencies),
            }
        )

    for repo in repos:
        for dependency in repo["depends_on"]:
            if dependency not in names:
                raise PlanError(
                    f"{repo['name']}: unknown dependency {dependency!r}"
                )

    release_order(repos)
    return repos


def release_order(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return repositories in stable topological order."""
    by_name = {repo["name"]: repo for repo in repos}
    unresolved = {
        repo["name"]: set(repo["depends_on"])
        for repo in repos
    }
    ordered: list[dict[str, Any]] = []

    while unresolved:
        ready = [
            name
            for name in by_name
            if name in unresolved and not unresolved[name]
        ]
        if not ready:
            members = ", ".join(name for name in by_name if name in unresolved)
            raise PlanError(f"dependency cycle detected among: {members}")
        for name in ready:
            ordered.append(by_name[name])
            del unresolved[name]
        for dependencies in unresolved.values():
            dependencies.difference_update(ready)

    return ordered


def validate_sha(value: str, context: str) -> str:
    """Return a normalized full Git SHA or raise a useful error."""
    normalized = value.lower()
    if not SHA_PATTERN.fullmatch(normalized):
        raise PlanError(f"{context} must be a full 40-character Git SHA")
    return normalized


def build_plan(
    document: dict[str, Any],
    version: str,
    manifest_sha: str,
    resolve_sha: Callable[[str], str],
    *,
    dry_run: bool,
    manifest_path: str = "release/config/train.yaml",
) -> dict[str, Any]:
    """Build a deterministic release plan without changing any repository."""
    if not VERSION_PATTERN.fullmatch(version):
        raise PlanError(
            "version must match vMAJOR.MINOR.PATCH or vMAJOR.MINOR.PATCH-rc.N"
        )
    if not dry_run:
        raise PlanError("the prototype only supports dry-run mode")

    normalized_manifest_sha = validate_sha(manifest_sha, "manifest SHA")
    repos = release_order(validate_manifest(document))
    planned_repos = []
    for position, repo in enumerate(repos, start=1):
        source_sha = validate_sha(
            resolve_sha(repo["name"]), f"{repo['name']} source SHA"
        )
        planned_repos.append(
            {
                "order": position,
                "name": repo["name"],
                "source_sha": source_sha,
                "tag": version,
                "artifacts": repo["artifacts"],
                "depends_on": repo["depends_on"],
                "state": "planned",
            }
        )

    payload: dict[str, Any] = {
        "schema_version": 1,
        "mode": "dry-run",
        "version": version,
        "manifest": {
            "path": manifest_path,
            "sha": normalized_manifest_sha,
        },
        "repos": planned_repos,
    }
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    payload["plan_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload


class GitHubHeadResolver:
    """Resolve each repository's default branch head through the GitHub API."""

    def __init__(
        self,
        token: str | None = None,
        api_url: str = "https://api.github.com",
    ) -> None:
        self.token = token
        self.api_url = api_url.rstrip("/")

    def _get(self, path: str) -> dict[str, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "llm-d-release-planner",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(f"{self.api_url}{path}", headers=headers)
        try:
            with urlopen(request, timeout=20) as response:  # nosec B310
                result = json.load(response)
        except HTTPError as error:
            raise PlanError(
                f"GitHub API returned HTTP {error.code} for {path}"
            ) from error
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise PlanError(f"GitHub API request failed for {path}: {error}") from error
        if not isinstance(result, dict):
            raise PlanError(f"GitHub API returned an unexpected response for {path}")
        return result

    def __call__(self, repository: str) -> str:
        encoded_repository = quote(repository, safe="/")
        metadata = self._get(f"/repos/{encoded_repository}")
        default_branch = metadata.get("default_branch")
        if not isinstance(default_branch, str) or not default_branch:
            raise PlanError(f"{repository}: GitHub did not return a default branch")
        encoded_branch = quote(default_branch, safe="")
        commit = self._get(
            f"/repos/{encoded_repository}/commits/{encoded_branch}"
        )
        sha = commit.get("sha")
        if not isinstance(sha, str):
            raise PlanError(f"{repository}: GitHub did not return a commit SHA")
        return sha


def load_sha_map(path: Path) -> dict[str, str]:
    """Load a deterministic repository-to-SHA map for local rehearsal."""
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise PlanError(f"cannot read {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise PlanError(f"cannot parse {path}: {error}") from error
    if not isinstance(result, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in result.items()
    ):
        raise PlanError("source SHA file must be a JSON object of repository: SHA")
    return result


def render_markdown(plan: dict[str, Any]) -> str:
    """Render the plan for a GitHub Actions job summary."""
    lines = [
        "# llm-d release plan",
        "",
        f"- Version: `{plan['version']}`",
        f"- Mode: **{plan['mode']}**",
        f"- Manifest SHA: `{plan['manifest']['sha']}`",
        f"- Plan SHA-256: `{plan['plan_sha256']}`",
        f"- Repositories: **{len(plan['repos'])}**",
        "",
        "| Order | Repository | Source SHA | Tag | Artifacts |",
        "| ---: | --- | --- | --- | --- |",
    ]
    for repo in plan["repos"]:
        artifacts = ", ".join(f"`{item}`" for item in repo["artifacts"])
        lines.append(
            f"| {repo['order']} | `{repo['name']}` | "
            f"`{repo['source_sha']}` | `{repo['tag']}` | {artifacts} |"
        )
    lines.extend(
        [
            "",
            "> Dry-run only: no tags, releases, or repository dispatches were created.",
            "",
        ]
    )
    return "\n".join(lines)


def _write_github_output(path: Path, plan: dict[str, Any]) -> None:
    compact = json.dumps(plan, separators=(",", ":"), sort_keys=True)
    with path.open("a", encoding="utf-8") as output:
        output.write(f"plan_json={compact}\n")
        output.write(f"plan_sha256={plan['plan_sha256']}\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--manifest-sha", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--source-shas", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--checksum-output", type=Path)
    parser.add_argument("--github-summary", type=Path)
    parser.add_argument("--github-output", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.source_shas:
            sha_map = load_sha_map(args.source_shas)

            def resolve_sha(repository: str) -> str:
                try:
                    return sha_map[repository]
                except KeyError as error:
                    raise PlanError(
                        f"source SHA file has no entry for {repository}"
                    ) from error

        else:
            resolve_sha = GitHubHeadResolver(token=os.environ.get("GITHUB_TOKEN"))

        plan = build_plan(
            load_yaml(args.manifest),
            args.version,
            args.manifest_sha,
            resolve_sha,
            dry_run=args.dry_run,
            manifest_path=str(args.manifest),
        )
    except PlanError as error:
        print(f"release plan error: {error}", file=sys.stderr)
        return 2

    output = json.dumps(plan, indent=2, sort_keys=True) + "\n"
    args.output.write_text(output, encoding="utf-8")
    if args.checksum_output:
        file_checksum = hashlib.sha256(output.encode("utf-8")).hexdigest()
        args.checksum_output.write_text(
            f"{file_checksum}  {args.output.name}\n", encoding="utf-8"
        )

    markdown = render_markdown(plan)
    print(markdown)
    if args.github_summary:
        args.github_summary.write_text(markdown, encoding="utf-8")
    if args.github_output:
        _write_github_output(args.github_output, plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
