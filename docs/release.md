# Multi-node releases and rollback

Version clients, receivers and local pairings independently. A client bundle contains the entry point, adapters and tests. Operators manage receiver programs, launchers, authentication, private routes, inboxes and ledgers. For an inbound-only node, test compatibility by updating the sender. Installing a client on the receiver grants no reverse access.

## Build and verify a client bundle

Review the commit and file list in a trusted maintenance checkout. Replace `COMMIT` with the approved 40-character Git commit, `NEW_DIR` with a new absolute path under an existing private parent, and `BUNDLE` with the received bundle root. Obtain `DIGEST` independently.

```sh
python -I -B src/agent_bridge/release.py build NEW_DIR --commit COMMIT
python -I -B src/agent_bridge/release.py verify BUNDLE --commit COMMIT --sha256 DIGEST
```

- `build` reads Git objects from the specified commit and checks the individual entries in that commit's `.gitignore`. It exclusively creates `source` and `manifest.json` using reviewed regular source, test and documentation files. Review new files and the allowlist together. Working-tree files, private routes, test artifacts and installers are excluded.
- Record `commit`, `manifest_sha256` and `verified_files` in a trusted release record. Use an authorized transfer route and a trusted copy of the verifier independent of the candidate. The digest establishes content integrity. The trusted delivery channel establishes publisher identity.
- `verify` needs no Git installation. It checks structure, commit, manifest digest, sizes and SHA-256 values. It rejects extra, missing, changed or linked files. Use a local private directory without nested mounts or concurrent writers. Preserve failed candidates in place.
- Keep a pristine reference bundle and versions side by side by commit. Give tests and runtime separate verified copies. Recheck the pristine copy, then run `python -I -B tests/run.py` under the test copy's `source`. Tests retain fixtures. Keep routes, logs, results and state outside the original.
- The source entry point uses the adjacent `.local/registry.json`. Only a local maintainer should establish private references for a candidate, checking each target and adapter digest against existing bindings. A configured runtime copy is no longer pristine. Omit `--state` for existing pairings. Packaging and verification leave active routes unchanged.

## Switch one direction at a time

1. Record sender, target, direction, pairing, message and data protocols, previous entry point, candidate commit, receiver version, state format, fallback and evidence locally. Verify reconciliation through the old entry point. Pin commits instead of tracking a moving branch on live nodes.
2. Preflight platforms in parallel if useful. Check interpreters, pinned identities, tools, configuration paths, read/write boundaries and receipt compatibility. Cover old sender/new receiver, new sender/old receiver, both new and rollback with isolated fixtures. Mark unsupported directions inapplicable. Pause upgrades if old code cannot read new state and design compatible readers first.
3. Trial one idle route with explicit authorization for the node and sample directory. Run candidate `check` and verify connectivity. Test a unique synthetic message, follow-up, original-ID query and absence of duplicate execution. Verify small-file hashes, resumption, receipts and boundary rejection. Check in-flight tasks, unknown outcomes, pending transfers and outstanding receipts. Keep the old route if anything remains unresolved. Never send a second task to compensate.
4. With explicit switch approval, pause new dispatch on that route in a maintenance window. Recheck idleness and versions. Change only that direction's entry point and retain the old path. For a shared entry point, trial explicit version paths and update the index only after all affected routes pass. Keep a single writer for the active ledger. Verify the first real request's commit, target, receipt and file digests before expanding.
5. Release and approve receivers independently. Deploy an old-request-compatible receiver first, then update the sender and finally enable new features. Change one side at a time. Inspect pinned launchers, explicit arguments, tools and data directories in addition to source defaults. Keep the original service when no compatible receiver exists.
6. Stop rollout on identity or digest mismatch, duplicate execution, missing receipts, persistent timeouts or inconsistent files. Freeze new requests on that route. Reconcile the original conversation, `operation_id`, `request_id` or `transfer_id`. Once the old version can read current state and concurrent writes have stopped, an authorized operator can switch new calls back and repeat synthetic acceptance. If newer events are unreadable, stay paused and preserve both versions and all records. Never restore a stale ledger over new events or resubmit on another node.

## Local acceptance record

Record values and timestamps for each direction. Mark missing evidence unverified. Keep real identities, paths, receipts and manifests private.

| Area | Evidence |
| --- | --- |
| Versions | Sender, target, component, old and candidate versions, manifest digest and receiver entry point |
| Preflight | Bindings, offline tests, compatibility combinations, readable state, pending and unknown items |
| Integration | Synthetic task and follow-up, reconnect reconciliation, original transfer ID, full hashes and rejection checks |
| Decision | Authorization, trial result, observations, fallback, rollback rehearsal and next route |

Only consider a version for manual archive review after launchers, services, configuration, indexes, in-flight work, historical receipts and recovery no longer depend on it. Release tooling never archives automatically.

Follow the [remote test closeout procedure](../CONTRIBUTING.md#close-out-remote-tests) after compatibility or rollback trials. Check verifier dependencies first. Keep any bound `test.log` and its manifest. After archival, verify bundles, logs, selection records and fallback entry points against original digests without re-running tests or switching versions.

## Per-route selector for native Linux clients

Keep the original `bridge.py` command. The local maintainer owns the adjacent `.local/upgrade-v1` control directory. Client updates leave the controller and receiver separate. Initial enrollment requires review of entry-point backups, private registry digest, ownership of historical operation IDs and each route's baseline. Never manufacture missing native identities. Windows compatibility pairings retain their own entry points.

1. Build and verify the clean bundle as above. `python -I -B src/agent_bridge/rollout.py pack --bundle BUNDLE --commit COMMIT --sha256 DIGEST` writes binary stdout. Route it through an approved deployment channel, never to a terminal. In the trusted receiver control directory, `python3 -I -B rollout.py stage --commit COMMIT --sha256 DIGEST` reads stdin. Use the independent release record and deploy only reviewed source and tests. These tools cannot authenticate the publisher.
2. `stage` limits size, checks digests in memory, exclusively creates the package and reads it back. Run tests in isolation and retain logs and fixtures. Rechecking a passed version reuses its package. Stop on incomplete directories and preserve the evidence. Never synchronize source over a live directory.
3. In the control directory, `python3 -I -B rollout.py status --target TARGET` reports the generation and last two selections. Run `python3 -I -B rollout.py check --target TARGET --commit COMMIT --sha256 DIGEST` offline against the original adapter. Verify real receipts and compatibility separately for each route.
4. After approval, use `python3 -I -B rollout.py activate --target TARGET --commit COMMIT --sha256 DIGEST --generation N` with the generation just observed. Runtime changes are refused by default. Add `--compatibility-reviewed` only after an authorized maintainer has resolved pending work and verified state compatibility, live integration and rollback. The initial baseline also needs confirmation.
5. Use `rollback` in the same form with the previous commit and digest and the current generation. Rollback appends a selection. On uncertainty, query `status` first. The historical ID digest table binds only registered operations to the first baseline. Review subsequent tasks before the next switch. If a shared lock returns `route_busy`, let the current call finish naturally and reassess. Manage targets independently.

The selector checks the local registry, version manifest and source on each call. Stop on unreadable records, digest drift or unverifiable state. The lock covers only a CLI invocation through the stable entry point. Reconcile asynchronous work, other native entry points and external processes separately. Control directories, routes and runtime data stay out of the bundle. This guide grants no deployment authority.
