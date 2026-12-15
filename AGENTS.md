# Development agent guide

## Scope and authority

This public fork develops an opt-in compressed RAR reader improvement independently of upstream Ratarmount. Start with [the project design and gates](docs/rar-stream-reuse/README.md). Work only on `feature/rar-stream-reuse` unless the owner explicitly approves another ref. Preserve upstream attribution, licence, code conventions and unrelated behavior. Do not merge into `master`, create release tags, publish packages, open upstream issues/PRs or deploy to a live system without explicit owner approval.

## Phase contract

- Only setup/documentation has been authorized at initialization. Each implementation phase requires an explicit owner GO; the plan and acceptance gates are in the project reference.
- Within an approved phase, choose the implementation and tests autonomously, run appropriate isolated checks, resolve ordinary obstacles, and commit a reviewable result. Escalate only blockers that require owner action, material scope/constraint changes or an irreversible operation.
- Close a phase with evidence against its exit gates, actual test outcomes, limitations, and the next proposed phase. Stop before starting that phase. A failed gate does not imply authorization to waive it or broaden scope.
- Maintain bounded resources, byte correctness, safe cancellation, cleanup, and compatibility. Use generated or upstream-authorized fixtures. No production service access, storage changes or real user archives are required for autonomous development.
- This is a public fork. Do not commit credentials, private paths, real archive names/content, internal infrastructure, personal logs or private knowledge-base links. Keep external environment details in their appropriate private operational reference.

## Documentation standard

Documentation is a maintained reference for an unfamiliar agent, not a diary. Optimize accurate independent reuse relative to reading effort; concision is useful only when context remains sufficient.

- Keep current purpose, scope, verified state, baseline revisions, dependencies, exact reproducible commands, decision rationale, constraints, failure modes, tests, recovery, unresolved questions and next safe action at the appropriate level.
- Distinguish observed behavior, inferred mechanisms, proposed design and unverified outcomes. Never claim a test, benchmark, deployment or approval that has not occurred.
- Update the existing canonical reference when its facts change; remove superseded detail only when necessary context and evidence remain discoverable. Retain material evidence and test artifacts when they enable reproduction. No chronological status dumps, redundant prose or speculative templates.
- Keep the upstream README and docs intact; project-specific design belongs beneath `docs/rar-stream-reuse/`. Code and automated tests are authoritative for behavior. Cross-link rather than duplicate extensive technical detail.
- Follow the upstream Python compatibility, lint and testing conventions. Run focused tests before broader checks; report unavailable dependencies or runners, and do not silently substitute synthetic tests for real RAR/FUSE validation.
