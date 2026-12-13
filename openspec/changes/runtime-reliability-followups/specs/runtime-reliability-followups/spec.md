## ADDED Requirements

### Requirement: Cooperative cancellation

The CLI SHALL preserve completed results and attempt task-owned cleanup after SIGINT or SIGTERM, without scoring cancelled work or promising bounded exit.

#### Scenario: An active runtime run is interrupted

- **WHEN** an active runtime run receives SIGINT or SIGTERM
- **THEN** the CLI attempts to clean up its own resources and preserves completed results without duplicates
- **AND** unrelated projects remain untouched

### Requirement: Auditable runtime evaluation

Every result SHALL record evaluator revision and the effective check hash. Reports SHALL distinguish command observations. Stalls SHALL be attributed to infrastructure only with positive evidence.

#### Scenario: A behavioral gate verifies both outcomes

- **WHEN** an authenticated user who does not meet the action's prerequisites attempts it
- **THEN** the action is blocked with an actionable explanation
- **AND** an authenticated user who meets the prerequisites and has permission can proceed

### Requirement: Public synthetic lifecycle verification

The repository SHALL provide an opt-in full runtime test with a public synthetic fixture, real Docker and DDEV, and scripted agent and judge responses.

#### Scenario: The synthetic runtime test runs without private data

- **WHEN** the test runs with Docker and DDEV available
- **THEN** it verifies setup, scoring, persistence and teardown without private submodules or paid model calls
- **AND** an interrupted run leaves an unrelated DDEV project untouched
