"""Tests for the immutable llm-d release planner."""

from copy import deepcopy
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.release_plan import GitHubHeadResolver, PlanError, build_plan, load_yaml


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "release/config/train.yaml"
MANIFEST_SHA = "a" * 40


class ReleasePlanTests(unittest.TestCase):
    def setUp(self):
        self.manifest = load_yaml(MANIFEST_PATH)
        self.source_shas = {
            repo["name"]: f"{index:040x}"
            for index, repo in enumerate(self.manifest["repos"], start=1)
        }

    def build(self, version="v1.2.3", source_shas=None):
        values = source_shas or self.source_shas
        return build_plan(
            self.manifest,
            version,
            MANIFEST_SHA,
            values.__getitem__,
            dry_run=True,
        )

    def test_contract_convergence_set_is_planned_in_dependency_order(self):
        plan = self.build()
        names = [repo["name"] for repo in plan["repos"]]

        self.assertEqual(
            names,
            [
                "llm-d/llm-d-async",
                "llm-d/llm-d-kv-cache",
                "llm-d/llm-d-latency-predictor",
                "llm-d/llm-d-inference-payload-processor",
                "llm-d/llm-d-batch-gateway",
                "llm-d/llm-d-pd-utils",
                "llm-d/llm-d-router",
                "llm-d/llm-d",
            ],
        )
        self.assertLess(
            names.index("llm-d/llm-d-async"),
            names.index("llm-d/llm-d-router"),
        )
        self.assertEqual(names[-1], "llm-d/llm-d")

    def test_plan_locks_manifest_and_source_shas(self):
        plan = self.build()

        self.assertEqual(plan["manifest"]["sha"], MANIFEST_SHA)
        self.assertEqual(
            {repo["name"]: repo["source_sha"] for repo in plan["repos"]},
            self.source_shas,
        )
        self.assertEqual({repo["tag"] for repo in plan["repos"]}, {"v1.2.3"})
        self.assertRegex(plan["plan_sha256"], r"^[0-9a-f]{64}$")

    def test_same_inputs_produce_same_plan_identity(self):
        self.assertEqual(
            self.build()["plan_sha256"],
            self.build()["plan_sha256"],
        )

    def test_source_change_invalidates_plan_identity(self):
        first = self.build()
        changed = dict(self.source_shas)
        changed["llm-d/llm-d-router"] = "f" * 40
        second = self.build(source_shas=changed)

        self.assertNotEqual(first["plan_sha256"], second["plan_sha256"])

    def test_release_candidate_version_is_supported(self):
        self.assertEqual(self.build("v2.0.0-rc.1")["version"], "v2.0.0-rc.1")

    def test_invalid_versions_are_rejected(self):
        for version in ("1.2.3", "v1.2", "v01.2.3", "v1.2.3-rc.0", "latest"):
            with self.subTest(version=version):
                with self.assertRaisesRegex(PlanError, "version must match"):
                    self.build(version)

    def test_short_source_sha_is_rejected(self):
        changed = dict(self.source_shas)
        changed["llm-d/llm-d-router"] = "deadbeef"

        with self.assertRaisesRegex(PlanError, "full 40-character Git SHA"):
            self.build(source_shas=changed)

    def test_real_mode_is_disabled(self):
        with self.assertRaisesRegex(PlanError, "only supports dry-run"):
            build_plan(
                self.manifest,
                "v1.2.3",
                MANIFEST_SHA,
                self.source_shas.__getitem__,
                dry_run=False,
            )

    def test_unknown_dependency_is_rejected(self):
        manifest = deepcopy(self.manifest)
        manifest["repos"][0]["depends_on"] = ["llm-d/missing"]

        with self.assertRaisesRegex(PlanError, "unknown dependency"):
            build_plan(
                manifest,
                "v1.2.3",
                MANIFEST_SHA,
                self.source_shas.__getitem__,
                dry_run=True,
            )

    def test_dependency_cycle_is_rejected(self):
        manifest = deepcopy(self.manifest)
        manifest["repos"][0]["depends_on"] = ["llm-d/llm-d-router"]

        with self.assertRaisesRegex(PlanError, "dependency cycle"):
            build_plan(
                manifest,
                "v1.2.3",
                MANIFEST_SHA,
                self.source_shas.__getitem__,
                dry_run=True,
            )

    def test_unsupported_contract_fields_are_rejected(self):
        manifest = deepcopy(self.manifest)
        manifest["repos"][0]["release_entry_point"] = "workflow_dispatch"

        with self.assertRaisesRegex(PlanError, "unsupported fields"):
            build_plan(
                manifest,
                "v1.2.3",
                MANIFEST_SHA,
                self.source_shas.__getitem__,
                dry_run=True,
            )

    def test_unknown_artifact_kind_is_rejected(self):
        manifest = deepcopy(self.manifest)
        manifest["repos"][0]["artifacts"] = ["container-ish"]

        with self.assertRaisesRegex(PlanError, "unsupported artifacts"):
            build_plan(
                manifest,
                "v1.2.3",
                MANIFEST_SHA,
                self.source_shas.__getitem__,
                dry_run=True,
            )

    def test_github_resolver_reads_default_branch_head(self):
        responses = [
            io.BytesIO(json.dumps({"default_branch": "main"}).encode()),
            io.BytesIO(json.dumps({"sha": "b" * 40}).encode()),
        ]
        with patch("scripts.release_plan.urlopen", side_effect=responses) as request:
            resolved = GitHubHeadResolver(token="test-token")(
                "llm-d/llm-d-router"
            )

        self.assertEqual(resolved, "b" * 40)
        self.assertEqual(request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
