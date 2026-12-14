#!/usr/bin/env bash

set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

task_id="${1:-}"
target_dir="${2:-}"

usage() {
    echo "usage: $0 <runtime_e2e_change|runtime_e2e_block> <target_dir>" >&2
}

case "$task_id" in
    runtime_e2e_change | runtime_e2e_block) ;;
    *)
        usage
        exit 2
        ;;
esac

if [ -z "$target_dir" ]; then
    usage
    exit 2
fi

if [ -e "$target_dir" ]; then
    echo "target directory already exists: $target_dir" >&2
    exit 2
fi

mkdir -p "$target_dir"
cp -R "${script_dir}/project/." "$target_dir/"
mkdir -p "${target_dir}/tasks/manifest" "${target_dir}/tasks/checks"
cp "${script_dir}/manifest/${task_id}.yaml" "${target_dir}/tasks/manifest/${task_id}.yaml"
cp "${script_dir}/checks/${task_id}.yaml" "${target_dir}/tasks/checks/${task_id}.yaml"

git -C "$target_dir" init --quiet --initial-branch="task/${task_id}"
git -C "$target_dir" add -- .gitignore composer.json fixture_note.txt web/.gitkeep \
    .ddev/config.yaml "tasks/manifest/${task_id}.yaml" "tasks/checks/${task_id}.yaml"
git -C "$target_dir" \
    -c user.name="NicheBench Fixture" \
    -c user.email="fixture@localhost" \
    commit --quiet -m "Public runtime E2E fixture baseline (${task_id})"

cd "$target_dir" && pwd
