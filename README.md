# p2pool eCash (XEC) — Python 3 / PyPy 3

Python 3 port of the P2Pool share-chain mining pool engine configured for **eCash (XEC)** on the Bitcoin ABC network. This tree implements the eCash V36 share format, including consensus-required miner-fund and staking-reward outputs and eCash address handling.

This repository is the cleaned initial revision of our p2pool eCash code base. Runtime data (`data/`), node wallets and private deployment configuration are not included.

## Network profile

| Network | `--net` | Sharechain P2P | Stratum / web |
|---|---|---:|---:|
| eCash (Bitcoin ABC) | `ecash` | 9350 | 9351 |

eCash specifics implemented in this tree:

- V36 share type (`ECashShare`) only; `p2pool/networks/ecash.py` sets `GENESIS_SHARE_VERSION = 36`.
- eCash uses **100 satoshis per XEC** (`SATS_PER_COIN = 100`); display/API calculations use the network's `sats_per_coin` rather than assuming 1e8.
- Each block template reserves outputs for the eCash miner fund (32%) and staking reward (10%); PPLNS payouts are calculated from the remaining `payout_subsidy`.
- CashAddr (`ecash:...`) and P2SH32 addresses are handled by the Bitcoin-family address code.
- Requires a Bitcoin ABC 0.34.x-class daemon (`xecd`/`bitcoind`) with the eCash rules.

## Requirements

- Linux x86_64 (pure Python; POSIX systems).
- **Python 3.10+**, with **PyPy 3.10** recommended (tested runtime: PyPy 3.10.16, Twisted 26.10.0).
- A fully synced **Bitcoin ABC** daemon for eCash. The example below assumes RPC on `127.0.0.1:8338` and P2P on `127.0.0.1:8339`; adjust to your setup.
- RPC credentials in the daemon config or passed to p2pool as trailing positional arguments.

### Install Python dependencies

```bash
sudo apt-get update
sudo apt-get install -y gcc make git libssl-dev pkg-config
# Install PyPy 3.10 (or use pypy3 >= Python 3.10)
pypy3 -m ensurepip
pypy3 -m pip install --upgrade pip
pypy3 -m pip install -r requirements.txt
pypy3 -m compileall -q p2pool
```

The vendored `SOAPpy`, `wstools` and `nattraverso` directories are used from the source tree.

## Native libraries and coin PoW

| Coin | `--net` | PoW hash | Native PoW library |
|---|---|---|---|
| eCash / Bitcoin ABC | `ecash` | SHA-256d (pure Python `p2pool.bitcoin.data.hash256`) | none |

No coin-specific PoW `.so` is needed for eCash. The only native build in this
repository is the optional fast-crypto helper `p2pool/util/p2pool_fast.c` →
`p2pool/util/libp2pool_fast.so` (SHA-256d / Merkle / tx-parse acceleration,
not PoW):

```bash
./build_native.sh
```

Requirements: `gcc`, `make`, `libssl-dev`. `*.so` outputs are git-ignored and
must be rebuilt on each machine. Details: [`p2pool/util/README.md`](p2pool/util/README.md).

## Daemon configuration (Bitcoin ABC / eCash)

Example `xec.conf` (path can be any location passed to `--bitcoind-config-path`):

```ini
server=1
rpcuser=poolrpc
rpcpassword=change-this-to-a-long-random-password
rpcbind=127.0.0.1
rpcallowip=127.0.0.1
rpcport=8338
port=8339
```

Start the daemon and verify sync:

```bash
bitcoind -datadir=/home/pool/.xec -daemon
bitcoin-cli -datadir=/home/pool/.xec getblockchaininfo
```

> The daemon must report the eCash chain (`chain: main`, `Bitcoin ABC` subversion). Do not expose its RPC port publicly.

## Running the pool

```bash
pypy3 run_p2pool.py \
  --net ecash \
  -a ecash:qyourpayoutaddress \
  --give-author 0 \
  --fee 1 \
  --no-bugreport \
  --disable-upnp \
  --datadir /var/lib/p2pool-xec \
  --bitcoind-address 127.0.0.1 \
  --bitcoind-rpc-port 8338 \
  --bitcoind-p2p-port 8339 \
  --p2pool-port 9350 \
  --worker-port 0.0.0.0:9351
```

If you do not use `--bitcoind-config-path`, pass the RPC username and password as the final two positional arguments:

```bash
pypy3 run_p2pool.py --net ecash -a ecash:qyourpayoutaddress ... --worker-port 0.0.0.0:9351 rpcuser rpcpassword
```

Or point p2pool at the daemon config directly:

```bash
--bitcoind-config-path /home/pool/.xec/xec.conf
```

### Mining

- Stratum endpoint: `stratum+tcp://YOUR_HOST:9351`
- Username: your eCash payout address (`ecash:...`), optionally with `.worker` suffix, e.g. `ecash:qyourpayoutaddress.rig1`.
- Password: any value (`x`).
- c2pool web dashboard / API: `http://YOUR_HOST:9351/static/dashboard.html` (JSON endpoints include `/local_stats`, `/global_stats`, `/stratum_stats`, `/merged_stats`).

### Private share-chain peers

To connect to another node on the same share chain:

```bash
-n OTHER_HOST:9350
```

The eCash network profile is configured with dedicated share-chain constants (`IDENTIFIER`, `PREFIX`, `P2P_PORT`, `WORKER_PORT`) and eCash parent network parameters. Keep all peers on a compatible share-chain version (V36).

## Running as a service

Minimal `systemd` unit:

```ini
[Unit]
Description=P2Pool eCash (XEC)
After=network-online.target
Wants=network-online.target

[Service]
User=p2pool
Group=p2pool
WorkingDirectory=/opt/p2pool-xec
ExecStart=/usr/local/bin/pypy3 run_p2pool.py --net ecash -a ecash:qyourpayoutaddress --give-author 0 --fee 1 --no-bugreport --disable-upnp --datadir /var/lib/p2pool-xec --bitcoind-address 127.0.0.1 --bitcoind-rpc-port 8338 --bitcoind-p2p-port 8339 --p2pool-port 9350 --worker-port 0.0.0.0:9351
Restart=on-failure
RestartSec=10
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now p2pool-xec
sudo journalctl -u p2pool-xec -f
```

## Command-line options

Run `pypy3 run_p2pool.py --help` for the full list. Common options:

- `--net ecash` — eCash share/parent network profile.
- `-a, --address ADDRESS` — pool payout address (`ecash:...`), or `dynamic`.
- `--datadir DIR` — share-chain and log directory.
- `--bitcoind-config-path FILE`, `--bitcoind-address HOST`, `--bitcoind-rpc-port PORT`, `--bitcoind-p2p-port PORT` — daemon connection settings.
- `--p2pool-port PORT`, `-n/--p2pool-node ADDR[:PORT]` — share-chain P2P.
- `--worker-port [ADDR:]PORT` — Stratum/web listener.
- `--fee PERCENT`, `--give-author PERCENT` — operator fee / upstream donation.
- `--coinbtext TEXT` — optional coinbase tag.
- `--merged URL` — optional standard P2Pool merged-mining RPC endpoint (`getauxblock`-compatible).
- `--disable-upnp`, `--no-bugreport`, `--debug`, `--logfile FILE`.

## Layout

- `run_p2pool.py` — entry point.
- `p2pool/bitcoin/` — Bitcoin-family protocol primitives, eCash helper rules, address/script code, Stratum, worker interface and P2P.
- `p2pool/bitcoin/networks/ecash.py` — eCash parent network parameters (chain, ports, miner fund, staking ratio).
- `p2pool/networks/ecash.py` — eCash share-chain profile.
- `p2pool/data.py` — share types including `ECashShare` and reserved-output validation.
- `p2pool/work.py`, `node.py`, `web.py`, `web_ext.py` — work generation, tracking and web API.
- `p2pool/test/` — unit tests including eCash reserved-output, unified compatibility and daemon compatibility tests.
- `web-static/` — c2pool dashboard interface (the only bundled web interface).
- `conf/`, `dev/`, `SOAPpy/`, `wstools/`, `nattraverso/` — upstream P2Pool support files.

## Tests

After installing dependencies:

```bash
pypy3 -m unittest p2pool.test.test_ecash p2pool.test.test_unified p2pool.test.test_daemon_compat
```

Some legacy upstream Python 2 tests are retained in the tree for reference and are not part of the production test command.

## Security notes

- Bind daemon RPC to localhost and protect the daemon config (`chmod 600`).
- Run p2pool as a non-root user; keep `--datadir` writable only by that user.
- Do not put RPC passwords in shell history; use `--bitcoind-config-path` or environment-protected scripts.
- Back up share-chain data only if you need to preserve history; wallet backups belong to the daemon, not p2pool.

## License

The original P2Pool code is distributed under the GNU General Public License v3 (see `COPYING`). Python 3/PyPy port and eCash V36 additions follow the same license.
## Credits

Original P2Pool was created by **forrestv**. Significant contributions and maintenance were made by **veqtrus**, **Robert LeBlanc** and **jtoomim**. Thanks to **frstrtr** for the P2Pool work and for **c2pool**; the c2pool dashboard/API interface and V36-compatible share formats are used in this repository. Thanks also to all upstream P2Pool, c2pool and miner-software contributors.


## What is different from the original P2Pool pools

This is a Python 3 / PyPy 3 port of P2Pool eCash support. The main differences from the upstream Python 2 P2Pool trees:

- **Fast block-template parsing and low-latency work generation**: modern `getblocktemplate` responses with transaction dictionaries are consumed directly as raw dicts (no Python transaction unpack/re-serialization on the hot path); transaction-id hashes are cached in `txidcache` (rolling 30-minute cache), and parsed template/transaction maps are cached per work template (`_template_cache` in `work.py`) so repeated miner requests and new work do not rebuild the full transaction map each time (with optional native `fastcrypto` merkle acceleration in the Bitcoin-family trees). Together with low-latency stratum socket handling and fresh-work keepalive, this reduces work-generation latency, stale/DOA shares and orphan blocks.
- **Python 3 / PyPy 3**: full engine port with Python 3.10/PyPy compatibility across P2P, Stratum, RPC, address/script code and tests.
- **eCash V36 implementation**: dedicated `ECashShare`/`ecash` network profile; consensus-required miner-fund (32%) and staking-reward (10%) reserved outputs; eCash `reserved_outputs` validation; `payout_subsidy` calculation for PPLNS; `getstakingreward`/RTT target handling and Bitcoin ABC RPC compatibility.
- **eCash units and addresses**: 100 satoshis per XEC (`SATS_PER_COIN=100`), CashAddr (`ecash:`) and P2SH32 handling, strict share-type selection (V36 only on eCash).
- **c2pool-compatible web/API**: c2pool dashboard in `web-static` with the c2pool compatibility endpoints and low-height stats fallback (`/api/pools`, `/api/node_topology`, `/sharechain/*`, `/merged_stats`, `/pplns`, `/v36_status`, `/best_share`, `/node_info`), plus `miner` in `/recent_blocks`.
- **Stratum/ASIC improvements**: `clean_jobs` on parent-work changes only, accepted-only vardiff, idle downshift floor 0.001, lower-only `suggest_difficulty`, keepalive job refresh and integer difficulty formatting.
- **Daemon/RPC compatibility**: Bitcoin ABC 0.34.x-style GBT dictionaries, missing `weight` handling for non-SegWit transactions, fallback header handling disabled for eCash rules, and required softfork checks.
- **Safety/validation**: strict payout-address validation (no silent redirect to pool address), network-specific share type checks, and eCash/unified/daemon compatibility unit tests.
- **Bootstrap list**: includes our four public nodes (`p2p-spb.xyz`, `ekb.p2p-spb.xyz`, `usa.p2p-spb.xyz`, `rov.p2p-spb.xyz`) on the eCash sharechain port.
