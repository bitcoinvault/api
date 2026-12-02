from unittest.mock import Mock

import pytest

from db import query_cache
from db.models import Address, Block, CacheState
from test_daemon_cache import daemon


def candidate(height):
    return {'hash': 'block-' + str(height), 'height': height,
            'previousblockhash': 'block-' + str(height - 1)}


def save_tip(block):
    Block(hash=block['hash'], height=block['height'], time=1, difficulty=1,
          insert_time=1, update_time=1).save()


def insert_tip(block, new, deleted, before_write):
    before_write()
    save_tip(block)


def state():
    return CacheState.objects.get(id=query_cache.STATE_ID).to_mongo()


def forbid_poll_writes(daemon, monkeypatch):
    def forbidden_insert(block, new, deleted, before_write):
        before_write()
        pytest.fail('losing poll reached its first mutation')

    monkeypatch.setattr(daemon, 'insert_block', forbidden_insert)
    for name in ('update_addresses', 'update_analyzer'):
        monkeypatch.setattr(daemon, name, Mock(side_effect=AssertionError(name)))
    monkeypatch.setattr(daemon.analyzer, 'piechart_data',
                        Mock(side_effect=AssertionError('must not warm the cache')))


@pytest.mark.parametrize('empty_chain', [False, True])
def test_next_height_and_parent_come_from_one_tip(daemon, monkeypatch, empty_chain):
    if empty_chain:
        Block.objects.delete()
        CacheState.objects.delete()
    height = 0 if empty_chain else 11
    fetch = Mock(side_effect=candidate)
    # A cached or separately read analyzer height is not the ingestion anchor.
    monkeypatch.setattr(daemon.analyzer, 'max_block_number', lambda: 100)
    monkeypatch.setattr(daemon, 'get_block_count', lambda: height)
    monkeypatch.setattr(daemon, 'get_block', fetch)
    monkeypatch.setattr(daemon, 'insert_block', insert_tip)

    daemon.update_blockchain()
    published = query_cache.get_generation()
    assert published not in (None, 'initial')
    daemon.update_blockchain()
    fetch.assert_called_once_with(height)
    assert query_cache.get_generation() == published


@pytest.mark.parametrize('without_state', [False, True])
@pytest.mark.parametrize('interleave', ['valid_block', 'wrong_parent', 'wrong_tip'])
def test_late_poll_does_not_take_or_invalidate_winners_generation(
        daemon, monkeypatch, without_state, interleave):
    if without_state:
        CacheState.objects.delete()
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    forbid_poll_writes(daemon, monkeypatch)
    winner_state = []

    def winner():
        with monkeypatch.context() as active:
            active.setattr(daemon, 'get_block_hash', lambda h: candidate(h)['hash'])
            active.setattr(daemon, 'get_block', candidate)
            active.setattr(daemon, 'insert_block', insert_tip)
            active.setattr(daemon, 'update_analyzer', lambda: None)
            active.setattr(daemon, 'update_addresses', lambda *_: Address.objects.update(inc__balance=2))
            active.setattr(daemon.analyzer, 'piechart_data', lambda *_: [])
            daemon.update_blockchain()
        winner_state.append(state())

    def late_response(height):
        winner()
        if interleave == 'wrong_tip':
            return 'stale-fork'
        result = candidate(height)
        if interleave == 'wrong_parent':
            result['previousblockhash'] = 'stale-fork'
        return result

    method = 'get_block_hash' if interleave == 'wrong_tip' else 'get_block'
    monkeypatch.setattr(daemon, method, late_response)
    daemon.update_blockchain()
    assert [state()] == winner_state
    assert state()['ready']
    assert Block.objects.count() == 2
    assert Address.objects.get(hash='address-one').balance == 9


@pytest.mark.parametrize('response', ['canonical', 'other_hash', 'advanced_tip'])
def test_obsolete_verifier_neither_invalidates_nor_republishes(daemon, monkeypatch, response):
    token = query_cache.begin_update()
    query_cache.mark_writes_complete(token, 10, 'block-10')
    forbid_poll_writes(daemon, monkeypatch)
    winner_state = []

    def complete_elsewhere():
        query_cache.complete_update(token)
        if response == 'advanced_tip':
            next_token = query_cache.begin_update()
            save_tip(candidate(11))
            query_cache.mark_writes_complete(next_token, 11, 'block-11')
            query_cache.complete_update(next_token)
        winner_state.append(state())
        return 11

    monkeypatch.setattr(daemon, 'get_block_count', complete_elsewhere)
    if response == 'other_hash':
        monkeypatch.setattr(daemon, 'get_block_hash', lambda _: 'stale-fork')
    daemon.update_blockchain()
    assert [state()] == winner_state
    assert state()['ready']


@pytest.mark.parametrize('bad_parent', [False, True])
def test_losing_poll_leaves_in_progress_writer_untouched(daemon, monkeypatch, bad_parent):
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    forbid_poll_writes(daemon, monkeypatch)
    writing = []

    def after_other_writer_started(height):
        query_cache.begin_update()
        writing.append(state())
        block = candidate(height)
        if bad_parent:
            block['previousblockhash'] = 'stale-fork'
        return block

    monkeypatch.setattr(daemon, 'get_block', after_other_writer_started)
    daemon.update_blockchain()
    assert [state()] == writing
    # A fresh poll cannot treat a pre-existing incomplete write as contention.
    with pytest.raises(RuntimeError, match='unfinished'):
        daemon.update_blockchain()


@pytest.mark.parametrize('phase', ['tip', 'first_block', 'verification'])
def test_failed_read_defers_even_if_another_writer_now_owns_the_state(daemon, monkeypatch, phase):
    token = None
    if phase == 'verification':
        token = query_cache.begin_update()
        query_cache.mark_writes_complete(token, 10, 'block-10')
    writing = []

    def failed_read(*_):
        if token is not None:
            query_cache.complete_update(token)
        query_cache.begin_update()
        writing.append(state())
        raise daemon.RPCError('transport unavailable')

    monkeypatch.setattr(daemon, 'get_block_count', lambda: 11)
    method = 'get_block' if phase == 'first_block' else 'get_block_hash'
    monkeypatch.setattr(daemon, method, failed_read)
    monkeypatch.setattr(daemon, 'try_to_connect', lambda: None)
    monkeypatch.setattr(daemon, 'sleep', Mock(side_effect=StopIteration('poll deferred')))
    with pytest.raises(StopIteration, match='poll deferred'):
        daemon.run()
    assert [state()] == writing
    assert Block.objects.count() == 1
    assert Address.objects.get(hash='address-one').balance == 7


def test_rpc_failure_after_own_insert_stops_for_recovery(daemon, monkeypatch):
    def fetch(height):
        if height == 12:
            raise daemon.RPCError('second fetch unavailable')
        return candidate(height)

    monkeypatch.setattr(daemon, 'get_block_count', lambda: 12)
    monkeypatch.setattr(daemon, 'get_block', fetch)
    monkeypatch.setattr(daemon, 'insert_block', insert_tip)
    monkeypatch.setattr(daemon, 'try_to_connect', lambda: None)
    monkeypatch.setattr(daemon, 'sleep', Mock(side_effect=AssertionError('must stop')))
    with pytest.raises(RuntimeError, match='unfinished'):
        daemon.run()
    assert Block.objects.get(hash='block-11').height == 11
    assert not state()['ready'] and not state()['writes_complete']


def test_real_reorg_without_cache_state_requires_recovery(daemon, monkeypatch):
    CacheState.objects.delete()
    forbid_poll_writes(daemon, monkeypatch)
    monkeypatch.setattr(daemon, 'get_block_count', lambda: 10)
    monkeypatch.setattr(daemon, 'get_block_hash', lambda _: 'other-fork')
    with pytest.raises(RuntimeError, match='not canonical'):
        daemon.update_blockchain()
    assert not state()['ready'] and not state()['writes_complete']
    with pytest.raises(RuntimeError, match='unfinished'):
        daemon.update_blockchain()
