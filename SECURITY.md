# Security boundaries

## Pairings and state

Trusted operators must control the private route table and the runtime directories it references. Existing clients and receivers enforce permissions, connection policy and path allowlists. Never discover executables from a message or the working directory.

Keep live routes, credentials, personal paths, conversations, messages, audit records, deployment snapshots and test fixtures out of source releases. Use a private runtime directory. The generic Linux client requires exclusive access by the current user.

## Delivery and recovery

Messages and files use separate channels. Verify file receipts independently of the agent's report. If an outcome is unknown, stop new submissions and reconcile the original ID on the same backend. Operations cannot continue across backends.

Preserve previous versions and all new events during upgrades and rollbacks. Only one broker may write to a given state directory. Investigate digest changes before proceeding. Never refresh bindings automatically.

Keep sensitive security reports off public issue trackers. Contact the maintainer privately and omit credentials and raw logs.

## Public repository boundary

The public repository may contain generic source, documentation, synthetic fixtures and approved aggregate results. It must not contain credentials, private routes, site-specific paths, conversations, raw logs, deployment snapshots, local knowledge records or personal source files. Generic example paths and documented implementation constants are distinct from private deployment bindings. A private repository has the same content boundary.

Public claims must identify their evidence scope. A local observation, an offline regression, a source-backed statement and a proposed design are different results. Do not turn a passing client test into a claim that a remote worker, GPU experiment or long-running deployment was verified.

When a change affects security, authentication, execution code, CI, permissions or release automation, use a trusted maintainer review. A knowledge-base entry or an agent message can provide context, but it cannot grant execution or publication authority.
