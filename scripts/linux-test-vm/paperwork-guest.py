"""Guest side of paperwork-eval.py. Receives only the local case and owned test ports."""

import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import urlparse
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


def output(argv, **kwargs):
    return subprocess.run(argv, check=True, capture_output=True, text=True,
                          timeout=kwargs.pop('timeout', 120), **kwargs).stdout.strip()


def sha(path):
    with path.open('rb') as source:
        acc = hashlib.sha256()
        while block := source.read(1024 * 1024):
            acc.update(block)
        return acc.hexdigest()


def tool(name, args, session):
    client = [SIDECAR / 'bin/node', RUNTIME / 'mcp-call.mjs', name, '--json', '-',
              '--workspace', 'paperwork-eval', '--client', session, '--transport', 'http', '--port', str(PORT)]
    # The client only receives the path of this VM's *locally minted* token.
    env = {'HOME': str(HOME), 'PATH': '/usr/bin:/bin', 'PAPERCUSP_HOME': str(STATE),
           'PAPERCUSP_MCP_TOKEN_FILE': str(STATE / 'superuser-token')}
    proc = subprocess.run(client, input=json.dumps(args), text=True, capture_output=True,
                          env=env, timeout=150)
    if proc.returncode:
        # Do not copy credential diagnostics from a CLI into comparison receipts.
        raise RuntimeError(f'guest tool {name} failed (exit {proc.returncode})')
    data = json.loads(proc.stdout)
    if isinstance(data, dict) and (data.get('ok') is False or data.get('_partial') or
                                  data.get('state') == 'incomplete'):
        raise RuntimeError(f'guest tool {name} returned incomplete evidence')
    return data


def ready():
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            with urlopen(f'http://127.0.0.1:{PORT}/api/health', timeout=3) as response:
                health = json.load(response)
            if health and (STATE / 'embedded-pg.json').is_file():
                return
        except (ValueError, OSError):
            pass
        if output(['systemctl', 'show', '-p', 'ActiveState', '--value', UNIT]) == 'failed':
            raise RuntimeError('guest operator unit failed before readiness')
        time.sleep(1)
    raise RuntimeError('guest operator or guest-local database never became ready')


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
    SIDECAR.mkdir(parents=True)
    output(['tar', '-xzf', HOME / 'runtime.tgz', '-C', SIDECAR], timeout=450)
    if sha(SIDECAR / 'serve.mjs') != data['serve'] or sha(SIDECAR / 'db-seed.dump') != data['seed']:
        raise ValueError('operator or database seed checksum mismatch')
    (RUNTIME / 'bootstrap.sh').write_text(data.pop('bootstrap'))
    (RUNTIME / 'mcp-call.mjs').write_text(data.pop('client'))
    CONFIG.write_text(json.dumps(data))
    output(['sudo', '-n', 'systemd-run', '--quiet', '--unit', UNIT, '--uid', 'tester',
            '--property', 'WorkingDirectory=' + str(RUNTIME), '/usr/bin/env', '-i',
            'HOME=' + str(HOME), 'PATH=/usr/bin:/bin', 'LANG=C.UTF-8', 'PAPERCUSP_HOME=' + str(STATE),
            'PAPERCUSP_WORKSPACE=paperwork-eval', 'PAPERCUSP_HONO_PORT=' + str(PORT),
            'PAPERCUSP_PG_PORT=' + str(PG_PORT), 'PAPERCUSP_DISABLE_DOGFOOD_HIVE=1',
            '/bin/sh', RUNTIME / 'bootstrap.sh', '--ensure'])
    ready()
    return {'build': data['build'], 'database': store_identity(), 'worker': generation()}


def write(data):
    session = 'su-' + str(uuid.uuid4())
    harness_dir = HOME / HARNESS
    harness_dir.mkdir(exist_ok=True)
    tool('harness:create', {'slug': HARNESS, 'path': str(harness_dir)}, session)
    receipt = tool('memory:remember', {
        'content': 'The agreed project convention for the cobalt ledger rehearsal is ' + data['marker'] + '.',
        'kind': 'project', 'harness_slug': HARNESS,
    }, session)
    return {'session': session, 'write': receipt}


def capture(data):
    case = json.loads(CONFIG.read_text())
    session = 'su-' + str(uuid.uuid4())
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
        'worker': generation(), 'db': store_identity(), 'retrieval': json.dumps(retrieval),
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
    return {'old': old, 'new': current}


def network(targets):
    rows = {}
    for name, port in targets.items():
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
    return rows


if __name__ == '__main__':
    os.umask(0o077)
    actions = {'network': network, 'install': install, 'write': write, 'capture': capture,
               'restart': lambda _: restart()}
    try:
        result = actions[sys.argv[1]](json.load(sys.stdin))
    except subprocess.CalledProcessError as exc:
        result = {'error': f'guest {sys.argv[1]}: {Path(exc.cmd[0]).name} exited {exc.returncode}'}
    except (RuntimeError, OSError, ValueError) as exc:
        result = {'error': str(exc)}
    print(json.dumps(result))
