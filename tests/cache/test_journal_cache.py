"""Verify the cross-process writer/reader contract using shared Mongo state."""
from unittest.mock import Mock

import pytest

from db import query_cache
from db.models import Address, QueryCacheEntry
from test_cache_safety import query


def test_handoff_retires_legacy_results_and_stale_write_claims(chain_data):
    assert query() == [{'total_coin_supply': 7.0}]
    old = query_cache.get_generation()
    query_cache.enter_journal_mode()
    assert query_cache.get_generation() is None
    assert query_cache.try_begin_update(old) is None
    Address.objects.update(set__balance=11)
    query_cache.enter_journal_mode()
    assert query() == [{'total_coin_supply': 11.0}]
    assert QueryCacheEntry.objects.count() == 1
    query_cache.leave_journal_mode()
    assert query_cache.get_generation() is None
    assert query_cache.try_begin_update(old) is None
    new = query_cache.try_begin_update(None)
    assert new is not None and new != old
    query_cache.mark_writes_complete(new, 10, 'block-10')
    assert query_cache.finish_verification(new, canonical=True)
    assert query() == [{'total_coin_supply': 11.0}]
    assert QueryCacheEntry.objects.count() == 2


@pytest.mark.parametrize('writes_complete', [False, True])
def test_journal_cannot_replay_over_pending_legacy_batch(chain_data, monkeypatch, writes_complete):
    import daemon
    old = query_cache.begin_update()
    if writes_complete:
        query_cache.mark_writes_complete(old, 10, 'block-10')
    replay = Mock()
    monkeypatch.setattr(daemon.block_recovery, 'apply_pending', replay)
    with pytest.raises(RuntimeError, match='Unfinished'):
        daemon.update_with_journal()
    replay.assert_not_called()
    assert query_cache.get_generation() is None
    pending = query_cache.get_pending_verification()
    assert (pending.generation if pending else None) == (old if writes_complete else None)
