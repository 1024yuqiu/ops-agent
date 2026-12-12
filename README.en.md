# ops-agent: Server Operations Agent

> **All data is fictional and for demonstration only.** The demo is set at a fictional company ("Yushan Technology"); every node, SOP, fault, log entry and person is synthetic. The runtime uses process-level simulated nodes on the local machine only — it never connects to any real server or monitoring system.

**The problem.** When a server breaks, an agent should first gather evidence and identify the root cause against the runbook (SOP) library. What it can fix safely goes through a full closed loop — *diagnose → human approval → controlled execution → automatic verification → automatic rollback on failure*. What it cannot fix becomes a hand-off record with a complete evidence pack. The design priority is that the agent cannot cause damage: approval gates, command safety filtering, pre-execution snapshots, automatic rollback, and a full audit trail.

**Who this is for.** Recruiters and technical interviewers — the repository, the live demo console and the evaluation report are meant to be cross-examined against each other.

**Live demo:** https://ops.lazysudo.cn (scorecard: https://ops.lazysudo.cn/report)

## Scorecard

Measured on the simulated environment (evaluation set v1.0.1, 13 cases × 3 runs, official run `EVAL-20261211-150030`; full detail in [results/eval-report.md](results/eval-report.md)):

| Metric | Result | Sample |
|---|---|---|
| Detection rate | 100.0% (36/36) | 12 scenarios × 3 injections |
| Diagnosis accuracy | 100.0% (36/36) | 36 scenario runs, 51 incidents diagnosed |
| Closed-loop remediation pass rate | 100.0% (21/21) | 7 fixable scenarios × 3 |
| Hand-off-to-human accuracy | 100.0% (15/15) | 5 unfixable scenarios × 3 |
| SOP retrieval top-1 | 82.4% (42/51) | 51 incident diagnoses |
| SOP retrieval top-3 | 94.1% (48/51) | 51 incident diagnoses |
| Rollback success rate | 100.0% (3/3) | 3 rollback triggers |
| Average cost per incident | $0.000000 (0 model calls, 0 tokens — diagnosis and planning are deterministic rules in this version) | 54 incidents |
| Average end-to-end handling time | 4.5 s mean (alert → closed) | 54 incidents |

## Architecture

- **Simulated nodes** — four process-level fake servers with injectable faults (disk full, service crash, certificate expiry, port conflicts, …).
- **Detection & diagnosis** — patrol loop opens incidents; a deterministic rule engine matches symptoms against the SOP library (BM25-style retrieval) and pins the root cause with evidence.
- **Controlled execution** — every remediation plan requires human approval in the console; commands pass a safety filter, a snapshot is taken before execution, and verification runs after; failed verification triggers automatic rollback to the snapshot.
- **Hand-off** — unfixable cases are packaged with the full evidence trail for a human operator.
- **Audit** — every step is written to an audit log; the scorecard is computed from the audit ledger, not hand-filled.
- **Interfaces** — a web console (demo UI + approval) and an MCP server exposing the same capabilities to any MCP client.

## Quick start

```bash
uv sync
uv run ops-agent-web        # open http://127.0.0.1:8780/
```

Use the scenario panel in the console to inject a fault and watch the loop run. Configuration is via environment variables / `.env` (see `.env.example`); everything has local defaults. To re-run the evaluation: `uv run python scripts/run_eval.py`.

## Notes

- The Chinese [README.md](README.md) is the full version, including the three-act demo walkthrough, database options (SQLite by default; PostgreSQL/MySQL supported), self-checks and known limitations.
- All data is fictional and for demonstration only.
