# Codex × GPT Review Loop — MVP Reset Plan v1

**Decision date:** 2026-09-08
**Status:** Adopted
**Owner:** User / project owner
**Primary project root:** `<PROJECT_ROOT>`

## 1. Executive decision

The former high-assurance lineage is frozen immediately. The following task
families must not be continued, resumed, repaired, retried, or used as the
active delivery path:

- `PHASE3-R2-P0-R5R9-CLEAN-SA-*`
- `CLEAN-SA-IMPL-P0-R1-IR-DR1`
- subsequent finalizer forensics, disposition recovery, authorization
  packages, Stage M, Stage A, and source adjudication

Existing implementation candidates, review evidence, forensic evidence, ZIP
files, MANIFEST files, and canonical instructions remain read-only research and
audit history. They are neither modified nor imported into this MVP. The DR1
disposition-recovery instruction is superseded and must not be executed.

## 2. MVP objective

Deliver a practical internal alpha for this bounded workflow:

```text
Task
  → Implementer writes code
  → Local checks run
  → GPT reviewer reviews the current diff and test evidence
  → Implementer fixes blocking findings
  → Repeat at most twice
  → Human approval for risky actions
  → Complete or stop as BLOCKED
```

The MVP minimizes context growth, retains sufficient operational evidence, and
pauses before credentials, production access, destructive actions, deployment,
push, or merge require human approval.

## 3. Included and excluded scope

Included in the alpha:

1. A local CLI orchestrator and per-project configuration.
2. One implementer and one reviewer adapter.
3. Local lint, typecheck, and test command execution.
4. At most two automated implementation/review iterations.
5. Human approval checkpoints, pause, and resume.
6. Lightweight event and result logging.
7. Manual-review fallback when an external adapter is unavailable.
8. Multi-project support through configuration, followed later by a simple
   queue with optional `not_before` scheduling.

Excluded from the MVP:

- Stage M/A and source-adjudication verdict infrastructure;
- evidence ZIP/MANIFEST generation and repository-wide attestations;
- reviewer-of-reviewer loops, failure-specific forensics, and finalizers;
- automatic production, Git push/merge/release, or deployment;
- dynamic model routing, a full GUI, distributed workers, and continuous
  background monitoring.

Implementation starts with the Python 3.9 standard library. Dependencies may
be added only when they materially reduce code and receive explicit approval.

## 4. State machine

```text
CREATED
  → PRECHECK
  → IMPLEMENTING
  → TESTING
  → REVIEWING
  → APPROVED
     or
  → FIXING → TESTING → REVIEWING
     or
  → WAITING_FOR_HUMAN
     or
  → BLOCKED
     or
  → FAILED
```

Rules:

- maximum implementation/review iterations: 2;
- no hidden retry;
- at most one explicitly recorded retry for a clearly transient adapter
  failure in a later milestone;
- `CHANGES_REQUIRED` is a normal review result;
- a correction request at iteration 2 ends as `BLOCKED`;
- resume loads stored state and never rebuilds the complete prompt history.

## 5. Context-minimization contract

Each iteration may send only the original task, current project policy, current
diff/change bundle, current test summary, unresolved findings from the
immediately preceding review, and a short state summary. Complete conversation
history, resolved reviews, historical evidence packages, and unrelated
unchanged source files are excluded.

## 6. Reviewer contract

```json
{
  "verdict": "APPROVE | CHANGES_REQUIRED | HUMAN_APPROVAL_REQUIRED | BLOCKED",
  "summary": "string",
  "findings": [
    {
      "id": "R-001",
      "severity": "BLOCKER | HIGH | MEDIUM | LOW",
      "path": "relative/path",
      "line": 0,
      "title": "string",
      "evidence": "string",
      "required_fix": "string"
    }
  ],
  "recommended_profile": {
    "model": "string",
    "reasoning": "string",
    "reason": "string"
  }
}
```

Only `BLOCKER` and `HIGH` findings prevent approval by default; project policy
may be stricter.

## 7. Human approval boundaries

The orchestrator stops in `WAITING_FOR_HUMAN` before credential access, enabling
network, package installation, destructive operations outside run-owned
temporary space, production database work, Git writes, deployment/release,
unapproved Docker execution, writes outside the configured project root,
security-policy changes, or exceeding the iteration budget.

An approval record is a small JSON document bound to run ID, gate ID, action,
and timestamp. It does not require a ZIP, MANIFEST, or independent review.

## 8. Lightweight evidence model

```text
runs/<run_id>/
├── state.json
├── events.jsonl
├── task.md
├── policy-snapshot.json
├── baseline.json
├── iteration-001/
│   ├── change-summary.json
│   ├── diff.patch
│   ├── checks.json
│   ├── implementer.stdout.log
│   ├── implementer.stderr.log
│   └── review.json
├── approvals/
└── final-summary.md
```

Required durability is atomic replacement of `state.json`, append-only
`events.jsonl`, retained process stdout/stderr, exact command/cwd/exit/timeout/
duration results, and secret redaction before persistence. Per-run ZIPs are not
required.

## 9. Milestones

- **M0 — Freeze and bootstrap (0.5 day):** record this decision; add the fresh
  repository skeleton, schemas, interfaces, mock contract tests, and no old
  Stage M/A code.
- **M1 — Mock end-to-end loop (1 day):** harden the mock implementation/review
  workflow and correction-cycle behavior.
- **M2 — Real local adapters (1–2 days):** discover local CLI syntax, add
  configurable adapters/checks, and manual handoff.
- **M3 — Human gates and resume (1 day):** complete operator approval/resume and
  confirm secrets are not persisted.
- **M4 — First project pilot (1 day):** run one low-risk, non-production task.
- **M5 — Multi-project and scheduled start (1–2 days, after M4):** add registry,
  queue, and `not_before` with a simple local launcher.

Target to internal alpha is 4–6 working days; scheduling plus a second project
is 6–8 working days. These are management targets, not guarantees.

## 10. Hard stops and definition of done

The MVP must not create a new Stage M/A lineage, canonical-instruction lineage
per failure, reviewer-forensics task, disposition-recovery task, more than ten
persistent files per iteration, more than two correction cycles, more than one
infrastructure retry, or an unneeded new security subsystem.

The internal alpha is done only when a real non-production task completes
end-to-end within the configured root; checks and delta-focused review evidence
are retained; blocking findings return to the implementer; terminal state is
`APPROVED`, `BLOCKED`, or `WAITING_FOR_HUMAN`; resume avoids replay; secrets are
absent from evidence; approval protects Git, deployment, production, and
credential actions; and `final-summary.md` is sufficient for the operator.

M0 does not start M1 automatically.
