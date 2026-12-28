"""Issued assets (Liquid) in lightningd's own wallet: an output holds one
asset, so ours are L-BTC coins (listfunds' `outputs`) or asset coins
(`asset_outputs`), never both.  They share addresses, keys, reservations and
signing, but asset units must never be taken for sats.

    TEST_NETWORK=liquid-regtest pytest tests/test_asset_wallet.py
"""
from fixtures import *  # noqa: F401,F403
from decimal import Decimal
from pyln.client import RpcError
from utils import only_one, sync_blockheight, wait_for, TEST_NETWORK

import os
import pytest
import subprocess

pytestmark = pytest.mark.skipif(TEST_NETWORK != 'liquid-regtest', reason='Liquid only')

FEE = 500
COIN = 10**8
UNITS = 10**10      # 100 whole coins: as sats, 100 L-BTC


def units(amount):
    """elementsd's decimal amounts in base units."""
    return round(Decimal(str(amount)) * COIN)


def coins(amount):
    """Base units as elementsd takes amounts."""
    return '{}.{:08d}'.format(amount // COIN, amount % COIN)


def issue(bitcoind):
    bitcoind.rpc.syncwithvalidationinterfacequeue()
    asset = bitcoind.rpc.issueasset(1000, 0, False)['asset']
    bitcoind.generate_block(1)
    return asset


def lbtc_id(bitcoind):
    return bitcoind.rpc.dumpassetlabels()['bitcoin']


def send_to(bitcoind, addr, amount, asset=None):
    """elementsd pays amount base units (of L-BTC, or asset) to addr."""
    args = [addr, coins(amount)]
    if asset:
        args += ['', '', False, False, None, None, None, asset]
    return bitcoind.rpc.sendtoaddress(*args)


def pay_many(bitcoind, outs):
    """One explicit transaction of elementsd's paying outs [(addr, units, asset)]."""
    raw = bitcoind.rpc.createrawtransaction(
        [], [{addr: coins(amount), 'asset': asset} for addr, amount, asset in outs])
    raw = bitcoind.rpc.fundrawtransaction(raw)['hex']
    raw = bitcoind.rpc.blindrawtransaction(raw)
    return bitcoind.rpc.sendrawtransaction(bitcoind.rpc.signrawtransactionwithwallet(raw)['hex'])


def addr(node):
    return node.rpc.newaddr('bech32')['bech32']


def coins_of(node, spent=False):
    """(L-BTC coins, asset coins) as listfunds has them."""
    funds = node.rpc.listfunds(spent=spent)
    return funds['outputs'], funds['asset_outputs']


def sats(node):
    return sum(int(o['amount_msat']) for o in coins_of(node)[0]) // 1000


def held(node, asset):
    return sum(o['units'] for o in coins_of(node)[1] if o['asset'] == asset)


def mine(bitcoind, nodes, *txids, blocks=1):
    bitcoind.generate_block(blocks, wait_for_mempool=list(txids) or 0)
    sync_blockheight(bitcoind, nodes)


def fund(bitcoind, node, asset, amount=UNITS, lbtc=10**6):
    """Give node one coin of asset and (unless 0) one of L-BTC, confirmed."""
    txids = [send_to(bitcoind, addr(node), amount, asset)]
    if lbtc:
        txids.append(send_to(bitcoind, addr(node), lbtc))
    mine(bitcoind, [node], *txids)


def asset_pset(bitcoind, node, dest, asset, amount, fee=FEE):
    """A PSET spending node's first coin of asset and first L-BTC coin."""
    lbtcs, assets = coins_of(node)
    a = [o for o in assets if o['asset'] == asset][0]
    b = lbtcs[0]
    outs = [{dest: coins(amount), 'asset': asset}]
    if a['units'] > amount:
        outs.append({addr(node): coins(a['units'] - amount), 'asset': asset})
    outs += [{addr(node): coins(int(b['amount_msat']) // 1000 - fee)}, {'fee': coins(fee)}]
    return bitcoind.rpc.createpsbt([{'txid': o['txid'], 'vout': o['output']} for o in (a, b)],
                                   outs), a, b


def sign_and_send(node, psbt):
    node.rpc.reserveinputs(psbt)
    return node.rpc.sendpsbt(node.rpc.signpsbt(psbt)['signed_psbt'])['txid']


def test_receive_and_send(node_factory, bitcoind):
    """An asset paid to an ordinary address is ours, and goes out again with
    the ordinary commands, paid for with L-BTC from the same wallet."""
    asset = issue(bitcoind)
    l1 = node_factory.get_node()
    assert coins_of(l1) == ([], [])

    dest = addr(l1)
    txid = send_to(bitcoind, dest, UNITS, asset)
    mine(bitcoind, [l1], txid)
    coin = only_one(coins_of(l1)[1])
    assert coins_of(l1)[0] == []
    assert (coin['txid'], coin['asset'], coin['units']) == (txid, asset, UNITS)
    assert coin['address'] == dest
    assert (coin['status'], coin['reserved']) == ('confirmed', False)
    assert coin['blockheight'] == bitcoind.rpc.getblockcount()
    assert 'amount_msat' not in coin

    mine(bitcoind, [l1], send_to(bitcoind, addr(l1), 10**6))
    out = bitcoind.getnewaddress()
    psbt, a, b = asset_pset(bitcoind, l1, out, asset, 4 * 10**9)
    txid = sign_and_send(l1, psbt)

    # Our change is known at once, unconfirmed.
    assert {o['status'] for o in coins_of(l1)[1] if o['txid'] == txid} == {'unconfirmed'}
    mine(bitcoind, [l1], txid)
    assert held(l1, asset) == UNITS - 4 * 10**9
    assert sats(l1) == 10**6 - FEE
    assert sum(units(u['amount']) for u in bitcoind.rpc.listunspent(1, 999999, [out])
               if u['asset'] == asset) == 4 * 10**9
    # Spent coins only show if asked for.
    assert a['txid'] not in [o['txid'] for o in coins_of(l1)[1]]
    old = only_one([o for o in coins_of(l1, spent=True)[1] if o['txid'] == a['txid']])
    assert old['status'] == 'spent'
    # It survives a restart, and nothing went wrong on the way.
    l1.restart()
    assert (held(l1, asset), sats(l1)) == (UNITS - 4 * 10**9, 10**6 - FEE)
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


# bwatch (--experimental-bwatch) is lightningd's other way of finding coins.
BWATCH = {'experimental-bwatch': None, 'bwatch-poll-interval': 500, 'rescan': 0}


@pytest.mark.parametrize("opts", [{}, BWATCH], ids=['topology', 'bwatch'])
def test_one_tx_many_assets(node_factory, bitcoind, opts):
    """One transaction paying us L-BTC and two assets: each output is counted
    once, for what it holds, and the L-BTC ledger only knows the L-BTC."""
    lbtc, a1, a2 = lbtc_id(bitcoind), issue(bitcoind), issue(bitcoind)
    l1 = node_factory.get_node(options=opts)
    # The numbers match: only the asset tells them apart.
    txid = pay_many(bitcoind, [(addr(l1), 10**6, lbtc), (addr(l1), 10**6, a1),
                               (addr(l1), 2 * 10**6, a2)])
    mine(bitcoind, [l1], txid)
    wait_for(lambda: len(coins_of(l1)[1]) == 2)
    lbtcs, assets = coins_of(l1)
    assert [int(o['amount_msat']) for o in lbtcs] == [10**9]
    assert sorted((o['asset'], o['units']) for o in assets) == \
        sorted([(a1, 10**6), (a2, 2 * 10**6)])
    assert {o['txid'] for o in lbtcs + assets} == {txid}

    # Seeing the blocks again changes nothing.
    l1.restart()
    mine(bitcoind, [l1])
    wait_for(lambda: len(coins_of(l1)[1]) == 2)
    assert (sats(l1), held(l1, a1), held(l1, a2)) == (10**6, 10**6, 2 * 10**6)
    wallet = only_one([a for a in l1.rpc.call('bkpr-listbalances', {})['accounts']
                       if a['account'] == 'wallet'])
    assert [b['balance_msat'] for b in wallet['balances']] == [10**9]
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


def test_spend_with_bwatch(node_factory, bitcoind):
    """bwatch also notices asset coins being spent."""
    asset = issue(bitcoind)
    l1 = node_factory.get_node(options=BWATCH)
    fund(bitcoind, l1, asset)
    wait_for(lambda: held(l1, asset) == UNITS and sats(l1) == 10**6)
    psbt, a, _ = asset_pset(bitcoind, l1, bitcoind.getnewaddress(), asset, UNITS - 7)
    mine(bitcoind, [l1], sign_and_send(l1, psbt))
    wait_for(lambda: held(l1, asset) == 7)
    wait_for(lambda: only_one([o for o in coins_of(l1, spent=True)[1]
                               if o['txid'] == a['txid']])['status'] == 'spent')
    assert sats(l1) == 10**6 - FEE
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


def test_lbtc_commands_ignore_assets(node_factory, bitcoind):
    """Nothing that spends L-BTC sees asset coins, whatever their number."""
    asset = issue(bitcoind)
    l1, l2 = node_factory.get_nodes(2)
    l1.rpc.connect(l2.info['id'], 'localhost', l2.port)
    # A lot of the asset, no L-BTC: we can't afford anything.
    fund(bitcoind, l1, asset, lbtc=0)
    coin = only_one(coins_of(l1)[1])
    outpoint = '{}:{}'.format(coin['txid'], coin['output'])
    for cmd, params in (
            ('fundpsbt', {'satoshi': 1000, 'feerate': '253perkw', 'startweight': 250}),
            ('fundpsbt', {'satoshi': 'all', 'feerate': '253perkw', 'startweight': 250}),
            ('withdraw', {'destination': bitcoind.getnewaddress(), 'satoshi': 1000}),
            ('withdraw', {'destination': bitcoind.getnewaddress(), 'satoshi': 'all'}),
            ('fundchannel', {'id': l2.info['id'], 'amount': 100000})):
        with pytest.raises(RpcError, match='(?i)afford|insufficient|not enough'):
            l1.rpc.call(cmd, params)
    # Nor may anyone ask for it by name.
    for cmd, params in (
            ('utxopsbt', {'satoshi': 0, 'feerate': '253perkw', 'startweight': 250,
                          'utxos': [outpoint]}),
            ('withdraw', {'destination': bitcoind.getnewaddress(), 'satoshi': 'all',
                          'utxos': [outpoint]})):
        with pytest.raises(RpcError, match='holds asset {}'.format(asset)):
            l1.rpc.call(cmd, params)
    assert only_one(coins_of(l1)[1])['reserved'] is False

    # With L-BTC, emptying the wallet takes that only.
    mine(bitcoind, [l1], *[send_to(bitcoind, addr(l1), 10**5) for _ in range(3)])
    txid = l1.rpc.withdraw(bitcoind.getnewaddress(), 'all')['txid']
    assert len(bitcoind.rpc.getrawtransaction(txid, True)['vin']) == 3
    mine(bitcoind, [l1], txid)
    assert (sats(l1), held(l1, asset)) == (0, UNITS)

    # So does a channel.
    mine(bitcoind, [l1], send_to(bitcoind, addr(l1), 10**6))
    res = l1.rpc.fundchannel(l2.info['id'], 'all')
    assert held(l1, asset) == UNITS
    mine(bitcoind, [l1, l2], res['txid'])
    assert held(l1, asset) == UNITS
    assert not l1.daemon.is_in_log(r'\*\*BROKEN\*\*')


@pytest.mark.parametrize("opts", [{}, BWATCH], ids=['topology', 'bwatch'])
def test_asset_does_not_pay_invoice(node_factory, bitcoind, opts):
    """An L-BTC invoice's on-chain address paid in an asset stays unpaid."""
    asset = issue(bitcoind)
    l1 = node_factory.get_node(options={'invoices-onchain-fallback': None, **opts})
    inv = l1.rpc.invoice(1000 * 1000, 'inv', 'on-chain')
    fallback = only_one(l1.rpc.decode(inv['bolt11'])['fallbacks'])['addr']
    mine(bitcoind, [l1], send_to(bitcoind, fallback, 10**6, asset))
    wait_for(lambda: held(l1, asset) == 10**6)
    mine(bitcoind, [l1])
    assert only_one(l1.rpc.listinvoices('inv')['invoices'])['status'] == 'unpaid'
    # The right coin does pay it.
    mine(bitcoind, [l1], send_to(bitcoind, fallback, 1000))
    assert l1.rpc.waitinvoice('inv')['status'] == 'paid'


def test_blinded(node_factory, bitcoind):
    """We can't see what's in a blinded output: it isn't ours to count, and
    the blocks it's in are read all the same."""
    asset = issue(bitcoind)
    l1 = node_factory.get_node()
    key = bitcoind.rpc.getaddressinfo(bitcoind.rpc.getnewaddress())['confidential_key']
    conf = bitcoind.rpc.createblindedaddress(addr(l1), key)
    ids = [send_to(bitcoind, conf, UNITS, asset), send_to(bitcoind, conf, 10**6)]
    mine(bitcoind, [l1], *ids)
    l1.daemon.wait_for_logs(['pays us, but is blinded'] * 2)
    assert coins_of(l1) == ([], [])
    fund(bitcoind, l1, asset, 5)
    assert (held(l1, asset), sats(l1)) == (5, 10**6)


def test_offline_reorg_restore(node_factory, bitcoind):
    """Deposits made while we're down, a reorg, and starting over from the
    seed: each asset coin is found once, at the right height."""
    asset = issue(bitcoind)
    l1 = node_factory.get_node(may_reconnect=True)
    dest = [addr(l1) for _ in range(3)]
    start = bitcoind.rpc.getblockcount()

    # Down for a while.
    l1.stop()
    txid = send_to(bitcoind, dest[0], 1000, asset)
    bitcoind.generate_block(1, wait_for_mempool=txid)
    height = bitcoind.rpc.getblockcount()
    bitcoind.generate_block(120)
    l1.start()
    sync_blockheight(bitcoind, [l1])
    assert [(o['units'], o['blockheight']) for o in coins_of(l1)[1]] == [(1000, height)]

    # A reorg moves a deposit two blocks up.
    mine(bitcoind, [l1], send_to(bitcoind, dest[1], 200, asset))
    height2 = bitcoind.rpc.getblockcount()
    assert held(l1, asset) == 1200
    bitcoind.simple_reorg(height2, shift=2)
    sync_blockheight(bitcoind, [l1])
    wait_for(lambda: sorted((o['units'], o.get('blockheight')) for o in coins_of(l1)[1])
             == [(200, height2 + 2), (1000, height)])

    # A reorg undoes a spend, which then confirms later.
    mine(bitcoind, [l1], send_to(bitcoind, dest[2], 10**6))
    psbt, _, _ = asset_pset(bitcoind, l1, bitcoind.getnewaddress(), asset,
                            coins_of(l1)[1][0]['units'])
    spent = coins_of(l1)[1][0]['units']
    mine(bitcoind, [l1], sign_and_send(l1, psbt))
    assert held(l1, asset) == 1200 - spent
    bitcoind.simple_reorg(bitcoind.rpc.getblockcount(), shift=2)
    sync_blockheight(bitcoind, [l1])
    wait_for(lambda: held(l1, asset) == 1200 - spent)
    before = sorted((o['txid'], o['output'], o['units']) for o in coins_of(l1)[1])
    lbtc_before = sats(l1)

    # A new node with the same seed, reading the chain again.
    l1.stop()
    netdir = os.path.join(l1.daemon.lightning_dir, TEST_NETWORK)
    os.rename(os.path.join(netdir, 'lightningd.sqlite3'), os.path.join(netdir, 'old.sqlite3'))
    l1.daemon.opts['rescan'] = -(start - 1)
    l1.start()
    sync_blockheight(bitcoind, [l1])
    assert sorted((o['txid'], o['output'], o['units']) for o in coins_of(l1)[1]) == before
    assert sats(l1) == lbtc_before


def test_reservations(node_factory, bitcoind):
    """Asset coins are reserved and signed for like any other: not twice,
    not unreserved, and not once spent."""
    asset = issue(bitcoind)
    l1 = node_factory.get_node()
    fund(bitcoind, l1, asset)
    mine(bitcoind, [l1], send_to(bitcoind, addr(l1), 10**6))
    psbt, a, b = asset_pset(bitcoind, l1, bitcoind.getnewaddress(), asset, UNITS)
    with pytest.raises(RpcError, match='not reserved'):
        l1.rpc.signpsbt(psbt)
    l1.rpc.reserveinputs(psbt)
    coin = only_one(coins_of(l1)[1])
    assert coin['reserved'] and coin['reserved_to_block'] > coin['blockheight']
    with pytest.raises(RpcError, match='already reserved'):
        l1.rpc.reserveinputs(psbt)
    # Reservations outlive us.
    l1.restart()
    assert only_one(coins_of(l1)[1])['reserved']
    l1.rpc.unreserveinputs(psbt)
    assert not only_one(coins_of(l1)[1])['reserved']
    # Burning or inventing units is not something the chain lets us do.
    lbtc_in = {'txid': b['txid'], 'vout': b['output']}
    asset_in = {'txid': a['txid'], 'vout': a['output']}
    change = coins(int(b['amount_msat']) // 1000 - FEE)
    for given in (UNITS - 1, UNITS + 1):
        bad = bitcoind.rpc.createpsbt([asset_in, lbtc_in], [
            {bitcoind.getnewaddress(): coins(given), 'asset': asset},
            {addr(l1): change}, {'fee': coins(FEE)}])
        l1.rpc.reserveinputs(bad)
        signed = l1.rpc.signpsbt(bad)['signed_psbt']
        with pytest.raises(RpcError, match='Error broadcasting'):
            l1.rpc.sendpsbt(signed)
        l1.rpc.unreserveinputs(bad)
    assert (held(l1, asset), sats(l1)) == (UNITS, 2 * 10**6)
    mine(bitcoind, [l1], sign_and_send(l1, psbt))
    assert held(l1, asset) == 0
    with pytest.raises(RpcError, match='already spent'):
        l1.rpc.reserveinputs(psbt)


def test_upgrade_and_downgrade(node_factory, bitcoind):
    """A node from before asset coins (OLD_LIGHTNINGD, if given) upgrades, and
    goes back with lightning-downgrade: its L-BTC and channels are untouched,
    its asset coins forgotten until it is upgraded and rescans."""
    asset = issue(bitcoind)
    new = os.path.join(os.getcwd(), 'lightningd', 'lightningd')
    old = os.getenv('OLD_LIGHTNINGD')
    start = bitcoind.rpc.getblockcount()
    l1, l2 = node_factory.get_nodes(2, opts={'may_reconnect': True})
    if old:
        # The same node, from the start, on the old version.
        l1.stop()
        db = os.path.join(l1.daemon.lightning_dir, TEST_NETWORK, 'lightningd.sqlite3')
        os.unlink(db)
        l1.daemon.executable = old
        l1.rpc.jsonschemas = {}
        l1.start()
        # Our version isn't a release: it won't touch an old database unasked.
        # (startup fails: "Refusing to irreversibly upgrade db")
    fund(bitcoind, l1, asset) if not old else mine(
        bitcoind, [l1], send_to(bitcoind, addr(l1), UNITS, asset),
        send_to(bitcoind, addr(l1), 10**6))
    l1.rpc.connect(l2.info['id'], 'localhost', l2.port)
    chan = l1.rpc.fundchannel(l2.info['id'], 10**5)
    mine(bitcoind, [l1, l2], chan['txid'], blocks=6)

    def lbtc_state():
        c = only_one(l1.rpc.listpeerchannels()['channels'])
        return (sum(int(o['amount_msat']) for o in l1.rpc.listfunds()['outputs']),
                c['channel_id'], int(c['to_us_msat']))
    state = lbtc_state()

    if old:
        assert 'asset_outputs' not in l1.rpc.listfunds()
        l1.stop()
        l1.daemon.executable = new
        l1.daemon.opts['database-upgrade'] = True
        l1.start()
        assert l1.daemon.is_in_log('Updating database from version 290 to 292')
        assert lbtc_state() == state
        # It ignored the asset then: only a rescan finds it.
        assert held(l1, asset) == 0
        l1.stop()
        l1.daemon.opts['rescan'] = -(start - 1)
        l1.start()
        sync_blockheight(bitcoind, [l1])
        del l1.daemon.opts['rescan']
    assert held(l1, asset) == UNITS
    assert lbtc_state() == state

    l1.stop()
    cmd = ['tools/lightning-downgrade', '--to-db-version=290', '--network=' + TEST_NETWORK,
           '--lightning-dir=' + l1.daemon.lightning_dir]
    assert b'Downgrade to database version 290 succeeded' in subprocess.check_output(cmd)
    assert b'Already at database version 290' in subprocess.check_output(cmd)
    rows = l1.db_query("SELECT * FROM our_outputs")
    assert rows and all('asset' not in r and r['satoshis'] > 0 for r in rows)
    if old:
        l1.daemon.executable = old
        l1.start()
        assert lbtc_state() == state
        l1.stop()
        l1.daemon.executable = new

    # And up again.
    l1.daemon.opts.update({'database-upgrade': True, 'rescan': -(start - 1)})
    l1.start()
    sync_blockheight(bitcoind, [l1])
    assert held(l1, asset) == UNITS
    assert lbtc_state() == state
