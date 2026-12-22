# llm-d-infra
[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-infra.svg?type=shield)](https://app.fossa.com/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-infra?ref=badge_shield)


Repo for CI and infrastructure required to maintain llm-d org member repos.

## Reusable Workflows

This repo provides [reusable GitHub Actions workflows](https://docs.github.com/en/actions/sharing-automations/reusing-workflows) that standardize CI/CD across all llm-d repos. Instead of copy-pasting workflow files, each repo calls the shared version with a thin caller workflow.

### Available Workflows

| Workflow | Purpose | Caller Trigger |
|----------|---------|----------------|
| `reusable-prow-commands.yaml` | Prow-style commands (/lgtm, /approve, /assign, etc.) | `issue_comment` |
| `reusable-prow-automerge.yaml` | Auto-merge PRs with `lgtm` label | `schedule` (every 5 min) |
| `reusable-prow-remove-lgtm.yaml` | Remove `lgtm` label on PR push | `pull_request` |
| `reusable-stale.yaml` | Mark stale issues/PRs, then rotten, then close | `schedule` (daily) |
| `reusable-unstale.yaml` | Remove stale/rotten labels on activity | `issues` + `issue_comment` |
| `reusable-signed-commits.yaml` | Enforce signed/DCO commits | `pull_request_target` |
| `reusable-non-main-gatekeeper.yaml` | Block PRs to non-main branches | `pull_request` |
| `reusable-release-plan.yaml` | Resolve an immutable, side-effect-free release plan | `workflow_dispatch` or `workflow_call` |
| `release-rehearsal.yaml` | Plan, dispatch, and verify the Batch Gateway pilot rehearsal | `workflow_dispatch` |

### Release control plane prototype

The [release control plane design](docs/release-control-plane.md) starts with an
immutable plan and a Batch Gateway vertical slice. The planner validates the
contract-shaped train manifest and resolves every participant to an exact
commit SHA. The pilot then dispatches Batch Gateway's standard
`ci-release.yaml` dry-run entry point, monitors the exact returned run ID, and
verifies plan-bound artifact evidence. It cannot create tags or publish a
release.

### Nightly router validation

The reusable benchmark workflow supports optional llmdv smoke validation. See
[enabling validation and reading its results](docs/nightly-validation.md) for the
release pin, non-blocking rollout, artifacts, and optional verdict gate.

### Usage

Create a thin caller workflow in your repo's `.github/workflows/` directory. Each caller is typically 8-12 lines:

```yaml
# .github/workflows/prow-github.yaml
name: Prow Commands
on:
  issue_comment:
    types: [created]
jobs:
  prow:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-prow-commands.yaml@main
    permissions:
      issues: write
      pull-requests: write
```

```yaml
# .github/workflows/prow-pr-automerge.yaml
name: Prow Auto-merge
on:
  schedule:
    - cron: "*/5 * * * *"
jobs:
  auto-merge:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-prow-automerge.yaml@main
```

```yaml
# .github/workflows/prow-pr-remove-lgtm.yaml
name: Prow Remove LGTM
on: pull_request
jobs:
  remove-lgtm:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-prow-remove-lgtm.yaml@main
```

```yaml
# .github/workflows/stale.yaml
name: Mark Stale Issues
on:
  schedule:
    - cron: '0 1 * * *'
jobs:
  stale:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-stale.yaml@main
    permissions:
      issues: write
      pull-requests: write
```

```yaml
# .github/workflows/unstale.yaml
name: Unstale Issues
on:
  issues:
    types: [reopened]
  issue_comment:
    types: [created]
jobs:
  unstale:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-unstale.yaml@main
    permissions:
      issues: write
```

```yaml
# .github/workflows/ci-signed-commits.yaml
name: Check Signed Commits
on: pull_request_target
jobs:
  signed-commits:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-signed-commits.yaml@main
    permissions:
      contents: read
      pull-requests: write
```

```yaml
# .github/workflows/non-main-gatekeeper.yaml
name: Non-Main Gatekeeper
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
jobs:
  gatekeeper:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-non-main-gatekeeper.yaml@main
```

### Customization

Most workflows accept optional inputs. See each workflow file for available inputs and defaults:

```yaml
jobs:
  stale:
    uses: llm-d/llm-d-infra/.github/workflows/reusable-stale.yaml@main
    with:
      days-before-issue-stale: 60  # override default of 90
```

## Templates

The `templates/` directory contains canonical configuration files for adoption across repos:

| Template | Purpose | Copy To |
|----------|---------|---------|
| `dependabot.yml` | Automated dependency updates for Go, Actions, Docker | `.github/dependabot.yml` |
| `.pre-commit-config.yaml` | File hygiene, shell/Dockerfile/markdown/YAML linting | repo root |

## Migrating Existing Repos

To migrate from copy-pasted workflows to shared reusable ones:

1. Replace each local workflow file with the corresponding thin caller (see examples above)
2. Remove any duplicate logic now handled by the reusable workflow
3. Test by opening a PR and verifying workflows trigger correctly

## Sync Workflow

The `sync-caller-workflows.yaml` checks which consuming repos still use local copies vs. shared reusable workflows. It runs when reusable workflows change and generates an adoption report in the workflow summary.


## License
[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-infra.svg?type=large)](https://app.fossa.com/projects/git%2Bgithub.com%2Fllm-d%2Fllm-d-infra?ref=badge_large)
