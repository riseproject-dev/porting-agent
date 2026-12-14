#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
#
# Install the pinned gh-aw v1.4.12 CLI binary into DIR and print its path.
# The SHA-256 is pinned here (from the release's checksums.txt) rather than
# read from the release at run time.
#   scripts/install_gh_aw.sh DIR      (needs GH_TOKEN for gh release download)
set -eu
dir=${1:?install directory}
version=v1.4.12
case "$(uname -m)" in
    x86_64) asset=linux-amd64; sha=ee0faf3a7b04fa4d2ec8f07c51d29fbb062a24f25e33589c509fb6dc61da16df ;;
    aarch64) asset=linux-arm64; sha=3c471daa1568bd01eed133eecaf56434d7dd42799c12c573a028e6246dcba332 ;;
    *) echo "unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac
mkdir -p "$dir"
gh release download "$version" -R github/gh-aw -p "$asset" -D "$dir" --clobber >&2
echo "$sha  $dir/$asset" | sha256sum -c - >&2
chmod +x "$dir/$asset"
mv "$dir/$asset" "$dir/gh-aw"
"$dir/gh-aw" version | grep -q "$version" || { echo "unexpected gh-aw version" >&2; exit 1; }
echo "$dir/gh-aw"
