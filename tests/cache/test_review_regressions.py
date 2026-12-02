from copy import deepcopy
from unittest.mock import Mock

import pytest
import requests
from pymongo.errors import AutoReconnect

from blockchain import rpc
from db import db, query_cache
from db.models import Address, Block, CacheState, UTXO
from test_daemon_cache import daemon


P2PKH = '76a914' + '42' * 20 + '88ac'


def transaction(txid, inputs, addresses):
    return {'txid': txid, 'hash': txid, 'vin': inputs,
            'vout': [{'n': 0, 'value': 2, 'scriptPubKey': {
                'addresses': addresses, 'hex': P2PKH if addresses else '51',
                'type': 'pubkeyhash' if addresses else 'nonstandard',
            }}]}


def block(height, transactions):
    return {'hash': 'block-' + str(height), 'height': height,
            'previousblockhash': 'block-' + str(height - 1),
            'time': height, 'difficulty': 1, 'tx': transactions}


def store_legacy_origin(origin):
    stored = db.create_block(block(11, [deepcopy(origin)]))
    db.set_insert_or_update_time(stored)
    stored.save(force_insert=True)
    assert Block.objects.get(height=11).tx[0].txid == origin['txid']


@pytest.mark.parametrize('script_hex', ['51', '52', '535493'])
def test_spending_an_intentionally_untracked_output_completes_ingestion(daemon, monkeypatch, script_hex):
    origin = transaction('untracked', [{'coinbase': '00'}], [])
    origin['vout'][0]['scriptPubKey']['hex'] = script_hex
    decoded = Mock(return_value={'type': 'nonstandard', 'p2sh': 'not-the-destination'})
    monkeypatch.setattr(db, 'decode_script', decoded)
    previous = Mock(return_value=deepcopy(origin))
    db.insert_block(block(11, [origin]), {}, {})
    daemon.update_analyzer()
    monkeypatch.setattr(db, 'get_raw_transaction', previous, raising=False)
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 12)
    monkeypatch.setattr(daemon, 'get_block', lambda height: block(height, [
        transaction('spend', [{'txid': 'untracked', 'vout': 0}], ['recipient']),
    ]))

    daemon.update_blockchain()

    assert query_cache.get_generation() not in (None, 'initial')
    assert Block.objects.get(hash='block-12').height == 12
    assert Address.objects.get(hash='recipient').balance == 2
    assert Address.objects.get(hash='address-one').balance == 7
    assert UTXO.objects(id='untracked0').first() is None
    previous.assert_called_once_with('untracked')
    assert [call[0] for call in decoded.call_args_list] == [(script_hex,), (script_hex,)]


@pytest.mark.parametrize('script', [
    {'hex': P2PKH, 'type': 'pubkeyhash'},
    {'hex': P2PKH, 'type': 'pubkeyhash', 'addresses': []},
    {'hex': P2PKH, 'type': 'nonstandard'},
    {'hex': '6a', 'type': 'nulldata', 'addresses': None},
    {'type': 'nonstandard'},
    {'hex': 'xy', 'type': 'nonstandard'},
    {'hex': P2PKH, 'type': 'pubkeyhash', 'addresses': ['']},
])
def test_unresolved_output_cannot_advance_tip_or_certify_supply(daemon, monkeypatch, script):
    incoming = transaction('fund', [{'coinbase': '00'}], ['recipient'])
    incoming['vout'].append({'n': 1, 'value': 2, 'scriptPubKey': script})
    solver_results = {P2PKH: {'type': 'pubkeyhash', 'addresses': ['recipient']}}
    monkeypatch.setattr(db, 'decode_script', solver_results.__getitem__)
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [incoming]))
    with pytest.raises(rpc.RPCError):
        daemon.update_blockchain()
    assert Block.objects.order_by('-height').first().height == 10
    assert UTXO.objects.count() == 0
    assert Address.objects(hash='recipient').first() is None
    assert daemon.analyzer.total_coin_supply() == 7
    assert query_cache.get_generation() is None
    with pytest.raises(RuntimeError, match='unfinished'):
        daemon.update_blockchain()


def test_historical_unindexed_spend_needs_no_new_marker(daemon, monkeypatch):
    # Pre-upgrade Block rows have already lost script type/bytes; no UTXO was stored.
    origin = transaction('old-output', [{'coinbase': '00'}], [])
    origin['vout'][0]['scriptPubKey'] = {'type': 'nonstandard', 'hex': '52'}
    store_legacy_origin(origin)
    monkeypatch.setattr(db, 'get_raw_transaction', lambda txid: origin)
    monkeypatch.setattr(db, 'decode_script', {'52': {'type': 'nonstandard'}}.__getitem__)
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 12)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [
        transaction('spend', [{'txid': 'old-output', 'vout': 0}], ['recipient']),
    ]))
    daemon.update_blockchain()
    assert UTXO.objects.get(id='spend0').address == 'recipient'
    assert daemon.analyzer.total_coin_supply() == 9
    assert query_cache.get_generation() not in (None, 'initial')


def test_pre_upgrade_completed_batch_is_not_certified_by_new_writer(daemon, clean_database, monkeypatch):
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 10)
    clean_database.cache_state.update_one({'_id': 'blockchain'}, {'$set': {
        'ready': False, 'writes_complete': True, 'verification_height': 10,
        'verification_hash': 'block-10', 'generation': '0' * 32,
    }})
    with pytest.raises(RuntimeError, match='verified recovery'):
        daemon.update_blockchain()
    assert query_cache.get_generation() is None


def test_common_outputs_need_no_extra_rpc(daemon, monkeypatch):
    tx = transaction('reward', [{'coinbase': '00'}], ['recipient'])
    tx['vout'].append({'n': 1, 'value': 0, 'scriptPubKey': {'type': 'nulldata', 'hex': '6a0100'}})
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [tx]))
    # Outbound RPC is forbidden by the cache suite's autouse fixture.
    daemon.update_blockchain()
    assert query_cache.get_generation() not in (None, 'initial')
    assert UTXO.objects(id='reward1').count() == 0
    assert daemon.analyzer.total_coin_supply() == 9


@pytest.mark.parametrize('decoded', [None, {}, {'type': 'pubkeyhash'},
                                    {'type': 'nonstandard', 'addresses': ['observed']}])
def test_ambiguous_solver_result_is_not_a_skip(monkeypatch, decoded):
    monkeypatch.setattr(db, 'decode_script', lambda raw: decoded)
    with pytest.raises(rpc.RPCError):
        db._has_indexed_destination({'hex': '52', 'type': 'nonstandard'})


def stored_writer_data(database):
    return {name: list(database[name].find().sort('_id', 1))
            for name in ('cache_state', 'block', 'address', 'utxo')}


@pytest.mark.parametrize('source,failed_rpc', [
    ('output', 'decodescript'),
    ('prevout', 'getrawtransaction'),
    ('prevout', 'decodescript'),
])
def test_transient_first_lookup_preserves_checkpoint_then_retries(
        daemon, clean_database, monkeypatch, source, failed_rpc):
    script = {'type': 'nonstandard', 'hex': '52'}
    origin = transaction('old-output', [{'coinbase': '00'}], [])
    origin['vout'][0]['scriptPubKey'] = dict(script)
    if source == 'prevout':
        # A legacy row has no script bytes or UTXO for this intentionally skipped output.
        store_legacy_origin(origin)
        height, inputs = 12, [{'txid': 'old-output', 'vout': 0}]
    else:
        height, inputs = 11, [{'coinbase': '00'}]
    incoming = transaction('fund', inputs, ['recipient'])
    if source == 'output':
        incoming['vout'].append({'n': 1, 'value': 0, 'scriptPubKey': dict(script)})
    monkeypatch.setattr(daemon, 'get_block_count', lambda: height)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [deepcopy(incoming)]))

    calls = []

    def post(url, *, json, **kwargs):
        method, params = json['method'], json['params']
        calls.append((method, query_cache.get_generation()))
        if method == 'getrawtransaction':
            assert params == ['old-output', True]
            result = deepcopy(origin)
        else:
            assert method == 'decodescript' and params == ['52']
            result = {'type': 'nonstandard', 'asm': '2'}
        if method == failed_rpc and sum(name == method for name, _ in calls) == 1:
            raise requests.Timeout('first lookup')
        response = Mock()
        response.json.return_value = {'error': None, 'result': result}
        return response

    monkeypatch.setattr(rpc.requests, 'post', post)
    claim = Mock(wraps=query_cache.try_begin_update)
    monkeypatch.setattr(query_cache, 'try_begin_update', claim)
    before = stored_writer_data(clean_database)
    with pytest.raises(rpc.RPCError):
        daemon.update_blockchain()
    assert stored_writer_data(clean_database) == before
    claim.assert_not_called()

    first_poll = len(calls)
    daemon.update_blockchain()
    expected = ['getrawtransaction', 'decodescript'] if source == 'prevout' else ['decodescript']
    assert calls[first_poll:] == [(name, 'initial') for name in expected]
    claim.assert_called_once_with('initial')
    assert query_cache.get_generation() not in (None, 'initial')
    assert Block.objects.get(height=height).hash == 'block-' + str(height)
    assert UTXO.objects.get(id='fund0').value == Address.objects.get(hash='recipient').balance == 2
    assert UTXO.objects.count() == 1
    assert daemon.analyzer.total_coin_supply() == 9


def test_transient_lookup_after_first_block_write_requires_recovery(daemon, clean_database, monkeypatch):
    funded = transaction('funded', [{'coinbase': '00'}], ['recipient'])
    later = transaction('later', [{'coinbase': '00'}], [])
    later['vout'][0]['scriptPubKey'] = {'type': 'nonstandard', 'hex': '52'}
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 12)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [deepcopy({11: funded, 12: later}[h])]))

    def timeout(url, *, json, **kwargs):
        assert (json['method'], json['params']) == ('decodescript', ['52'])
        assert query_cache.get_generation() is None
        assert Block.objects.get(height=11).hash == 'block-11'
        assert UTXO.objects.get(id='funded0').value == 2
        raise requests.Timeout('later lookup')

    post = Mock(side_effect=timeout)
    monkeypatch.setattr(rpc.requests, 'post', post)
    with pytest.raises(rpc.RPCError):
        daemon.update_blockchain()
    state = clean_database.cache_state.find_one({'_id': 'blockchain'})
    assert state['ready'] is False and not state.get('writes_complete')
    assert Block.objects(height=12).count() == 0
    partial = stored_writer_data(clean_database)
    with pytest.raises(RuntimeError, match='verified recovery'):
        daemon.update_blockchain()
    assert stored_writer_data(clean_database) == partial
    post.assert_called_once()


def test_prevout_timeout_after_deletion_in_first_block_is_not_a_read_only_poll(daemon, monkeypatch):
    UTXO(id='tracked0', address='address-one', value=7, insert_time=1, update_time=1).save()
    spend = transaction('spend', [{'txid': 'tracked', 'vout': 0}, {'txid': 'old', 'vout': 0}],
                        ['recipient'])
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [deepcopy(spend)]))

    def timeout(url, *, json, **kwargs):
        assert (json['method'], json['params']) == ('getrawtransaction', ['old', True])
        assert query_cache.get_generation() is None
        assert UTXO.objects(id='tracked0').count() == 0
        raise requests.Timeout('second input')

    monkeypatch.setattr(rpc.requests, 'post', timeout)
    monkeypatch.setattr(daemon, 'try_to_connect', lambda: None)
    monkeypatch.setattr(daemon, 'sleep', Mock(side_effect=AssertionError('must stop before retry')))
    with pytest.raises(RuntimeError, match='verified recovery'):
        daemon.run()
    assert Block.objects(height=11).count() == 0
    assert UTXO.objects.count() == 0
    assert Address.objects(hash='recipient').count() == 0
    assert query_cache.get_generation() is None


def test_ambiguous_first_claim_is_not_replayed(daemon, clean_database, monkeypatch):
    tx = transaction('reward', [{'coinbase': '00'}], ['recipient'])
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [deepcopy(tx)]))
    expected = stored_writer_data(clean_database)
    real_claim = query_cache.try_begin_update

    def lost_reply(generation):
        token = real_claim(generation)
        pending = clean_database.cache_state.find_one({'_id': 'blockchain'})
        assert token and pending['generation'] == token and pending['ready'] is False
        expected['cache_state'] = [pending]
        raise AutoReconnect('claim reply lost')

    claim = Mock(side_effect=lost_reply)
    monkeypatch.setattr(query_cache, 'try_begin_update', claim)
    with pytest.raises(AutoReconnect, match='claim reply lost'):
        daemon.update_blockchain()
    with pytest.raises(RuntimeError, match='verified recovery'):
        daemon.update_blockchain()
    claim.assert_called_once_with('initial')
    assert stored_writer_data(clean_database) == expected


def test_failed_solver_read_does_not_take_another_writers_pending_state(daemon, clean_database, monkeypatch):
    tx = transaction('reward', [{'coinbase': '00'}], [])
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    monkeypatch.setattr(daemon, 'get_block', lambda h: block(h, [deepcopy(tx)]))
    expected = stored_writer_data(clean_database)

    def concurrent_claim_then_timeout(url, *, json, **kwargs):
        assert (json['method'], json['params']) == ('decodescript', ['51'])
        token = query_cache.try_begin_update('initial')
        pending = clean_database.cache_state.find_one({'_id': 'blockchain'})
        assert token and pending['generation'] == token and pending['ready'] is False
        expected['cache_state'] = [pending]
        raise requests.Timeout('solver unavailable')

    monkeypatch.setattr(rpc.requests, 'post', concurrent_claim_then_timeout)
    monkeypatch.setattr(daemon, 'try_to_connect', lambda: None)
    monkeypatch.setattr(daemon, 'sleep', Mock(side_effect=StopIteration('poll deferred')))
    with pytest.raises(StopIteration, match='poll deferred'):
        daemon.run()
    assert stored_writer_data(clean_database) == expected


@pytest.mark.parametrize('expected', [['first'], ['first', 'second']])
def test_single_advertised_multisig_destination_requires_complete_decode(monkeypatch, expected):
    key = '02' + '11' * 32
    script = {'hex': '5121' + key + '51ae', 'type': 'multisig', 'addresses': ['first']}
    decode = Mock(return_value={'type': 'multisig', 'addresses': expected})
    monkeypatch.setattr(db, 'decode_script', decode)
    if expected == ['first']:
        assert db._has_indexed_destination(script)
    else:
        with pytest.raises(rpc.RPCError):
            db._has_indexed_destination(script)
    decode.assert_called_once_with(script['hex'])


def test_missing_tracked_output_is_still_an_error(daemon, monkeypatch):
    previous = transaction('missing', [{'coinbase': '00'}], ['address-one'])
    monkeypatch.setattr(db, 'get_raw_transaction', Mock(return_value=previous), raising=False)
    with pytest.raises(UTXO.DoesNotExist):
        db.insert_block(block(11, [transaction(
            'spend', [{'txid': 'missing', 'vout': 0}], ['recipient'])]), {}, {})
    assert Block.objects(hash='block-11').first() is None


@pytest.mark.parametrize('script_type,script_hex', [
    ('pubkeyhash', '76a914' + '42' * 20 + '88ac'),
    ('nonstandard', '76a914' + '42' * 20 + '88ac'),
    ('unknown', '51'),
])
def test_incomplete_prevout_cannot_certify_balances(daemon, monkeypatch, script_type, script_hex):
    previous = {'txid': 'missing', 'vout': [{'n': 0, 'scriptPubKey': {
        'type': script_type, 'hex': script_hex,
    }}]}
    monkeypatch.setattr(db, 'get_raw_transaction', lambda txid: previous)
    solver_results = {P2PKH: {'type': 'pubkeyhash', 'addresses': ['address-one']}}
    monkeypatch.setattr(db, 'decode_script', solver_results.__getitem__)
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    monkeypatch.setattr(daemon, 'get_block', lambda height: block(height, [
        transaction('spend', [{'txid': 'missing', 'vout': 0}], ['recipient']),
    ]))

    with pytest.raises(rpc.RPCError, match='did not prove'):
        daemon.update_blockchain()

    assert Block.objects(hash='block-11').first() is None
    assert Address.objects.get(hash='address-one').balance == 7
    assert Address.objects(hash='recipient').first() is None
    assert query_cache.get_generation() is None


@pytest.mark.parametrize('previous', [
    {'txid': 'wrong', 'vout': []},
    {'txid': 'missing', 'vout': []},
    {'txid': 'missing', 'vout': [{'n': False, 'scriptPubKey': {'type': 'nonstandard', 'hex': '51'}}]},
    {'txid': 'missing', 'vout': [{'n': 1}, {'n': 0, 'scriptPubKey': {'type': 'nonstandard', 'hex': '51'}}]},
    {'txid': 'missing', 'vout': [{'n': 0, 'scriptPubKey': {}}]},
    {'txid': 'missing', 'vout': [{'n': 0, 'scriptPubKey': {
        'hex': '51', 'type': 'nonstandard', 'address': 'single-address',
    }}]},
])
def test_unproven_missing_output_is_not_ignored(daemon, monkeypatch, previous):
    monkeypatch.setattr(db, 'get_raw_transaction', Mock(return_value=previous), raising=False)
    with pytest.raises((RuntimeError, UTXO.DoesNotExist)):
        db.insert_block(block(11, [transaction(
            'spend', [{'txid': 'missing', 'vout': 0}], ['recipient'])]), {}, {})
    assert Block.objects(hash='block-11').first() is None


@pytest.mark.parametrize('payload', [
    {'result': None, 'error': {'code': -28, 'message': 'warming up'}},
    {'result': None, 'error': None},
    {'error': None},
    [],
])
def test_rpc_errors_and_malformed_responses_are_not_success(monkeypatch, payload):
    response = Mock()
    response.json.return_value = payload
    monkeypatch.setattr(rpc.requests, 'post', Mock(return_value=response))
    with pytest.raises(RuntimeError, match='RPC'):
        rpc.RPC('getblockhash', [10]).execute()


def test_rpc_timeout_is_bounded_and_classified(monkeypatch):
    post = Mock(side_effect=requests.Timeout('transport details'))
    monkeypatch.setattr(rpc.requests, 'post', post)
    with pytest.raises(RuntimeError, match='RPC'):
        rpc.RPC('getblockcount').execute()
    assert post.call_args[1]['timeout'] == (5, 30)


def test_lagging_node_does_not_invalidate_verified_data(daemon, monkeypatch):
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 9)
    with pytest.raises(RuntimeError, match='behind'):
        daemon.update_blockchain()
    assert query_cache.get_generation() == 'initial'
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 10)
    daemon.update_blockchain()
    assert query_cache.get_generation() == 'initial'


def test_null_tip_hash_is_not_misclassified_as_a_reorg(daemon, monkeypatch):
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 10)
    monkeypatch.setattr(daemon, 'get_block_hash', lambda height: None)
    with pytest.raises(RuntimeError, match='RPC'):
        daemon.update_blockchain()
    assert query_cache.get_generation() == 'initial'


def test_completed_writes_resume_verification_without_replaying_balances(daemon, monkeypatch):
    error_type = getattr(rpc, 'RPCError', RuntimeError)
    counts = Mock(side_effect=[11, error_type('RPC unavailable'), 11])
    monkeypatch.setattr(daemon, 'get_block_count', counts)
    monkeypatch.setattr(daemon, 'get_block', lambda height: block(height, [
        transaction('coinbase', [{'coinbase': '00'}], ['address-one']),
    ]))
    with pytest.raises(error_type, match='RPC unavailable'):
        daemon.update_blockchain()

    state = CacheState.objects.get(id='blockchain')
    assert getattr(state, 'writes_complete', False) is True
    assert state.ready is False
    assert Address.objects.get(hash='address-one').balance == 9

    monkeypatch.setattr(daemon, 'insert_block', Mock(side_effect=AssertionError('must not replay')))
    daemon.update_blockchain()
    assert query_cache.get_generation() is not None
    assert Address.objects.get(hash='address-one').balance == 9


def test_pending_verification_cannot_publish_a_changed_tip(daemon, monkeypatch):
    error_type = getattr(rpc, 'RPCError', RuntimeError)
    monkeypatch.setattr(daemon, 'get_block_count', Mock(side_effect=[11, error_type('RPC unavailable'), 11]))
    monkeypatch.setattr(daemon, 'get_block', lambda height: block(height, [
        transaction('coinbase', [{'coinbase': '00'}], ['address-one']),
    ]))
    with pytest.raises(error_type):
        daemon.update_blockchain()
    monkeypatch.setattr(daemon, 'get_block_hash', lambda height: 'other-fork')
    with pytest.raises(RuntimeError, match='canonical'):
        daemon.update_blockchain()
    assert query_cache.get_generation() is None
    with pytest.raises(RuntimeError, match='unfinished'):
        daemon.update_blockchain()


def test_daemon_retries_only_classified_rpc_errors(daemon, monkeypatch):
    error_type = getattr(rpc, 'RPCError', RuntimeError)
    update = Mock(side_effect=[error_type('RPC unavailable'), RuntimeError('data failure')])
    monkeypatch.setattr(daemon, 'try_to_connect', lambda: None)
    monkeypatch.setattr(daemon, 'update_blockchain', update)
    monkeypatch.setattr(daemon, 'sleep', lambda seconds: None)
    with pytest.raises(RuntimeError, match='data failure'):
        daemon.run()
    assert update.call_count == 2


def test_obsolete_writer_cannot_mark_writes_complete():
    token = query_cache.begin_update()
    query_cache.invalidate()
    with pytest.raises(RuntimeError, match='generation changed'):
        query_cache.mark_writes_complete(token, 11, 'block-11')
    assert query_cache.get_pending_verification() is None


@pytest.mark.parametrize('result', [None, True, -1, '10', 10.5])
def test_invalid_rpc_height_is_not_accepted(monkeypatch, result):
    response = Mock()
    response.json.return_value = {'result': result, 'error': None}
    monkeypatch.setattr(rpc.requests, 'post', Mock(return_value=response))
    with pytest.raises(RuntimeError, match='RPC'):
        rpc.get_block_count()


def test_rpc_does_not_include_credentials_in_transport_errors(monkeypatch):
    post = Mock(side_effect=requests.ConnectionError('http://secret-user:secret-pass@host'))
    monkeypatch.setattr(rpc.requests, 'post', post)
    with pytest.raises(RuntimeError) as failure:
        rpc.get_block_hash(1)
    assert 'secret-' not in str(failure.value)
    assert failure.value.__suppress_context__ is True


@pytest.mark.parametrize('method,argument,result', [
    ('get_block_hash', 10, 'block-10'),
    ('get_block_count', None, 10),
    ('get_hashrate', None, 123),
    ('get_raw_transaction', 'tx-1', {'txid': 'tx-1', 'vout': []}),
    ('decode_script', '52', {'type': 'nonstandard'}),
])
def test_valid_rpc_results_keep_their_contract(monkeypatch, method, argument, result):
    response = Mock()
    response.json.return_value = {'result': result, 'error': None}
    monkeypatch.setattr(rpc.requests, 'post', Mock(return_value=response))
    function = getattr(rpc, method)
    assert (function() if argument is None else function(argument)) == result


@pytest.mark.parametrize('result', [{'hash': 'block-10'}, []])
def test_get_block_validates_rpc_result(monkeypatch, result):
    response = Mock()
    response.json.side_effect = [
        {'result': 'block-10', 'error': None}, {'result': result, 'error': None},
    ]
    monkeypatch.setattr(rpc.requests, 'post', Mock(return_value=response))
    if isinstance(result, dict):
        assert rpc.get_block(10) == result
    else:
        with pytest.raises(RuntimeError, match='RPC'):
            rpc.get_block(10)


def test_invalid_rpc_hash_is_rejected(monkeypatch):
    response = Mock()
    response.json.return_value = {'result': 42, 'error': None}
    monkeypatch.setattr(rpc.requests, 'post', Mock(return_value=response))
    with pytest.raises(RuntimeError, match='RPC'):
        rpc.get_block_hash(10)


def test_rpc_error_during_partial_writes_stops_without_retrying(daemon, monkeypatch):
    query_cache.begin_update()
    update = Mock(side_effect=[rpc.RPCError('RPC unavailable'), RuntimeError('unexpected retry')])
    monkeypatch.setattr(daemon, 'try_to_connect', lambda: None)
    monkeypatch.setattr(daemon, 'update_blockchain', update)
    monkeypatch.setattr(daemon, 'sleep', lambda seconds: None)
    with pytest.raises(RuntimeError, match='unfinished'):
        daemon.run()
    assert update.call_count == 1


def test_btcv_alert_metadata_is_preserved_without_reclassifying_alert_outputs(daemon):
    incoming = block(11, [transaction('regular', [{'coinbase': '00'}], ['recipient'])])
    alert = transaction('alert', [{'txid': 'regular', 'vout': 0}], ['alert-recipient'])
    alert.update(type='alert', status='pending')
    incoming['atx'] = [alert]
    new, deleted = {}, {}
    db.insert_block(incoming, new, deleted)
    daemon.update_addresses(new, deleted)
    stored = Block.objects.get(hash='block-11')
    assert stored.atx[0].txid == 'alert'
    assert stored.atx[0].type == 'alert'
    assert stored.atx[0].status == 'pending'
    assert UTXO.objects.get(id='regular0').value == 2
    assert Address.objects.get(hash='recipient').balance == 2
    assert Address.objects(hash='alert-recipient').first() is None
