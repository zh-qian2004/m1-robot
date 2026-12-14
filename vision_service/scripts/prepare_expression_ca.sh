#!/usr/bin/env bash
set -euo pipefail
root=/userdata/vision_service
node=/userdata/developer/audio-agent/runtime/node/bin/node
mkdir -p "$root/config"
"$node" -e 'process.stdout.write(require("node:tls").rootCertificates.join(String.fromCharCode(10)))' > "$root/config/decision-ca.pem.next"
chmod 644 "$root/config/decision-ca.pem.next"
mv "$root/config/decision-ca.pem.next" "$root/config/decision-ca.pem"
echo "Trusted decision API CA bundle prepared"
