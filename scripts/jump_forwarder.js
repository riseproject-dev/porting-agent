// SPDX-FileCopyrightText: 2026 The RISE Project
// SPDX-License-Identifier: MIT
//
// Relay every TCP connection to one fixed address: scripts/jump_forwarder.sh
// runs this in the sidecar that carries the agent's SSH to the jumpbox.
'use strict';

const net = require('node:net');

const [target, portArgument] = process.argv.slice(2);
const port = Number(portArgument);
if (!net.isIPv4(target) || !Number.isInteger(port) || port < 1 || port > 65535) {
  console.error('usage: jump_forwarder.js <IPv4 address> <port>');
  process.exit(2);
}

const server = net.createServer((client) => {
  const upstream = net.connect({ host: target, port });
  const close = () => {
    client.destroy();
    upstream.destroy();
  };
  client.on('error', close);
  upstream.on('error', close);
  client.on('close', close);
  upstream.on('close', close);
  client.pipe(upstream);
  upstream.pipe(client);
});
// An SSH session holds one connection, and a ProxyCommand one more.
server.maxConnections = 32;
server.listen(port, '0.0.0.0', () => console.log(`forwarding :${port} to ${target}:${port}`));
