# Contributing to Agent Bridge

## Report an issue

People and agents use the same [feedback template](.github/ISSUE_TEMPLATE/feedback.md). Search [existing issues](https://github.com/cxywhite/agent-bridge/issues) for the symptom and error code. Add evidence to an existing report when possible and keep each new issue focused on one problem.

**Small reports need only the relevant details.** For a documentation fix, provide the page/section, what was confusing and the suggested correction. For an idea, give the user problem and one concrete success example. Runtime bugs need the version, minimal steps, expected/actual result and redacted evidence. Keep only the relevant template sections; a typo does not need a deployment inventory or experiment.

- **GitHub website.** Choose **Bug report or improvement** on the New issue page. If the default branch lacks the template, copy its body from the link above.
- **Agent, CLI or API.** Start at the first `##` heading. Omit the front matter and HTML comments. Use `[Type][Component] One-line description` for the title. An agent without permission to publish should prepare a draft only.
- **Before submitting**, check the title, body and attachments against the [security boundaries](SECURITY.md). Provide a minimal redacted example. Identify the version you ran, the code you inspected and any hypotheses separately. Reconcile uncertain results by original ID without resubmitting work.

This sample report uses synthetic events.

> **[Improvement][Wait] Show whether a new event arrived before timeout**
>
> **Context and impact.** A caller waiting for a long task cannot tell if the current wait expired.
>
> **Version and entry point.** Windows compatibility client, version unknown, `wait --timeout 45`.
>
> **Observations and evidence.** In an isolated replay, two waits returned `running`, `seq=8` and exit code 0. Those fields alone cannot establish progress.
>
> **Expected behavior and acceptance criteria.** Return `wait.timed_out=true` when the wait expires. Preserve the original state and sequence. A second wait must never submit another task.

### How agents check for duplicates

1. Read the local template. Draft, format and redact offline. Query GitHub only when you need to check prior reports.
2. With the registered DSH read-only `github_api` tool, request `{"path":"/repos/cxywhite/agent-bridge/issues?state=all&per_page=30&page=1"}`. Other clients may use an authorized GitHub connector or the official REST API. Use a web reader for ordinary pages. Never send credentials to a web page, query parameter or another node.
3. Exclude entries with a `pull_request` field. Filter by title, state and error code before reading relevant bodies and comments, for example `/repos/cxywhite/agent-bridge/issues/3/comments`. Follow pagination. Reduce page size and recheck page numbers if responses are truncated. Request paths may be logged, so keep them free of private information.
4. Report the scope checked. Mark the search incomplete after a timeout, authentication failure, rate limit, 404 or incomplete pagination. Keep the draft. Git access alone does not establish Issues API access. Publishing and commenting require explicit authorization and write access.

## Develop and test

For a community contribution, start from the current default branch and use a focused branch for your change. Check the branch and working tree first; preserve unrelated edits. Put node components in [scheduler](src/agent_bridge/scheduler/) and retain [gpu.py](src/agent_bridge/gpu.py) as the coordinator entry point. Update affected guides, tests and the exact release allowlist together.

The owner's existing scheduler work continues on `feature/lightweight-scheduler` under its local instructions. Community contributions do not need that branch's private pairings or node setup. Merging and deploying remain separate maintenance decisions; the [remote closeout procedure](#close-out-remote-tests) applies only when running explicitly authorized node tests.

Run `python -I -B tests/run.py` with Python 3.10 or newer. Tests use new synthetic fixtures and local IPC. Retain fixtures for inspection and keep tests offline, including SSH and model services. For protocol changes, check compatibility, target mismatches, duplicate events, original-ID resumption and receipt verification.

Review each public file before release. The project has no specified open-source license. Confirm the owner's authorization before publishing or redistributing it.

## Prepare a pull request

Use an independent branch and keep the change easy to review. The pull request should describe the user problem, the resulting behavior and the evidence that supports the claim. Keep implementation details in the linked files and keep private site evidence in the local maintenance record.

- State the [evidence scope](docs/project-status.md#evidence-scope): source inspection, offline regression, live verification or design proposal. Include the tested version and limits.
- Link the affected user path; include architecture and recovery details when the change affects them.
- Check changed examples, links, anchors and diagrams. Update the public file allowlist when adding a release file.
- For code changes, run `python -I -B tests/run.py` and record the exact result and platform-specific skips. For documentation-only changes, validate affected links, examples and claims; explain any additional checks needed.
- Check the complete diff, filenames, metadata, commit message and generated release manifest for private paths, credentials, routes, logs and session data.
- Preserve existing history and recovery records. Do not reset, clean, force-push or replace a unique copy.

The repository includes a [pull request template](.github/pull_request_template.md). A passing local test does not establish remote or node deployment success. Mark those checks separately.

## Public release review

Scale review to the change. These four perspectives are useful for a substantial release; they do not require four reviewers, agents or model calls. A small documentation correction may need only the relevant checks.

1. **First-use review.** Start from the README with no conversation context. Follow one complete path from command to result and recovery.
2. **Visual review.** Check that diagrams and images explain the surrounding text, that static first frames are readable and that research figures keep units and conditions clear.
3. **Content and integrity review.** Check versions, links, anchors, examples, capability labels, evidence scope, data ranges and release files.
4. **Challenge the claims.** Look for claims that mix implemented and proposed behavior, missing denominators, unreproducible demonstrations, incorrect navigation and private information. Seek an independent review when the impact warrants it.

Record repeated comments, historical notes, conditional risks and confirmed defects separately. A review count is not a defect count.

The README has wide and narrow SVG illustrations with equivalent text. Use a light base, white result cards, dark text and restrained teal/amber accents. Keep their values explicitly illustrative, retain text labels alongside colors, and check both at actual reading width. New assets need exact entries in `.gitignore` and the release allowlist; public visuals must not embed remote resources, scripts, credentials or unapproved live receipts. A local preview checks layout, while GitHub rendering still needs a separate check after publication.

## Close out remote tests

Before testing, choose a private directory outside mounts in your own container. Record version, batch, estimated writes and free space. Inventory new artifacts after every run, including failures and interruptions. **Only confirmed idle temporary samples with explicit move authorization go into private `trash` for manual review.** Never delete remote files or let releases, scripts or services clear directories automatically.

1. **Classify the artifacts.** Consider only your own temporary samples and expired copies. Check that work has ended and there are no active writers or external references. Keep failure reproductions, acceptance logs, manifests, rollback entry points, permits, ledgers, locks and unfinished transfers in place. Record why each remains.
2. **Verify boundaries.** Check the node, pinned container identity, owner, real paths and mounts. Source, destination and parents must be in the authorized private area with no nested mounts. Report and leave links, special files, mounted paths, uncertain ownership or uncertain use untouched. Check references and open handles.
3. **Record before moving.** Preserve relative paths under `trash/<project>/<date>/<new-batch>/` on the same filesystem. Exclusively create `MANIFEST.json` with original and destination paths, counts, byte totals, hashes and algorithm. Recheck paths and state, then use an atomic move that fails if the destination exists. Never copy and delete across filesystems or replace a previous batch.
4. **Verify the move.** Check source absence, destination contents, retained logs and rollback access. Exclusively create `VERIFIED.json` with the node, manifest SHA-256 and number of checks passed. After failure or disconnection inspect both ends and the receipt for the original batch. Restoration requires separate authorization and a vacant original destination. Stop on conflict.
5. **Report space.** Provide counts and sizes for new, moved, retained and unresolved items, including zero counts. Moving within a disk does not free capacity. Include `trash` in the budget. If capacity is insufficient, pause large writes and report the path, free space and requirement privately for the owner to decide.

Keep manifests, receipts and real paths private. See [permissions on shared nodes](docs/architecture.md#permissions-on-shared-nodes).
