#!/bin/bash
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
#
# Start, or stop, the sidecar that lets the agent open SSH to the jumpbox of
# RISE RISC-V Runners, before the agent starts.
#
# AWF lets only HTTP and HTTPS out of the agent's sandbox, and a machine of
# that service is reached over SSH through its jumpbox. The sidecar relays
# one TCP port to the jumpbox and nothing else: its process connects to one
# address, and the runner's firewall drops any other packet it sends.
#
# The container is named after the jumpbox. AWF gives the agent a hosts entry
# for each container it attaches (`--topology-attach`), so the jumpbox's name
# resolves to the sidecar in the sandbox and the SSH settings the service
# returns work there unchanged.
#
#   scripts/jump_forwarder.sh start <jumpbox host> <port>
#   scripts/jump_forwarder.sh stop <jumpbox host>
set -euo pipefail

action=${1:?start or stop}
host=${2:?jumpbox host}
[[ "$host" =~ ^[a-z0-9][a-z0-9.-]*$ ]] || { echo "not a host name: $host" >&2; exit 1; }

# Docker Hub's node image, by digest, through Google's pull-through mirror:
# the image the workflows already run pi-web-access with.
image=mirror.gcr.io/library/node:lts-alpine@sha256:0b8e30cad39525bc7475b098af04fae90f37a981945a51bc129288087ec9129f
network=porting-jump
subnet=172.31.252.0/24
here=$(cd "$(dirname "$0")" && pwd)

# rules <-I or -D> <jumpbox address> <port>: what the sidecar may send.
# DOCKER-USER sees what it routes out, INPUT the connections it opens to the
# runner itself.
rules() {
  local op=$1 address=$2 port=$3
  sudo iptables "$op" INPUT -s "$subnet" -m conntrack --ctstate NEW -j DROP
  sudo iptables "$op" DOCKER-USER -s "$subnet" -j DROP
  sudo iptables "$op" DOCKER-USER -s "$subnet" -d "$address" -p tcp --dport "$port" -j RETURN
}

if [ "$action" = stop ]; then
  labels=$(docker inspect "$host" --format '{{index .Config.Labels "jump.address"}} {{index .Config.Labels "jump.port"}}' 2>/dev/null || true)
  docker rm -f "$host" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
  if [[ "$labels" =~ ^([0-9.]+)\ ([0-9]+)$ ]]; then
    rules -D "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" 2>/dev/null || true
  fi
  exit 0
fi
[ "$action" = start ] || { echo "unknown action: $action" >&2; exit 1; }
port=${3:?jumpbox port}
[[ "$port" =~ ^[0-9]{1,5}$ ]] || { echo "not a port: $port" >&2; exit 1; }

# The address is fixed here, on the runner: the sidecar has no resolver to
# be steered through.
address=$(getent ahostsv4 "$host" | awk '$2 == "STREAM" { print $1; exit }')
[[ "$address" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "cannot resolve $host" >&2; exit 1; }
case "$address" in
  10.*|127.*|169.254.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|0.*)
    echo "$host resolves to $address, which is not a public address" >&2; exit 1;;
esac

docker network create --subnet "$subnet" -o com.docker.network.bridge.enable_icc=false "$network" >/dev/null
rules -I "$address" "$port"
docker run -d --name "$host" --network "$network" --dns 127.0.0.1 \
  --label "jump.address=$address" --label "jump.port=$port" \
  --user 65534:65534 --read-only --cap-drop ALL --security-opt no-new-privileges \
  --memory 256m --pids-limit 64 \
  -v "$here/jump_forwarder.js:/jump_forwarder.js:ro" \
  "$image" node /jump_forwarder.js "$address" "$port" >/dev/null

sidecar=$(docker inspect "$host" --format "{{(index .NetworkSettings.Networks \"$network\").IPAddress}}")
listening=false
for _ in $(seq 1 30); do
  if docker logs "$host" 2>&1 | grep -q '^forwarding '; then listening=true; break; fi
  sleep 1
done
[ "$listening" = true ] || { docker logs "$host" 2>&1 | tail -n 20 >&2; echo "the jump forwarder did not start" >&2; exit 1; }

# The jumpbox answering is not required: an agent that does not use a
# machine is not stopped by an outage of the service.
if banner=$(timeout 10 bash -c "exec 3<>/dev/tcp/$sidecar/$port && head -c 8 <&3" 2>/dev/null) && [ "$banner" = "SSH-2.0-" ]; then
  echo "jump forwarder ready: $host:$port -> $address:$port"
else
  echo "::warning::the jumpbox $host:$port does not answer through the jump forwarder"
fi
