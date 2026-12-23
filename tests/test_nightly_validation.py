"""Exercise workflow shell and verdict handling without a cluster or GitHub writes."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load(
    (ROOT / ".github/workflows/reusable-ci-nightly-benchmark.yaml").read_text()
)
STEPS = {s["id"]: s for s in WORKFLOW["jobs"]["benchmark"]["steps"] if "id" in s}


def expression(source, values, cancelled=False):
    """Evaluate the small boolean subset used by these step conditions."""
    source = source.removeprefix("${{").removesuffix("}}").strip()
    source = source.replace("always()", "True").replace("cancelled()", str(cancelled))
    source = re.sub(
        r"\b(?:steps|inputs)\.[a-zA-Z0-9_.]+",
        lambda m: repr(values.get(m[0], "")),
        source,
    )
    source = source.replace("&&", " and ").replace("||", " or ")
    source = re.sub(r"!(?!=)", " not ", source)
    return eval(source, {"__builtins__": {}}, {})


def render(source, values):
    return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", lambda m: values.get(m[1], ""), source)


def teardown_env(step_name, *, ready=False):
    values = {
        "steps.prereqs_setup_extrac_cli_parms_llmdbenchmark.outcome":
            "success" if ready else "skipped",
    }
    return {
        key: str(expression(value, values)).lower() if value.startswith("${{") else value
        for key, value in STEPS[step_name].get("env", {}).items()
    }


class WorkflowTests(unittest.TestCase):
    def test_disabled_defaults(self):
        inputs = WORKFLOW[True]["workflow_call"]["inputs"]
        self.assertEqual(inputs["llmdv_version"]["default"], "")
        self.assertEqual(inputs["llmdv_blocking"]["default"], "false")
        self.assertEqual(inputs["standup_engine"]["default"], "llmdbenchmark")
        self.assertEqual(
            STEPS["prereq_install_lens"]["if"],
            "env.LLMDBENCH_CICD_STANDUP_ENGINE == 'lens'",
        )

    def test_start_guards(self):
        values = {
            "steps.guide_standup.outcome": "success",
            "inputs.standup_method": "kustomize",
            "inputs.llmdv_version": "0.1.4",
            "inputs.dry_run": "false",
        }
        condition = STEPS["prepare_llmdv"]["if"]
        self.assertTrue(expression(condition, values))
        self.assertFalse(expression(condition, values, cancelled=True))
        for key, value in [
            ("steps.guide_standup.outcome", "failure"),
            ("inputs.standup_method", "standalone"),
            ("inputs.llmdv_version", ""),
            ("inputs.dry_run", "true"),
        ]:
            with self.subTest(key=key):
                self.assertFalse(expression(condition, {**values, key: value}))

    def test_only_recorded_failure_gates_regardless_of_upload(self):
        condition = STEPS["gate_llmdv"]["if"]
        for blocking in ("true", "false"):
            for code in ("", "0", "1", "2", "3", "4", "5", "6"):
                for upload in ("success", "failure"):
                    with self.subTest(blocking=blocking, code=code, upload=upload):
                        values = {
                            "inputs.llmdv_blocking": blocking,
                            "steps.validate_llmdv.outputs.verification_exit": code,
                            "steps.upload_llmdv.outcome": upload,
                        }
                        self.assertEqual(
                            expression(condition, values),
                            blocking == "true" and code == "1",
                        )
        self.assertEqual(
            subprocess.run(["bash", "-e", "-c", STEPS["gate_llmdv"]["run"]]).returncode,
            1,
        )

    def test_order_and_tolerated_delivery(self):
        order = list(STEPS)
        self.assertLess(order.index("benchmark_run"), order.index("prepare_llmdv"))
        self.assertLess(
            order.index("prepare_llmdv"), order.index("guide_teardown_again")
        )
        self.assertLess(
            order.index("infra_upload_results_to_gcs"), order.index("gate_llmdv")
        )
        self.assertLess(order.index("gate_llmdv"), order.index("detect_failure"))
        self.assertLess(order.index("finalize_llmdv"), order.index("guide_teardown_again"))
        self.assertLess(order.index("guide_teardown_again"), order.index("upload_llmdv"))
        self.assertEqual(STEPS["guide_teardown_again"]["if"], "always()")
        for name in (
            "prepare_llmdv",
            "validate_llmdv",
            "finalize_llmdv",
            "upload_llmdv",
        ):
            self.assertTrue(STEPS[name]["continue-on-error"])
            self.assertGreater(STEPS[name]["timeout-minutes"], 0)
        self.assertTrue(
            expression(
                STEPS["upload_llmdv"]["if"],
                {"steps.prepare_llmdv.outputs.runs_dir": "/tmp/partial"},
                cancelled=True,
            )
        )
        self.assertFalse(expression(STEPS["upload_llmdv"]["if"], {}))

    def test_warnings_distinguish_setup_from_verdict(self):
        step = next(
            s
            for s in WORKFLOW["jobs"]["benchmark"]["steps"]
            if s["name"] == "Report validation integration or upload problems"
        )
        for code, upload, expected in [
            ("", "success", True),
            ("1", "success", False),
            ("1", "failure", True),
        ]:
            values = {
                "steps.validate_llmdv.outcome": "failure",
                "steps.validate_llmdv.outputs.verification_exit": code,
                "steps.upload_llmdv.outcome": upload,
            }
            self.assertEqual(expression(step["if"], values), expected)
        self.assertTrue(step["continue-on-error"])

    def test_finalize_runs_after_cancel_and_preserves_recovered_failure(self):
        self.assertTrue(
            expression(
                STEPS["finalize_llmdv"]["if"],
                {"steps.prepare_llmdv.outputs.work_dir": "/tmp/state"},
                cancelled=True,
            )
        )
        self.assertTrue(
            expression(
                STEPS["gate_llmdv"]["if"],
                {
                    "inputs.llmdv_blocking": "true",
                    "steps.finalize_llmdv.outputs.verification_exit": "1",
                },
            )
        )
        self.assertFalse(
            expression(
                STEPS["validate_llmdv"]["if"],
                {"steps.prepare_llmdv.outputs.status": "prepared"},
                cancelled=True,
            )
        )
        self.assertIn("exec bash", STEPS["validate_llmdv"]["run"])
        # Keep the admission reserve aligned with all bounded validation phases.
        minutes = (
            sum(
                STEPS[s]["timeout-minutes"]
                for s in (
                    "prepare_llmdv",
                    "validate_llmdv",
                    "finalize_llmdv",
                    "upload_llmdv",
                )
            )
            + 20
        )
        self.assertIn(f"(240 - {minutes}) * 60", STEPS["prepare_llmdv"]["run"])

    def test_failure_categories(self):
        for benchmark, gate, expected in [
            ("success", "failure", "validation"),
            ("failure", "failure", "benchmark"),
            ("failure", "skipped", "benchmark"),
        ]:
            with (
                self.subTest(benchmark=benchmark, gate=gate),
                tempfile.TemporaryDirectory() as tmp,
            ):
                output = Path(tmp) / "output"
                values = {
                    "steps.benchmark_run.outcome": benchmark,
                    "steps.gate_llmdv.outcome": gate,
                }
                result = subprocess.run(
                    [
                        "bash",
                        "-e",
                        "-c",
                        render(STEPS["detect_failure"]["run"], values),
                    ],
                    env={**os.environ, "GITHUB_OUTPUT": str(output)},
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    output.read_text().strip(), f"failure_category={expected}"
                )

    def test_validation_badge(self):
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/reusable-update-badge.yaml").read_text()
        )
        script = next(
            s["run"]
            for job in workflow["jobs"].values()
            for s in job["steps"]
            if 'case "${{ inputs.failure_category }}"' in s.get("run", "")
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            # Find the result input by reading the existing badge workflow expression.
            values = {
                "inputs.failure_category": "validation",
                "inputs.result": "failure",
            }
            result = subprocess.run(
                ["bash", "-e", "-c", render(script, values)],
                env={**os.environ, "GITHUB_OUTPUT": str(output)},
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("message=validation-error", output.read_text())

    def test_lens_plan_and_live_lifecycle(self):
        setup = STEPS["prereqs_setup_extrac_cli_parms_llmdbenchmark"]["run"]
        standup = STEPS["guide_standup"]["run"]
        benchmark_run = render(STEPS["benchmark_run"]["run"], {
            "inputs.standup_method": "kustomize",
        })
        teardown = render(STEPS["guide_teardown_again"]["run"], {
            "steps.guide_standup.outcome": "success",
        })
        mocks = r'''
llmdbenchmark() {
    if [[ "$1" == --version ]]; then
        echo llmdbenchmark:0.8.0
    elif [[ "$1" == --spec ]]; then
        printf 'llmdbenchmark %s\n' "$*" >> "$CALLS"
    fi
}
kubectl() { :; }
llmd() {
    printf '%s\n' "$*" >> "$CALLS"
    if [[ "$1" == -o && "$3" == list ]]; then
        if [[ -n "${LLMD_LIST_JSON:-}" ]]; then
            echo "$LLMD_LIST_JSON"
        else
            echo '{"instances":[{"instance":"pilot"}]}'
        fi
    elif [[ "$1" == -o && "$3" == status ]]; then
        echo '{"inferenceEndpoint":{"url":"http://router:80"}}'
    fi
}
'''
        for dry_run, verb in [
            ("true", "plan --offline"),
            ("false", "standup --wait --timeout 120"),
        ]:
            with self.subTest(dry_run=dry_run), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                github_env = path / "env"
                calls = path / "calls"
                command_log = path / "commands"
                command_log.touch()
                env = {
                    **os.environ,
                    "GITHUB_ENV": str(github_env),
                    "RUNNER_TEMP": directory,
                    "CALLS": str(calls),
                    "LLMDBENCH_CICD_BENCHMARK_PATH": directory,
                    "LLMDBENCH_CICD_CMD_LOG": str(command_log),
                    "LLMDBENCH_CICD_TARGET": "xpu",
                    "LLMDBENCH_IS_DRY_RUN": dry_run,
                    "LLMDBENCH_CICD_METHOD": "kustomize",
                    "LLMDBENCH_CICD_STANDUP_ENGINE": "lens",
                    "LLMDBENCH_CICD_SCENARIO_DIR": "guides",
                    "LLMDBENCH_CICD_SCENARIO": "optimized-baseline",
                    "LLMDBENCH_CICD_REPO_PATH": directory,
                    "LLMDBENCH_CICD_INFRA_PROVIDER": "",
                    "LLMDBENCH_CICD_ACCELERATOR": "xpu",
                    "LLMDBENCH_CICD_BACKEND": "vllm",
                    "LLMDBENCH_CICD_DETECTED_MODEL": "Qwen/Qwen3-0.6B",
                    "LLMDBENCH_CICD_KUSTOMIZE_STANDUP_TIMEOUT": "120",
                    "LLMDBENCH_CICD_STANDUP_ATTEMPTS": "1",
                    "LLMDBENCH_CICD_NS": "smoke",
                    "LLMDBENCH_CICD_R": "pilot",
                    "LLMDBENCH_CICD_CLEANUP": "true",
                    "LLMDBENCH_CICD_DEEP_CLEANING": "true",
                }
                for script, step_env in (
                    (setup, {}),
                    (standup, {}),
                    (benchmark_run, {}),
                    (teardown, teardown_env("guide_teardown_again")),
                ):
                    subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", mocks + script],
                        env={**env, **step_env}, check=True, capture_output=True, text=True,
                    )
                    env.update(line.split("=", 1) for line in github_env.read_text().splitlines())
                invocations = calls.read_text().splitlines()
                self.assertTrue(invocations[0].startswith(f"{verb} guides/optimized-baseline "))
                self.assertNotIn("--allow-privileged", invocations[0].split())
                if dry_run == "true":
                    self.assertEqual(len(invocations), 2)
                    self.assertIn("--dry-run", invocations[1].split())
                    self.assertIn("run", invocations[1].split())
                    self.assertNotIn("--endpoint-url", invocations[1])
                else:
                    self.assertEqual(len(invocations), 5)
                    self.assertEqual(invocations[1], "-o json status pilot --namespace smoke")
                    self.assertIn(" run ", invocations[2])
                    self.assertIn("--endpoint-url http://router:80", invocations[2])
                    self.assertEqual(invocations[3], "-o json list --namespace smoke")
                    self.assertEqual(invocations[4], "teardown --delete-harness pilot --namespace smoke --yes")

    def test_lens_allow_privileged_forwarded(self):
        standup = STEPS["guide_standup"]["run"]
        mocks = r'''
llmd() {
    printf '%s\n' "$*" >> "$CALLS"
    if [[ "$1" == -o && "$3" == status ]]; then
        echo '{"inferenceEndpoint":{"url":"http://router:80"}}'
    fi
}
'''
        for dry_run, verb in [("true", "plan --offline"), ("false", "standup --wait --timeout 120")]:
            with self.subTest(dry_run=dry_run), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                github_env = path / "env"
                calls = path / "calls"
                command_log = path / "commands"
                command_log.touch()
                env = {
                    **os.environ,
                    "GITHUB_ENV": str(github_env),
                    "RUNNER_TEMP": directory,
                    "CALLS": str(calls),
                    "LLMDBENCH_CICD_BENCHMARK_PATH": directory,
                    "LLMDBENCH_CICD_CMD_LOG": str(command_log),
                    "LLMDBENCH_IS_DRY_RUN": dry_run,
                    "LLMDBENCH_CICD_SCENARIO_DIR": "guides",
                    "LLMDBENCH_CICD_SCENARIO": "wide-ep",
                    "LLMDBENCH_CICD_REPO_PATH": directory,
                    "LLMDBENCH_CICD_INFRA_PROVIDER": "gke",
                    "LLMDBENCH_CICD_ACCELERATOR": "gpu",
                    "LLMDBENCH_CICD_BACKEND": "vllm",
                    "LLMDBENCH_CICD_DETECTED_MODEL": "Qwen/Qwen3-0.6B",
                    "LLMDBENCH_CICD_KUSTOMIZE_STANDUP_TIMEOUT": "120",
                    "LLMDBENCH_CICD_STANDUP_ATTEMPTS": "1",
                    "LLMDBENCH_CICD_NS": "smoke",
                    "LLMDBENCH_CICD_R": "pilot",
                    "LLMDBENCH_MONITORING_ENABLED": "true",
                    "LLMDBENCH_CICD_ALLOW_PRIVILEGED": "true",
                    "LLMDBENCH_CICD_STANDUP_ENGINE": "lens",
                }
                subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", mocks + standup],
                    env=env, check=True, capture_output=True, text=True,
                )
                invocations = calls.read_text().splitlines()
                self.assertTrue(invocations[0].startswith(f"{verb} guides/wide-ep "))
                self.assertIn("--allow-privileged", invocations[0].split())

    def test_lens_teardown_skips_missing_inventory_and_preserves_errors(self):
        pre_teardown = STEPS["guide_teardown"]["run"]
        post_teardown = STEPS["guide_teardown_again"]["run"]
        mocks = r'''
kubectl() {
    printf 'kubectl %s\n' "$*" >> "$CALLS"
}
llmd() {
    printf 'llmd %s\n' "$*" >> "$CALLS"
    if [[ "$1" == -o && "$3" == list ]]; then
        if [[ "${LLMD_LIST_FAIL:-0}" -ne 0 ]]; then
            return "${LLMD_LIST_FAIL}"
        fi
        if [[ -n "${LLMD_LIST_JSON:-}" ]]; then
            echo "$LLMD_LIST_JSON"
        else
            echo '{"instances":[]}'
        fi
    elif [[ "$1" == teardown && "${LLMD_TEARDOWN_FAIL:-0}" -ne 0 ]]; then
        return "${LLMD_TEARDOWN_FAIL}"
    fi
}
'''
        for step_name, script in [("guide_teardown", pre_teardown), ("guide_teardown_again", post_teardown)]:
            with self.subTest(step=step_name, case="missing_inventory"), tempfile.TemporaryDirectory() as directory:
                calls = Path(directory) / "calls"
                env = {
                    **os.environ,
                    "CALLS": str(calls),
                    "LLMDBENCH_IS_DRY_RUN": "false",
                    "LLMDBENCH_CICD_CLEANUP": "true",
                    "LLMDBENCH_CICD_NS": "smoke",
                    "LLMDBENCH_CICD_R": "pilot",
                    "LLMDBENCH_CICD_STANDUP_ENGINE": "lens",
                    "LLMD_LIST_JSON": '{"instances":[{"instance":"other"}]}',
                    **teardown_env(step_name),
                }
                subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", mocks + script],
                    env=env, check=True, capture_output=True, text=True,
                )
                invocations = calls.read_text().splitlines()
                self.assertEqual(invocations[0], "llmd -o json list --namespace smoke")
                self.assertFalse(any(line.startswith("llmd teardown") for line in invocations))
                self.assertTrue(any(line.startswith("kubectl -n smoke exec -i access-to-harness-data-workload-pvc") for line in invocations))

            with self.subTest(step=step_name, case="list_error"), tempfile.TemporaryDirectory() as directory:
                calls = Path(directory) / "calls"
                env = {
                    **os.environ,
                    "CALLS": str(calls),
                    "LLMDBENCH_IS_DRY_RUN": "false",
                    "LLMDBENCH_CICD_CLEANUP": "true",
                    "LLMDBENCH_CICD_NS": "smoke",
                    "LLMDBENCH_CICD_R": "pilot",
                    "LLMDBENCH_CICD_STANDUP_ENGINE": "lens",
                    "LLMD_LIST_FAIL": "5",
                    **teardown_env(step_name),
                }
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", mocks + script],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 5)
                if step_name == "guide_teardown_again":
                    self.assertIn("kubectl -n smoke exec -i access-to-harness-data-workload-pvc", calls.read_text())

        with self.subTest(case="missing_cli_post_teardown"), tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / "calls"
            kubectl_mock = 'kubectl() { printf "kubectl %s\\n" "$*" >> "$CALLS"; }\n'
            env = {
                "PATH": "/usr/bin:/bin",
                "CALLS": str(calls),
                "LLMDBENCH_IS_DRY_RUN": "false",
                "LLMDBENCH_CICD_CLEANUP": "true",
                "LLMDBENCH_CICD_NS": "smoke",
                "LLMDBENCH_CICD_R": "pilot",
                "LLMDBENCH_CICD_STANDUP_ENGINE": "lens",
                **teardown_env("guide_teardown_again"),
            }
            subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", kubectl_mock + post_teardown],
                env=env, check=True, capture_output=True, text=True,
            )
            self.assertIn("kubectl -n smoke exec -i access-to-harness-data-workload-pvc", calls.read_text())

    def test_llmdbenchmark_standup_engine_lifecycle(self):
        setup = STEPS["prereqs_setup_extrac_cli_parms_llmdbenchmark"]["run"]
        pre_teardown = STEPS["guide_teardown"]["run"]
        standup = STEPS["guide_standup"]["run"]
        benchmark_run = render(STEPS["benchmark_run"]["run"], {
            "inputs.standup_method": "kustomize",
        })
        post_teardown = STEPS["guide_teardown_again"]["run"]
        mocks = r'''
llmdbenchmark() {
    printf 'llmdbenchmark %s\n' "$*" >> "$CALLS"
}
kubectl() { :; }
llmd() {
    printf 'llmd %s\n' "$*" >> "$CALLS"
    return 99
}
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            github_env = path / "env"
            calls = path / "calls"
            command_log = path / "commands"
            command_log.touch()
            env = {
                **os.environ,
                "GITHUB_ENV": str(github_env),
                "RUNNER_TEMP": directory,
                "CALLS": str(calls),
                "LLMDBENCH_CICD_BENCHMARK_PATH": directory,
                "LLMDBENCH_CICD_CMD_LOG": str(command_log),
                "LLMDBENCH_CICD_TARGET": "kind",
                "LLMDBENCH_IS_DRY_RUN": "false",
                "LLMDBENCH_CICD_METHOD": "kustomize",
                "LLMDBENCH_CICD_SCENARIO_DIR": "guides",
                "LLMDBENCH_CICD_SCENARIO": "optimized-baseline",
                "LLMDBENCH_CICD_STANDUP_ATTEMPTS": "1",
                "LLMDBENCH_CICD_NS": "smoke",
                "LLMDBENCH_CICD_R": "pilot",
                "LLMDBENCH_CICD_GATEWAY_CLASS": "istio",
                "LLMDBENCH_CICD_CLEANUP": "true",
                "LLMDBENCH_CICD_STANDUP_ENGINE": "llmdbenchmark",
            }
            for script, step_env in (
                (setup, {}),
                (pre_teardown, teardown_env("guide_teardown")),
                (standup, {}),
                (benchmark_run, {}),
                (post_teardown, teardown_env("guide_teardown_again", ready=True)),
            ):
                subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", mocks + script],
                    env={**env, **step_env}, check=True, capture_output=True, text=True,
                )
                env.update(line.split("=", 1) for line in github_env.read_text().splitlines())
            invocations = calls.read_text().splitlines()
            self.assertFalse(any(line.startswith("llmd ") for line in invocations))
            self.assertEqual(len(invocations), 4)
            self.assertIn(" teardown ", invocations[0])
            self.assertIn(" standup ", invocations[1])
            self.assertIn(" run ", invocations[2])
            self.assertNotIn("--endpoint-url", invocations[2])
            self.assertEqual(invocations[0], invocations[3])

    def test_llmdbenchmark_teardown_guards_and_failure(self):
        mocks = r'''
llmdbenchmark() { printf 'benchmark %s\n' "$*"; return "$BENCHMARK_EXIT"; }
kubectl() { echo pvc-cleanup; }
'''
        benchmark = (
            "benchmark --spec guides/optimized-baseline-gpu --non-admin teardown --deep "
            "--namespace smoke --release pilot --gateway-class istio --methods kustomize"
        )
        for step_name, dry_run, cleanup, ready, cli_exit, expected_status, expected_calls in (
            ("guide_teardown", "false", "true", True, 0, 0, [benchmark, "pvc-cleanup"]),
            ("guide_teardown", "true", "true", True, 7, 0, []),
            ("guide_teardown", "false", "false", True, 7, 7, [benchmark]),
            ("guide_teardown_again", "true", "true", True, 7, 0, []),
            ("guide_teardown_again", "false", "false", True, 7, 0, []),
            ("guide_teardown_again", "false", "true", False, 7, 0, []),
            ("guide_teardown_again", "false", "true", True, 7, 7, [benchmark, "pvc-cleanup"]),
        ):
            with self.subTest(step=step_name, dry_run=dry_run, cleanup=cleanup, ready=ready):
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", mocks + STEPS[step_name]["run"]],
                    env={
                        **os.environ,
                        "BENCHMARK_EXIT": str(cli_exit),
                        "LLMDBENCH_CICD_BENCHMARK_PATH": str(ROOT),
                        "LLMDBENCH_CICD_STANDUP_ENGINE": "llmdbenchmark",
                        "LLMDBENCH_IS_DRY_RUN": dry_run,
                        "LLMDBENCH_CICD_CLEANUP": cleanup,
                        "LLMDBENCH_CICD_SCENARIO_DIR": "guides",
                        "LLMDBENCH_CICD_SCENARIO": "optimized-baseline/gpu",
                        "LLMDBENCH_CICD_NS": "smoke",
                        "LLMDBENCH_CICD_R": "pilot",
                        "LLMDBENCH_CICD_GATEWAY_CLASS": "istio",
                        "LLMDBENCH_CICD_METHOD": "kustomize",
                        "LLMDBENCH_EXTRA_CMD": " --non-admin ",
                        "LLMDBENCH_EXTRA_TEARDOWN_OPERATION_CMD": " --deep ",
                        **teardown_env(step_name, ready=ready),
                    },
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertEqual(
                    [line for line in result.stdout.splitlines() if not line.startswith("###")],
                    expected_calls,
                )

    def test_unsupported_standup_engine_fails(self):
        for step_name in ("guide_teardown", "guide_standup", "guide_teardown_again"):
            with self.subTest(step=step_name), tempfile.TemporaryDirectory() as directory:
                step_env = (
                    teardown_env(step_name, ready=True)
                    if step_name in ("guide_teardown", "guide_teardown_again")
                    else {}
                )
                env = {
                    **os.environ,
                    "LLMDBENCH_CICD_BENCHMARK_PATH": directory,
                    "LLMDBENCH_CICD_STANDUP_ENGINE": "unknown-engine",
                    "LLMDBENCH_CICD_CLEANUP": "true",
                    "LLMDBENCH_IS_DRY_RUN": "false",
                    "LLMDBENCH_CICD_NS": "smoke",
                    "LLMDBENCH_CICD_R": "pilot",
                    **step_env,
                }
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", STEPS[step_name]["run"]],
                    env=env, capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unsupported standup_engine: unknown-engine", result.stdout + result.stderr)


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.command(
            "timeout", '#!/bin/bash\n[[ "$1" == -k && "$2" == 5 && "$3" == 120 ]] || exit 99\nshift 3\nexec "$@"\n'
        )
        self.command(
            "git",
            """#!/bin/bash
if [[ "$1" != clone ]]; then
  [[ -z "${FAKE_GIT_LOG:-}" ]] || printf '%s\n' "$@" >> "$FAKE_GIT_LOG"
  if [[ "$1" == init ]]; then mkdir -p "${!#}"; fi
  if [[ "$*" == *"checkout -q --detach FETCH_HEAD"* ]]; then
    mkdir -p "$2/deploy/llm-d-nightly"
    echo 'touch "$POISON_FILE"' > "$2/deploy/llm-d-nightly/smoke-step.sh"
  fi
  exit 0
fi
[[ "$*" == *"--branch v0.1.4"* ]] || exit 98
[[ "$*" == *"https://github.com/llm-d-incubation/llm-d-validate.git"* ]] || exit 97
[[ "${FAKE_CLONE_FAIL:-0}" == 0 ]] || exit 128
destination="${!#}"
mkdir -p "$destination/deploy/llm-d-nightly"
cat > "$destination/deploy/llm-d-nightly/smoke-step.sh" <<'SH'
[[ "$LLMDV_VERSION" == 0.1.4 && "$1" == prepare ]] || exit 96
mkdir -p "$RUNNER_TEMP/llmdv-runs"
echo 'status=prepared' >> "$GITHUB_OUTPUT"
echo "profile_root=$LLMDV_PROFILE_ROOT" >> "$GITHUB_OUTPUT"
echo '{"status":"prepared"}' > "$RUNNER_TEMP/llmdv-runs/integration.json"
echo "verification_exit=${FAKE_VERDICT:-0}" >> "$GITHUB_OUTPUT"
exit "${FAKE_VERDICT:-0}"
SH
""",
        )

    def command(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def run_setup(self, **extra):
        output = self.root / "output"
        output.write_text("")
        env = {
            **os.environ,
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "RUNNER_TEMP": str(self.root),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "LLMDV_VERSION": "0.1.4",
            "LLMDV_JOB_STARTED_AT": str(int(time.time())),
            "LLMDV_PROFILE_REPOSITORY": "llm-d-incubation/llm-d-validate",
            "LLMDV_PROFILE_REF": "",
            "LLMDV_PROFILE": "",
            "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
            **extra,
        }
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", STEPS["prepare_llmdv"]["run"]],
            env=env,
            text=True,
            capture_output=True,
        )
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return result, values

    def test_release_and_outputs(self):
        result, values = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values["verification_exit"], "0")
        self.assertTrue((Path(values["runs_dir"]) / "integration.json").is_file())

    def test_repeated_calls_are_isolated(self):
        _, first = self.run_setup()
        _, second = self.run_setup()
        self.assertNotEqual(first["runs_dir"], second["runs_dir"])
        self.assertNotEqual(first["artifact_name"], second["artifact_name"])

    def test_verdict_survives_wrapper_failure(self):
        result, values = self.run_setup(FAKE_VERDICT="1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(values["verification_exit"], "1")

    def test_clone_failure_has_no_verdict(self):
        result, values = self.run_setup(FAKE_CLONE_FAIL="1")
        self.assertEqual(result.returncode, 128)
        self.assertNotIn("verification_exit", values)
        self.assertTrue(Path(values["runs_dir"]).is_dir())

    def test_profile_fork_and_commit_do_not_execute_profile_scripts(self):
        log = self.root / "git-log"
        poison = self.root / "executed-profile-code"
        commit = "a" * 40
        result, values = self.run_setup(
            LLMDV_PROFILE_REPOSITORY="example/profiles",
            LLMDV_PROFILE_REF=commit,
            LLMDV_PROFILE="profiles/custom.yaml",
            FAKE_GIT_LOG=str(log),
            POISON_FILE=str(poison),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("https://github.com/example/profiles.git", log.read_text())
        self.assertIn(commit, log.read_text())
        self.assertTrue(values["profile_root"].endswith("/profiles"))
        self.assertFalse(poison.exists())

    def test_low_budget_skips_before_checkout(self):
        result, values = self.run_setup(LLMDV_JOB_STARTED_AT="1")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(values, {})
        self.assertIn("reserving time", (self.root / "summary").read_text())

    def test_missing_clock_skips(self):
        result, values = self.run_setup(LLMDV_JOB_STARTED_AT="")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(values, {})

    def test_invalid_repository_or_ref_cannot_execute(self):
        for overrides in (
            {"LLMDV_PROFILE_REPOSITORY": "https://bad/path"},
            {"LLMDV_PROFILE_REF": "--upload-pack=bad"},
        ):
            result, values = self.run_setup(**overrides)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(values, {})

    def test_invalid_versions_do_not_clone(self):
        for version in ("v0.1.4", "--help", "0.1.4;exit 0", "main", ""):
            with self.subTest(version=version):
                result, values = self.run_setup(LLMDV_VERSION=version)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(values, {})


if __name__ == "__main__":
    unittest.main()
