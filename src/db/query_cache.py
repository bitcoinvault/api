import hashlib
import logging
import os
import uuid
from datetime import datetime, timedelta

from bson import BSON
from mongoengine.errors import NotUniqueError, OperationError
from pymongo.errors import PyMongoError
from pymongo import ReadPreference
from pymongo.write_concern import WriteConcern

from db.models import CacheState, QueryCacheEntry


CACHE_TTL_SECONDS = 3600
STATE_ID = 'blockchain'
JOURNAL_GENERATION = 'journal-bypass'
CHECKED_OUTPUTS_PREFIX = 'outputs-v1:'


def _mode_state():
    return CacheState._get_collection().with_options(
        read_preference=ReadPreference.PRIMARY, write_concern=WriteConcern(w=1, j=True))


def enter_journal_mode():
    # A journal replay can start writing immediately. Disable cache hits for
    # independent readers durably before inspecting or applying its intent.
    states = _mode_state()
    row = states.find_one({'_id': STATE_ID})
    marker = {'generation': JOURNAL_GENERATION, 'ready': False, 'writes_complete': False}
    if row is None:
        states.insert_one(dict(marker, _id=STATE_ID))
        return
    if row == dict(marker, _id=STATE_ID):
        return
    if (row.get('ready') is not True or not row.get('generation')
            or row['generation'] == JOURNAL_GENERATION):
        raise RuntimeError('Unfinished or invalid cache state: cannot switch to journal ingestion')
    changed = states.replace_one(
        {'_id': STATE_ID, 'generation': row['generation'], 'ready': True},
        dict(marker, _id=STATE_ID))
    if changed.matched_count != 1:
        raise RuntimeError('Cache generation changed before journal handoff')


def leave_journal_mode():
    # Called only AFTER the legacy startup guard, with the journal writer fenced.
    # Absence bypasses cache; only a verified subsequent legacy update publishes.
    states = _mode_state()
    key = {'_id': STATE_ID, 'generation': JOURNAL_GENERATION}
    row = states.find_one(key)
    if row is None:
        return
    marker = dict(key, ready=False, writes_complete=False)
    if row != marker or states.delete_one(marker).deleted_count != 1:
        raise RuntimeError('Journal bypass marker changed before legacy handoff')


def get_update_state():
    state = CacheState.objects(id=STATE_ID).first()
    if state is not None and not state.ready:
        if not state.writes_complete or not state.generation.startswith(CHECKED_OUTPUTS_PREFIX):
            raise RuntimeError('An unfinished or pre-upgrade blockchain update requires verified recovery')
    return state


def assert_no_pending_update():
    state = get_update_state()
    if state is not None and not state.ready:
        raise RuntimeError('An unfinished blockchain update requires verified recovery')
    return state


def get_pending_verification():
    return CacheState.objects(id=STATE_ID, ready=False, writes_complete=True).first()


def begin_update():
    state = assert_no_pending_update()
    generation = try_begin_update(state.generation if state is not None else None)
    if generation is None:
        raise RuntimeError('A concurrent blockchain update has started')
    return generation


def _writing_state(generation):
    return dict(set__generation=generation, set__ready=False, set__writes_complete=False,
                unset__verification_height=1, unset__verification_hash=1)


def try_begin_update(expected_generation):
    """Acquire exactly the observed ready generation (None means no state document)."""
    # A pending token from an older writer cannot attest to output validation.
    generation = CHECKED_OUTPUTS_PREFIX + uuid.uuid4().hex
    if expected_generation is None:
        try:
            CacheState(id=STATE_ID, generation=generation, ready=False).save(force_insert=True)
        except NotUniqueError:
            return None
    else:
        updated = CacheState.objects(
            id=STATE_ID, generation=expected_generation, ready=True).update_one(**_writing_state(generation))
        if updated != 1:
            return None
    return generation


def invalidate():
    CacheState.objects(id=STATE_ID).update_one(upsert=True, **_writing_state(uuid.uuid4().hex))


def mark_writes_complete(generation, height, block_hash):
    updated = CacheState.objects(
        id=STATE_ID, generation=generation, ready=False).update_one(
            set__writes_complete=True, set__verification_height=height,
            set__verification_hash=block_hash)
    if updated != 1:
        raise RuntimeError('Cache generation changed before verification')


def complete_update(generation):
    updated = CacheState.objects(
        id=STATE_ID, generation=generation, ready=False).update_one(set__ready=True)
    if updated != 1:
        raise RuntimeError('Cache generation changed while updating blockchain data')


def finish_verification(generation, *, canonical):
    """Publish or invalidate only while this generation still awaits verification."""
    changes = {'set__ready': True} if canonical else _writing_state(uuid.uuid4().hex)
    return CacheState.objects(id=STATE_ID, generation=generation, ready=False,
                              writes_complete=True).update_one(**changes) == 1


def get_generation():
    state = CacheState.objects(id=STATE_ID, ready=True).first()
    return state.generation if state is not None else None


def _generation_or_none():
    try:
        return get_generation()
    except (PyMongoError, OperationError) as error:
        logging.warning('Query cache state unavailable (%s)', type(error).__name__)
        return None


def execute(pipeline, collection, cache_type, params):
    # A secondary may still advertise the old ready generation. Verify-only
    # HTTP workers also must not attempt cache DDL or writes on a miss.
    if (os.environ.get('API_BLOCK_INDEX_MODE') == 'verify'
            or collection._collection.read_preference != ReadPreference.PRIMARY):
        return list(collection.aggregate(pipeline))
    generation = _generation_or_none()
    if generation is None:
        return list(collection.aggregate(pipeline))

    payload = {
        'generation': generation,
        'collection': collection._collection.full_name,
        'type': cache_type,
        'params': params,
        'pipeline': pipeline,
    }
    key = hashlib.sha256(BSON.encode(payload)).hexdigest()
    try:
        entry = QueryCacheEntry.objects(id=key, expires_at__gt=datetime.utcnow()).first()
        if entry is not None and _generation_or_none() == generation:
            return entry.result
    except (PyMongoError, OperationError) as error:
        logging.warning('Query cache read failed (%s)', type(error).__name__)

    result = list(collection.aggregate(pipeline))
    # Never retain a result computed across a daemon update or a reorg.
    if _generation_or_none() == generation:
        try:
            QueryCacheEntry.objects(id=key).update_one(
                upsert=True, set__result=result,
                set__expires_at=datetime.utcnow() + timedelta(seconds=CACHE_TTL_SECONDS))
        except (PyMongoError, OperationError) as error:
            logging.warning('Query cache write failed (%s)', type(error).__name__)
    return result
