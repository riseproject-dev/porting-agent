#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
#
# Install the pinned gh-aw v1.5.6 CLI binary into DIR and print its path.
# The SHA-256 is pinned here (from the release's checksums.txt) rather than
# read from the release at run time.
#   scripts/install_gh_aw.sh DIR      (needs GH_TOKEN for gh release download)
set -eu
dir=${1:?install directory}
version=v1.5.6
case "$(uname -m)" in
    x86_64) asset=linux-amd64; sha=4206106bb8e3e43289a8623f782a89c477c45fd3ab320c1ea59f13fc0fc7a8a6 ;;
    aarch64) asset=linux-arm64; sha=805f483954234c55f446c6a03deaefc09126c5df41f609580c3478e9b2d9c12b ;;
    *) echo "unsupported architecture $(uname -m)" >&2; exit 1 ;;
esac
mkdir -p "$dir"
gh release download "$version" -R github/gh-aw -p "$asset" -D "$dir" --clobber >&2
echo "$sha  $dir/$asset" | sha256sum -c - >&2
chmod +x "$dir/$asset"
mv "$dir/$asset" "$dir/gh-aw"
"$dir/gh-aw" version | grep -q "$version" || { echo "unexpected gh-aw version" >&2; exit 1; }
echo "$dir/gh-aw"
