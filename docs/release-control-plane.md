# llm-d release control plane

The release contract defines the policy for an llm-d release wave. This design
adds the execution boundary needed to make that policy reproducible and safe.
The control plane lives in `llm-d-infra`; participating repositories retain
their own build and publishing workflows.

## Repository boundaries

```mermaid
flowchart LR
    operator[Release operator] --> caller[Thin caller in llm-d]
    caller --> planner[Reusable planner in llm-d-infra]
    manifest[train.yaml] --> planner
    planner --> plan[Immutable release plan]
    plan --> rehearsal[Central rehearsal dispatcher]
    rehearsal --> gateway[Batch Gateway ci-release.yaml]
    gateway --> evidence[Artifact and dependency evidence]
    evidence --> state[Central release-status.json]
    state --> approval[Protected approval]
    approval --> dispatcher[Tag dispatcher]
    dispatcher --> repos[Participating repositories]
    repos --> releaseEvidence[Published artifact evidence]
    releaseEvidence --> recovery[Wave state and safe resume]
```

- `llm-d-infra` owns the train manifest, plan generation, dispatch policy,
  evidence verification, and recovery state.
- `llm-d` will own only a thin human-facing caller after the reusable workflow
  is stable and pinned to a reviewed `llm-d-infra` commit.
- Each participating repository keeps its existing tag-triggered publishing
  workflow and adds the contract's `workflow_dispatch` dry-run path.

## Phase 1: immutable dry-run plan

The initial implementation is deliberately side-effect free.

1. `.github/workflows/reusable-release-plan.yaml` accepts a version and an
   `infra_ref`, then checks out that exact `llm-d-infra` revision.
2. `release/config/train.yaml` declares the contract's eight-repository
   convergence set using only the per-repository contract fields: `name`,
   `artifacts`, and `depends_on`.
3. `scripts/release_plan.py` validates the manifest, resolves each repository's
   default-branch head to a full Git SHA, and topologically orders the wave.
4. The workflow uploads `release-plan.json` and `release-plan.sha256`. The plan
   records the manifest SHA and every repository source SHA.
5. The same plan must later be used for rehearsal and a real release. Any
   participant, dependency, artifact, version, or source-SHA change produces a
   different plan identity and requires another rehearsal and approval.

The artifact declarations combine the contract example and the measured
migration matrix. The draft PR should explicitly confirm two differences
between those sources: the contract example gives `llm-d-async` a chart that
the matrix does not list, while the matrix observes router provenance that the
contract example omits.

## Phase 2: Batch Gateway vertical slice

The first end-to-end prototype keeps the central policy generic while limiting
execution to one reviewed pilot repository.

1. An operator starts `.github/workflows/release-rehearsal.yaml` with a version
   and reviewed `llm-d-infra` ref.
2. The existing reusable planner resolves the full eight-repository train and
   uploads its immutable plan. The manifest contract remains limited to
   `name`, `artifacts`, and `depends_on`.
3. The dispatcher creates a short-lived GitHub App token scoped only to Batch
   Gateway and the Actions permission.
4. `scripts/release_dispatch.py` verifies the plan hash and calls the standard
   `.github/workflows/ci-release.yaml` entry point in Batch Gateway with the
   planned version, exact source SHA, plan SHA-256, and `dry_run=true`.
5. GitHub returns the exact workflow-run ID. The dispatcher monitors only that
   run, downloads its rehearsal bundle, and verifies that
   `release-evidence.json` matches the plan and run URL.
6. The central workflow uploads `release-status.json` plus the repository's
   evidence bundle. A complete record is `verified`; a record with missing
   image digests is explicitly `verified-with-gaps` rather than being reported
   as complete.

The repository workflow rehearses the same binary, image, and chart build graph
used by a tagged release, but its dry-run path has read-only permissions and no
registry login or publishing steps. The central prototype never creates a tag.

### GitHub App configuration

The pilot requires a GitHub App installed on `llm-d/llm-d-batch-gateway` with
the repository **Actions: read and write** permission. Configure the App ID as
the `LLM_D_RELEASE_APP_ID` Actions variable and its private key as
the `LLM_D_RELEASE_APP_PRIVATE_KEY` Actions secret in `llm-d-infra`. The token
is limited to the pilot repository and is revoked after the dispatcher job.

The Batch Gateway `ci-release.yaml` workflow must be present on its `main`
branch before the central rehearsal can be run. The pilot stops monitoring
after 50 minutes so the entire dispatch-and-verification sequence remains
inside the GitHub App installation token's one-hour lifetime.

## Planned implementation phases

### Phase 3: expand rehearsal coverage

- Adapt two or three more pilot repositories to the standard
  `.github/workflows/ci-release.yaml` entry point.
- Run the same build and verification graph as each repository's tag path,
  skipping only publishing during dry runs.
- Extend the central dispatcher to honor dependency waves and produce one
  combined status report while preserving exact run IDs and plan-bound
  evidence for every repository.

### Phase 4: protected tag dispatch and recovery

- Authenticate with a short-lived, repository-scoped GitHub App token.
- Require a protected environment approval bound to the plan SHA-256.
- Create tags at the source SHAs recorded in the approved plan.
- Persist per-repository state and verify existing successful tags on retry.
- Stop on a tag/SHA conflict and resume from the first incomplete repository;
  never move or recreate an immutable tag.
- Verify dependency pins before dispatching a dependent repository and verify
  all declared artifacts after the wave.

### Phase 5: llm-d front door

Add a thin caller in `llm-d/.github/workflows/` that invokes the reviewed
reusable workflow from `llm-d-infra` by immutable commit SHA and passes the same
SHA as `infra_ref`. The release logic must remain in `llm-d-infra`; the caller
otherwise supplies only the version and mode.

## Assumptions to revisit

- Phase 1 resolves the default-branch head for each repository. If a repository
  releases from a maintained release branch, source-ref selection must become
  an explicit planning decision before real dispatch is enabled.
- The full train roster and artifact declarations remain evidence-driven.
- Hosting the dispatcher in `llm-d-infra` follows the current prototype
  direction; the contract itself intentionally leaves hosting open.
