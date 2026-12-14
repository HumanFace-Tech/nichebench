# Minimal test-only cage image for the public runtime E2E fixture.
#
# This is NOT an agent image: it only provides an `opencode` executable that
# behaves like the scripted agent of the fixture (see opencode-shim.sh).  The
# real DDEV/Drush/Drupal stack runs on the host, so the image needs nothing but
# a POSIX shell.
#
# Build (from the repository root):
#
#   docker build -t nichebench/runtime-e2e-shim:1.0 \
#       tests/fixtures/runtime_e2e/agent
#
# The tag must contain a repository separator and an explicit tag: the runtime
# host preflight rejects unpinned or floating image references.

FROM alpine:3.20

# The cage runs the container as --user 1000:1000; give that id a real entry.
RUN addgroup -S -g 1000 opencode \
    && adduser -S -u 1000 -G opencode opencode

COPY opencode-shim.sh /usr/local/bin/opencode
RUN chmod 0755 /usr/local/bin/opencode

USER 1000:1000
WORKDIR /workspace
