"""Web extensions for c2pool web-static compatibility + multi-pool proxy (p2pool-bch py3 fork).

Installed from p2pool/web.py:get_web_root(). Adds the JSON endpoints that the c2pool
dashboard expects (best_share, luck_stats, peer_list, stratum_stats, sharechain API, ...)
on top of classic p2pool data, plus /api/pools + /api/<id>/... proxy so one node can
serve the dashboard for many pools (multipool.js switcher).
"""

import json
import os
import time
import urllib.parse

from twisted.internet import defer, reactor
from twisted.python import log
from twisted.web import resource
from twisted.web.client import Agent, readBody
from twisted.web.http_headers import Headers
from twisted.web.server import NOT_DONE_YET

import p2pool
from p2pool.bitcoin import data as bitcoin_data
from . import data as p2pool_data
from p2pool.util import deferral, deferred_resource


class WebInterface(deferred_resource.DeferredResource):
    def __init__(self, func, mime_type='application/json', args=()):
        deferred_resource.DeferredResource.__init__(self)
        self.func, self.mime_type, self.args = func, mime_type, args

    def getChild(self, child, request):
        if isinstance(child, bytes):
            child = child.decode('utf-8', 'replace')
        return WebInterface(self.func, self.mime_type, self.args + (child,))

    @defer.inlineCallbacks
    def render_GET(self, request):
        request.setHeader(b'Content-Type', self.mime_type.encode())
        request.setHeader(b'Access-Control-Allow-Origin', b'*')
        try:
            res = yield self.func(*self.args)
        except KeyError:
            res = [] if self.mime_type == 'application/json' else ''
        except Exception:
            import sys, traceback
            traceback.print_exc(file=sys.stderr)
            res = [] if self.mime_type == 'application/json' else ''
        if self.mime_type == 'application/json':
            res = json.dumps(res, default=str)
        if isinstance(res, str):
            res = res.encode('utf-8')
        defer.returnValue(res)


def install(web_root, new_root, node, wb, start_time, get_current_txouts, get_local_stats, get_global_stats, datadir_path):
    def _sym():
        p = getattr(node.net, 'PARENT', None)
        return getattr(p, 'SYMBOL', None) or getattr(node.net, 'SYMBOL', 'COIN')

    def _name():
        p = getattr(node.net, 'PARENT', None)
        return getattr(p, 'NAME', None) or getattr(node.net, 'NAME', None) or _sym()

    # ---------------- pools registry (multi-pool switcher) ----------------
    pools_candidates = [
        os.environ.get('P2POOL_POOLS_FILE'),
        os.path.join(datadir_path, 'pools.json'),
        os.path.join(os.path.dirname(datadir_path), 'pools.json'),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'pools.json'),
    ]
    pools_file = next((p for p in pools_candidates if p and os.path.exists(p)), pools_candidates[1])
    def load_pools():
        for cand in pools_candidates:
            if not cand:
                continue
            try:
                with open(cand, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data = data.get('pools', [])
                out = [p for p in data if isinstance(p, dict) and p.get('id')]
                if out:
                    return out
            except Exception:
                continue
        return []
    def pools_public():
        res = []
        for p in load_pools():
            res.append(dict(
                id=p['id'], name=p.get('name') or p.get('symbol') or p['id'],
                symbol=p.get('symbol') or p['id'].upper(),
                color=p.get('color'),
                url=p.get('direct_url', ''),
                direct_url=p.get('direct_url', ''),
            ))
        return res

    # ---------------- small classic helpers ----------------
    def _reg():
        return getattr(wb, 'stratum_sessions', None) or {}

    def _best():
        try:
            return node.tracker.items.get(node.best_share_var.value)
        except Exception:
            return None

    def _best_hash():
        return node.best_share_var.value

    def _short(h):
        if h is None:
            return None
        return ('%064x' % (h & ((1 << 256) - 1)))[:16]

    def _full(h):
        return '%064x' % (h & ((1 << 256) - 1))

    def _network_difficulty():
        try:
            return bitcoin_data.target_to_difficulty(node.bitcoind_work.value['bits'].target)
        except Exception:
            return None

    def _win_size():
        w = int(getattr(node.net, 'REAL_CHAIN_LENGTH', 0) or getattr(node.net, 'CHAIN_LENGTH', 0) or 4320)
        return max(1, min(w, 20000))

    # ---- chain cache: list of shares newest-first, up to limit ----
    _chain_cache = {'key': None, 'ts': 0.0, 'list': []}
    def _get_chain(limit=None):
        if limit is None:
            limit = _win_size()
        best = _best_hash()
        now = time.time()
        c = _chain_cache
        if c['key'] != best or (now - c['ts']) > 3.0:
            res = []
            h = best
            maxlen = max(limit, _win_size())
            while h is not None and len(res) < maxlen:
                sh = node.tracker.items.get(h)
                if sh is None:
                    break
                res.append(sh)
                h = getattr(sh, 'previous_hash', None)
            c.update(key=best, ts=now, list=res)
        return c['list'][:limit]

    def _share_addr(sh):
        a = getattr(sh, 'address', None)
        if a:
            return a
        try:
            return bitcoin_data.script2_to_address(sh.new_script, node.net.ADDRESS_VERSION, node.net.PARENT)
        except Exception:
            return ''

    def _share_is_blk(sh):
        try:
            return sh.pow_hash <= sh.header['bits'].target
        except Exception:
            return False

    def _share_wire(sh, verified_map=None):
        if verified_map is None:
            verified_map = node.tracker.verified.items
        si = None
        try:
            si = sh.share_data.get('stale_info')
        except Exception:
            pass
        s_kind = 2 if si in ('doa', 'dead', 254) else (1 if si in ('orphan', 253) else 0)
        V = int(getattr(sh, 'VERSION', 0) or 0)
        dv = V
        try:
            dv = int(sh.share_data.get('desired_version', V) or V)
        except Exception:
            pass
        try:
            b = int(sh.header['bits'].bits)
        except Exception:
            b = 0
        return dict(
            h=_short(sh.hash),
            H=_full(sh.hash),
            s=s_kind,
            v=1 if sh.hash in verified_map else 0,
            V=V,
            dv=dv,
            m=_share_addr(sh),
            blk=1 if _share_is_blk(sh) else 0,
            t=int(sh.timestamp) if sh.timestamp is not None else 0,
            b=b,
        )

    # ---------------- payouts / pplns ----------------
    def _payouts_flat():
        try:
            txouts = get_current_txouts()
        except Exception:
            return {}
        return {addr: v / bitcoin_data.sats_per_coin(node.net) for addr, v in txouts.items()}

    def _payouts_merged():
        return {addr: dict(amount=amt, merged=[]) for addr, amt in _payouts_flat().items()}

    def _pplns_snapshot():
        pay = _payouts_flat()
        total = sum(pay.values())
        miners = []
        for addr, amt in sorted(pay.items(), key=lambda kv: -kv[1]):
            if amt <= 0:
                continue
            miners.append(dict(address=addr, amount=amt,
                               pct=(amt / total * 100.0) if total > 0 else 0.0,
                               merged=[]))
        best = _best()
        tip = _short(best.hash) if best is not None else None
        return dict(
            miners=miners,
            total_primary=total,
            merged_chains=[],
            merged_totals={},
            schema_version='1.0',
            window_size=_win_size(),
            tip=tip,
            coin=_sym(),
            computed_at=int(time.time()),
        )

    def pplns_current():
        return _pplns_snapshot()

    def pplns_miner(addr):
        pay = _payouts_flat()
        total = sum(pay.values())
        amt = pay.get(addr, 0)
        return dict(
            address=addr,
            in_window=amt > 0,
            amount=amt,
            pct=(amt / total * 100.0) if total > 0 else 0.0,
            merged=[],
            shares_in_window=0,
        )

    # ---------------- /sharechain/* ----------------
    def _window_payload():
        limit = _win_size()
        chain = _get_chain(limit)
        vmap = node.tracker.verified.items
        wires = [_share_wire(sh, vmap) for sh in chain]
        full_blocks = [w['H'] for w in wires if w['blk']]
        short_blocks = [w['h'] for w in wires if w['blk']]
        best = _best()
        tip = wires[0]['h'] if wires else (_short(best.hash) if best is not None else None)
        try:
            chain_length = node.tracker.get_height(_best_hash()) + 1
        except Exception:
            chain_length = len(wires)
        try:
            heads = [_short(h) for h in node.tracker.heads]
        except Exception:
            heads = []
        my_addresses = []
        try:
            own = getattr(wb, 'address', None)
            if own:
                my_addresses.append(own)
        except Exception:
            pass
        return dict(
            shares=wires,
            window_size=limit,
            chain_length=chain_length,
            tip=tip,
            heads=heads,
            blocks=short_blocks,
            block_hashes=full_blocks,
            doge_blocks=[],
            my_address=(my_addresses[0] if my_addresses else ''),
            my_addresses=my_addresses,
            fee_hash160='',
            pplns_current=_payouts_flat(),
            pplns={},
        )

    def sharechain_window():
        return _window_payload()

    def sharechain_tip():
        best = _best()
        if best is None:
            return dict(hash=None, height=0)
        try:
            height = node.tracker.get_height(_best_hash())
        except Exception:
            height = 0
        return dict(hash=_short(best.hash), height=height)

    def sharechain_stats():
        best = _best()
        share_count = 0
        try:
            share_count = node.tracker.get_height(_best_hash()) + 1
        except Exception:
            pass
        return dict(
            chain_length=share_count,
            window_size=_win_size(),
            share_count=share_count,
            symbol=_sym(),
            network_difficulty=_network_difficulty(),
            tip=_short(best.hash) if best is not None else None,
        )

    def sharechain_delta(since=''):
        limit = _win_size()
        chain = _get_chain(limit)
        vmap = node.tracker.verified.items
        since = (since or '').strip().lower()
        new = []
        found = False
        if since:
            for sh in chain:
                hs = _short(sh.hash)
                hf = _full(sh.hash)
                if since == hf or since == hs:
                    found = True
                    break
                new.append(sh)
        fork = bool(since) and not found
        if not since:
            new = []
            fork = True
        if fork:
            new = chain[:200]
        wires = [_share_wire(sh, vmap) for sh in new]
        best = _best()
        try:
            heads = [_short(h) for h in node.tracker.heads]
        except Exception:
            heads = []
        out = dict(
            shares=wires,
            count=len(wires),
            tip=_short(best.hash) if best is not None else None,
            fork_switch=fork,
            window_size=limit,
            heads=heads,
            blocks=[w['h'] for w in wires if w['blk']],
            block_hashes=[w['H'] for w in wires if w['blk']],
        )
        return out

    # ---------------- classic-ish endpoints ----------------
    def sync_status():
        best = node.best_share_var.value
        ch = node.tracker.get_height(best) if best is not None else 0
        try:
            nh = node.bitcoind_work.value['height']
        except Exception:
            nh = None
        return dict(
            synced=best is not None,
            downloading=best is None,
            sharechain_height=ch,
            current_height=ch,
            network_height=nh,
            best_share_hash=('%064x' % best) if best is not None else None,
            symbol=_sym(),
        )

    def best_share():
        best = _best()
        if best is None:
            return {}
        nd = _network_difficulty() or 0
        chain = _get_chain(_win_size())
        def diff_of(sh):
            try:
                return bitcoin_data.target_to_difficulty(sh.target)
            except Exception:
                return 0.0
        def entry(sh):
            d = diff_of(sh)
            return dict(
                difficulty=d,
                pct_of_block=(d / nd * 100.0) if nd else 0.0,
                hash=_full(sh.hash),
                miner=_share_addr(sh),
                pct_basis='current',
            )
        round_shares = []
        for sh in chain:
            round_shares.append(sh)
            if _share_is_blk(sh):
                break
        cand_round = round_shares or [best]
        bw_r = max(cand_round, key=diff_of)
        bw_a = max(chain, key=diff_of) if chain else best
        out = dict(
            has_best_share=True,
            network_difficulty=nd,
            round=entry(bw_r),
            all_time=entry(bw_a),
        )
        return out

    def luck_stats():
        best = _best()
        if best is None:
            return {}
        try:
            att = bitcoin_data.target_to_average_attempts(node.bitcoind_work.value['bits'].target)
            pool_rate = p2pool_data.get_pool_attempts_per_second(node.tracker, _best_hash(), min(node.tracker.get_height(_best_hash()), 720))
            exp_time = att / max(1.0, pool_rate) if pool_rate else None
        except Exception:
            exp_time = None
        return dict(
            current_round=dict(effort=None, elapsed=None, expected_time=exp_time,
                               source='estimate', since=None),
            periods={},
        )

    def peer_list():
        res = []
        try:
            peers = list(node.p2p_node.peers.values())
        except Exception:
            peers = []
        now = time.time()
        for peer in peers:
            try:
                host, port = '?', 0
                addr = getattr(peer, 'addr', None)
                if isinstance(addr, (tuple, list)) and len(addr) == 2:
                    host, port = addr
                else:
                    tp = peer.transport.getPeer()
                    host, port = tp.host, tp.port
                ver = getattr(peer, 'other_sub_version', '') or ''
                if isinstance(ver, bytes):
                    ver = ver.decode('utf-8', 'replace')
                ct = getattr(peer, 'connected_at', None) or now
                res.append(dict(
                    address='%s:%i' % (host, int(port or 0)),
                    version=ver,
                    incoming=bool(getattr(peer, 'incoming', False)),
                    uptime=max(0.0, now - ct),
                    txpool=len(getattr(peer, 'remembered_txs', {}) or {}),
                    txpool_size=getattr(peer, 'remembered_txs_size', 0),
                ))
            except Exception:
                import sys, traceback
                traceback.print_exc(file=sys.stderr)
                continue
        return res

    def node_info():
        try:
            wp = node.net.WORKER_PORT
        except Exception:
            wp = 0
        env_wp = os.environ.get('P2POOL_WORKER_PORT')
        if env_wp:
            try:
                wp = int(env_wp)
            except Exception:
                pass
        return dict(
            symbol=_sym(), name=_name(),
            version=p2pool.__version__,
            network=getattr(node.net, 'NAME', ''),
            external_host=os.environ.get('P2POOL_EXTERNAL_HOST') or None,
            external_ip='',
            worker_port=wp,
        )

    def version_signaling():
        v = node.cur_share_ver
        chain = _get_chain(_win_size())
        share_types = {}
        desired = {}
        for sh in chain:
            V = int(getattr(sh, 'VERSION', 0) or 0)
            share_types[str(V)] = share_types.get(str(V), 0) + 1
            try:
                dv = int(sh.share_data.get('desired_version', V) or V)
            except Exception:
                dv = V
            desired[str(dv)] = desired.get(str(dv), 0) + 1
        return dict(
            current_share_type=v,
            target_version=v,
            show_transition=False,
            share_types={k: dict(count=c) for k, c in share_types.items()},
            full_chain_versions={k: dict(count=c) for k, c in desired.items()},
        )

    def v36_status():
        return dict(
            auto_ratchet=dict(state='native', live_share_version=node.cur_share_ver, v36_active=False),
            share_chain=dict(v36_percentage=None),
        )

    def ban_stats():
        bans = {}
        banscores = {}
        try:
            bans = {k: v for k, v in node.p2p_node.bans.items() if v > time.time()}
            banscores = dict(node.p2p_node.banscores)
        except Exception:
            pass
        return dict(banned_count=len(bans), bans=bans, banscores=banscores)

    def _stratum_workers():
        workers = {}
        now = time.time()
        for e in list(_reg().values()):
            uname = e.get('username') or 'unknown'
            w = workers.get(uname)
            if w is None:
                w = dict(
                    username=uname, address=e.get('address'),
                    difficulty=e.get('difficulty') or 0,
                    accepted=0, rejected=0, connections=0,
                    last_share_age_s=None, state='active', connected_s=0,
                    worker=e.get('worker') or '',
                )
                workers[uname] = w
            w['connections'] += 1
            w['accepted'] += e.get('accepted', 0) or 0
            w['rejected'] += e.get('rejected', 0) or 0
            if e.get('difficulty'):
                w['difficulty'] = e['difficulty']
            ct = e.get('connected_at') or now
            w['connected_s'] = max(w['connected_s'], now - ct)
            if e.get('last_share_time'):
                age = max(0.0, now - e['last_share_time'])
                if w['last_share_age_s'] is None or age < w['last_share_age_s']:
                    w['last_share_age_s'] = age
        return workers

    def stratum_stats():
        workers = _stratum_workers()
        conns = []
        now = time.time()
        for e in list(_reg().values()):
            conns.append(dict(
                id=e.get('id'), username=e.get('username'),
                worker=e.get('worker'), address=e.get('address'),
                difficulty=e.get('difficulty'), accepted=e.get('accepted', 0),
                rejected=e.get('rejected', 0),
                connected_s=max(0.0, now - (e.get('connected_at') or now)),
                last_share_age_s=(max(0.0, now - e['last_share_time']) if e.get('last_share_time') else None),
            ))
        return dict(
            workers=workers, connections=conns,
            pool=dict(scope='node', sessions=len(conns), workers=len(workers),
                      accepted=sum(w['accepted'] for w in workers.values()),
                      rejected=sum(w['rejected'] for w in workers.values())),
        )

    def stratum_security():
        w = _stratum_workers()
        return dict(workers=w, bans=ban_stats()['banned_count'])

    def connected_miners():
        w = _stratum_workers()
        return dict(count=len(w), miners=[dict(username=k, address=v.get('address'), difficulty=v.get('difficulty')) for k, v in w.items()])

    def _miner_rates(addr):
        try:
            hr, dhr = wb.get_local_rates()
        except Exception:
            hr, dhr = {}, {}
        aw = 0.0
        for name, rate in hr.items():
            if name == addr or name.startswith(addr + '.') or name.startswith(addr + '_'):
                aw += rate
        adw = 0.0
        for name, rate in dhr.items():
            if name == addr or name.startswith(addr + '.') or name.startswith(addr + '_'):
                adw += rate
        return aw, adw

    def miner_stats(addr):
        aw, adw = _miner_rates(addr)
        lsd = {}
        try:
            lsd = get_local_stats() or {}
        except Exception:
            pass
        return dict(
            address=addr, hashrate=aw, dead_hashrate=adw,
            shares=lsd.get('shares', {}),
            difficulty=lsd.get('diff', None),
        )

    def miner_payouts(addr=''):
        try:
            txouts = get_current_txouts()
            return dict((a, v / bitcoin_data.sats_per_coin(node.net)) for a, v in txouts.items() if a == addr)
        except Exception:
            return {}

    def merged_miner_payouts(addr):
        return {}

    def current_merged_payouts():
        return _payouts_merged()

    def merged_stats():
        mw = getattr(wb, 'merged_work', None)
        chains = []
        if mw is not None:
            try:
                chains = [dict(chainid=98)] if 98 in mw.value else []
            except Exception:
                pass
        return dict(merged_chains=chains, current_merged_payouts={})

    # ---------------- broadcaster_status from real bitcoind peers ----------------
    def _map_peerinfo(pi):
        now = time.time()
        peers = []
        for p in (pi or []):
            if not isinstance(p, dict):
                continue
            try:
                ct = p.get('conntime')
                conntime = max(0.0, now - ct) if isinstance(ct, (int, float)) else 0.0
            except Exception:
                conntime = 0.0
            peers.append(dict(
                addr=p.get('addr') or '',
                subver=p.get('subver') or '',
                startingheight=p.get('startingheight'),
                conntime=conntime,
                connected=True,
                inbound=bool(p.get('inbound')),
                version=p.get('version'),
                banned=bool(p.get('banscore', 0)),
            ))
        return peers

    @defer.inlineCallbacks
    def broadcaster_status():
        try:
            pi = yield node.bitcoind.rpc_getpeerinfo()
        except Exception:
            pi = None
        if pi is None:
            defer.returnValue(dict(running=False))
        peers = _map_peerinfo(pi)
        defer.returnValue(dict(
            running=True,
            peers=peers,
            connections=len(peers),
            database_size=len(peers),
            chain=_sym(),
            version=p2pool.__version__,
        ))

    # ---------------- graph_data new streams are in web.py ----------------
    # register endpoints on new_root ("/web/...") and web_root ("/...")
    new_root.putChild(b'sync_status', WebInterface(sync_status))
    web_root.putChild(b'sync_status', WebInterface(sync_status))
    web_root.putChild(b'best_share', WebInterface(best_share))
    web_root.putChild(b'luck_stats', WebInterface(luck_stats))
    # security-hardening: disabled public endpoint peer_list
    web_root.putChild(b'node_info', WebInterface(node_info))
    web_root.putChild(b'version_signaling', WebInterface(version_signaling))
    web_root.putChild(b'v36_status', WebInterface(v36_status))
    # security-hardening: disabled public endpoint ban_stats
    web_root.putChild(b'connected_miners', WebInterface(connected_miners))
    web_root.putChild(b'stratum_stats', WebInterface(stratum_stats))
    web_root.putChild(b'stratum_security', WebInterface(stratum_security))
    web_root.putChild(b'miner_stats', WebInterface(miner_stats))
    web_root.putChild(b'miner_payouts', WebInterface(miner_payouts))
    web_root.putChild(b'merged_miner_payouts', WebInterface(merged_miner_payouts))
    web_root.putChild(b'current_merged_payouts', WebInterface(current_merged_payouts))
    # security-hardening: disabled public endpoint merged_stats
    web_root.putChild(b'recent_merged_blocks', WebInterface(lambda: []))
    web_root.putChild(b'discovered_merged_blocks', WebInterface(lambda: []))
    # security-hardening: disabled public endpoint broadcaster_status
    # security-hardening: disabled public endpoint merged_broadcaster_status
    sc_root = resource.Resource()
    web_root.putChild(b'sharechain', sc_root)

    class DeltaResource(resource.Resource):
        isLeaf = True
        def render_GET(self, request):
            since = ''
            try:
                v = request.args.get(b'since') or request.args.get('since')
                if v:
                    since = v[0].decode('utf-8', 'replace') if isinstance(v[0], bytes) else str(v[0])
            except Exception:
                pass
            request.setHeader(b'Content-Type', b'application/json')
            request.setHeader(b'Access-Control-Allow-Origin', b'*')
            try:
                payload = json.dumps(sharechain_delta(since), default=str).encode('utf-8')
            except Exception:
                import sys, traceback
                traceback.print_exc(file=sys.stderr)
                payload = b'{"error":"delta failed"}'
            return payload

    sc_root.putChild(b'window', WebInterface(sharechain_window))
    sc_root.putChild(b'tip', WebInterface(sharechain_tip))
    sc_root.putChild(b'delta', DeltaResource())
    sc_root.putChild(b'stats', WebInterface(sharechain_stats))
    pplns_root = resource.Resource()
    web_root.putChild(b'pplns', pplns_root)
    pplns_root.putChild(b'current', WebInterface(pplns_current))
    pplns_root.putChild(b'miner', WebInterface(pplns_miner))

    # ---------------- SSE /sharechain/stream ----------------
    sse_clients = set()
    last_tip = {'h': None}

    class StreamResource(resource.Resource):
        isLeaf = True
        def render_GET(self, request):
            if len(sse_clients) >= 50:
                request.setResponseCode(503)
                request.setHeader(b'Content-Type', b'text/plain')
                return b'busy'
            request.setHeader(b'Content-Type', b'text/event-stream')
            request.setHeader(b'Cache-Control', b'no-cache')
            request.setHeader(b'Access-Control-Allow-Origin', b'*')
            request.setHeader(b'X-Accel-Buffering', b'no')
            request.write(b'retry: 3000\n\n')
            request.write(b'data: {"connected":true}\n\n')
            try:
                best = _best()
                if best is not None:
                    request.write(('data: ' + json.dumps(dict(hash=_short(best.hash), height=node.tracker.get_height(_best_hash()))) + '\n\n').encode())
            except Exception:
                pass
            sse_clients.add(request)
            def cleanup(_):
                sse_clients.discard(request)
            request.notifyFinish().addBoth(cleanup)
            return NOT_DONE_YET

    sc_root.putChild(b'stream', StreamResource())

    def _push_tip(*a):
        best = _best()
        if best is None:
            return
        h = _short(best.hash)
        if h == last_tip['h']:
            return
        last_tip['h'] = h
        try:
            height = node.tracker.get_height(_best_hash())
        except Exception:
            height = 0
        msg = ('data: ' + json.dumps(dict(hash=h, height=height)) + '\n\n').encode()
        for rq in list(sse_clients):
            try:
                rq.write(msg)
            except Exception:
                sse_clients.discard(rq)
    try:
        node.best_share_var.changed.watch(lambda _: _push_tip())
    except Exception:
        pass

    def _sse_heartbeat():
        for rq in list(sse_clients):
            try:
                rq.write(b': ping\n\n')
            except Exception:
                sse_clients.discard(rq)
    hb = deferral.RobustLoopingCall(_sse_heartbeat)
    hb.start(20)

    # ---------------- multi-pool API: /api/pools, /api/node_topology, /api/<id>/... ----------------
    agent = Agent(reactor)

    class ProxyResource(resource.Resource):
        isLeaf = False
        def __init__(self, pool, parts=()):
            resource.Resource.__init__(self)
            self.pool = pool
            self.parts = tuple(parts)
        def getChild(self, name, request):
            if isinstance(name, bytes):
                name = name.decode('utf-8', 'replace')
            return ProxyResource(self.pool, self.parts + (name,))
        def render_GET(self, request):
            base = (self.pool.get('local_url') or self.pool.get('direct_url') or '').rstrip('/')
            if not base:
                request.setResponseCode(404)
                return b'no upstream url for pool'
            path = '/'.join(urllib.parse.quote(p, safe=':@!$&\'()*+,;=-._~') for p in self.parts)
            q = request.uri.split(b'?', 1)
            qs = ('?' + q[1].decode('latin1')) if len(q) > 1 else ''
            url = '%s/%s%s' % (base, path, qs)
            @defer.inlineCallbacks
            def fetch():
                try:
                    resp = yield agent.request(b'GET', url.encode('utf-8'), Headers({b'User-Agent': [b'p2pool-web-proxy']}))
                    body = yield readBody(resp)
                    ct = resp.headers.getRawHeaders(b'Content-Type', [b'application/json'])[0]
                    defer.returnValue((resp.code, ct, body))
                except Exception as e:
                    defer.returnValue((502, b'text/plain', ('proxy error: %s' % (e,)).encode()))
            def done(res):
                code, ct, body = res
                request.setResponseCode(code)
                request.setHeader(b'Content-Type', ct)
                request.setHeader(b'Access-Control-Allow-Origin', b'*')
                request.write(body)
                request.finish()
            d = fetch()
            d.addCallback(done)
            d.addErrback(lambda f: log.err(f))
            return NOT_DONE_YET

    class ApiRoot(resource.Resource):
        isLeaf = False
        def getChild(self, name, request):
            if isinstance(name, bytes):
                name = name.decode('utf-8', 'replace')
            if name == 'pools':
                return WebInterface(pools_public)
            if name == 'node_topology':
                def _topology():
                    sym = _sym()
                    try:
                        npeers = len(node.p2p_node.peers)
                    except Exception:
                        npeers = 0
                    try:
                        nheight = node.bitcoind_work.value['height']
                    except Exception:
                        nheight = None
                    coins = [dict(coin=sym, peers=npeers, synced=node.best_share_var.value is not None,
                                  height=nheight, primary=True)]
                    return dict(coins=coins, node_symbol=sym)
                return WebInterface(_topology)
            if name == 'negotiate':
                return WebInterface(lambda: dict(apiVersion='1.0'))
            for p in load_pools():
                if p['id'] == name:
                    return ProxyResource(p)
            return resource.NoResource()

    web_root.putChild(b'api', ApiRoot())
    return dict(pools_file=pools_file)
