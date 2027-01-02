# p2pool native fast-crypto helper

`p2pool_fast.c` is an optional C helper loaded by `p2pool/util/fastcrypto.py`
through ctypes. It accelerates SHA-256d, Merkle root/branch and raw transaction
parsing. It is **not** a coin PoW verifier: coin-specific PoW libraries are
documented in the repository README and in their own directories.

## Build on your machine

From the repository root:

```bash
./build_native.sh
```

The script compiles this file with `gcc`, the OpenSSL headers (`libssl-dev`)
and writes:

```text
p2pool/util/libp2pool_fast.so
```

Manual build:

```bash
gcc -O2 -fPIC -shared -Ip2pool/util \
    p2pool/util/p2pool_fast.c -lcrypto \
    -o p2pool/util/libp2pool_fast.so
```

`*.so` files are architecture/libc-specific and are not committed. Rebuild
them on every machine. `p2pool/bitcoin/data.py` uses this helper when it can
be loaded and falls back to its Python implementation otherwise.
