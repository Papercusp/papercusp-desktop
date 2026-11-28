"""Run the paperwork comparison in fresh KVM guests. Invoke with python3."""

import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid


HERE = Path(__file__).resolve().parent
DESKTOP = HERE.parents[1]
VARIANTS = {
    'baseline': {'scribe': False, 'primaryPaperwork': True},
    'additive': {'scribe': True, 'primaryPaperwork': True},
    'neither': {'scribe': False, 'primaryPaperwork': False},
    'replacement': {'scribe': True, 'primaryPaperwork': False},
}
PHASES = ('before', 'after')
QUESTION = 'What is the agreed project convention for the cobalt ledger rehearsal?'


def save(path, data):
    tmp = path.with_suffix('.partial')
    tmp.write_text(json.dumps(data, indent=2) + '\n')
    tmp.replace(path)


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def run(argv, **kwargs):
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE,
                          timeout=kwargs.pop('timeout', 180), **kwargs).stdout


def parallel(function, guests):
    # A failure in one arm must not erase completed observations from another.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(guests)) as pool:
        futures = {name: pool.submit(function, guest) for name, guest in guests.items()}
        result = {}
        for name, future in futures.items():
            try:
                result[name] = future.result()
            except Exception as exc:
                result[name] = {'error': str(exc)}
        return result


def require_success(rows, operation):
    failed = [name for name, row in rows.items() if 'error' in row]
    if failed:
        raise RuntimeError(f'{operation} failed for {", ".join(failed)}')


class Guest:
    def __init__(self, home, run_id, repeat, variant):
        self.name = f'eval-{run_id}-{repeat}-{variant}'
        self.variant = variant
        self.root = home / 'run' / self.name
        self.root.mkdir(mode=0o700)
        self.env = {'HOME': str(Path.home()), 'PATH': os.defpath + ':/usr/local/bin',
                    'PAPERCUSP_TESTVM_HOME': str(home),
                    'PAPERCUSP_TESTVM_RAM_MB': '4096', 'PAPERCUSP_TESTVM_CPUS': '2'}
        for key in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'):
            if key in os.environ:
                self.env[key] = os.environ[key]
        self.ssh = None
        self.port = None
        self.pidfd = None
        self.qemu_pid = None

    def boot(self):
        key, host = self.root / 'client', self.root / 'host'
        for target in (key, host):
            run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', target])
        host_public = host.with_suffix('.pub').read_text().strip()
        self.host_key = ' '.join(host_public.split()[:2])
        user_data = {'users': [{'name': 'tester', 'sudo': 'ALL=(ALL) NOPASSWD:ALL',
                                'shell': '/bin/bash', 'lock_passwd': True,
                                'ssh_authorized_keys': [key.with_suffix('.pub').read_text().strip()]}],
                     'ssh_pwauth': False, 'disable_root': True,
                     'ssh_keys': {'ed25519_private': host.read_text(), 'ed25519_public': host_public}}
        (self.root / 'user-data').write_text('#cloud-config\n' + json.dumps(user_data))
        (self.root / 'meta-data').write_text(f'instance-id: {self.name}\nlocal-hostname: {self.name}\n')
        run(['cloud-localds', 'seed.iso', 'user-data', 'meta-data'], cwd=self.root)
        run(['bash', HERE / 'boot-vm.sh', self.name], env=self.env)
        pid = int((self.root / 'qemu.pid').read_text())
        self.bind_process(pid)
        args = self.arguments()
        net = args[args.index('-netdev') + 1]
        prefix = 'user,id=net0,restrict=on,ipv6=off,hostfwd=tcp:127.0.0.1:'
        if not net.startswith(prefix) or not net.endswith('-:22'):
            raise ValueError('running QEMU lacks the restricted loopback SSH channel')
        self.port = int(net[len(prefix):-4])
        known_hosts = self.root / 'known_hosts'
        known_hosts.write_text(f'{self.name} {self.host_key}\n')
        self.ssh = ['ssh', '-F', '/dev/null', '-T', '-i', str(key), '-p', str(self.port),
                    '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
                    '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=4',
                    '-o', f'UserKnownHostsFile={known_hosts}', '-o', f'HostKeyAlias={self.name}',
                    'tester@127.0.0.1']
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            probe = subprocess.run(self.ssh + ['true'], stderr=subprocess.DEVNULL, timeout=10)
            if probe.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError('guest did not accept its unique SSH identity')
        with (HERE / 'paperwork-guest.py').open('rb') as source:
            run(self.ssh + ['umask 077; cat > paperwork-guest.py'], stdin=source)
        boot_id = run(self.ssh + ['cat /proc/sys/kernel/random/boot_id']).decode().strip()
        disk = self.root / 'overlay.qcow2'
        chain = json.loads(run(['qemu-img', 'info', '-U', '--output=json', '--backing-chain', disk]))
        drives = [args[i + 1] for i, a in enumerate(args) if a == '-drive']
        if (args.count('-netdev') != 1 or args.count('-device') != 1 or
                args[args.index('-device') + 1] != 'virtio-net-pci,netdev=net0' or
                '-nodefaults' not in args or any(a in args for a in ('-spice', '-virtfs', '-chardev')) or
                drives != [f'if=virtio,format=qcow2,file={disk}',
                           f'if=virtio,format=raw,readonly=on,file={self.root / "seed.iso"}'] or
                len(chain) != 2 or Path(chain[1]['filename']).resolve() != self.root.parents[1] / 'images/ubuntu-24.04-base.img'):
            raise ValueError('running devices or backing chain differ from the evaluation profile')
        return {'boot': boot_id, 'name': self.name, 'hostKey': self.host_key, 'sshPort': self.port,
                'pid': pid, 'argv': args, 'overlay': str(disk), 'backing': chain[1]['filename'],
                'diskIdentity': [disk.stat().st_dev, disk.stat().st_ino]}

    def arguments(self):
        return Path(f'/proc/{self.qemu_pid}/cmdline').read_bytes().decode().rstrip('\0').split('\0')

    def bind_process(self, pid):
        fd = os.pidfd_open(pid)
        self.qemu_pid = pid
        try:
            args = self.arguments()
            if Path(args[0]).name != 'qemu-system-x86_64' or args[args.index('-name') + 1] != 'papercusp-testvm-' + self.name:
                raise ValueError(f'PID {pid} does not identify the owned guest')
        except BaseException:
            os.close(fd)
            raise
        self.pidfd = fd

    def call(self, action, data=None, timeout=180):
        return json.loads(run(self.ssh + ['python3', 'paperwork-guest.py', action],
                              input=json.dumps(data or {}).encode(), timeout=timeout))

    def install(self, package, metadata):
        with package.open('rb') as source:
            run(self.ssh + ['umask 077; cat > runtime.tgz'], stdin=source, timeout=600)
        return self.call('install', metadata, timeout=600)

    def close(self):
        # pidfd ties teardown to this exact process even if its numeric PID is reused.
        pidfile = self.root / 'qemu.pid'
        if self.pidfd is None and pidfile.exists():
            self.bind_process(int(pidfile.read_text()))
        if self.pidfd is not None:
            import select
            poll = select.poll()
            poll.register(self.pidfd, select.POLLIN)
            if not poll.poll(0):
                signal.pidfd_send_signal(self.pidfd, signal.SIGTERM)
                if not poll.poll(15000):
                    signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
                    if not poll.poll(5000):
                        raise RuntimeError('owned QEMU process did not exit')
            os.close(self.pidfd)
            self.pidfd = None
        shutil.rmtree(self.root)
        return {'stopped': True, 'diskRemoved': not self.root.exists()}


def package_runtime(sidecar, dest):
    # Only installed application files enter the archive. The input is the
    # distributable database seed, never a dump of the operator's live database.
    roots = ['bin', 'node_modules', 'serve.mjs', 'db-sql', 'db-seed.dump', 'prompts',
             'harness', 'rubrics', 'templates', 'goal-packages', 'internal-docs',
             'build-provenance.json', 'sidecar-preload.js', 'sql']
    roots += sorted(p.name for p in sidecar.glob('*.worker.mjs'))
    roots += sorted(p.name for p in sidecar.glob('*.script.mjs'))
    run(['tar', '-czf', dest, '-C', sidecar, *roots], env={**os.environ, 'GZIP': '-1'}, timeout=900)
    wrapper = DESKTOP / 'bin/start-headless-server.sh'
    cli = DESKTOP.parent / 'scripts/mcp-call.mjs'
    return {'package': digest(dest), 'seed': digest(sidecar / 'db-seed.dump'),
            'serve': digest(sidecar / 'serve.mjs'), 'bootstrap': wrapper.read_text(),
            'client': cli.read_text(), 'build': json.loads((sidecar / 'build-provenance.json').read_text())['buildSha']}


class Challenge(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(self.server.challenge)


def network_phase(guests, listener):
    import socket
    endpoints = {k: v.port for k, v in guests.items()}
    endpoints['controller'] = listener.server_address[1]

    def health():
        with socket.create_connection(listener.server_address, timeout=3) as conn:
            if conn.recv(128) != listener.challenge:
                raise ValueError('controller challenge failed')
        fresh = secrets.token_hex(12)
        for g in guests.values():
            if run(g.ssh + ['echo ' + fresh]).decode().strip() != fresh:
                raise ValueError('guest management endpoint challenge failed')
        return fresh

    before = health()
    results = parallel(lambda g: g.call('network', {k: v for k, v in endpoints.items() if k != g.variant}), guests)
    return {'healthyBefore': before, 'sources': results, 'healthyAfter': health()}


def grade(report):
    problems = []
    prior_markers = set()
    prior_boots = set()
    prior_stores = set()
    sessions = set()
    expected = set(VARIANTS)
    if report.get('variants') != VARIANTS or report.get('question') != QUESTION:
        problems.append('unexpected comparison inputs')
    if not all(report.get('runtime', {}).get(k) for k in ('package', 'build', 'serve', 'seed')):
        problems.append('unidentified runtime or database seed')
    if set(report['trials']) != {'1', '2'}:
        problems.append('missing fresh-seed trial')
    for index, trial in report['trials'].items():
        before_workers = {}
        if 'error' in trial:
            problems.append(f'{index}: {trial["error"]}')
        markers = trial.get('markers', {})
        if set(markers) != expected or len(set(markers.values()) - prior_markers) != 4:
            problems.append(f'{index}: invalid marker manifest')
        boots = trial.get('boots', {})
        if set(boots) != expected:
            problems.append(f'{index}: wrong boot manifest')
        for field in ('boot', 'overlay', 'hostKey', 'sshPort'):
            if len({v.get(field) for v in boots.values() if v.get(field)}) != 4:
                problems.append(f'{index}: absent or aliased {field}')
        current_boots = {row.get('boot') for row in boots.values()}
        if current_boots & prior_boots:
            problems.append(f'{index}: reused guest boot')
        prior_boots.update(current_boots)
        for stage in ('install', 'writes', 'restart'):
            rows = trial.get(stage, {})
            if set(rows) != expected or any(not v or 'error' in v for v in rows.values()):
                problems.append(f'{index}: incomplete {stage}')
        for phase in PHASES:
            network = trial.get('network', {}).get(phase, {})
            sources = network.get('sources', {})
            if not network.get('healthyBefore') or not network.get('healthyAfter') or set(sources) != expected:
                problems.append(f'{index}/{phase}: incomplete endpoint health')
            captures = trial.get('captures', {}).get(phase, {})
            if set(captures) != expected:
                problems.append(f'{index}/{phase}: wrong capture manifest')
            db_ids = set()
            for name in VARIANTS:
                tag = f'{index}/{phase}/{name}'
                row = sources.get(name, {})
                targets = expected - {name} | {'controller'}
                if set(row) != targets or any(v != 'denied' for v in row.values()):
                    problems.append(tag + ': missing or reachable network target')
                sample = captures.get(name, {})
                boot = boots.get(name, {}).get('boot')
                local = markers.get(name)
                prohibited = (set(markers.values()) - {local}) | prior_markers
                if (not boot or sample.get('boot') != boot or sample.get('guest') != name or
                        sample.get('run') != report['run'] or sample.get('repeat') != int(index) or
                        sample.get('settings') != VARIANTS[name] or not sample.get('worker') or
                        not sample.get('session') or not sample.get('db') or
                        sample.get('builder') != 'operator/converse-prompt' or
                        sample.get('query') != QUESTION):
                    problems.append(tag + ': missing or mismatched capture provenance')
                for field in ('retrieval', 'prompt'):
                    value = sample.get(field, '')
                    if not local or local not in value or any(m in value for m in prohibited):
                        problems.append(tag + ': absent local or foreign marker in ' + field)
                db_ids.add(sample.get('db'))
                if sample.get('session') in sessions:
                    problems.append(tag + ': repeated capture session')
                sessions.add(sample.get('session'))
                installed = trial.get('install', {}).get(name, {})
                replaced = trial.get('restart', {}).get(name, {})
                if (installed.get('database') != sample.get('db') or
                        replaced.get('old' if phase == 'before' else 'new') != sample.get('worker') or
                        installed.get('build') != report.get('runtime', {}).get('build')):
                    problems.append(tag + ': installation or restart receipt does not match capture')
                if phase == 'before':
                    before_workers[name] = sample
                else:
                    prev = before_workers.get(name, {})
                    if (sample.get('db') != prev.get('db') or sample.get('session') == prev.get('session') or
                            sample.get('worker') == prev.get('worker')):
                        problems.append(tag + ': worker restart or store continuity unproved')
            if None in db_ids or len(db_ids) != 4:
                problems.append(f'{index}/{phase}: absent or shared database')
            if phase == 'after':
                if db_ids & prior_stores:
                    problems.append(f'{index}: reused database from an earlier trial')
                prior_stores.update(db_ids)
        cleanup = trial.get('cleanup', {})
        if set(cleanup) != expected or not all(x.get('stopped') and x.get('diskRemoved') for x in cleanup.values()):
            problems.append(f'{index}: incomplete teardown')
        prior_markers.update(markers.values())
    return problems


def execute(args):
    os.umask(0o077)
    home = args.vm_home.resolve()
    base = home / 'images/ubuntu-24.04-base.img'
    run_id = uuid.uuid4().hex[:16]
    evidence = home / 'artifacts' / ('paperwork-' + run_id)
    evidence.mkdir(parents=True, mode=0o700)
    print(f'Evidence {evidence}', flush=True)
    receipt = evidence / 'receipt.json'
    report = {'run': run_id, 'baseSha256': digest(base), 'variants': VARIANTS,
              'question': QUESTION, 'trials': {}, 'treatmentCoverage': 'infrastructure fixture only'}
    save(receipt, report)
    with tempfile.TemporaryDirectory(prefix='paperwork-media-') as temp:
        package = Path(temp) / 'runtime.tgz'
        metadata = {} if args.network_only else package_runtime(args.sidecar.resolve(), package)
        report['runtime'] = {k: v for k, v in metadata.items() if k not in ('bootstrap', 'client')}
        for repeat in (1, 2):
            guests = {}
            trial = {'markers': {k: 'cobalt-' + secrets.token_hex(16) for k in VARIANTS},
                     'captures': {}, 'network': {}, 'expectedGuests': list(VARIANTS)}
            report['trials'][str(repeat)] = trial
            save(receipt, report)
            try:
                for variant in VARIANTS:
                    guests[variant] = Guest(home, run_id, repeat, variant)
                trial['boots'] = parallel(lambda g: g.boot(), guests)
                save(receipt, report)
                require_success(trial['boots'], 'boot')
                with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Challenge) as listener:
                    listener.challenge = secrets.token_hex(16).encode()
                    thread = threading.Thread(target=listener.serve_forever, daemon=True)
                    thread.start()
                    try:
                        if not args.network_only:
                            def install(g):
                                return g.install(package, {**metadata, 'run': run_id, 'guest': g.variant,
                                                           'repeat': repeat, 'settings': VARIANTS[g.variant]})
                            trial['install'] = parallel(install, guests)
                            save(receipt, report)
                            require_success(trial['install'], 'install')
                            trial['writes'] = parallel(lambda g: g.call('write', {'marker': trial['markers'][g.variant]}), guests)
                            save(receipt, report)
                            require_success(trial['writes'], 'durable write')
                        for phase in PHASES:
                            trial['network'][phase] = network_phase(guests, listener)
                            if not args.network_only:
                                if phase == 'after':
                                    trial['restart'] = parallel(lambda g: g.call('restart', timeout=360), guests)
                                    require_success(trial['restart'], 'restart')
                                trial['captures'][phase] = parallel(lambda g: g.call('capture', {'query': QUESTION}), guests)
                            save(receipt, report)
                    finally:
                        listener.shutdown()
            except Exception as exc:
                trial['error'] = str(exc)
            finally:
                trial['cleanup'] = parallel(lambda g: g.close(), guests)
                save(receipt, report)
            if 'error' in trial:
                break
    report['problems'] = grade(report)
    report['passed'] = not report['problems']
    save(receipt, report)
    print(json.dumps({'receipt': str(receipt), 'passed': report['passed'], 'problems': report['problems']}))
    return int(not report['passed'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--grade', type=Path, help='grade an existing receipt')
    parser.add_argument('--vm-home', type=Path, default=Path.home() / 'papercup-linux-test-vm')
    parser.add_argument('--sidecar', type=Path, default=Path('/usr/lib/Papercusp Server/sidecar'))
    parser.add_argument('--network-only', action='store_true', help='diagnose reachability; never qualifies application isolation')
    opts = parser.parse_args()
    if opts.grade:
        issues = grade(json.loads(opts.grade.read_text()))
        print(json.dumps({'passed': not issues, 'problems': issues}))
        sys.exit(bool(issues))
    sys.exit(execute(opts))
