import os
import sys
import time

from twisted.internet import defer
from twisted.python import log

import p2pool
from p2pool.bitcoin import data as bitcoin_data
import binascii
from p2pool.util import deferral, jsonrpc, pack, block_spool
txlookup = {}

def parse_supported_softforks(blockchaininfo, dep=None):
    """Extract supported deployments from old/new getblockchaininfo and
    getdeploymentinfo responses (Core <=23 softforks, 24-30 deployments, 31+ script_flags)."""
    softforks_supported = set()
    sf = blockchaininfo.get('softforks') if isinstance(blockchaininfo, dict) else None
    if isinstance(sf, dict):
        for k, v in sf.items():
            if isinstance(v, dict) and v.get('active') is False:
                continue
            softforks_supported.add(k)
    elif isinstance(sf, list):
        for item in sf:
            if isinstance(item, str):
                softforks_supported.add(item)
            elif isinstance(item, dict) and 'id' in item:
                softforks_supported.add(item['id'])
    b9 = blockchaininfo.get('bip9_softforks') if isinstance(blockchaininfo, dict) else None
    if isinstance(b9, dict):
        softforks_supported.update(b9.keys())
    elif isinstance(b9, list):
        for item in b9:
            if isinstance(item, str):
                softforks_supported.add(item)
            elif isinstance(item, dict) and 'id' in item:
                softforks_supported.add(item['id'])
    if isinstance(dep, dict):
        # v31+: script_flags is the authoritative list (v32 removed taproot
        # from deployments, leaving only buried deployments there).
        flag_map = {
            'WITNESS': 'segwit',
            'TAPROOT': 'taproot',
            'CHECKLOCKTIMEVERIFY': 'bip65',
            'CHECKSEQUENCEVERIFY': 'csv',
        }
        for flag in dep.get('script_flags') or []:
            if isinstance(flag, str) and flag in flag_map:
                softforks_supported.add(flag_map[flag])
        for name, info in (dep.get('deployments') or {}).items():
            if isinstance(info, dict) and info.get('active') is False:
                continue
            softforks_supported.add(name)
    return softforks_supported

@deferral.retry('Error while checking Bitcoin connection:', 1)
@defer.inlineCallbacks
def check(bitcoind, net, args):
    if not (yield net.PARENT.RPC_CHECK(bitcoind)):
        print("    Check failed! Make sure that you're connected to the right bitcoind with --bitcoind-rpc-port, and that it has finished syncing!", file=sys.stderr)
        raise deferral.RetrySilentlyException()
    
    version_check_result = net.VERSION_CHECK((yield bitcoind.rpc_getnetworkinfo())['version'])
    if version_check_result == True: version_check_result = None # deprecated
    if version_check_result == False: version_check_result = 'Coin daemon too old! Upgrade!' # deprecated
    if version_check_result is not None:
        print('    ' + version_check_result, file=sys.stderr)
        raise deferral.RetrySilentlyException()
    
    try:
        blockchaininfo = yield bitcoind.rpc_getblockchaininfo()
        dep = None
        if getattr(net, 'SOFTFORKS_REQUIRED', set()) and not parse_supported_softforks(blockchaininfo):
            try:
                dep = yield bitcoind.rpc_getdeploymentinfo()
            except Exception:
                dep = None
        softforks_supported = parse_supported_softforks(blockchaininfo, dep)
    except jsonrpc.Error_for_code(-32601): # Method not found
        softforks_supported = set()
    unsupported_forks = getattr(net, 'SOFTFORKS_REQUIRED', set()) - softforks_supported
    if unsupported_forks:
        print("You are running a coin daemon that does not support all of the ")
        print("forking features that have been activated on this blockchain.")
        print("Consequently, your node may mine invalid blocks or may mine blocks that")
        print("are not part of the Nakamoto consensus blockchain.\n")
        print("Missing fork features:", ', '.join(unsupported_forks))
        if not args.allow_obsolete_bitcoind:
            print("\nIf you know what you're doing, this error may be overridden by running p2pool")
            print("with the '--allow-obsolete-bitcoind' command-line option.\n\n\n")
            raise deferral.RetrySilentlyException()

@deferral.retry('Error getting work from bitcoind:', 3)
@defer.inlineCallbacks
def getwork(bitcoind, net, use_getblocktemplate=False, txidcache=None, feecache=None, feefifo=None, known_txs=None):
    if txidcache is None: txidcache = {}
    if feecache is None: feecache = {}
    if feefifo is None: feefifo = []
    if known_txs is None: known_txs = {}
    def go():
        if use_getblocktemplate:
            rules = getattr(net, 'GBT_RULES', None)
            if rules is None:
                rules = ['segwit', 'mweb'] if 'mweb' in getattr(net, 'SOFTFORKS_REQUIRED', set()) else ['segwit']
            return bitcoind.rpc_getblocktemplate(dict(mode='template', rules=list(rules)))
        else:
            return bitcoind.rpc_getmemorypool()
    try:
        start = time.time()
        work = yield go()
        end = time.time()
    except jsonrpc.Error_for_code(-32601): # Method not found
        use_getblocktemplate = not use_getblocktemplate
        try:
            start = time.time()
            work = yield go()
            end = time.time()
        except jsonrpc.Error_for_code(-32601): # Method not found
            print('Error: Bitcoin version too old! Upgrade to v0.5 or newer!', file=sys.stderr)
            raise deferral.RetrySilentlyException()

    if 'start' not in txidcache: # cleared every 30 min
        txidcache['start'] = time.time()

    t0 = time.time()
    raw_txs = work['transactions']
    gbt_dict_mode = bool(raw_txs) and isinstance(raw_txs[0], dict) and ('data' in raw_txs[0]) and ('hash' in raw_txs[0])
    if gbt_dict_mode:
        # Bitcoin Core getblocktemplate returns tx dicts with data/txid/hash/fee/weight.
        # They are kept raw: no Python transaction parsing is needed here.
        transactions_out = raw_txs
        txhashes = []
        for xk in raw_txs:
            hh = xk.get('hash')
            if hh:
                if hh in txidcache:
                    txhashes.append(txidcache[hh])
                else:
                    hv = bitcoin_data.hex_to_hash(hh)
                    txidcache[hh] = hv
                    txhashes.append(hv)
            else:
                txhashes.append(None)
        transaction_fees_out = [xk.get('fee', None) for xk in raw_txs]
        cachehits = cachemisses = knownhits = knownmisses = 0
        if time.time() - txidcache.get('start', time.time()) > 30*60.:
            txidcache.clear()
            txidcache['start'] = time.time()
    else:
        unpacked_transactions = []
        txhashes = []
        cachehits = 0
        cachemisses = 0
        knownhits = 0
        knownmisses = 0
        for x in raw_txs:
            fee = x.get('fee', None) if isinstance(x, dict) else None
            x = x['data'] if isinstance(x, dict) else x
            packed = None
            if x in txidcache:
                cachehits += 1
                txid = txidcache[x]
                txhashes.append(txid)
            else:
                cachemisses += 1
                packed = bytes.fromhex(x)
                txid = bitcoin_data.hash256(packed)
                txidcache[x] = txid
                txhashes.append(txid)
            if txid in known_txs:
                knownhits += 1
                unpacked = known_txs[txid]
            else:
                knownmisses += 1
                if not packed:
                    packed = bytes.fromhex(x)
                unpacked = bitcoin_data.tx_type.unpack(packed)
            unpacked_transactions.append(unpacked)
            if txid not in feecache:
                feecache[txid] = fee
                feefifo.append(txid)
        transactions_out = unpacked_transactions
        transaction_fees_out = [xk.get('fee', None) if isinstance(xk, dict) else None for xk in raw_txs]
        if time.time() - txidcache['start'] > 30*60.:
            keepers = {(xk['data'] if isinstance(xk, dict) else xk): txid for xk, txid in zip(raw_txs, txhashes)}
            txidcache.clear()
            txidcache.update(keepers)
            while len(feefifo) > 100000:
                del feecache[feefifo.pop(0)]

    ecash = get_ecash_work(work, net) if getattr(net.PARENT, 'ECASH_RULES', False) else {}
    if ecash:
        winners = yield get_ecash_staking_winners(bitcoind, work['previousblockhash'])
        if winners is not None:
            staking_winners[int(work['previousblockhash'], 16)] = winners
            while len(staking_winners) > 50:
                del staking_winners[next(iter(staking_winners))]

    if 'height' not in work:
        work['height'] = (yield bitcoind.rpc_getblock(work['previousblockhash']))['height'] + 1
    elif p2pool.DEBUG:
        assert work['height'] == (yield bitcoind.rpc_getblock(work['previousblockhash']))['height'] + 1

    t1 = time.time()
    if p2pool.BENCH: print("%8.3f ms for helper.py:getwork(). Cache: %i hits %i misses, %i known_tx %i unknown %i cached" % ((t1 - t0)*1000., cachehits, cachemisses, knownhits, knownmisses, len(txidcache)))
    new_work = dict(
        version=work['version'],
        previous_block=int(work['previousblockhash'], 16),
        transactions=transactions_out,
        transaction_hashes=txhashes,
        transaction_fees=transaction_fees_out,
        subsidy=work['coinbasevalue'],
        time=work['time'] if 'time' in work else work['curtime'],
        bits=bitcoin_data.FloatingIntegerType().unpack(bytes.fromhex(work['bits'])[::-1]) if isinstance(work['bits'], str) else bitcoin_data.FloatingInteger(work['bits']),
        coinbaseflags=bytes.fromhex(work['coinbaseflags']) if 'coinbaseflags' in work else b''.join(bytes.fromhex(x) for x in work['coinbaseaux'].values()) if 'coinbaseaux' in work else b'',
        height=work['height'],
        rules=work.get('rules', []),
        mintime=work.get('mintime'),
        curtime=work.get('curtime') or work.get('time'),
        weightlimit=work.get('weightlimit'),
        sizelimit=work.get('sizelimit'),
        sigoplimit=work.get('sigoplimit'),
        last_update=time.time(),
        use_getblocktemplate=use_getblocktemplate,
        latency=end - start,
        mweb='01' + work['mweb'] if 'mweb' in work else '',
        **ecash
    )
    defer.returnValue(new_work)

# previous block hash (int) -> frozenset of payout scripts our node accepts as staking
# reward winners for the block built on it. Read by data.ECashShare.check().
staking_winners = {}

def get_ecash_work(work, net):
    '''Parse the eCash-specific getblocktemplate fields into the coinbase outputs
    that must be paid before the PPLNS split (see Bitcoin ABC src/rpc/mining.cpp).
    Supports both default coinbasetxn shape and -simplegbt top-level shape.'''
    parent = net.PARENT
    coinbasevalue = int(work['coinbasevalue'])
    height = int(work.get('height') or 0)
    coinbasetxn = work.get('coinbasetxn') or {}

    # --- miner fund (32% since Cowperthwaite; fail closed if missing/underpaid) ---
    mf_script = None
    mf_value = None
    if isinstance(coinbasetxn, dict) and 'minerfund' in coinbasetxn:
        minerfund = coinbasetxn['minerfund']
        addresses = minerfund.get('addresses') or []
        if not addresses:
            raise ValueError('getblocktemplate minerfund has no addresses (is -enableminerfund=0 set?)')
        scripts = [bitcoin_data.address_to_script2(addr, parent) for addr in addresses]
        known = [x for x in scripts if x in parent.MINER_FUND_SCRIPTS]
        if not known:
            raise ValueError('Node reports unknown miner fund addresses %r; update MINER_FUND_SCRIPTS in p2pool/bitcoin/networks/%s.py' % (addresses, parent.NAME))
        mf_script = known[0]
        mf_value = int(minerfund.get('minimumvalue') or 0)
    elif isinstance(work.get('minerfund'), dict) and 'script' in work['minerfund']:
        # -simplegbt=1 shape: top-level {script: hex, amount: int}
        mf_simple = work['minerfund']
        mf_script = bytes.fromhex(mf_simple['script'])
        if mf_script not in parent.MINER_FUND_SCRIPTS:
            raise ValueError('simplegbt minerfund script %s is not in MINER_FUND_SCRIPTS' % (mf_simple['script'],))
        mf_value = int(mf_simple.get('amount') or 0)
    else:
        raise ValueError('getblocktemplate has no minerfund (coinbasetxn or simplegbt). Is this a Bitcoin ABC (eCash) node?')
    if mf_value < parent.MINER_FUND_RATIO * coinbasevalue // 100:
        raise ValueError('getblocktemplate minerfund minimumvalue %d is below required %d' % (mf_value, parent.MINER_FUND_RATIO * coinbasevalue // 100))
    reserved_outputs = [dict(value=mf_value, script=mf_script)]

    # --- staking rewards (10% from Cowperthwaite height 818669; fail closed) ---
    staking_required = (height == 0 or height >= getattr(parent, 'STAKING_REWARD_HEIGHT', 818669))
    stk_script = None
    stk_value = None
    if isinstance(coinbasetxn, dict) and 'stakingrewards' in coinbasetxn:
        stakingrewards = coinbasetxn['stakingrewards']
        payout = stakingrewards.get('payoutscript') or {}
        if payout.get('hex'):
            stk_script = bytes.fromhex(payout['hex'])
            stk_value = int(stakingrewards.get('minimumvalue') or 0)
    elif isinstance(work.get('stakingrewards'), dict) and 'script' in work['stakingrewards']:
        # -simplegbt=1 shape
        stk_script = bytes.fromhex(work['stakingrewards']['script'])
        stk_value = int(work['stakingrewards'].get('amount') or 0)
    if stk_script is None:
        if staking_required:
            raise ValueError('getblocktemplate has no stakingrewards payout script (is -avalanchestakingrewards=1 and Avalanche ready?)')
    else:
        if staking_required and stk_value < parent.STAKING_REWARD_RATIO * coinbasevalue // 100:
            raise ValueError('getblocktemplate staking reward minimumvalue %d is below required %d' % (stk_value, parent.STAKING_REWARD_RATIO * coinbasevalue // 100))
        reserved_outputs.append(dict(value=stk_value, script=stk_script))

    rtt_target = None
    rtt = work.get('rtt')
    if isinstance(rtt, dict) and rtt.get('nexttarget'):
        rtt_target = bitcoin_data.FloatingIntegerType().unpack(bytes.fromhex(rtt['nexttarget'])[::-1]).target
    return dict(
        reserved_outputs=reserved_outputs,
        payout_subsidy=coinbasevalue - sum(o['value'] for o in reserved_outputs), # what PPLNS actually splits
        rtt_target=rtt_target,
    )

@defer.inlineCallbacks
def get_ecash_staking_winners(bitcoind, previousblockhash):
    '''All payout scripts the node accepts as staking reward winners, or None if unknown.'''
    try:
        winners = yield bitcoind.rpc_getstakingreward(previousblockhash)
    except jsonrpc.Error as e:
        if getattr(get_ecash_staking_winners, '_last_err', None) != str(e):
            get_ecash_staking_winners._last_err = str(e)
            print('Warning: getstakingreward(%s) failed: %s' % (previousblockhash, e))
        defer.returnValue(None)
    defer.returnValue(frozenset(bytes.fromhex(w['hex']) for w in winners) or None)

@deferral.retry('Error submitting primary block: (will retry)', 10, 10)
def submit_block_p2p(block, factory, net):
    if factory.conn.value is None:
        print('No bitcoind connection when block submittal attempted! %s%064x' % (net.PARENT.BLOCK_EXPLORER_URL_PREFIX, bitcoin_data.hash256(bitcoin_data.block_header_type.pack(block['header']))), file=sys.stderr)
        raise deferral.RetrySilentlyException()
    factory.conn.value.send_block(block=block)

def retry_rpc_forever(func, args, label, key, delay=10, net_name=None,
                      block_height=None, prev_hash=None,
                      rpc_getblockheader=None, rpc_getblockcount=None,
                      existing_path=None):
    return block_spool.retry_rpc_forever(
        func, args, label, key, delay=delay, net_name=net_name,
        block_height=block_height, prev_hash=prev_hash,
        rpc_getblockheader=rpc_getblockheader,
        rpc_getblockcount=rpc_getblockcount, existing_path=existing_path)


@defer.inlineCallbacks
def _submit_primary_spooled(spool_path, payload, ignore_failure, bitcoind,
                            bitcoind_work, net):
    hex_full = payload.get('hex')
    hex_plain = payload.get('hex_plain', hex_full)
    if not hex_full:
        print('Warning: pending block spool has no block hex: %s' % (spool_path,), file=sys.stderr)
        defer.returnValue(None)
    block_hash_str = payload.get('hash', '')
    block_height = payload.get('height')
    prev_hash = payload.get('prev_hash')
    expected = payload.get('expected', True)
    if block_height is None and prev_hash:
        try:
            hdr = yield bitcoind.rpc_getblockheader(prev_hash)
            if isinstance(hdr, dict) and hdr.get('height') is not None:
                block_height = int(hdr['height']) + 1
                payload['height'] = block_height
                if spool_path and payload.get('spool_key'):
                    block_spool.save_pending(
                        getattr(net, 'NAME', 'unknown'), 'primary',
                        payload['spool_key'], payload)
        except Exception:
            pass
    use_gbt = bool(bitcoind_work.value.get('use_getblocktemplate', True))

    @defer.inlineCallbacks
    def submit_once():
        if use_gbt:
            try:
                result = yield bitcoind.rpc_submitblock(hex_full)
            except jsonrpc.Error_for_code(-32601):
                result = yield bitcoind.rpc_getblocktemplate(
                    dict(mode='submit', data=hex_plain))
            defer.returnValue(result)
        else:
            result = yield bitcoind.rpc_getmemorypool(hex_plain)
            defer.returnValue(bool(result))

    label = 'Error submitting block %s' % (block_hash_str or os.path.basename(spool_path or '?'))
    result = yield block_spool.submit_until_done(
        submit_once, label, delay=10,
        rpc_getblockheader=getattr(bitcoind, 'rpc_getblockheader', None),
        rpc_getblockcount=getattr(bitcoind, 'rpc_getblockcount', None),
        prev_hash=prev_hash, block_height=block_height)
    success = block_spool.is_accepted_result(result)
    if success:
        block_spool.clear_pending(spool_path)
    if (not success and expected and not ignore_failure) or (success and not expected):
        print('Block submittal result: %s (%r) Expected: %s' %
              (success, result, expected), file=sys.stderr)
    defer.returnValue(None)


@defer.inlineCallbacks
def submit_block_rpc(block, ignore_failure, bitcoind, bitcoind_work, net,
                     block_height=None):
    # hack: manually serialize blocks with hex transactions instead of using bitcoin/data.py
    hexed_block = binascii.hexlify(bitcoin_data.block_header_type.pack(block['header'])).decode() + \
                  binascii.hexlify(pack.VarIntType().pack(len(block['txs']))).decode() + \
                  ''.join(block['txs'])
    mweb = block.get('mweb', bitcoind_work.value.get('mweb', ''))
    header_bytes = bitcoin_data.block_header_type.pack(block['header'])
    block_hash = bitcoin_data.hash256(header_bytes)
    prev_hash = '%064x' % block['header']['previous_block']
    if block_height is None:
        try:
            if (bitcoind_work.value.get('previous_block') == block['header']['previous_block']
                    and bitcoind_work.value.get('height') is not None):
                block_height = int(bitcoind_work.value['height'])
        except Exception:
            block_height = None
    success_expected = net.PARENT.POW_FUNC(header_bytes) <= block['header']['bits'].target
    spool_key = 'primary-%064x' % block_hash
    payload = {
        'hex': hexed_block + mweb,
        'hex_plain': hexed_block,
        'hash': '%064x' % block_hash,
        'prev_hash': prev_hash,
        'height': block_height,
        'expected': bool(success_expected),
        'ignore_failure': bool(ignore_failure),
        'network': getattr(net, 'NAME', ''),
        'spool_key': spool_key,
    }
    spool_path = block_spool.save_pending(
        getattr(net, 'NAME', 'unknown'), 'primary', spool_key, payload)
    yield _submit_primary_spooled(
        spool_path, payload, ignore_failure, bitcoind, bitcoind_work, net)


def recover_pending_blocks(bitcoind, bitcoind_work, net):
    net_name = getattr(net, 'NAME', 'unknown')
    entries = block_spool.list_pending(net_name, kind='primary')
    if not entries:
        return
    print('Recovering %d saved block(s) for network %s...' %
          (len(entries), net_name))
    for entry in entries:
        payload = entry.get('payload') or {}
        if not payload.get('hex'):
            print('Warning: pending block file without hex, skipping: %s' %
                  (entry.get('path'),), file=sys.stderr)
            continue
        payload.setdefault('spool_key', entry.get('key'))
        payload.setdefault('expected', True)
        payload.setdefault('ignore_failure', True)
        print('  Retrying saved block %s height=%s from %s' %
              (payload.get('hash', '?'), payload.get('height'),
               entry.get('path')))
        d = _submit_primary_spooled(
            entry.get('path'), payload, payload.get('ignore_failure', True),
            bitcoind, bitcoind_work, net)
        d.addErrback(lambda err, p=entry.get('path'): log.err(
            err, 'Error recovering pending block %s' % (p,)))


def submit_block(block, ignore_failure, node, block_height=None):
    # fixme: in bitcoin/data.py, block_type needs to be updated to accept hex raw transactions
    # submit_block_p2p(block, node.factory, node.net)
    submit_block_rpc(block, ignore_failure, node.bitcoind,
                     node.bitcoind_work, node.net, block_height=block_height)


@defer.inlineCallbacks
def check_block_header(bitcoind, block_hash):
    try:
        yield bitcoind.rpc_getblockheader(block_hash)
    except jsonrpc.Error_for_code(-5):
        defer.returnValue(False)
    else:
        defer.returnValue(True)
