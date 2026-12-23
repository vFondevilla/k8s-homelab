#!/usr/bin/env bash
# Exercise the exact init script and image selected by the management overlay.
set -euo pipefail
cd "$(dirname "$0")/.."
pod=$(kustomize build overlays/management | yq 'select(.kind == "Deployment" and .metadata.name == "meshcentral") | .spec.template.spec')
image=$(yq -r '.containers[] | select(.name == "meshcentral") | .image' <<< "$pod")
init=$(yq '.initContainers[] | select(.name == "prepare-sider")' <<< "$pod")
[[ "$image" == *@sha256:* && "$image" == "$(yq -r '.image' <<< "$init")" ]]

docker run --rm -i --network none --platform linux/amd64 --user 1000 \
    --read-only --cap-drop ALL --security-opt no-new-privileges \
    --tmpfs /sider:mode=1777 --tmpfs /tmp:mode=1777 \
    "$image" sh -ec 'node -e "$1" && exec node' sh "$(yq -r '.args[0]' <<< "$init")" <<'JS'
const assert = require('node:assert/strict');
const fs = require('node:fs');
const drive = require('/sider/amt-ider-module.js').CreateAmtRemoteIder();

// Sparse ISO with distinct markers before, at and beyond the signed 32-bit boundary.
const blocks = 1429620;
const sectors = [16, 1048575, 1048576, blocks - 1];
const path = '/tmp/test.iso';
const fd = fs.openSync(path, 'w');
for (const [i, sector] of sectors.entries()) {
  fs.writeSync(fd, Buffer.alloc(2048, i + 1), 0, 2048, sector * 2048);
}
fs.closeSync(fd);
assert.equal(drive.diskSetup(null, path), 0);
const commands = [];
drive.parent = { xxSend: packet => commands.push(packet[0]), Stop() {} };
drive.iderinfo = { readbfr: 8192 };

// Send a CD-ROM command through the same parser as a real AMT session.
function request(opcode, sector = 0) {
  const packet = Buffer.alloc(28);
  packet[0] = 0x50;
  packet.writeUInt32LE(drive.inSequence, 4);
  packet[14] = 0xb0;
  packet[16] = opcode;
  packet.writeUInt32BE(sector, 18);
  packet[24] = 1;
  return new Promise((resolve, reject) => {
    drive.SendCommandEndResponse = () => reject(Error('Read failed at sector ' + sector));
    drive.SendDataToHost = (_, done, data) => resolve(data);
    drive.ProcessData(packet);
  });
}

async function test() {
  drive.Start();
  try {
    const capacity = await request(0x25);
    assert.equal(capacity.readUInt32BE(0) + 1, blocks);
    for (const [i, sector] of sectors.entries()) {
      assert.deepEqual(await request(0x28, sector), Buffer.alloc(2048, i + 1));
    }
    await new Promise(resolve => setTimeout(resolve, 5300));
    assert.deepEqual(commands, [0x40, 0x44]); // OPEN_SESSION, KEEPALIVEPING
  } finally {
    drive.Stop();
    fs.closeSync(drive.cdrom.ptr);
  }
  assert.equal(drive.pingTimer, null);
  console.log('SIDER capacity, sector reads, keepalive and cleanup passed');
}
const deadline = setTimeout(() => process.exit(1), 15000);
test().then(() => clearTimeout(deadline)).catch(err => { console.error(err); process.exit(1); });
JS
