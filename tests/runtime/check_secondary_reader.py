"""Exercise a cold Gunicorn reader against a real replica set, using local images only.

    python tests/runtime/check_secondary_reader.py --runtime-image APP --mongo-image MONGO
"""
import argparse
import json
import os
import re
import subprocess
import uuid


# The localhost exception is used only inside the disposable primary. The API
# receives just its database's built-in read role, never the setup credential.
SEED = """
const adm = db.getSiblingDB('admin');
assert(rs.initiate({_id:'reader', members:[
  {_id:0,host:'mongo-primary:27017'}, {_id:1,host:'mongo-secondary:27017',priority:0}]}).ok);
while (!adm.hello().isWritablePrimary) sleep(200);
adm.createUser({user:'setup',pwd:process.env.SETUP_PASS,roles:['root']});
assert(adm.auth('setup', process.env.SETUP_PASS).ok);
assert(adm.version() === '6.0.3');
for (const name of ['indexed','missing']) {
  const d = db.getSiblingDB(name);
  const wc = {w:2,wtimeout:30000};
  d.createUser({user:'reader',pwd:process.env.READER_PASS,roles:['read']}, wc);
  d.block.insertOne({height:17}, {writeConcern:wc});
  if (name === 'indexed')
    d.block.createIndex({height:1}, {writeConcern:wc});
  d.address.insertMany([{_id:'alice',balance:1},{_id:'bob',balance:2},{_id:'empty',balance:0}],
                       {writeConcern:wc});
}
"""

FIRST_GET = """
import http.client, json, time
conn = http.client.HTTPConnection('127.0.0.1', 5000, timeout=12)
deadline = time.monotonic() + 10
while True:
    try:
        conn.connect()
        break
    except ConnectionRefusedError:
        if time.monotonic() >= deadline:
            raise
        time.sleep(.1)
conn.request('GET', '/nonemptywalletsnumber')
resp = conn.getresponse()
assert resp.headers.get_content_type() == 'application/json', resp.status
print(json.dumps([resp.status, json.load(resp)]))
"""


def check(runtime_image, mongo_image):
    run = 'reader-' + uuid.uuid4().hex
    label = 'btcv.secondary.run=' + run
    # Match the daemon fixture's local-engine boundary, including DOCKER_HOST in CI.
    env = os.environ.copy()
    context = env.pop('DOCKER_CONTEXT', None)
    host = env.pop('DOCKER_HOST', None)
    if context or not host:
        host = subprocess.check_output(['docker', 'context', 'inspect', '--format',
                                        '{{.Endpoints.docker.Host}}'] + ([context] if context else []),
                                       text=True).strip()
    if not re.fullmatch(r'unix:///(?!/).+|npipe:////\./pipe/[A-Za-z0-9_.-]+', host):
        raise ValueError('local Docker engine required')

    def docker(*args, timeout=90):
        try:
            return subprocess.check_output(['docker', '--host', host, *args], text=True, env=env,
                                           timeout=timeout).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            # Arguments can contain temporary fixture credentials.
            raise RuntimeError(f'docker {args[0]} failed: {type(exc).__name__}') from None

    runtime, mongo = (docker('image', 'inspect', '--format', '{{.Id}}', '--', ref)
                      for ref in (runtime_image, mongo_image))
    key, password, setup = (uuid.uuid4().hex for _ in range(3))
    start = ['run', '-d', '--pull=never', '--network', run, '--label', label]
    print(f'run={run} runtime={runtime} mongo={mongo}', flush=True)
    try:
        docker('network', 'create', '--internal', '--label', label, run)
        members = []
        for alias in ('mongo-primary', 'mongo-secondary'):
            members.append(docker(*start, '--network-alias', alias, '--tmpfs', '/data/db:size=512m',
                                  '--tmpfs', '/data/configdb:size=32m', '-e', 'RS_KEY=' + key,
                                  '--entrypoint', 'bash', mongo, '-ec',
                                  'umask 077; printf %s "$RS_KEY" > /tmp/rs-key; chown mongodb /tmp/rs-key; '
                                  'exec docker-entrypoint.sh mongod --keyFile /tmp/rs-key --replSet reader '
                                  '--bind_ip_all --wiredTigerCacheSizeGB 0.25'))
        primary, secondary = members
        for member in members:
            docker('exec', member, 'bash', '-ec',
                   'until mongosh --quiet --eval "db.adminCommand({ping:1})" >/dev/null 2>&1; do sleep 1; done',
                   timeout=40)
        docker('exec', '-e', 'READER_PASS=' + password, '-e', 'SETUP_PASS=' + setup,
               primary, 'mongosh', '--quiet', '--eval', SEED)
        docker('stop', '--time', '10', primary)
        if docker('inspect', '--format', '{{.State.Status}}', primary) != 'exited':
            raise RuntimeError('fixture primary did not stop')
        docker('exec', secondary, 'mongosh', '--quiet', '--eval',
               'while (db.hello().primary) sleep(200); assert(db.hello().secondary === true)', timeout=40)
        print('MongoDB 6.0.3: primary stopped; surviving member SECONDARY', flush=True)
        for db, expected in [('indexed', [200, 2]), ('missing', [
                503, {'error': 'Required ascending block height index is missing or unusable'}])]:
            app = docker(*start, '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                         '--tmpfs', '/tmp:size=16m', '-e', 'API_BLOCK_INDEX_MODE=verify',
                         '-e', 'DB_URL=mongo-primary:27017,mongo-secondary', '-e', 'DB_PORT=27017',
                         '-e', 'DB_NAME=' + db, '-e', 'DB_USERNAME=reader', '-e', 'DB_PASSWORD=' + password,
                         '-e', 'DB_URI_PARAMS=?replicaSet=reader&readPreference=secondary&serverSelectionTimeoutMS=3000',
                         '--entrypoint', 'gunicorn', runtime, '-w', '1', '-b', '127.0.0.1:5000', 'api:app')
            result = json.loads(docker('exec', app, 'python', '-B', '-c', FIRST_GET, timeout=30))
            print(f'{db}: first GET /nonemptywalletsnumber -> {result}', flush=True)
            if result != expected:
                raise AssertionError(f'{db}: expected {expected}, got {result}')
    finally:
        for listing, remove in [(['ps', '-aq'], ['rm', '-fv']),
                                (['network', 'ls', '-q'], ['network', 'rm'])]:
            query = listing + ['--filter', 'label=' + label]
            owned = docker(*query).split()
            if owned:
                docker(*remove, *owned)
            if docker(*query):
                raise RuntimeError('incomplete cleanup: ' + run)
        print('cleanup: no run containers or network; Mongo data and config used tmpfs', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-image', required=True)
    parser.add_argument('--mongo-image', required=True)
    args = parser.parse_args()
    check(args.runtime_image, args.mongo_image)
