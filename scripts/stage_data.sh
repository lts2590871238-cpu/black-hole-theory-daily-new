#!/usr/bin/env bash
# Stage only durable state and deletion/update of legacy tracked diagnostics.
# git add with an unmatched pathspec exits 128, including after retention
# removes the final tracked file. Probe the index and untracked files first.
set -euo pipefail

if [[ "${1:-}" == "--recovery-only" ]]; then
    # Failed runs may keep valid cached decisions and pending work, but must
    # not advance the publication checkpoint or delete prior queue entries.
    for path in data/cache/llm data/review_queue ':(glob)data/reports/*.json'; do
        if [[ -n "$(git ls-files -- "$path")" || -n "$(git ls-files --others --exclude-standard -- "$path")" ]]; then
            git add --ignore-removal -- "$path"
        fi
    done
    exit 0
fi

for path in data/papers data/cache/llm data/cache/terminal data/review_queue data/state.json ':(glob)data/reports/*.json'; do
    if [[ -n "$(git ls-files -- "$path")" || -n "$(git ls-files --others --exclude-standard -- "$path")" ]]; then
        git add -A -- "$path"
    fi
done
for path in data/raw data/normalized data/rejected; do
    if [[ -n "$(git ls-files -- "$path")" ]]; then
        git add -u -- "$path"
    fi
done
