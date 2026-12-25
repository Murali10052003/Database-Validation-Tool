# Technical Documentation

Detailed technical documentation for the Database Migration Validation Platform.
The [main README](../README.md) covers the overview, features, deployment and local
installation.

## Contents

| Document | What it covers |
| --- | --- |
| [Capabilities and Support](capabilities-and-support.md) | Supported database engines, adapter identifiers and driver extras |
| [Row Count and LOB Behavior](row-count-and-lob-behavior.md) | How row-count and aggregate checks behave, including LOB columns, and where NULL differences are found |
| [Correctness Hardening](correctness-hardening.md) | Comparison policies, saved progress and remaining limits |
| [Full Data Compare](full-data-compare.md) | Row-by-row comparison: how it works, status meanings, keys without an index, parallel mode, cancel and resume, benchmarks |
| [Reports and Exports](reports-and-exports.md) | Report formats, report view and JSON schema |
| [Architecture](architecture.md) | Layers and design summary |
| [Microsoft Entra ID Authentication](entra-authentication.md) | Entra sign-in and Azure App Registration setup |
| [Web UI](web-ui.md) | Web interface behavior, development and build |
| [Implementation Workflow and Extending to a New Database](implementation-and-extension.md) | Rollout steps and adding a database adapter |

## Other guides

- [Architecture overview](../docs/architecture-overview.md) — layers, design patterns,
  end-to-end row-count trace, extensibility, and a presentation script.
- [Datatype coverage](../documentation/datatype-coverage.md) — certification targets,
  fixtures, unsupported cases, and setup/execution instructions.
- [Comparison policies and remaining limits](../documentation/correctness.md) —
  correctness hardening and its remaining limitations.
- [Reports and run logs](../documentation/reports-and-logs.md) — status
  semantics, data coverage, storage/retention settings, API endpoints, and limits.
- [Desktop persistence and reruns](../documentation/desktop-persistence-and-reruns.md) —
  persistence implementation, import/restore procedures, and scoped rerun behavior.
