#!/bin/bash
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
#
# Start the agent's isolated build daemon, before the agent starts.
#
# The daemon is rootless Docker in its own non-privileged container: the
# agent reaches it only through the socket this script publishes under
# /tmp/gh-aw/buildd, never through the runner's daemon. Root in the
# daemon's containers is the runner's uid on the host, so a build writes the
# checkout as the runner user, and an escape lands as that unprivileged user
# inside the sidecar, with none of the job's credentials.
#
# Phase one pulls the reproduction image anonymously in a short-lived
# container on the default bridge and checks it runs as riscv64 under the
# runner's QEMU binfmt. Phase two runs the daemon on the same storage on an
# internal network with no route out; AWF attaches it to its own internal
# network (`--topology-attach porting-buildd`), whose only egress is Squid.
#
#   scripts/build_daemon.sh <checkout to share>
set -euo pipefail

checkout=${1:?checkout to share with the build daemon}
[ -d "$checkout" ] || { echo "no checkout at $checkout" >&2; exit 1; }
checkout=$(realpath "$checkout")

# Docker Hub's official image through Google's pull-through mirror: Docker
# Hub limits anonymous pulls per address, and runners that share one hit it
# (HTTP 429 at auth.docker.io). The digest pins the same content either way.
daemon_image=mirror.gcr.io/library/docker:29.10.2-dind-rootless@sha256:050be9f76fef6484506bdafa3ff56fe4632d37dbc0c6ae961cf85be06a89da1a
reproduction=ghcr.io/riseproject-dev/porting-agent/ubuntu-24.04-riscv
name=porting-buildd
park=porting-buildd-park
park_subnet=172.31.253.0/24
# AWF's fixed Squid address on its internal network `awf-net`
# (src/config/sandbox-network-policy.json of the pinned AWF).
squid=http://172.30.0.10:3128
public=/tmp/gh-aw/buildd
state="$RUNNER_TEMP/buildd"
uid=$(id -u)
gid=$(id -g)
[ "$uid" -ne 0 ] || { echo "the build daemon runs as the runner user, not root" >&2; exit 1; }

# Identity files for the daemon's user: rootlesskit maps its root to this
# uid and needs a name, a home and a subordinate id range for it.
mkdir -p "$state/etc" "$state/home/run" "$public/client"
chmod 0700 "$state/home" "$state/home/run"
docker run --rm --entrypoint cat "$daemon_image" /etc/passwd > "$state/etc/passwd"
docker run --rm --entrypoint cat "$daemon_image" /etc/group > "$state/etc/group"
echo "buildd:x:$uid:$gid::/home/buildd:/bin/sh" >> "$state/etc/passwd"
echo "buildd:x:$gid:" >> "$state/etc/group"
echo "$uid:100000:65536" > "$state/etc/subuid"
echo "$uid:100000:65536" > "$state/etc/subgid"

# Ubuntu restricts unprivileged user namespaces to processes whose AppArmor
# profile allows them (kernel.apparmor_restrict_unprivileged_userns), even
# unconfined ones, and rootlesskit needs one. The daemon's container runs
# under a profile of its own, unconfined like Docker's `apparmor=unconfined`
# but allowed `userns`: the restriction stays on for every other process of
# the runner. A host without AppArmor has no such restriction.
if [ -d /sys/kernel/security/apparmor ]; then
  sudo apparmor_parser --replace <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>

profile porting-buildd flags=(unconfined) {
  userns,
}
PROFILE
  apparmor=porting-buildd
else
  apparmor=unconfined
fi

# start <container> <network> [extra docker run arguments...]
start() {
  local container=$1 network=$2 hosts=(--host=unix:///home/buildd/run/docker.sock)
  shift 2
  [ "$container" != "$name" ] || hosts+=(--host=unix:///buildd/docker.sock)
  docker run -d --name "$container" --network "$network" --user "$uid:$gid" \
    --security-opt seccomp=unconfined --security-opt apparmor="$apparmor" \
    --security-opt systempaths=unconfined \
    --device /dev/net/tun --device /dev/fuse \
    --memory 12g --pids-limit 8192 \
    -e HOME=/home/buildd -e USER=buildd -e XDG_RUNTIME_DIR=/home/buildd/run \
    -v "$state/etc/passwd:/etc/passwd:ro" -v "$state/etc/group:/etc/group:ro" \
    -v "$state/etc/subuid:/etc/subuid:ro" -v "$state/etc/subgid:/etc/subgid:ro" \
    -v "$state/home:/home/buildd" \
    "$@" \
    "$daemon_image" dockerd "${hosts[@]}" >/dev/null
}
# dk <container> <docker arguments...>: a docker command against that daemon
dk() {
  local container=$1
  shift
  docker exec "$container" docker --host unix:///home/buildd/run/docker.sock "$@"
}
ready() {
  local container=$1
  for _ in $(seq 1 60); do
    if dk "$container" info >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  docker logs "$container" 2>&1 | tail -n 40 >&2
  echo "build daemon $container did not start" >&2
  return 1
}

# Phase one: anonymous pull, exact digest, riscv64 under QEMU.
start porting-buildd-pull bridge
ready porting-buildd-pull
pulled=false
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  if dk porting-buildd-pull pull --platform linux/riscv64 "$reproduction:latest"; then pulled=true; break; fi
  sleep $((attempt * 15))
done
[ "$pulled" = true ] || { echo "image pull failed after bounded retry" >&2; exit 1; }
resolved=$(dk porting-buildd-pull image inspect --platform linux/riscv64 "$reproduction:latest" \
    --format '{{range .RepoDigests}}{{println .}}{{end}}' \
  | grep "^${reproduction}@sha256:[0-9a-f]\{64\}$" | head -n1)
[[ "$resolved" =~ ^ghcr\.io/riseproject-dev/porting-agent/ubuntu-24\.04-riscv@sha256:[0-9a-f]{64}$ ]] \
  || { echo "anonymous image digest resolution failed" >&2; exit 1; }
docker rm -f porting-buildd-pull >/dev/null
# The killed daemon leaves its runtime files (docker.pid, rootlesskit's
# state) in the shared home. PIDs in a fresh container repeat, so the stale
# docker.pid can name a live process of the next container and stop its
# daemon from starting: the second daemon gets an empty runtime directory.
rm -rf "$state/home/run"
mkdir -m 0700 "$state/home/run"

# Phase two: the agent's daemon, on the same storage, with no route out
# until AWF attaches it to awf-net.
docker network create --internal --subnet "$park_subnet" "$park" >/dev/null
start "$name" "$park" \
  -e HTTP_PROXY="$squid" -e HTTPS_PROXY="$squid" -e http_proxy="$squid" -e https_proxy="$squid" \
  -e NO_PROXY=localhost,127.0.0.1 -e no_proxy=localhost,127.0.0.1 \
  -v "$checkout:$checkout" \
  -v "$public:/buildd"
ready "$name"
networks=$(docker inspect "$name" --format '{{range $k, $v := .NetworkSettings.Networks}}{{println $k}}{{end}}' | sed '/^$/d')
[ "$networks" = "$park" ] || { echo "build daemon is attached to unexpected networks: $networks" >&2; exit 1; }
arch=$(dk "$name" run --rm --pull never --network none --platform linux/riscv64 "$resolved" uname -m)
[ "$arch" = riscv64 ] || { echo "reproduction image is not riscv64 in the build daemon" >&2; exit 1; }

# The agent's client configuration (AWF sets DOCKER_HOST and DOCKER_CONFIG
# in the agent container): Squid as the proxy of every container it creates.
# The proxy settings are only for compatibility: the network is what confines
# egress.
cat > "$public/client/config.json" <<JSON
{"proxies": {"default": {"httpProxy": "$squid", "httpsProxy": "$squid",
                         "noProxy": "localhost,127.0.0.1"}}}
JSON
[ -S "$public/docker.sock" ] || { echo "the agent's build daemon socket is missing" >&2; exit 1; }

printf '%s' "$resolved" > /tmp/gh-aw/agent/reproduction-image
echo "build daemon $name ready; reproduction image $resolved"
