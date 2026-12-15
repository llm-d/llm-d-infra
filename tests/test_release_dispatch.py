"""Tests for central dry-run release dispatch and evidence verification."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts.release_dispatch import (
    DispatchError,
    GitHubActionsClient,
    extract_zip_safely,
    run_rehearsal,
    validate_plan,
)
from scripts.release_plan import build_plan


REPOSITORY = "llm-d/llm-d-batch-gateway"
SOURCE_SHA = "a" * 40
MANIFEST_SHA = "b" * 40
RUN_ID = 1234
RUN_URL = f"https://github.com/{REPOSITORY}/actions/runs/{RUN_ID}"


def make_plan() -> dict:
    """Build a real planner output for one test repository."""
    return build_plan(
        {
            "schema_version": 1,
            "repos": [
                {
                    "name": REPOSITORY,
                    "artifacts": ["binary", "image", "chart"],
                    "depends_on": [],
                }
            ],
        },
        "v1.2.3-rc.1",
        MANIFEST_SHA,
        lambda repository: SOURCE_SHA,
        dry_run=True,
    )


def make_evidence(plan: dict, evidence_status: str = "complete") -> dict:
    """Return evidence bound to the test plan and workflow run."""
    return {
        "schema_version": 1,
        "repository": REPOSITORY,
        "version": plan["version"],
        "source_sha": SOURCE_SHA,
        "plan_sha256": plan["plan_sha256"],
        "mode": "dry-run",
        "published": False,
        "workflow_run_url": RUN_URL,
        "evidence_status": evidence_status,
        "artifacts": [{"kind": "binary", "name": "batch-gateway"}],
        "dependencies": {"format": "go-module-graph", "modules": []},
    }


def make_archive(evidence: dict, filename: str = "release-evidence.json") -> bytes:
    """Create a small Actions-style rehearsal artifact."""
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(filename, json.dumps(evidence))
    return output.getvalue()


class FakeGitHubClient:
    """Record dispatch inputs and serve a deterministic completed run."""

    def __init__(
        self,
        archive: bytes,
        conclusion: str = "success",
        head_sha: str = SOURCE_SHA,
    ) -> None:
        self.archive = archive
        self.conclusion = conclusion
        self.head_sha = head_sha
        self.dispatch_call = None

    def dispatch_workflow(self, repository, workflow, ref, inputs):
        self.dispatch_call = (repository, workflow, ref, inputs)
        return {"workflow_run_id": RUN_ID, "html_url": RUN_URL}

    def get_workflow_run(self, repository, run_id):
        return {
            "id": run_id,
            "status": "completed",
            "conclusion": self.conclusion,
            "event": "workflow_dispatch",
            "head_sha": self.head_sha,
            "html_url": RUN_URL,
        }

    def list_run_artifacts(self, repository, run_id):
        return [
            {
                "id": 55,
                "name": "release-rehearsal-v1.2.3-rc.1",
                "expired": False,
            }
        ]

    def download_artifact(self, repository, artifact_id, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.archive)


class ReleaseDispatchTests(unittest.TestCase):
    def run_once(self, evidence_status="complete"):
        plan = make_plan()
        client = FakeGitHubClient(
            make_archive(make_evidence(plan, evidence_status=evidence_status))
        )
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        status = run_rehearsal(
            plan=plan,
            repository=REPOSITORY,
            workflow="ci-release.yaml",
            workflow_ref="main",
            client=client,
            evidence_dir=root / "evidence",
            status_path=root / "release-status.json",
            timeout_seconds=10,
            poll_interval=0,
            sleep=lambda _: None,
        )
        return temporary, root, plan, client, status

    def test_dispatches_exact_planned_inputs_and_verifies_evidence(self):
        temporary, root, plan, client, status = self.run_once()
        self.addCleanup(temporary.cleanup)

        self.assertEqual(status["result"], "succeeded")
        self.assertEqual(status["repositories"][0]["state"], "verified")
        self.assertEqual(status["repositories"][0]["workflow_run_id"], RUN_ID)
        self.assertEqual(
            client.dispatch_call,
            (
                REPOSITORY,
                "ci-release.yaml",
                "main",
                {
                    "version": "v1.2.3-rc.1",
                    "source_sha": SOURCE_SHA,
                    "plan_sha256": plan["plan_sha256"],
                    "dry_run": "true",
                },
            ),
        )
        on_disk = json.loads((root / "release-status.json").read_text())
        self.assertEqual(on_disk["repositories"][0]["evidence_status"], "complete")

    def test_github_dispatch_uses_standard_endpoint_and_returned_run_id(self):
        response = BytesIO(
            json.dumps(
                {
                    "workflow_run_id": RUN_ID,
                    "run_url": f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{RUN_ID}",
                    "html_url": RUN_URL,
                }
            ).encode()
        )
        with patch("scripts.release_dispatch.urlopen", return_value=response) as call:
            result = GitHubActionsClient("test-token").dispatch_workflow(
                REPOSITORY,
                "ci-release.yaml",
                "main",
                {"dry_run": "true"},
            )

        request = call.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            request.full_url,
            "https://api.github.com/repos/llm-d/llm-d-batch-gateway/"
            "actions/workflows/ci-release.yaml/dispatches",
        )
        self.assertEqual(
            json.loads(request.data),
            {"ref": "main", "inputs": {"dry_run": "true"}},
        )
        self.assertEqual(result["workflow_run_id"], RUN_ID)

    def test_partial_image_evidence_is_visible_without_claiming_complete(self):
        temporary, _, _, _, status = self.run_once(evidence_status="partial")
        self.addCleanup(temporary.cleanup)

        self.assertEqual(status["result"], "succeeded")
        self.assertEqual(
            status["repositories"][0]["state"], "verified-with-gaps"
        )
        self.assertEqual(status["repositories"][0]["evidence_status"], "partial")

    def test_tampered_plan_is_rejected_before_dispatch(self):
        plan = make_plan()
        plan["repos"][0]["source_sha"] = "c" * 40

        with self.assertRaisesRegex(DispatchError, "does not match"):
            validate_plan(plan, REPOSITORY)

    def test_evidence_mismatch_fails_and_persists_central_status(self):
        plan = make_plan()
        evidence = make_evidence(plan)
        evidence["source_sha"] = "d" * 40
        client = FakeGitHubClient(make_archive(evidence))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(DispatchError, "does not match"):
                run_rehearsal(
                    plan=plan,
                    repository=REPOSITORY,
                    workflow="ci-release.yaml",
                    workflow_ref="main",
                    client=client,
                    evidence_dir=root / "evidence",
                    status_path=root / "release-status.json",
                    timeout_seconds=10,
                    poll_interval=0,
                    sleep=lambda _: None,
                )

            status = json.loads((root / "release-status.json").read_text())
            self.assertEqual(status["result"], "failed")
            self.assertEqual(status["repositories"][0]["state"], "failed")

    def test_failed_repository_workflow_is_not_treated_as_evidence(self):
        plan = make_plan()
        client = FakeGitHubClient(
            make_archive(make_evidence(plan)), conclusion="failure"
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(DispatchError, "conclusion 'failure'"):
                run_rehearsal(
                    plan=plan,
                    repository=REPOSITORY,
                    workflow="ci-release.yaml",
                    workflow_ref="main",
                    client=client,
                    evidence_dir=root / "evidence",
                    status_path=root / "release-status.json",
                    timeout_seconds=10,
                    poll_interval=0,
                    sleep=lambda _: None,
                )
            status = json.loads((root / "release-status.json").read_text())
            self.assertEqual(status["result"], "failed")

    def test_workflow_ref_drift_from_planned_source_is_rejected(self):
        plan = make_plan()
        client = FakeGitHubClient(
            make_archive(make_evidence(plan)), head_sha="e" * 40
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(DispatchError, "planned source SHA"):
                run_rehearsal(
                    plan=plan,
                    repository=REPOSITORY,
                    workflow="ci-release.yaml",
                    workflow_ref="main",
                    client=client,
                    evidence_dir=root / "evidence",
                    status_path=root / "release-status.json",
                    timeout_seconds=10,
                    poll_interval=0,
                    sleep=lambda _: None,
                )

    def test_artifact_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "unsafe.zip"
            archive.write_bytes(make_archive({}, filename="../release-evidence.json"))

            with self.assertRaisesRegex(DispatchError, "unsafe path"):
                extract_zip_safely(archive, root / "bundle")


if __name__ == "__main__":
    unittest.main()
