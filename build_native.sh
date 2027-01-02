#!/bin/sh
# Build native helpers on THIS machine (architecture/libc-specific binaries are not shipped).
set -eu
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
CC="${CC:-gcc}"
"$CC" -O2 -fPIC -shared -I"$ROOT/p2pool/util" "$ROOT/p2pool/util/p2pool_fast.c" -lcrypto -o "$ROOT/p2pool/util/libp2pool_fast.so"
echo "Built $ROOT/p2pool/util/libp2pool_fast.so"
