#!/bin/sh

set -eu

task_id="${NB_TASK_ID:-unknown}"
output_island="${NB_ISLAND_OUTPUT_TRACE:-}"
workspace="${PWD}"

case "$task_id" in
    runtime_e2e_block)
        trap 'printf "nichebench-runtime-e2e: interrupted\n"; exit 143' INT TERM
        if [ -n "$output_island" ]; then
            printf 'ready\n' > "${output_island}/e2e_ready_marker"
        fi
        printf 'nichebench-runtime-e2e: task %s is ready and blocking\n' "$task_id"
        while : ; do
            sleep 1 &
            wait $! || true
        done
        ;;
    runtime_e2e_change)
        printf 'nichebench-runtime-e2e-marker: applied by %s\n' "$task_id" >> "${workspace}/fixture_note.txt"
        printf 'nichebench-runtime-e2e: appended the marker line to fixture_note.txt\n'
        ;;
    *)
        printf 'Unknown runtime E2E task ID: %s\n' "$task_id" >&2
        exit 2
        ;;
esac
