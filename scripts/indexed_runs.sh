#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
# The runs behind an artifact index, with the properties that decide whether
# a receipt of the run can be trusted, read from the run itself and not from
# a filtered run listing, which lags behind the state of a run by minutes.
# Reads the lines of `scripts/artifact_index.sh` (`<run> <artifact id>
# <expires_at>`) on stdin and writes one line for each run of this
# repository, newest artifact first and one per run:
#   <run> <artifact id> <expires_at or -> <path> <status> <branch> <event> <title>
# `--skip FILE` leaves out the runs that FILE lists (one id per line). At
# most $MAX_RUN_READS (20) runs are read, one `GET /actions/runs/{id}` each;
# a run that cannot be read is named on stderr and makes the exit status 1
# after the others are written. A run of another repository (or of a fork
# that is gone) is left out. Needs GH_TOKEN and GITHUB_REPOSITORY.
set -eu
skip=
if [ "${1:-}" = --skip ]; then
    skip=${2:?skip file}
fi
limit=${MAX_RUN_READS:-20}
reads=0
failed=0
list=$(mktemp)
trap 'rm -f "$list"' EXIT
sort -k2,2nr | awk '!seen[$1]++' > "$list"
while read -r run id expires; do
    [ -n "$run" ] || continue
    if [ -n "$skip" ] && grep -qx "$run" "$skip"; then
        continue
    fi
    [ "$reads" -lt "$limit" ] || break
    reads=$((reads + 1))
    if ! body=$(gh api "/repos/$GITHUB_REPOSITORY/actions/runs/$run"); then
        echo "run $run could not be read" >&2
        failed=1
        continue
    fi
    printf '%s' "$body" | jq -r --arg repo "$GITHUB_REPOSITORY" --arg run "$run" --arg id "$id" --arg expires "${expires:--}" '
        select((.id | tostring) == $run
               and .repository.full_name == $repo
               and .head_repository.full_name == $repo)
        | "\($run) \($id) \($expires) \(.path) \(.status) \(.head_branch // "-") \(.event) \((.display_title // "") | gsub("[\r\n]"; " "))"' \
        || { echo "run $run could not be decoded" >&2; failed=1; }
done < "$list"
exit "$failed"
