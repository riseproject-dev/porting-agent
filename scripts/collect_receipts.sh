#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
# Collect the trusted receipts of the runs that uploaded the artifact NAME
# into DIR/<run>/ (the unpacked artifact and `artifact-id`), driven by the
# artifact index, which is the authoritative "a receipt exists" signal, and
# not by a filtered run listing, which lags. The run of each indexed artifact
# is confirmed by one direct read (`scripts/indexed_runs.sh`): one of the
# workflow files PATH..., on main, started by workflow_dispatch, of this
# repository. A run that has completed is collected. A run that has not
# completed is added to the in-flight inventory FILE (`--in-flight`, a JSON
# list of `{id, status, title}` that the controller wrote from the listing,
# when it could read it), unless it is listed: whatever the listing said, a
# run with an artifact is seen in flight or as a receipt, never as neither.
# Usage: collect_receipts.sh NAME DIR [--in-flight FILE] PATH...
# Needs GH_TOKEN and GITHUB_REPOSITORY.
set -eu
here=$(dirname "$0")
name=${1:?artifact name}
dir=${2:?receipt directory}
shift 2
flight=
if [ "${1:-}" = --in-flight ]; then
    flight=${2:?in-flight inventory}
    shift 2
fi
mkdir -p "$dir"
if ! index=$("$here/artifact_index.sh" "$name"); then
    echo "$name artifact index unavailable this tick" >&2
    exit 0
fi
found=$(mktemp)
trap 'rm -f "$found"' EXIT
printf '%s\n' "$index" | "$here/indexed_runs.sh" > "$found" \
    || echo "some $name runs could not be read this tick" >&2
while read -r run id _expires path status branch event title; do
    [ -n "$run" ] || continue
    [ "$branch" = main ] && [ "$event" = workflow_dispatch ] || continue
    trusted=
    for expected in "$@"; do
        [ "$path" = "$expected" ] && trusted=1
    done
    [ -n "$trusted" ] || continue
    if [ "$status" != completed ]; then
        if [ -n "$flight" ] && [ -f "$flight" ]; then
            jq --argjson id "$run" --arg status "$status" --arg title "$title" \
                'if any(.[]; .id == $id) then . else . + [{id: $id, status: $status, title: $title}] end' \
                "$flight" > "$flight.tmp" && mv "$flight.tmp" "$flight"
        fi
        continue
    fi
    mkdir -p "$dir/$run"
    gh api "/repos/$GITHUB_REPOSITORY/actions/artifacts/$id/zip" > "$dir/$run/a.zip" \
        && unzip -q -o -j "$dir/$run/a.zip" -d "$dir/$run" \
        || { rm -rf "$dir/$run"; continue; }
    printf '%s' "$id" > "$dir/$run/artifact-id"
done < "$found"
