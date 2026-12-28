"""Dual-funded channels (open_channel2) on Liquid, funded by both sides.  (Those
in an issued asset need the asset channel plugin: its tests have them.)

    TEST_NETWORK=liquid-regtest pytest tests/test_dualfund_liquid.py
"""
from fixtures import *  # noqa: F401,F403
from utils import only_one, sync_blockheight, wait_for, TEST_NETWORK

import unittest


# Dual funding is opt-in: the nodes turn it on themselves.
DUAL_FUND = {'experimental-dual-fund': None}


@unittest.skipIf(TEST_NETWORK != 'liquid-regtest', 'Liquid only')
def test_lbtc_dual_fund(node_factory, bitcoind):
    """Both sides put L-BTC into a channel: l2's funder plugin matches l1."""
    l1, l2 = node_factory.get_nodes(2, opts=DUAL_FUND)
    l1.fundwallet(10**7)
    l2.fundwallet(10**7)

    l2.rpc.funderupdate(policy='match', policy_mod=100,
                        fuzz_percent=0, leases_only=False)

    l1.rpc.connect(l2.info['id'], 'localhost', l2.port)
    amount = 10**6
    res = l1.rpc.fundchannel(l2.info['id'], amount)

    bitcoind.generate_block(1, wait_for_mempool=res['txid'])
    sync_blockheight(bitcoind, [l1, l2])
    l1.daemon.wait_for_log(' to CHANNELD_NORMAL')
    l2.daemon.wait_for_log(' to CHANNELD_NORMAL')

    chan = only_one(l1.rpc.listpeerchannels()['channels'])
    assert chan['total_msat'] == amount * 2 * 1000
    assert chan['funding']['local_funds_msat'] == amount * 1000
    assert chan['funding']['remote_funds_msat'] == amount * 1000

    # Both sides can pay the other straight away.
    inv = l2.rpc.invoice(100_000_000, 'l1-to-l2', 'desc')
    l1.rpc.xpay(inv['bolt11'])
    inv = l1.rpc.invoice(200_000_000, 'l2-to-l1', 'desc')
    l2.rpc.xpay(inv['bolt11'])

    # And close it again.
    l1.rpc.close(l2.info['id'])
    bitcoind.generate_block(1, wait_for_mempool=1)
    wait_for(lambda: only_one(l1.rpc.listpeerchannels()['channels'])['state']
             == 'ONCHAIN')
