#!/bin/sh
# Builds the Coglet and writes coglet.zip, the file to submit.
set -eu
cd "$(dirname "$0")"
# Paintbot refuses a module whose memory has no maximum, or one above 16 MiB.
RUSTFLAGS="-Clink-arg=--max-memory=16777216" cargo build --release --locked --target wasm32-wasip1
python3 - <<'PY'
import zipfile

with zipfile.ZipFile("coglet.zip", "w", zipfile.ZIP_DEFLATED) as package:
    package.write("target/wasm32-wasip1/release/paintbot_starter_coglet.wasm", "step.wasm")
    package.write("manifest.json")
PY
echo "wrote $PWD/coglet.zip"
