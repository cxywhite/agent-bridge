# Documentation

[Start here](getting-started.md) · [Commands](usage.md) · [Current evidence](project-status.md) · [Repository](../README.md)

Choose a path by what you need to accomplish. Everyday use does not require reading the maintenance or design studies.

## Use

| Goal | Guide |
| --- | --- |
| Explore offline, use an existing pairing or assess a new deployment | [Getting started](getting-started.md) |
| Delegate, continue, recover and retrieve a result | [One complete task](usage.md#walk-through-one-task) |
| Find work from another chat | [Task history](usage.md#find-tasks-for-the-current-chat) and [ID guide](usage.md#which-id-to-keep) |
| Understand a reply or timeout | [Wait semantics](usage.md#interpret-a-wait) and [Windows result readback](usage.md#read-task-results-on-windows) |
| Observe capacity and plan experiments | [GPU command guide](gpu.md) and [local queue](gpu-queue.md) |
| Know what a result proves | [Evidence map](project-status.md#capability-map) |

## Operate

| Goal | Guide |
| --- | --- |
| Select an existing integration path | [Architecture and compatibility](architecture.md#choose-an-execution-path) |
| Understand who records each stage | [Task lifecycle and record ownership](architecture.md#task-lifecycle-and-record-ownership) |
| Inspect node resources and model metadata | [Read-only observation](observation.md) |
| Run the bounded registered Ouro handler | [Worker prerequisites and limits](gpu-worker.md) |
| Upgrade one route while preserving recovery | [Release and rollback guide](release.md) |
| Reconcile outcomes and account for test artifacts | [Completion evidence](gpu-worker.md#reconcile-delivery) and [test closeout](../CONTRIBUTING.md#close-out-remote-tests) |
| Review trust and publication boundaries | [Security](../SECURITY.md) |

## Develop

Start with [contribution guidance](../CONTRIBUTING.md#develop-and-test), the [architecture](architecture.md) and the existing offline entry point, `python -I -B tests/run.py`. Public releases use an exact file allowlist; private deployment records stay local.

For changes to the execution path, read [planning and permits](gpu-planning.md), [runtime responsibilities](gpu-runtime.md) and [completion evidence](gpu-worker.md#reconcile-delivery). Existing integrations may still use the [CPU pilot](gpu-execution.md), [live pool](gpu-live.md) or [legacy delegation](gpu.md). Their records and protocols remain compatible; these are not interchangeable execution backends.

## Research

The [scheduler design study](scheduler-design.md) records alternatives, references and proposed mechanisms. It is not an implementation checklist or a report that every proposal has shipped.

Read the [verification scope](gpu-worker.md#verification-scope) before interpreting inference or storage results. Offline fixtures and a custom Ouro forward check do not establish native vLLM/SGLang behavior, SSD performance or end-to-end token savings. Versioned outcomes belong in evidence records, with inputs, costs and unresolved limitations.
