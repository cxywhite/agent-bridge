# Security boundaries

## Pairings and state

Trusted operators must control the private route table and the runtime directories it references. Existing clients and receivers enforce permissions, connection policy and path allowlists. Never discover executables from a message or the working directory.

Keep live routes, credentials, personal paths, conversations, messages, audit records, deployment snapshots and test fixtures out of source releases. Use a private runtime directory. The generic Linux client requires exclusive access by the current user.

## Delivery and recovery

Messages and files use separate channels. Verify file receipts independently of the agent's report. If an outcome is unknown, stop new submissions and reconcile the original ID on the same backend. Operations cannot continue across backends.

Preserve previous versions and all new events during upgrades and rollbacks. Only one broker may write to a given state directory. Investigate digest changes before proceeding. Never refresh bindings automatically.

Keep sensitive security reports off public issue trackers. Contact the maintainer privately and omit credentials and raw logs.
