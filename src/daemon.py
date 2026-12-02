import logging
import os
from decimal import Decimal
from time import sleep

from mongoengine import connect

from blockchain.blockchain_analyzer import BlockchainAnalyzer
from blockchain.rpc import RPCError, get_block, get_block_count, get_block_hash
from db import block_recovery
from db.db import (BlockLookupError, get_db_uri, get_address, get_addresses,
                   get_blockchain, get_utxos, insert_address, insert_block)
from db import query_cache

# logging.basicConfig(level=logging.DEBUG, filename="daemon.log", format='%(asctime)s %(levelname)-8s %(message)s',
#                     datefmt='%d-%m-%Y %H:%M:%S')

logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s %(levelname)-8s %(message)s',
    datefmt='%d-%m-%Y %H:%M:%S',
    handlers=[
        logging.StreamHandler()
    ]
)

analyzer = BlockchainAnalyzer()
MAX_CHUNK_SIZE = 2000
# Disable only automatic whole-history chart warming; ingestion and HTTP
# chart queries retain their existing behavior. Enabled by default for rollback.
PREWARM_ALL_STATS = os.environ.get('PREWARM_ALL_STATS', 'true').strip().lower() not in ('0', 'false', 'no')

period_block_map = {
    'hour': 6,
    'day': 144,
    'week': 1008,
    'month': 4320
}


def _crop_params(interval, lower_height, upper_height):
    if interval < 1:
        interval = 1
    elif interval > 4320:
        interval = 4320

    if lower_height < 1:
        lower_height = 1
    elif lower_height > analyzer.max_block_number():
        lower_height = analyzer.max_block_number()

    if upper_height < lower_height:
        upper_height = lower_height
    elif upper_height > analyzer.max_block_number():
        upper_height = analyzer.max_block_number()

    return interval, lower_height, upper_height


def period_to_block_range_and_interval(period):
    upper_height = analyzer.max_block_number()

    if period == 'week': return _crop_params(period_block_map['hour'], upper_height - period_block_map['week'],
                                             upper_height)
    if period == 'month': return _crop_params(period_block_map['day'], upper_height - period_block_map['month'],
                                              upper_height)

    return _crop_params(period_block_map['week'], 1, upper_height)


def update_addresses(new_utxos, del_utxos):
    def _update_balance(db_utxo, addresses, new_utxo=True):
        addr = db_utxo.address
        amount = Decimal(db_utxo.value)
        if addr not in addresses:
            addresses[addr] = get_address(addr)

        if new_utxo:
            addresses[addr].balance += amount
        else:
            addresses[addr].balance -= amount

    addresses = {}
    for db_utxo in new_utxos.values():
        _update_balance(db_utxo, addresses)

    for db_utxo in del_utxos.values():
        _update_balance(db_utxo, addresses, False)

    for address in addresses.values():
        insert_address(address)


def update_analyzer():
    analyzer.set_blockchain(get_blockchain())
    analyzer.set_addresses(get_addresses())
    analyzer.set_utxos(get_utxos())


class _NonCanonicalTip(RuntimeError):
    pass


class _PollReadError(RPCError):
    """This poll has no outstanding data writes; another writer's state is not ours."""


class _GenerationLost(Exception):
    """A competing writer claimed the observed generation first."""


def _poll_read(function, *args):
    try:
        return function(*args)
    except RPCError as error:
        raise _PollReadError(str(error)) from error


def _verify_stored_tip():
    node_height = get_block_count()
    tip = get_blockchain().only('hash', 'height').order_by('-height').first()
    if type(node_height) is not int or node_height < 0:
        raise RPCError('RPC returned an invalid chain height')
    if tip is None:
        return node_height, None
    if tip.height > node_height:
        raise RPCError('RPC node is behind the stored tip; waiting for synchronization')
    node_hash = get_block_hash(tip.height)
    if not isinstance(node_hash, str) or not node_hash:
        raise RPCError('RPC returned an invalid tip hash')
    if node_hash != tip.hash:
        raise _NonCanonicalTip('Stored blockchain tip is not canonical; verified recovery required')
    return node_height, tip


def _verify_completed_update(generation, height, block_hash):
    try:
        _, tip = _poll_read(_verify_stored_tip)
        if tip is None or tip.height != height or tip.hash != block_hash:
            raise _NonCanonicalTip('Stored tip changed before canonical verification; verified recovery required')
    except _NonCanonicalTip:
        if query_cache.finish_verification(generation, canonical=False):
            raise
        return False
    return query_cache.finish_verification(generation, canonical=True)


def update_with_journal():
    query_cache.enter_journal_mode()
    genesis = None

    def anchored_hash(height):
        # Bind pending replay and new plans to this poll's Core, never a process-wide default.
        nonlocal genesis
        if genesis is None:
            genesis = block_recovery.known_genesis(get_block_hash(0))
        return genesis if height == 0 else get_block_hash(height)

    recovered = block_recovery.apply_pending(anchored_hash)
    tip = block_recovery.checkpoint()
    last = -1 if tip is None else tip['height']
    target = get_block_count()
    if target < last or (tip and get_block_hash(last) != tip['_id']):
        raise ValueError('committed checkpoint is no longer canonical; refusing forward ingestion')
    for height in range(last + 1, target + 1):
        raw = get_block(height)
        if raw['height'] != height:
            raise ValueError('unexpected height from Core')
        block_recovery.ingest_block(raw, get_block_hash, genesis_hash=anchored_hash(0))
    if recovered or target > last:
        update_analyzer()
        return True
    return False


def update_blockchain():
    def _reexecute_queries():
        analyzer.piechart_data(100, 1, analyzer.max_block_number())
        periods = ['week', 'month']
        if PREWARM_ALL_STATS:
            periods.append('all')
        for period in periods:
            interval, lower_height, upper_height = period_to_block_range_and_interval(period)
            analyzer.mining_difficulty(interval, lower_height, upper_height)
            analyzer.transaction_volume(interval, lower_height, upper_height)

    mode = os.environ.get('DAEMON_RECOVERY_MODE', 'legacy')
    if mode == 'journal':
        if update_with_journal():
            _reexecute_queries()
        return
    if mode != 'legacy':
        raise ValueError('unknown DAEMON_RECOVERY_MODE')

    state = query_cache.get_update_state()
    if state is not None and not state.ready:
        if _verify_completed_update(state.generation, state.verification_height, state.verification_hash):
            _reexecute_queries()
        return

    expected_generation = state.generation if state is not None else None
    try:
        node_height, tip = _poll_read(_verify_stored_tip)
    except _NonCanonicalTip:
        if query_cache.try_begin_update(expected_generation) is not None:
            raise
        return
    start_block_number = tip.height + 1 if tip is not None else 0
    end_block_number = node_height + 1
    if start_block_number == end_block_number:
        return

    generation = None
    claim_attempted = False

    def claim():
        nonlocal generation, claim_attempted
        if generation is None:
            claim_attempted = True
            generation = query_cache.try_begin_update(expected_generation)
            if generation is None:
                raise _GenerationLost

    previous_hash = tip.hash if tip is not None else None
    chunk_size = end_block_number - start_block_number
    iterations = chunk_size // MAX_CHUNK_SIZE + 1

    try:
        for i in range(iterations):
            logging.debug("Processing chunk: {}/{}".format(i + 1, iterations))
            new_utxos = {}
            del_utxos = {}
            new_start_block_number = start_block_number + i * MAX_CHUNK_SIZE
            new_end_block_number = min(new_start_block_number + MAX_CHUNK_SIZE, end_block_number)

            for idx in range(new_start_block_number, new_end_block_number):
                logging.debug("Processing block = {}".format(idx))

                if generation is None:
                    block = _poll_read(get_block, idx)
                else:
                    block = get_block(idx)
                if (block.get('height') != idx or
                        (previous_hash is not None and block.get('previousblockhash') != previous_hash)):
                    claim()
                    raise RuntimeError('Fetched block does not extend the canonical chain; verified recovery required')
                n_utxos = {}
                d_utxos = {}

                if generation is None:
                    try:
                        insert_block(block, n_utxos, d_utxos, claim)
                    except BlockLookupError as error:
                        if not claim_attempted:
                            raise _PollReadError(str(error)) from error
                        raise
                    except Exception:
                        # Invalid data still fences the cache; never repeat an ambiguous claim.
                        if not claim_attempted:
                            claim()
                        raise
                    claim()  # A duplicate block may not have needed a write.
                else:
                    insert_block(block, n_utxos, d_utxos)
                previous_hash = block['hash']
                new_utxos = {**new_utxos, **n_utxos}
                del_utxos = {**del_utxos, **d_utxos}
                update_analyzer()

            update_addresses(new_utxos, del_utxos)

    except _GenerationLost:
        return
    except Exception as e:
        logging.error(e)
        raise

    query_cache.mark_writes_complete(generation, end_block_number - 1, previous_hash)
    if _verify_completed_update(generation, end_block_number - 1, previous_hash):
        _reexecute_queries()


def try_to_connect():
    try:
        connect(host=get_db_uri())
    except Exception as e:
        logging.error(e)
        raise


def prepare_writer():
    """After connect, before the first poll, with the previous writer fenced."""
    mode = os.environ.get('DAEMON_RECOVERY_MODE', 'legacy')
    if mode == 'legacy':
        block_recovery.require_legacy_compatible()
        query_cache.leave_journal_mode()
    elif mode != 'journal':
        raise ValueError('unknown DAEMON_RECOVERY_MODE')


def run():
    try_to_connect()
    prepare_writer()
    update_analyzer()
    while True:
        try:
            update_blockchain()
        except RPCError as error:
            if (os.environ.get('DAEMON_RECOVERY_MODE', 'legacy') == 'legacy'
                    and not isinstance(error, _PollReadError)):
                query_cache.get_update_state()
            logging.warning('%s; retrying after the polling interval', error)
        sleep(5)


if __name__ == '__main__':
    run()
