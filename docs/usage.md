# Command guide

[Getting started](getting-started.md) · [Documentation](index.md) · [Evidence](project-status.md)

First obtain a registered target label from your local pairing instructions. Replace `YOUR_REGISTERED_TARGET` in `python -I -B bridge.py --target YOUR_REGISTERED_TARGET check` with that label. The repository does not install a `demo` target; copying that illustrative label can produce `target_not_registered`. See [pairing setup and recovery](getting-started.md#use-an-existing-pairing). Help and `check` run offline. Other commands may connect or record receipts. Use them only for authorized work.

Top-level help groups commands by task, files, resources and maintenance. For everyday messaging, begin with `check`, `tasks`, `ask`, `wait`, `query` and `continue-task`; inspect `capabilities` when the backend or supported format is unclear. Generic v2 capability discovery may connect. Command grouping changes only help presentation; existing arguments and JSON output remain unchanged.

| Action | Registered v2 | Linux directory | Linux mailbox | Linux reverse |
| --- | --- | --- | --- | --- |
| Local check | check | check | check | check |
| Capabilities | capabilities (online handshake) | capabilities (local) | capabilities (local) | capabilities (local) |
| Query | status, tasks, query | status, tasks | status | peer-query |
| Submit | ask, continue-task | ask with a registered task | ask with explicit conversation | peer-plan, then peer-send with the plan ID |
| Wait | wait | wait | wait | peer-wait |
| Files | upload, transfer-status, resume-transfer, publish-result, link-artifact, download | plan-transfer, transfer-status, resume-transfer | Same as directory | Separate authorized data channel |

## Walk through one task

This PowerShell walkthrough is for an existing Windows compatibility or generic v2 pairing with structured messages and result publication enabled. Start in the repository root with Python 3.10+. The maintainer supplies a target label, authorized task/result scope and an approved local download parent. Check the command matrix above for other backends. A new checkout alone cannot provision these dependencies.

The notes below are synthetic input, not a recorded live demonstration. Run each step separately and inspect its receipt before proceeding. Enter the registered target when prompted; `demo` below is only a project name. Existing pairings do not use `--state`.

**1. Check the pairing and existing task history.** Use a distinct, stable chat context. If a matching task already exists, query its operation before deciding whether a new instruction is needed.

```powershell
$target = (Read-Host 'Registered target label from your local pairing instructions').Trim()
if ([string]::IsNullOrWhiteSpace($target)) { throw 'A registered target label is required' }
$context = $env:CODEX_THREAD_ID
if ([string]::IsNullOrWhiteSpace($context)) { throw 'Set a stable chat context before proceeding' }
python -I -B bridge.py --target $target check
if ($LASTEXITCODE -ne 0) { throw 'Local pairing check failed' }
python -I -B bridge.py --target $target tasks --context $context --project demo --task notes-review
if ($LASTEXITCODE -ne 0) { throw 'History query failed; do not infer an empty history' }
```

`check` verifies local bindings. A successful history query returns an array; `[]` means no match. Neither result establishes that a remote experiment is permitted or that the agent has completed any work.

**2. Submit one instruction and read its recorded outcome.** Allocate the UUID once and retain it locally along with the target, context, project and task. Do not regenerate it after an error or reconnect.

```powershell
$firstId = [guid]::NewGuid().ToString()
python -I -B bridge.py --target $target ask --context $context --project demo --task notes-review --operation-id $firstId --text 'Summarize these sample notes in one sentence: run A passed; run B needs a configuration check. Use no tools and change no files.'
if ($LASTEXITCODE -ne 0) { throw 'Inspect the error and reconcile firstId before any new submission' }
python -I -B bridge.py --target $target wait --operation-id $firstId --timeout 45
if ($LASTEXITCODE -ne 0) { throw 'Query failed; retain firstId for reconciliation' }
```

A submission receipt may still be `running`. For the successful path, expect `status=agent_completed`, then inspect `task_result.state` and `task_result.summary`. An elapsed wait or a completed agent turn is not itself task success. See [wait interpretation](#interpret-a-wait) and [Windows result readback](#read-task-results-on-windows).

**3. Follow up after the first turn completes.** If creating a new report is within this pairing's authorized scope, send only the additional instruction. The new operation inherits the original conversation and routing.

```powershell
$followId = [guid]::NewGuid().ToString()
python -I -B bridge.py --target $target continue-task --from-operation $firstId --operation-id $followId --text 'Using the prior sample notes, suggest two next steps. Save them as a new report.md in your authorized result directory. Stop if creation is not permitted or the file already exists; do not overwrite anything.'
if ($LASTEXITCODE -ne 0) { throw 'Reconcile followId before any further instruction' }
python -I -B bridge.py --target $target wait --operation-id $followId --timeout 45
if ($LASTEXITCODE -ne 0) { throw 'Query failed; retain followId for reconciliation' }
```

Expect the same `conversation_id` and a different `operation_id` where these fields are exposed. A reported artifact is still `agent_reported`, not a verified local file. If the receiver reports `auth_required`, `input_required` or failure, resolve that outcome before proceeding. Reusing the conversation does not prove model-cache hits or token savings.

**4. Retrieve the authorized report.** After checking the successful reply, set `$resultPath` to its approved relative result path and `$destination` to a new absolute directory beneath an existing allowlisted local parent. A name supplied by an agent is a candidate to review, not permission to fetch an arbitrary path. This step requires the pairing's result-publication capability.

```powershell
$transferId = [guid]::NewGuid().ToString()
python -I -B bridge.py --target $target publish-result --relative-path $resultPath --transfer-id $transferId --operation-id $followId
if ($LASTEXITCODE -ne 0) { throw 'Check the original transfer and operation before proceeding' }
python -I -B bridge.py --target $target transfer-status --transfer-id $transferId
if ($LASTEXITCODE -ne 0) { throw 'Transfer status unavailable; retain transferId' }
```

Confirm `status=verified`, the original transfer ID and the expected files in its manifest. Then download into the reviewed destination:

```powershell
python -I -B bridge.py --target $target download --transfer-id $transferId --destination $destination
if ($LASTEXITCODE -ne 0) { throw 'Inspect the retained destination and original receipt' }
```

Success returns `status=download_verified`, file and byte totals, and saves `transfer-receipt.json` in the destination. The client checks chunk digests, file sizes and complete file hashes. This verifies transfer integrity, not whether the report's conclusions are correct. An interrupted generic download retains its partial directory and will refuse to overwrite it; inspect it before choosing any separately approved new destination.

### Which ID to keep

| Identifier | Purpose | When it changes |
| --- | --- | --- |
| Target | Selects the registered pairing and its records. | Only for a distinct, explicitly chosen route; not for recovery. |
| Context, project, task | Finds a task across local chats. For v2, the pairing and this tuple determine the conversation. | For genuinely different work. In a new chat, search with the original context when continuing existing work. |
| Conversation ID | Keeps the remote dialogue together. | A new conversation; native mailbox callers supply it explicitly. |
| Operation ID | Identifies one instruction and its status. | Every new instruction, including a follow-up. Queries and waits retain it. |
| Transfer ID | Binds a file transfer to its plan and manifest. | New content or a new transfer. Upload resumption retains the original ID. |

To continue from another local chat, use [filtered history](#find-tasks-for-the-current-chat) with the saved original context/project/task. Select and query the appropriate operation, then use `continue-task --from-operation` for the next instruction. Native mailbox `request_id` values follow the backend-specific rule below; do not substitute the client operation ID.

### Recover after a disconnect

For the walkthrough, use `query --operation-id $followId` or `wait --operation-id $followId --timeout 45` on the same target. Keep `$firstId` instead if that was the interrupted operation. These actions inspect existing work; they do not send another instruction.

| Recorded outcome | Next action |
| --- | --- |
| Wait timed out; task still running | Wait or query the original operation. A timeout does not cancel it. |
| `agent_completed` | Inspect the task state, individual checks and artifacts before continuing. |
| `execution_unknown`, missing receipt or query failure | Preserve the original ID and reconcile the existing records. Do not retry as a new operation or change nodes. |
| Publication reply lost | Query the original transfer ID. Task completion and artifact publication are separate outcomes. |
| Upload paused or disconnected | Query the original transfer and follow the [resume conditions](#track-and-resume-an-upload). |

Recovery establishes the state in the available records. Proving the execution count of an external job additionally requires that job's durable execution evidence.

## Messages

**v2.** Try `ask --context sample --project demo --task summary --task-file examples/task.json`. Use a stable identifier for the current chat in place of `sample`. Continue a finished task with `continue-task --from-operation <original-id> --text <update>`. Each new instruction gets a new operation ID. If the outcome is uncertain, use `query --operation-id <original-id>` or `wait --operation-id <original-id>`.

**Native Linux.** Use `ask --context <chat> --project <project> --task <task> --text <instruction> --operation-id <new-uuid>`. The directory selects the registered project and task. Check the original directory if the context is unclear or the task is unregistered. Native client output is preserved.

- Directory callers wait on the returned `operation_id`.
- Independent mailboxes also need `--conversation <conversation-uuid>`. Allocate a conversation UUID only for a new task. The mailbox returns a `request_id` distinct from the client deduplication ID. Use `wait --operation-id <request_id>`.

**Reverse delegation.** Use the backend's native contract format with `peer-plan --context <chat> --task-file <native-contract>`. Review the plan before `peer-send --context <chat> --operation-id <plan-id>`. Use the same arguments for `peer-query` and `peer-wait`. Only plans registered through this entry point are accepted. Reconcile historical operations with their original tool. The receiver needs separate permission to claim and execute work.

### Find tasks for the current chat

Windows compatibility and generic v2 clients support any combination of `tasks --context`, `--project` and `--task`. All supplied filters match exactly and are case-sensitive. Filtered results include matching follow-ups and contain only operation IDs and statuses. With no filters the original list is preserved. No match returns `[]`. A failed query exits nonzero. The native Linux directory has no such filters.

```powershell
$target = (Read-Host 'Registered target label from your local pairing instructions').Trim()
if ([string]::IsNullOrWhiteSpace($target)) { throw 'A registered target label is required' }
if ([string]::IsNullOrWhiteSpace($env:CODEX_THREAD_ID)) { throw 'A distinct chat ID is required' }
$json = python -I -B bridge.py --target $target tasks --context $env:CODEX_THREAD_ID --project demo --task report
if ($LASTEXITCODE -ne 0) { throw 'Task history query failed' }
$rows = ($json -join "`n") | ConvertFrom-Json -NoEnumerate
$rows | Select-Object operation_id, status
```

Iterate over the top-level array `$rows` directly. If several operations match, check their IDs before continuing. The last row may belong to a different instruction.

### Interpret a wait

Generic v2 and Windows compatibility clients add a `wait` object alongside the original status. Exit code 0 means the query succeeded. Here the wait expired while the latest known state was still `running`.

```json
{
  "status": "running",
  "wait": {
    "timed_out": true,
    "waited_seconds": 45.002,
    "terminal": false,
    "source": "broker",
    "connected": true,
    "event_advanced": false,
    "progress": "unknown"
  }
}
```

- `source=broker` uses the broker's monotonic clock. `connected` reflects the connection at return. `event_advanced` compares the operation sequence at the beginning and end of this wait. Unknown observations are `null`. A heartbeat alone gives no evidence of task progress.
- With older brokers, `source=client_elapsed` may include startup time. For a nonterminal operation, `timed_out` is true if the client exhausted its budget and null if undetermined. The original `at` and `seq` fields remain unchanged. Native directory, mailbox and reverse clients retain their formats.
- `terminal=true` ends this wait. For `agent_completed`, inspect the task and artifacts separately. For `execution_unknown`, retain the original ID and reconcile. A timeout never cancels, changes or resubmits a task.

### Read task results on Windows

If an observer is registered, add `--checks config,shard` to a new text task and `--observe-progress` to a wait on the original ID. Inspect `wait.terminal`, `task_result.state`, `check_result.incomplete` and `task_result.checks`. See [legacy checks and progress](observation.md#checks-and-progress-on-legacy-pairings).

This offline PowerShell 7 example reads the turn status, extracts `task_result.state` and `task_result.summary`, and cross-checks `task_state`. Only legacy receipts without a structured result fall back to parsing `answer`. Keep the original reply for plain text, malformed records or conflicting states.

```powershell
function Read-BridgeTaskReceipt($Receipt) {
    $result = $Receipt.task_result
    $candidates = @()
    $state = 'unclassified'
    $summary = $null
    if ($Receipt.status -eq 'agent_completed') {
        $legacy = $null -eq $result
        if ($legacy -and $Receipt.answer -is [string]) {
            try { $result = $Receipt.answer | ConvertFrom-Json -NoEnumerate -ErrorAction Stop }
            catch { $result = $null }
        }
        $paths = $result.artifact_candidates
        if ($legacy) { $paths = $result.artifactPaths }
        if ($result -is [pscustomobject] -and $result.state -is [string] -and
            $result.state -cin 'completed','input_required','auth_required','failed','rejected' -and
            ($null -eq $Receipt.task_state -or $Receipt.task_state -ceq $result.state) -and
            $result.summary -is [string] -and $paths -is [array] -and
            @($paths | Where-Object { $_ -isnot [string] }).Count -eq 0) {
            $state = $result.state
            $summary = $result.summary
            $candidates = $paths
        }
    }
    [pscustomobject]@{
        Turn = $Receipt.status
        State = $state
        Summary = $summary
        Candidates = $candidates
        VerifiedFiles = @()
        OriginalAnswer = $Receipt.answer
    }
}
$examples = @(
    '{"status":"agent_completed","task_state":"completed","task_result":{"state":"completed","summary":"Report created","artifact_candidates":["demo.txt"],"evidence":"agent_reported","verified":false}}'
    '{"status":"agent_completed","answer":"{\"state\":\"input_required\",\"summary\":\"Specify a dataset\",\"artifactPaths\":[]}"}'
    '{"status":"agent_completed","answer":"Plain text reply"}'
)
$examples | ForEach-Object { Read-BridgeTaskReceipt ($_ | ConvertFrom-Json) } |
    Select-Object Turn, State, Summary, Candidates, VerifiedFiles
```

All three turns returned. Their task states are `completed`, `input_required` and `unclassified`. For live use, pass parsed JSON from a successful `wait`. Keep private replies local. `evidence=agent_reported` and `verified=false` identify reported candidates. Populate `VerifiedFiles` only from independently verified transfer receipts. The function neither downloads files nor resubmits work.

### Read error receipts

The CLI retains `error` and adds `code`, `stage`, `submission_state` and `next_action`. A local binding access failure may return `permission_denied`, `local_binding`, `not_submitted` and `check_local_access`. An older client reporting only `PermissionError` leaves the stage unknown.

| Stage | What to inspect |
| --- | --- |
| `local_binding`, `local_input` | Local binding and input files |
| `adapter_start`, `broker_ipc` | Adapter startup, broker and local IPC |
| `transport`, `remote_policy` | Transport outcome or an explicit remote policy rejection |
| `unknown` | Evidence is incomplete. Avoid guessing permissions or changing channels. |

`submission_state` applies to this invocation. Read-only calls report `not_submitted` and leave earlier operations intact. Reconcile `unknown` or `submitted` using the original ID. IDs are included only when supported by records or explicit valid receipts. Adapter diagnostics filter unknown text and never escalate privileges, open another agent conversation or resend work.

Check GPU observation separately with offline [gpu-preflight](gpu-runtime.md#discover-observation-capabilities).

## Files

Use `upload --source <approved-path>` for v2 and `download --transfer-id <id> --destination <new-directory>` for a verified result. For Linux incremental transfers, run `plan-transfer --source <absolute-directory> --label <name>`. Review the source and plan, then explicitly start or continue once with `resume-transfer --transfer-id <original-32-hex-id>`. Check local status with `transfer-status --transfer-id <id>` and add `--remote` for the native receiver. Native and v2 transfer IDs are incompatible.

Existing pairings use the deployed `bridge.py` without `--state`. The installed `agent-bridge` command requires an absolute `--state` pointing to a separately provisioned generic v2 runtime. Keep legacy live state with its original client.

### Track and resume an upload

Windows pairings and generic v2 support `--progress` for upload, resume and remote status. Windows checks the pinned client, target and data identity, then uses the project's v2 implementation and original ledger. Without this flag Windows retains its compatibility client. Native Linux incremental transfers do not support this flag.

~~~powershell
python -I -B $bridge --target $target upload --source $approvedSource --transfer-id $id --progress
~~~

Save a separate canonical UUID for each target. Intermediate JSON lines go to stderr at most once per second on phase changes or acknowledgments. Final stdout contains one JSON object. Use `--pause-after-chunks 2` only in isolated tests. On failure or timeout query the original ID and compare the manifest.

~~~powershell
python -I -B $bridge --target $target transfer-status --transfer-id $id --progress
~~~

Run `resume-transfer --transfer-id $id --progress` only after a `receiving` response, matching manifest, unchanged source and confirmed sender exit. A verified transfer needs no resume. Progress queries require the original upload plan. Use the original status command for other sources.

| Field | Meaning |
| --- | --- |
| `progress.sent_bytes` | Payload handed to the local pipe in this attempt |
| `confirmed_bytes` / `new_confirmed_bytes` | Remote total across the manifest / newly acknowledged chunks in bytes |
| `cached`, `stale`, `confirmed_at`, `age_seconds` | Last confirmation and freshness. Check exit status and stderr on failure. |
| `seconds` | Planning, connection, manifest handshake, source checks, transfer with acknowledgments, commit, status and receipt |
| `elapsed_seconds` / `effective_Bps` | Total attempt time / newly confirmed bytes divided by transfer and acknowledgment time |
| `checkpoint_gap_seconds` | Time between checkpoints, including human delays |

Wait for the final `verified` readback even after all bytes are acknowledged. The local progress log stops appending at 512 KiB per ID. Resume always checks remote offsets again. Older receivers cannot measure readback or disconnect duration separately, so both values are null.

## Check a Python environment

For an approved Windows pairing use the target and batch from the local acceptance record.

~~~powershell
python -I -B $bridge --target $target env-preflight --batch $batch --interpreter system
python -I -B $bridge --target $target env-preflight --batch $batch --interpreter empty --details
~~~

The read-only probe examines system Python or the verified empty environment in the batch. It checks four pinned packages for Linux Python 3.10+ against the [Doc-to-LoRA lockfile](https://github.com/SakanaAI/doc-to-lora/blob/baa85db4d5df9b29d618af432d6ebf28b3ad5a29/uv.lock). Differences appear by default. Review `unknown` manually. Metadata alone cannot establish inference readiness. The empty-environment check refuses an environment containing installed packages.

`creation` separates workspace creation, symlinks, `venv` and `ensurepip`. A discoverable module may still fail at runtime. Unregistered permissions remain unknown. Check for partial directories before requesting separately authorized maintenance. The probe never creates, repairs or cleans environments.

## Windows maintenance connections

Two reviewed routes sharing an entry point can opt into a local handshake lock. Normal calls need no extra flag. The lock is released at the ready signal. Before sending a read-only request, the client can back off and reconnect once for MaxStartups, early handshake closure or proxy forwarding failure. Writes get independent connections. Reconcile uncertain outcomes by original ID.

One CLI invocation can reuse a read-only SSH session for the same target, container binding, program digest and budget mode. Each read independently checks the container. Reuse stops at 16 reads, 8 seconds idle or 60 seconds of age. Sessions close at CLI exit. Message brokers and file channels keep their original behavior.

Add `--verify-reuse` to a registered environment check to read twice. Compare `attempts`, `reused`, `gate_ms`, `handshake_ms` and `request_ms` under `first_transport` and `transport`. For MaxStartups, `failure_hop` can identify a direct connection, gateway, destination or unknown hop. Total query time includes queuing. A locally established pre-send timestamp may exclude handshake delay from sample age. Waiting for peers still counts.

Place `--ssh-mode original` before a maintenance subcommand for a one-call fallback. Operators can use `--ssh-mode trial` on reviewed routes. A failed preflight grants no execution rights or evidence of availability. Changing routes must never duplicate a submission.

## Endpoints and port conflicts

Labels select registered local pairings. Never infer endpoints from messages or working directories. The client needs no fixed application port. Prefer SSH standard streams and local IPC.

For TCP receivers, keep ports in private service and route configurations. Assign distinct endpoints per user or instance. Check ownership before startup. On conflict, preserve the listener and report it. Never seize a port, terminate another process or silently switch endpoints. A port change requires coordinated receiver, client, authentication and rollback updates followed by full verification.
