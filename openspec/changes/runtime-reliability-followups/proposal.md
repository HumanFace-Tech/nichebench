## Why

The parallel runtime release did not include interruption handling. Runtime scores also lack an evaluator identity, and public CI cannot exercise the full Drupal lifecycle without a synthetic fixture.

## What changes

Ship cooperative cancellation first. Then make runtime evaluations traceable and validate one behavioral gate. Finally add an opt-in, provider-free lifecycle test.

## Capabilities

### New capabilities

- `runtime-reliability-followups`: Cooperative cancellation, evaluation provenance, and a public synthetic lifecycle test.

### Modified capabilities

None.

## Impact

Runtime execution, result reporting, task-pack gate definitions, tests, and release notes. Do not publish private task material or include the supervised-worker prototype.
