"""Exercise workflow shell and verdict handling without a cluster or GitHub writes."""

import os
from pathlib import Path
import re
import shlex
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
    def test_disabled_defaults(self):
        inputs = WORKFLOW[True]["workflow_call"]["inputs"]
        self.assertEqual(inputs["llmdv_version"]["default"], "")
        self.assertEqual(inputs["llmdv_blocking"]["default"], "false")

    def test_validation_results_are_uploaded(self):
        upload_llmdv = STEPS["upload_llmdv"]
        self.assertEqual(upload_llmdv["uses"], "actions/upload-artifact@v7")
        self.assertEqual(upload_llmdv["if"], "always() && steps.prepare_llmdv.outputs.runs_dir != ''")
        upload_gcs = STEPS["infra_upload_results_to_gcs"]
        self.assertEqual(upload_gcs["if"], "env.LLMDBENCH_CICD_TARGET != 'kind'")
        self.assertIn("gcloud storage cp -r", upload_gcs["run"])
        report = next(
            s
            for s in WORKFLOW["jobs"]["benchmark"]["steps"]
            if s["name"] == "Report validation integration or upload problems"
        )
        self.assertIn("steps.upload_llmdv.outcome == 'failure'", report["if"])

    def test_xpu_workflow_name_selects_xpu_runner(self):
        steps = WORKFLOW["jobs"]["ensure-nightly-build-image"]["steps"]
        routing = {step.get("id"): step for step in steps}
        script = render(routing["prepare_set_cluster_provider"]["run"], {
            "github.workflow": "Nightly - Optimized Baseline E2E (Intel XPU)",
            "inputs.standup_scenario": "optimized-baseline",
        })
        script += routing["prepare_set_runs_on"]["run"]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            subprocess.run(["bash", "-e", "-c", script], check=True, env={
                **os.environ,
                "GITHUB_OUTPUT": str(output),
                "GITHUB_ENV": str(Path(directory) / "env"),
            })
            self.assertEqual(output.read_text().splitlines(), ['cluster_type=xpu', 'runners=["xpu"]'])

    def test_lens_xpu_plan_and_live_lifecycle(self):
        setup = STEPS["prereqs_setup_extrac_cli_parms_llmdbenchmark"]["run"]
        standup = STEPS["guide_standup"]["run"]
        self.assertNotIn("if", STEPS["benchmark_run"])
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
                self.assertEqual(env["LLMDBENCH_EXTRA_TEARDOWN_OPERATION_CMD"].split(),
                                 ["--models", "Qwen/Qwen3-0.6B", "--deep"])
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

    def test_legacy_kustomize_keeps_no_prism_without_probing_cli(self):
        setup = STEPS["prereqs_setup_extrac_cli_parms_llmdbenchmark"]["run"]
        with tempfile.TemporaryDirectory() as directory:
            github_env = Path(directory) / "env"
            subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", "llmdbenchmark() { return 9; }\n" + setup],
                env={
                    **os.environ,
                    "GITHUB_ENV": str(github_env),
                    "LLMDBENCH_CICD_METHOD": "kustomize",
                    "LLMDBENCH_CICD_DEPLOYMENT_TOOL": "llmdbenchmark",
                },
                check=True, capture_output=True, text=True,
            )
            extra_run = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
            self.assertIn("--no-prism", extra_run["LLMDBENCH_EXTRA_RUN_OPERATION_CMD"].split())

    def test_lens_install_uses_isolated_cli(self):
        setup = STEPS["prereq_install_lens"]["run"]
        mocks = r'''
python3() {
    [[ "$1 $2" == "-m venv" ]] || return 9
    mkdir -p "$3/bin"
    cp "$MOCK_BIN/python" "$3/bin/python"
}
'''
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_bin = root / "mock-bin"
            mock_bin.mkdir()
            python = mock_bin / "python"
            python.write_text(r'''#!/bin/bash
set -e
[[ "$*" == "-m pip install git+https://github.com/llm-d-incubation/llm-d-lens.git@test-ref#subdirectory=apps/lens" ]]
cp "$MOCK_BIN/new-llmd" "${0%/*}/llmd"
''')
            stale_cli = mock_bin / "llmd"
            stale_cli.write_text("#!/bin/bash\nexit 2\n")
            new_cli = mock_bin / "new-llmd"
            new_cli.write_text('#!/bin/bash\n[[ "$*" == "teardown --delete-harness" ]]\n')
            for executable in (python, stale_cli, new_cli):
                executable.chmod(0o755)
            github_path = root / "path"
            env = {
                **os.environ,
                "PATH": f"{mock_bin}:{os.environ['PATH']}",
                "MOCK_BIN": str(mock_bin),
                "LENS_REF": "test-ref",
                "RUNNER_TEMP": directory,
                "GITHUB_PATH": str(github_path),
                "GITHUB_ENV": str(root / "env"),
            }
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", mocks + setup],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            cli_dir = Path(github_path.read_text().strip())
            self.assertEqual(list(cli_dir.iterdir()), [cli_dir / "llmd"])
            result = subprocess.run(
                ["llmd", "teardown", "--delete-harness"],
                env={**env, "PATH": f"{cli_dir}:{env['PATH']}"},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_cleanup_routes_by_deployment_tool(self):
        self.assertEqual(STEPS["prereq_install_lens"]["if"], "inputs.deployment_tool == 'lens'")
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
                        [normalize_cli_command(call) if call.startswith("llmdbenchmark ") else call
                         for call in actual_calls],
                        [normalize_cli_command(call) if call.startswith("llmdbenchmark ") else call
                         for call in expected_calls],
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

    def test_order_and_tolerated_validation_errors(self):
        order = list(STEPS)
        self.assertLess(order.index("benchmark_run"), order.index("prepare_llmdv"))
        self.assertLess(
            order.index("prepare_llmdv"), order.index("guide_teardown_again")
        )
        self.assertLess(
            order.index("guide_teardown_again"), order.index("gate_llmdv")
        )
        self.assertLess(order.index("gate_llmdv"), order.index("detect_failure"))
        self.assertLess(order.index("finalize_llmdv"), order.index("guide_teardown_again"))
        self.assertEqual(STEPS["guide_teardown_again"]["if"], "always()")
        for name in (
            "prepare_llmdv",
            "validate_llmdv",
            "finalize_llmdv",
        ):
            self.assertTrue(STEPS[name]["continue-on-error"])
            self.assertGreater(STEPS[name]["timeout-minutes"], 0)

    def test_warnings_distinguish_setup_from_verdict(self):
        step = next(
            s
            for s in WORKFLOW["jobs"]["benchmark"]["steps"]
            if s["name"] == "Report validation integration or upload problems"
        )
        for code, setup, expected in [
            ("", "success", True),
            ("1", "success", False),
            ("1", "failure", True),
        ]:
            values = {
                "steps.validate_llmdv.outcome": "failure",
                "steps.validate_llmdv.outputs.verification_exit": code,
                "steps.prepare_llmdv.outcome": setup,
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
                )
            )
            + 25
        )
        self.assertIn(f"(240 - {minutes}) * 60", STEPS["prepare_llmdv"]["run"])

    def test_failure_categories(self):
        for benchmark, gate, gcs_upload, expected in [
            ("success", "failure", "success", "validation"),
            ("failure", "failure", "skipped", "benchmark"),
            ("failure", "skipped", "skipped", "benchmark"),
            ("success", "success", "failure", "infra"),
        ]:
            with (
                self.subTest(benchmark=benchmark, gate=gate, gcs_upload=gcs_upload),
                tempfile.TemporaryDirectory() as tmp,
            ):
                output = Path(tmp) / "output"
                values = {
                    "steps.benchmark_run.outcome": benchmark,
                    "steps.gate_llmdv.outcome": gate,
                    "steps.infra_upload_results_to_gcs.outcome": gcs_upload,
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
