"""Exercise workflow shell and verdict handling without a cluster or GitHub writes."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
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


def normalize_cli_command(command):
    arguments = shlex.split(command)
    positionals = []
    options = []
    boolean_options = {"--deep", "--non-admin", "--verbose"}
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument.startswith("--"):
            if "=" in argument:
                option, value = argument.split("=", 1)
                options.append((option, value))
                index += 1
            elif argument in boolean_options:
                options.append((argument, None))
                index += 1
            else:
                options.append((argument, arguments[index + 1]))
                index += 2
        else:
            positionals.append(argument)
            index += 1
    return tuple(positionals), tuple(sorted(options))


class WorkflowTests(unittest.TestCase):
    def test_lens_xpu_plan_and_live_lifecycle(self):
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
  if [[ "$1" == -o ]]; then
    echo '{"endpoints":["http://metrics:9090"],"inferenceEndpoint":{"url":"http://router:80"}}'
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
                    "LLMDBENCH_CICD_DEPLOYMENT_TOOL": "lens",
                    "LLMDBENCH_IS_DRY_RUN": dry_run,
                    "LLMDBENCH_CICD_METHOD": "kustomize",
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
                    "LENS_INSTALL_OUTCOME": "success",
                }
                for script in (setup, standup, benchmark_run, teardown):
                    subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", mocks + script],
                        env=env, check=True, capture_output=True, text=True,
                    )
                    env.update(line.split("=", 1) for line in github_env.read_text().splitlines())
                invocations = calls.read_text().splitlines()
                self.assertTrue(invocations[0].startswith(f"{verb} guides/optimized-baseline "))
                self.assertIn("--var INFRA_PROVIDER=base", invocations[0])
                self.assertIn("--skip-admin-parts", invocations[0])
                if dry_run == "true":
                    self.assertEqual(len(invocations), 2)
                    self.assertIn("--dry-run", invocations[1].split())
                    self.assertIn("run", invocations[1].split())
                    self.assertNotIn("--endpoint-url", invocations[1])
                else:
                    self.assertEqual(len(invocations), 4)
                    self.assertEqual(invocations[1], "-o json status pilot --namespace smoke")
                    self.assertIn(" run ", invocations[2])
                    self.assertIn("--endpoint-url http://router:80", invocations[2])
                    self.assertEqual(invocations[3], "teardown --delete-harness pilot --namespace smoke --yes")

    def test_cleanup_routes_by_deployment_tool(self):
        mocks = r'''
llmd() {
  printf '%s\n' "$*"
  return "$MOCK_TEARDOWN_STATUS"
}
llmdbenchmark() {
    if [[ "$1" == "--version" ]]; then
        echo "llmdbenchmark: 1.0.0"
        return 0
    fi
    printf 'llmdbenchmark %s\n' "$*"
    return "$MOCK_LEGACY_STATUS"
}
kubectl() { echo "clean PVC"; }
'''
        for step_id in ("guide_teardown", "guide_teardown_again"):
            cases = [
                ("lens", "false", "true", "success", 0, 99, 0, True),
                ("lens", "false", "true", "success", 6, 0, 0, True),
                ("lens", "false", "true", "success", 6, 9, 9, True),
                ("lens", "false", "true", "success", 5, 99, 5, True),
                ("lens", "true", "true", "success", 6, 99, 0, False),
                ("llmdbenchmark", "false", "true", "skipped", 0, 0, 0, True),
                ("llmdbenchmark", "false", "true", "skipped", 0, 9, 9, True),
                ("llmdbenchmark", "true", "true", "skipped", 0, 0, 0, True),
            ]
            if step_id == "guide_teardown_again":
                cases.extend([
                    ("lens", "false", "false", "success", 6, 99, 0, False),
                    ("lens", "false", "true", "failure", 6, 99, 0, False),
                    ("llmdbenchmark", "false", "false", "skipped", 0, 99, 0, False),
                ])
            for tool, dry_run, cleanup, install, cli_status, legacy_status, expected_status, called in cases:
                with self.subTest(step=step_id, tool=tool, dry_run=dry_run, cleanup=cleanup, install=install,
                                  status=cli_status, legacy_status=legacy_status):
                    result = subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", mocks + STEPS[step_id]["run"]],
                        env={
                            **os.environ,
                            "LLMDBENCH_CICD_NS": "smoke",
                            "LLMDBENCH_CICD_R": "pilot",
                            "LLMDBENCH_CICD_CLEANUP": cleanup,
                            "LLMDBENCH_CICD_DEPLOYMENT_TOOL": tool,
                            "LLMDBENCH_IS_DRY_RUN": dry_run,
                            "LENS_INSTALL_OUTCOME": install,
                            "LEGACY_INSTALL_OUTCOME": "failure",
                            "LLMDBENCH_EXTRA_TEARDOWN_OPERATION_CMD": "--models Qwen/Qwen3-0.6B --deep",
                            "LLMDBENCH_CICD_BENCHMARK_PATH": str(ROOT),
                            "LLMDBENCH_CICD_CMD_LOG": os.devnull,
                            "LLMDBENCH_CICD_SCENARIO_DIR": "guides",
                            "LLMDBENCH_CICD_SCENARIO": "nested/scenario",
                            "LLMDBENCH_CICD_DETECTED_MODEL": "Qwen/Qwen3-0.6B",
                            "LLMDBENCH_CICD_GATEWAY_CLASS": "epponly",
                            "LLMDBENCH_CICD_METHOD": "kustomize",
                            "LLMDBENCH_EXTRA_CMD": "--non-admin --verbose",
                            "MOCK_TEARDOWN_STATUS": str(cli_status),
                            "MOCK_LEGACY_STATUS": str(legacy_status),
                        },
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, expected_status, result.stderr)
                    if called and cli_status == 6:
                        self.assertEqual(tool, "lens")
                    expected_calls = []
                    if called and tool == "lens":
                        expected_calls.append("teardown --delete-harness pilot --namespace smoke --yes")
                        if cli_status == 6:
                            expected_calls.append("### No Lens inventory; falling back to llmdbenchmark teardown")
                    if called and (tool != "lens" or cli_status == 6):
                        expected_calls.append(
                            "llmdbenchmark --spec guides/nested-scenario --non-admin --verbose teardown "
                            "--models Qwen/Qwen3-0.6B --deep --namespace smoke --release pilot "
                            "--gateway-class epponly --methods kustomize"
                        )
                    if called and (expected_status == 0 or (tool == "lens" and step_id == "guide_teardown_again")):
                        expected_calls.append("clean PVC")
                    actual_calls = [
                        line for line in result.stdout.splitlines()
                        if not line.startswith("### ") or line.startswith("### No Lens inventory")
                    ]
                    self.assertEqual(
                        [
                            normalize_cli_command(call)
                            if call.startswith("llmdbenchmark ")
                            else call
                            for call in actual_calls
                        ],
                        [
                            normalize_cli_command(call)
                            if call.startswith("llmdbenchmark ")
                            else call
                            for call in expected_calls
                        ],
                    )

    def test_only_recorded_failure_gates(self):
        condition = STEPS["gate_llmdv"]["if"]
        for blocking in ("true", "false"):
            for code in ("", "0", "1", "2", "3", "4", "5", "6"):
                with self.subTest(blocking=blocking, code=code):
                    values = {
                        "inputs.llmdv_blocking": blocking,
                        "steps.validate_llmdv.outputs.verification_exit": code,
                    }
                    self.assertEqual(
                        expression(condition, values),
                        blocking == "true" and code == "1",
                    )
        self.assertEqual(
            subprocess.run(["bash", "-e", "-c", STEPS["gate_llmdv"]["run"]]).returncode,
            1,
        )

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


if __name__ == "__main__":
    unittest.main()
