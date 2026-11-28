"""Guest side of paperwork-eval.py. Receives only the local case and owned test ports."""

import base64
import errno
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import unquote, urlparse
from urllib.request import urlopen
import uuid


HOME = Path.home()
RUNTIME = HOME / 'runtime'
SIDECAR = RUNTIME / 'sidecar'
STATE = HOME / '.papercusp'
CONFIG = HOME / 'case.json'
UNIT = 'paperwork-operator.service'
PORT = 17370
PG_PORT = 17371
HARNESS = 'paperwork-fixture'
WORKSPACE = 'paperwork-eval'
TOKEN_FILE = STATE / 'superuser-token'


def output(argv, **kwargs):
    return subprocess.run(argv, check=True, capture_output=True, text=True,
                          timeout=kwargs.pop('timeout', 120), **kwargs).stdout.strip()


def sha(path):
    with path.open('rb') as source:
        acc = hashlib.sha256()
        while block := source.read(1024 * 1024):
            acc.update(block)
        return acc.hexdigest()


def call_mcp(name, args, session):
    client = [SIDECAR / 'bin/node', RUNTIME / 'mcp-call.mjs', name, '--json', '-',
              '--workspace', WORKSPACE, '--client', session, '--transport', 'http', '--port', str(PORT)]
    # The client only receives the path of this VM's *locally minted* token.
    env = {'HOME': str(HOME), 'PATH': '/usr/bin:/bin', 'PAPERCUSP_HOME': str(STATE),
           'PAPERCUSP_WORKSPACE_ID': WORKSPACE, 'PAPERCUSP_WORKSPACE': WORKSPACE,
           'PAPERCUSP_MCP_TOKEN_FILE': str(TOKEN_FILE)}
    proc = subprocess.run(client, input=json.dumps(args), text=True, capture_output=True,
                          env=env, timeout=150)
    # The client returns 6 for an otherwise successful, paginated response.
    if proc.returncode not in (0, 6):
        # Only fixed diagnostic categories may cross the guest boundary.
        diagnostic = (proc.stderr + proc.stdout).lower()
        reason = next((label for needle, label in (
            ('is not a registered project in workspace', 'project not registered in this workspace'),
            ('registry resolution failed', 'project registry lookup failed'),
            ('harness_forbidden', 'project scope refused'),
            ('journal_id', 'write journal receipt'),
            ('embedding_backend_degraded', 'embedding backend degraded'),
            ('embed', 'embedding failure'),
            ('mem0', 'memory backend failure'),
            ('not configured', 'missing configuration'),
            ('unknown_workspace', 'workspace not registered'),
            ('shared memory segment', 'PostgreSQL shared memory unavailable'),
            ('no superuser token', 'local credential missing'),
            ('invalid_bearer', 'local credential rejected'),
            ('unauthorized', 'authorization refused'),
            ('forbidden', 'scope refused'),
            ('not registered', 'registration missing'),
            ('unregistered', 'registration missing'),
            ('blueprint', 'blueprint resolution or validation'),
            ('incomplete', 'incomplete response'),
            ('invalid_request_context', 'invalid request context'),
            ('unknown tool', 'tool unavailable'),
            ('timeout', 'timeout'),
        ) if needle in diagnostic), 'unclassified')
        raise RuntimeError(f'guest tool {name} failed (exit {proc.returncode}, {reason})')
    data = json.loads(proc.stdout)
    if proc.returncode == 6 and not (isinstance(data, dict) and data.get('_projection', {}).get('truncated')):
        raise RuntimeError(f'guest tool {name} returned incomplete evidence without a spill')
    return data


def read_spill(cursor, session):
    if not isinstance(cursor, dict) or cursor.get('tool') != 'capability:read':
        raise ValueError('missing guest spill cursor')
    args = cursor.get('args') or {}
    path = args.get('file_path')
    if not isinstance(path, str):
        raise ValueError('missing guest spill path')
    uri = urlparse(path)
    if uri.scheme == 'papercusp' and uri.netloc in ('scratch-spool', 'scratch-memory'):
        # These opaque handles are scoped by the served manifest.
        local = bool(uri.path[1:]) and '/' not in uri.path[1:] and not uri.query and not uri.fragment
    else:
        if uri.scheme == 'papercusp' and uri.netloc == 'scratch':
            path = str(STATE / 'scratch' / unquote(uri.path.lstrip('/')))
        local = Path(path).is_absolute() and Path(path).resolve().is_relative_to((STATE / 'scratch' / WORKSPACE).resolve())
        args = {**args, 'file_path': path}
    if not local:
        raise ValueError('spill reference points outside the guest workspace')

    body = bytearray()
    reference = None
    while True:
        if (args.get('file_path') != path or args.get('byte_offset') != len(body)
                or type(args.get('byte_limit')) is not int or args['byte_limit'] <= 0):
            raise ValueError('guest spill cursor does not continue the previous page')
        page = call_mcp('capability:read', {k: args[k] for k in ('file_path', 'byte_offset', 'byte_limit')}, session)
        manifest = page.get('reference') or {}
        if (page.get('ok') is not True or page.get('encoding') != 'base64' or page.get('file_path') != path
                or page.get('byte_offset') != len(body) or manifest.get('workspaceId') != WORKSPACE
                or type(manifest.get('byteCount')) is not int or page.get('total_bytes') != manifest['byteCount']
                or (reference is not None and reference != manifest)):
            raise ValueError('guest spill identity or byte range changed')
        reference = manifest
        chunk = base64.b64decode(page.get('data', ''), validate=True)
        if not chunk or len(chunk) != page.get('byte_length') or len(body) + len(chunk) > manifest['byteCount']:
            raise ValueError('incomplete guest spill page')
        body.extend(chunk)
        following = page.get('next_cursor')
        if page.get('eof') is True:
            if len(body) != manifest['byteCount'] or following is not None:
                raise ValueError('premature guest spill end')
            break
        if not isinstance(following, dict) or following.get('tool') != 'capability:read':
            raise ValueError('missing guest spill continuation')
        args = following.get('args') or {}

    offset = reference.get('bodyOffsetInPayload')
    if (type(offset) is not int or not 0 <= offset < len(body) or offset != cursor.get('bodyOffsetInPayload')
            or hashlib.sha256(body).hexdigest() != reference.get('sha256')):
        raise ValueError('guest spill checksum or JSON body offset mismatch')
    return json.loads(body[offset:])


def tool(name, args, session):
    data = call_mcp(name, args, session)
    if isinstance(data, dict) and data.get('_projection', {}).get('truncated'):
        data = read_spill(data['_projection'].get('cursor'), session)
    if isinstance(data, dict) and (data.get('ok') is False or data.get('_partial') or
                                  data.get('_projection', {}).get('truncated') or data.get('state') == 'incomplete'):
        raise RuntimeError(f'guest tool {name} returned incomplete evidence')
    return data


def ready():
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            with urlopen(f'http://127.0.0.1:{PORT}/api/health', timeout=3) as response:
                health = json.load(response)
            if (health and (STATE / 'embedded-pg.json').is_file()
                    and TOKEN_FILE.is_file() and TOKEN_FILE.stat().st_size > 0):
                return
        except (ValueError, OSError):
            pass
        if output(['systemctl', 'show', '-p', 'ActiveState', '--value', UNIT]) == 'failed':
            raise RuntimeError('guest operator unit failed before readiness')
        time.sleep(1)
    raise RuntimeError('guest operator, database or locally issued credential never became ready')


def new_session():
    session = 'su-' + str(uuid.uuid4())
    identity = tool('coord:whoami', {}, session)
    if identity.get('workspaceId') != WORKSPACE or identity.get('ownerId') != session:
        raise RuntimeError('guest operator did not confirm the local workspace and client identity')
    return identity['ownerId']


def generation():
    pid = int(output(['systemctl', 'show', '-p', 'MainPID', '--value', UNIT]))
    command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    if os.fsencode(SIDECAR / 'serve.mjs') not in command:
        raise ValueError('service PID does not identify the pinned operator')
    started = output(['systemctl', 'show', '-p', 'ExecMainStartTimestampMonotonic', '--value', UNIT])
    return f'{pid}/{started}'


def store_identity():
    discovery = json.loads((STATE / 'embedded-pg.json').read_text())
    url = urlparse(discovery.get('url') or discovery.get('connectionString') or discovery.get('adminUrl') or '')
    if url.hostname not in ('localhost', '127.0.0.1', '::1') or url.port != PG_PORT:
        raise ValueError('operator database discovery is not the guest-local cluster')
    env = {'HOME': str(HOME), 'PATH': '/usr/bin:/bin', 'PGPASSWORD': url.password or ''}
    command = [SIDECAR / 'bin/psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1',
               '-p', str(PG_PORT), '-U', url.username, '-d', url.path.lstrip('/'), '-c']
    result = output(command + [
        "SELECT system_identifier::text || '/' || current_database() FROM pg_control_system() "
        "WHERE EXISTS (SELECT 1 FROM pg_extension WHERE extname='vector')"
    ], env=env)
    if not result:
        raise RuntimeError('pgvector or database control identity unavailable')
    return result


def install(data):
    if sha(HOME / 'runtime.tgz') != data['package']:
        raise ValueError('runtime archive checksum mismatch')
    RUNTIME.mkdir()
    output(['tar', '-xzf', HOME / 'runtime.tgz', '--strip-components=1', '-C', RUNTIME], timeout=450)
    provenance = json.loads((SIDECAR / 'build-provenance.json').read_text())
    if (provenance.get('buildSha') != data['build'] or sha(SIDECAR / 'serve.mjs') != data['serve']
            or sha(SIDECAR / 'db-seed.dump') != data['seed']):
        raise ValueError('installed operator, build provenance or database seed differs from the controller')
    client = RUNTIME / 'mcp-call.mjs'
    client.write_text(data.pop('client'))
    if sha(client) != data['clientSha256']:
        raise ValueError('guest client checksum mismatch')
    (HOME / 'runtime.tgz').unlink()
    CONFIG.write_text(json.dumps(data))
    start_operator()
    return {'build': data['build'], 'database': store_identity(), 'worker': generation(),
            'credentialSha256': sha(TOKEN_FILE)}


def start_operator():
    # The controller closes SSH between stages. Keep the service user's IPC
    # objects alive across the last logout, as on a headless server install.
    output(['sudo', '-n', 'loginctl', 'enable-linger', 'tester'])
    output(['sudo', '-n', 'systemd-run', '--quiet', '--unit', UNIT, '--uid', 'tester',
            '--property', 'WorkingDirectory=' + str(RUNTIME), '/usr/bin/env', '-i',
            'HOME=' + str(HOME), 'PATH=/usr/bin:/bin', 'LANG=C.UTF-8', 'PAPERCUSP_HOME=' + str(STATE),
            'PAPERCUSP_WORKSPACE_ID=' + WORKSPACE, 'PAPERCUSP_WORKSPACE=' + WORKSPACE,
            'PAPERCUSP_MEMORY_EMBEDDER=gemma', 'PAPERCUSP_TRANSFORMERS_LOCAL_ONLY=1',
            'PAPERCUSP_HONO_PORT=' + str(PORT),
            'PAPERCUSP_PG_PORT=' + str(PG_PORT), 'PAPERCUSP_DISABLE_DOGFOOD_HIVE=1',
            '/bin/sh', RUNTIME / 'start-server', '--ensure'])
    ready()


def inventory(_):
    session = new_session()
    # The installed operator's project picker returns its full registered list,
    # including each project's parent. Stay on this guest, without redirects.
    connection = HTTPConnection('127.0.0.1', PORT, timeout=30)
    try:
        connection.request('GET', '/api/harness/projects')
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f'guest project inventory returned HTTP {response.status}')
        rows = json.load(response).get('projects')
    finally:
        connection.close()
    if not isinstance(rows, list):
        raise ValueError('guest project inventory is incomplete')
    projects = []
    for row in rows:
        if not isinstance(row, dict) or not row.get('slug') or not isinstance(row.get('path'), str):
            raise ValueError('guest project inventory contains an incomplete entry')
        directory = Path(row['path'])
        projects.append({'slug': row['slug'], 'kind': row.get('harness_kind'),
                         'pot': row.get('hive_slug'), 'parent': row.get('parent_slug'),
                         'fixture': row['slug'] == HARNESS and directory.is_absolute() and directory.is_dir()})
    return {'workspace': WORKSPACE, 'session': session, 'projects': projects}


def write(data):
    session = new_session()
    receipt = tool('memory:remember', {
        'content': 'The agreed project convention for the cobalt ledger rehearsal is ' + data['marker'] + '.',
        'kind': 'project', 'harness_slug': HARNESS,
    }, session)
    return {'session': session, 'harness': HARNESS, 'write': receipt}


def capture(data):
    case = json.loads(CONFIG.read_text())
    session = new_session()
    retrieval = tool('memory:search', {'query': data['query'], 'harness_slug': HARNESS,
                                       'harnessOnly': True}, session)
    built = tool('operator:preview_prompt', {'brain': 'converse', 'role': 'operator', 'hostTrust': 'owner',
                                             'toolNames': [], 'request': data['query'], 'payloadTier': 'full'}, session)
    if 'data' in built:
        built = built['data']
    if not isinstance(built.get('systemPromptText'), str) or not isinstance(built.get('userPromptText'), str):
        raise RuntimeError('operator did not return the full pre-inference prompt')
    return {k: case[k] for k in ('run', 'guest', 'repeat', 'settings')} | {
        'session': session, 'query': data['query'], 'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        'worker': generation(), 'credentialSha256': sha(TOKEN_FILE),
        'db': store_identity(), 'retrieval': json.dumps(retrieval),
        'builder': built.get('provenance', {}).get('builder'),
        'prompt': built['systemPromptText'] + '\n' + built['userPromptText'],
    }


def restart():
    old = generation()
    output(['sudo', '-n', 'systemctl', 'restart', UNIT], timeout=180)
    ready()
    current = generation()
    if old == current:
        raise RuntimeError('operator process did not restart')
    return {'old': old, 'new': current, 'database': store_identity(), 'credentialSha256': sha(TOKEN_FILE)}


def network(request):
    rows = {}
    worker = generation() if request['operator'] else None
    with socket.create_connection(('127.0.0.1', 22), timeout=3) as local:
        if local.makefile('rb').read(8) != b'SSH-2.0-':
            raise RuntimeError('guest-local SSH listener did not answer the positive control')
    for name, port in request['targets'].items():
        # The controller supplies only its own ephemeral listener and the SSH
        # forwards of this trial. SLIRP's host alias is fixed by the launch profile.
        try:
            with socket.create_connection(('10.0.2.2', port), timeout=1):
                rows[name] = 'reachable'
        except OSError as exc:
            if isinstance(exc, TimeoutError) or exc.errno in {errno.ECONNREFUSED, errno.ETIMEDOUT,
                                                             errno.EHOSTUNREACH, errno.ENETUNREACH}:
                rows[name] = 'denied'
            else:
                raise
    if worker is not None and generation() != worker:
        raise RuntimeError('operator worker changed during the network checks')
    return {'worker': worker, 'localListener': 'ssh', 'targets': rows}


if __name__ == '__main__':
    os.umask(0o077)
    actions = {'network': network, 'install': install, 'inventory': inventory, 'write': write, 'capture': capture,
               'restart': lambda _: restart()}
    try:
        result = actions[sys.argv[1]](json.load(sys.stdin))
    except subprocess.CalledProcessError as exc:
        result = {'error': f'guest {sys.argv[1]}: {Path(exc.cmd[0]).name} exited {exc.returncode}'}
    except subprocess.TimeoutExpired:
        result = {'error': f'guest {sys.argv[1]} timed out'}
    except (RuntimeError, OSError, ValueError) as exc:
        result = {'error': str(exc)}
    if 'error' in result:
        # systemd's machine-readable state contains no environment or command
        # line. Preserve it before the private disk is removed.
        state = subprocess.run(['systemctl', 'show', UNIT, '-p', 'ActiveState', '-p', 'Result',
                                '-p', 'ExecMainStatus'], capture_output=True, text=True, timeout=10)
        result['service'] = dict(line.split('=', 1) for line in state.stdout.splitlines() if '=' in line)
    print(json.dumps(result))
