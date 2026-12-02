# ADR-0001: Pluggable three-tier SAS scoring adapter

## Status
Accepted — Phase 0

## Context

SAS Viya for Learners restricts binary CAS port 5570 and
`client_credentials` app registration. Production Viya deployments allow
both, but per-request REST scoring cannot meet sub-second latency.

## Decision

Implement a `ScoringAdapter` protocol with three implementations:

- **mock** — deterministic simulator for dev/CI.
- **onnx** — Tier A hot path: ONNX artifacts exported from SAS Model
  Manager scored in-process via ONNX Runtime (<50 ms).
- **viya_rest** — Tier B live path: CAS REST actions over
  `cas-shared-default-http` with interactive user Bearer token.

SAS Viya remains the authoritative model factory, lineage tracker, and
governance plane regardless of which adapter serves a given request.

## Consequences

- Local dev and CI require zero SAS licenses.
- Production hot path never depends on Viya availability; Viya REST is
  used for lifecycle/governance and cold-path rescoring.
- Model export pipeline (Model Manager → ONNX) becomes a Phase-2
  deliverable with artifact-hash verification.
