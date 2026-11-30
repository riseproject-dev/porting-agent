#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
# The non-expired artifacts of this repository with the name $1, newest first,
# one line each: `<run id> <artifact id> <expires_at>`. One paginated listing
# of the repository (at most 5 pages of 100) replaces a listing per run.
# Needs GH_TOKEN and GITHUB_REPOSITORY.
set -eu
name=${1:?artifact name}
page=1
while [ "$page" -le 5 ]; do
    body=$(gh api "/repos/$GITHUB_REPOSITORY/actions/artifacts?name=$name&per_page=100&page=$page")
    printf '%s' "$body" | jq -r '.artifacts[] | select(.expired | not) | "\(.workflow_run.id) \(.id) \(.expires_at // "")"'
    [ "$(printf '%s' "$body" | jq '.artifacts | length')" -eq 100 ] || break
    page=$((page + 1))
done
