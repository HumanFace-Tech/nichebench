# Public runtime E2E fixture

This fixture uses a minimal Drupal project, a scripted `opencode` executable,
and a fixed judge response. It contains no runtime-pack files, generated site,
database dump, or model credentials.

- `runtime_e2e_change` appends one line to `fixture_note.txt`. The checks verify
  the line, Drupal bootstrap, and allowed paths.
- `runtime_e2e_block` writes `e2e_ready_marker` to the cage output island, then
  waits for a signal. It never needs a judge response.

`prepare_source_repo.sh <task-id> <new-directory>` copies the selected manifest
and check spec into a throwaway Git repository with the declared task branch.
The harness clones that repository rather than the NicheBench source tree.

The fixture uses `db_snapshot` without a snapshot. The normal DDEV startup
creates an empty database, and a post-setup Drush command installs Drupal's
minimal profile. This avoids shipping a database dump or config export.
Composer resolves supported major versions at setup, with security checks
enabled. The first run may need to download packages and container images.

The test cage does not need DDEV inside it: the agent changes a tracked text
file, while the harness runs real DDEV and Drush on the host. See the
[opt-in test guide](../../../docs/runtime/runtime-public-e2e.md).
