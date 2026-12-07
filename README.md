# Auto CI Merge

A small, policy-driven GitHub squash-merge runner. It verifies the exact combination of a PR's head and its target branch, waits for explicitly trusted checks to pass, and leaves deployment to your existing pipeline. It works with any compatible GitHub repository, whether it holds a website, backend, or infrastructure code.

## How it works

1. Load trusted policy for one repository, target branch, list of required check names and GitHub App IDs, and allowed file paths. No credentials go in policy.
2. Inspect the open, non-draft, same-repository PR and GitHub's proposed merge ref. Require the candidate's two parents to be the current target tip and PR head. Reject dependent or ambiguous PRs.
3. Check the latest result for every named check on that exact candidate commit, from the approved App. A missing, pending, failed or skipped result blocks a merge. Refuse policy-excluded paths, including renames out of excluded paths.
4. **Preview by default.** To execute, require a separate opt-in and native branch protection with strict, App-pinned status checks and administrator enforcement. Check that the target and PR did not drift. Squash once, with the head pinned, and verify the resulting tree and parent. If the outcome is uncertain, leave a local review marker and block subsequent writes.

The standalone command evaluates one PR per invocation. Your scheduler or orchestrator supplies PR numbers. The project does not install a polling service, mint App tokens, change GitHub protection rules, deploy code, or manage Kubernetes. It never relaxes failing checks.

## Architecture

The runner reads GitHub evidence and decides whether the PR is ready. GitHub branch protection still enforces the repository’s rules at merge time. The scheduler, token broker, and deployment pipeline belong to the team using the tool.

```mermaid
flowchart LR
    Trigger["Operator or scheduler<br/>supplies a PR number"] --> Runner["Auto CI Merge runner"]
    Policy["Operator-owned policy<br/>target, checks, allowed paths"] --> Runner
    Evidence["GitHub PR, proposed merge commit,<br/>and exact-commit check results"] --> Runner
    Runner --> Ready{"Exact candidate and all<br/>required checks verified?"}
    Ready -->|No| Stop["Stop without writing"]
    Ready -->|Yes| Mode{"Execute enabled?"}
    Mode -->|No| Preview["Report: would merge"]
    Mode -->|Yes| Protect{"Strict GitHub branch<br/>protection verified?"}
    Protect -->|No| Stop
    Protect -->|Yes| Merge["Request one squash merge"]
    Merge --> Result{"Parent and tree match<br/>the checked candidate?"}
    Result -->|Yes| Done["Verified merge"]
    Result -->|No or uncertain| Review["Keep review marker;<br/>block later writes"]
    Done -.-> Deployment["Optional existing deployment pipeline"]

    classDef mono fill:#fff,stroke:#111,color:#111;
    class Trigger,Runner,Policy,Evidence,Ready,Stop,Mode,Preview,Protect,Merge,Result,Done,Review,Deployment mono;
```

## Quickstart

Requires Python 3.10+ on a POSIX host with file locking, and access to the GitHub API. No third-party Python packages are needed.

1. Start with [the example policy](examples/policy.json). Its repository and App IDs are fictional. Save your real policy outside the PR-controlled checkout; keep it under operator control.
2. Set `GH_TOKEN` through your secret store or token broker. Use a read-only token scoped to that repository for preview. Inspect the proposed merge commit in your real repo and choose check contexts that actually report on that commit, not just on the feature head.
3. Run a preview from this source checkout:

```bash
python3 -m ci_merge_gate --policy /path/to/trusted-policy.json --pr 42
```

A successful preview returns `would-merge` and the checked commit IDs; it does not write to GitHub. A blocked run exits nonzero and gives the reason.

## Enable writes deliberately

After you verify preview, set `execute_enabled` in the trusted policy. Configure native GitHub branch protection for the exact target and all named App-pinned checks, with strict checks and administrator enforcement. Ensure the merge identity has **no bypass** and that squash merging is enabled. Token permissions must cover repository/check/PR reads, reading the branch protection configuration, and the squash endpoint; grant only to a dedicated identity and only for the target repository. If the API cannot prove protection or a repository plan does not support it, execution stops. Use an operator-owned directory with mode 0700 for state and a no-bypass token scoped to the target repository:

```bash
python3 -m ci_merge_gate --policy /path/to/trusted-policy.json --pr 42 \
  --state-dir /path/to/private-state --execute
```

Keep policy, runner source, tokens and state out of untrusted PR jobs. The built-in exclusions are not a complete inventory of possible CI controls; keep the path allowlist narrow and use trusted required checks that PR authors cannot rewrite. GitHub's merge endpoint pins the PR head, not the base. Native branch protection is the race-time enforcement; the runner checks the resulting parent and tree afterward. Do not clear `needs-review.json` until an operator has checked the PR, resulting commit and target branch on GitHub. Each live instance needs its own protected state directory; do not use separate instances concurrently for the same target.

## Tests and release status

```bash
python3 -B -m unittest discover -s tests -v
```

These tests use fictional evidence and do not contact GitHub. This standalone version is a review candidate. It has not been test-merged with a live GitHub App or installed in any hosted environment. Preview against your own repository before considering execution.
