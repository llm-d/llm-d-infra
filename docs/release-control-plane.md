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
    plan --> rehearsal[Per-repo dry runs]
    rehearsal --> approval[Protected approval]
    approval --> dispatcher[Tag dispatcher]
    dispatcher --> repos[Participating repositories]
    repos --> evidence[Artifact and dependency evidence]
    evidence --> state[Wave state and safe resume]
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

## Planned implementation phases

### Phase 2: per-repository rehearsal

- Add or adapt one publishing workflow per participating repository.
- Add `workflow_dispatch` inputs for `version` and `dry_run`.
- Run the same build and verification graph as the tag path, skipping only the
  publishing step during a dry run.
- Emit a machine-readable release record containing source SHA, exact artifact
  names and digests, SBOM/provenance references, and workflow-run identity.

### Phase 3: protected tag dispatch and recovery

- Authenticate with a short-lived, repository-scoped GitHub App token.
- Require a protected environment approval bound to the plan SHA-256.
- Create tags at the source SHAs recorded in the approved plan.
- Persist per-repository state and verify existing successful tags on retry.
- Stop on a tag/SHA conflict and resume from the first incomplete repository;
  never move or recreate an immutable tag.
- Verify dependency pins before dispatching a dependent repository and verify
  all declared artifacts after the wave.

### Phase 4: llm-d front door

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
