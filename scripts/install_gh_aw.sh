#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
#
# Install the pinned gh-aw v1.5.4 CLI binary into DIR and print its path.
# The SHA-256 is pinned here (from the release's checksums.txt) rather than
# read from the release at run time.
#   scripts/install_gh_aw.sh DIR      (needs GH_TOKEN for gh release download)
set -eu
dir=${1:?install directory}
version=v1.5.4
case "$(uname -m)" in
    x86_64) asset=linux-amd64; sha=e0369bd5b085cb4b12b51a24746341bd7f231335119556cfe90c8e4441182fdc ;;
    aarch64) asset=linux-arm64; sha=bdb57e5e05a46d6ca5a158b9ebbd0816eced13ce8a418804fc0876b0ca6d22a4 ;;
    *) echo "unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac
mkdir -p "$dir"
gh release download "$version" -R github/gh-aw -p "$asset" -D "$dir" --clobber >&2
echo "$sha  $dir/$asset" | sha256sum -c - >&2
chmod +x "$dir/$asset"
mv "$dir/$asset" "$dir/gh-aw"
"$dir/gh-aw" version | grep -q "$version" || { echo "unexpected gh-aw version" >&2; exit 1; }
echo "$dir/gh-aw"
