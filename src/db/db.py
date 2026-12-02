import logging
import os
import re

from mongoengine.errors import NotUniqueError
from pymongo.errors import OperationFailure

from db.db_utils import create_address, create_block, create_utxo, set_insert_or_update_time
from db.models import Address, Block, RequestCache, UTXO
from db import query_cache
from blockchain.rpc import RPCError, decode_script, get_raw_transaction

# logging.basicConfig(level=logging.DEBUG, filename="blockchain.log", format='%(asctime)s %(levelname)-8s %(message)s',
#                     datefmt='%d-%m-%Y %H:%M:%S')

logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s %(levelname)-8s %(message)s',
    datefmt='%d-%m-%Y %H:%M:%S',
    handlers=[
        logging.StreamHandler()
    ]
)

db_prot = os.getenv('DB_PROTOCOL', 'mongodb')
db_name = os.getenv('DB_NAME', 'blockchain')
db_host = os.getenv('DB_URL', 'mongo')
db_port = os.getenv('DB_PORT', '27017')
db_user = os.getenv('DB_USERNAME', '')
db_pass = os.getenv('DB_PASSWORD', '')
db_para = os.getenv('DB_URI_PARAMS', '')


def get_db_uri():
    uri = db_prot + '://'
    if db_user != '' and db_pass != '':
        uri += db_user + ':' + db_pass + '@'
    uri += db_host + ':' + db_port + '/' + db_name
    if db_para != '':
        uri += db_para
    return uri


def get_blockchain():
    return Block.objects()


def get_addresses():
    return Address.objects()


def get_address(addr):
    return Address.objects(hash=addr).first()


def get_utxos():
    return UTXO.objects()


def get_cache():
    return RequestCache.objects()


def get_highest_block_number_in_db():
    try:
        return get_blockchain().order_by('-height').limit(1).first().height
    except:
        return -1


def insert_address(address):
    query_set = Address.objects(hash=address.hash)
    if not query_set:
        set_insert_or_update_time(address)
        try:
            address.save(force_insert=True)
            logging.debug('Added address(' + str(address.hash) + ') to database')
        except NotUniqueError as e:
            logging.warning(e)
            raise
    elif query_set[0].to_mongo() != address.to_mongo():
        set_insert_or_update_time(address, False)
        query_set.update(balance=address.balance, txs=address.txs, update_time=address.update_time)
        logging.debug('Updated address(' + str(address.hash) + ') in database')


class BlockLookupError(RPCError):
    """A Core lookup failed, rather than returning an unverified destination."""


def _block_lookup(function, argument):
    try:
        return function(argument)
    except RPCError as error:
        raise BlockLookupError(str(error)) from error


def _has_indexed_destination(script):
    """Classify a verbose BTCV Core script before create_block drops its bytes."""
    if not isinstance(script, dict) or 'address' in script:
        raise RPCError('RPC returned an invalid output destination descriptor')
    kind, raw = script.get('type'), script.get('hex')
    addresses = script.get('addresses', [])
    if (not isinstance(raw, str) or re.fullmatch('[0-9a-f]*', raw) is None
            or len(raw) % 2 or not isinstance(addresses, list)):
        raise RPCError('RPC returned an invalid output script or address list')
    if not addresses:
        # OP_RETURN has no spendable destination, including coinbase commitments.
        if kind == 'nulldata' and raw.startswith('6a'):
            return False
        if kind == 'nonstandard':
            # Use Core's solver on the bytes, not a second copy of the label.
            # decodescript.p2sh and .segwit describe wrappers, not this output.
            decoded = _block_lookup(decode_script, raw)
            if (isinstance(decoded, dict) and decoded.get('type') == kind
                    and decoded.get('addresses', []) == [] and 'address' not in decoded):
                return False
        raise RPCError('RPC did not prove the output was untracked')

    if (len(addresses) != 1 or not isinstance(addresses[0], str) or not addresses[0].strip()
            or not raw or raw.startswith('6a')):
        raise RPCError('RPC returned an unsupported output destination')
    if kind in ('pubkey', 'pubkeyhash', 'scripthash', 'witness_v0_keyhash',
                'witness_v0_scripthash', 'witness_unknown'):
        return True
    if kind in ('multisig', 'vaultalert', 'vaultinstant'):
        # A partial address list cannot turn a multi-destination script into one owner.
        decoded = _block_lookup(decode_script, raw)
        if isinstance(decoded, dict) and decoded.get('type') == kind and decoded.get('addresses') == addresses:
            return True
    raise RPCError('RPC did not prove a supported output destination')


def _ordered_outputs(transaction):
    outputs = transaction.get('vout')
    if (not isinstance(outputs, list) or not outputs
            or any(not isinstance(out, dict) or type(out.get('n')) is not int
                   or out['n'] != i for i, out in enumerate(outputs))):
        raise RPCError('RPC returned missing or unordered transaction outputs')
    return outputs


def insert_block(block, new_utxos, del_utxos, before_write=None):
    previous_transactions = {}

    def begin_writes():
        nonlocal before_write
        if before_write is not None:
            before_write()
            before_write = None

    def _is_untracked_output(txid, output_number):
        if txid not in previous_transactions:
            previous_transactions[txid] = _block_lookup(get_raw_transaction, txid)
        transaction = previous_transactions[txid]
        if not isinstance(transaction, dict) or transaction.get('txid') != txid:
            raise RPCError('RPC could not verify the missing input transaction')
        outputs = _ordered_outputs(transaction)
        if type(output_number) is not int or not 0 <= output_number < len(outputs):
            raise RPCError('RPC could not verify the missing previous output')
        return not _has_indexed_destination(outputs[output_number].get('scriptPubKey'))

    def _parse_inputs(txid, vin, utxo, new_utxo, del_utxo):
        for inp in vin:
            if 'coinbase' in inp:
                continue
            in_txid = inp.txid
            in_vout = inp.vout
            tx_key = in_txid + str(in_vout)
            try:
                db_utxo = utxo.get(id=tx_key)
            except UTXO.DoesNotExist:
                if _is_untracked_output(in_txid, in_vout):
                    logging.info('Skipping verified untracked input %s:%s', in_txid, in_vout)
                    continue
                raise
            try:
                if db_utxo.id in new_utxo:
                    del new_utxo[db_utxo.id]
                else:
                    del_utxo[db_utxo.id] = db_utxo
                begin_writes()
                db_utxo.delete()
                logging.debug('Deleted utxo: ' + db_utxo.to_json())
            except Exception as e:
                logging.warning(e)
                raise

    def _parse_outputs(txid, vout, utxo, new_utxo, del_utxo):
        for out in vout:
            out_addresses = out.scriptPubKey.addresses
            if out_addresses == []:
                continue
            out_n = out.n
            out_addr, = out_addresses
            tx_key = txid + str(out_n)
            db_utxo = create_utxo(tx_key, out_addr, out.value)
            if not utxo(id=db_utxo.id):
                set_insert_or_update_time(db_utxo)
                try:
                    begin_writes()
                    db_utxo.save(force_insert=True)
                    new_utxo[db_utxo.id] = db_utxo
                    logging.debug('Added utxo: ' + db_utxo.to_json())
                except NotUniqueError as e:
                    logging.warning(e)
                    raise
            if not get_address(out_addr):
                address = create_address(out_addr, 0)
                begin_writes()
                insert_address(address)

    def _before_insert_block(block, new_utxos, del_utxos):
        utxo = get_utxos()
        for tx in block.tx:
            _parse_inputs(tx.txid, tx.vin, utxo, new_utxos, del_utxos)
            _parse_outputs(tx.txid, tx.vout, utxo, new_utxos, del_utxos)

    if Block.objects(hash=block['hash']):
        return

    # Validate all accounting outputs before stripping metadata or mutating UTXOs.
    # atx is stored as alert metadata, not credited by the legacy writer.
    for tx in block['tx']:
        for out in _ordered_outputs(tx):
            _has_indexed_destination(out.get('scriptPubKey'))
    db_block = create_block(block)
    _before_insert_block(db_block, new_utxos, del_utxos)
    set_insert_or_update_time(db_block)
    try:
        begin_writes()
        db_block.save(force_insert=True)
        logging.debug('Added block(' + str(db_block.height) + ') to database')
    except NotUniqueError as e:
        logging.warning(e)
        raise


def execute_query(pipeline, collection, **kwargs):
    if collection is None or not collection.only(collection._document._meta['id_field']):
        if 'default' in kwargs:
            return kwargs['default']
        raise Exception('execute_query failed: performed on empty collection without default value specified')

    try:
        if 'type' not in kwargs or 'params' not in kwargs:
            return list(collection.aggregate(*pipeline))
        return query_cache.execute(pipeline, collection, kwargs['type'], kwargs['params'])
    except OperationFailure as e:
        if 'default' in kwargs:
            return kwargs['default']
        raise
