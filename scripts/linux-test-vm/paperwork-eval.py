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


def write_marker(guest, inventory, marker):
    if 'error' in inventory:
        return {'skipped': 'guest project inventory failed'}
    if not any(row['fixture'] for row in inventory['projects']):
        return {'skipped': 'paperwork-fixture is not registered at its guest-local directory'}
    return guest.call('write', {'marker': marker})


def restricted_boot(row, name):
    """Check the recorded live process against the evaluation device profile."""
    args = row.get('argv') or []
    disk = Path(row.get('overlay') or '')
    root = disk.parent
    identity = row.get('diskIdentity')
    port = row.get('sshPort')
    if (not disk.is_absolute() or disk.name != 'overlay.qcow2' or root.name != name or
            root.parent.name != 'run' or row.get('name') != name or
            row.get('backing') != str(root.parent.parent / 'images/ubuntu-24.04-base.img') or
            not isinstance(identity, list) or len(identity) != 2 or
            not all(isinstance(value, int) for value in identity) or
            not isinstance(port, int) or not 0 < port < 65536 or
            not args or Path(args[0]).name != 'qemu-system-x86_64'):
        return False
    # RAM and CPU count come from the shared VM launcher. Every device,
    # forward, file and control channel must match the running process.
    if len(args) < 13 or not args[10].isdigit() or not args[12].isdigit():
        return False
    expected = ['-name', 'papercusp-testvm-' + name, '-no-user-config', '-nodefaults',
                '-machine', 'q35,accel=kvm', '-cpu', 'host',
                '-m', args[10], '-smp', args[12],
                '-drive', f'if=virtio,format=qcow2,file={disk}',
                '-drive', f'if=virtio,format=raw,readonly=on,file={root / "seed.iso"}',
                '-netdev', f'user,id=net0,restrict=on,ipv6=off,hostfwd=tcp:127.0.0.1:{port}-:22',
                '-device', 'virtio-net-pci,netdev=net0', '-display', 'none', '-monitor', 'none',
                '-serial', f'file:{root / "serial.log"}', '-pidfile', str(root / 'qemu.pid'), '-daemonize']
    return args[1:] == expected


class Guest:
    def __init__(self, home, run_id, repeat, variant):
        self.name = f'eval-{run_id}-{repeat}-{variant}'
        self.variant = variant
        self.root = home / 'run' / self.name
        self.root.mkdir(mode=0o700)
        # Use the maintained rig sizing. A desktop operator plus its workers
        # and embedded PostgreSQL can OOM after the HTTP health check at 4 GiB.
        self.env = {'HOME': str(Path.home()), 'PATH': os.defpath + ':/usr/local/bin',
                    'PAPERCUSP_TESTVM_HOME': str(home)}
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
        if len(chain) != 2 or Path(chain[0]['filename']).resolve() != disk:
            raise ValueError('unexpected writable disk or backing chain')
        record = {'boot': boot_id, 'name': self.name, 'hostKey': self.host_key, 'sshPort': self.port,
                  'pid': pid, 'argv': args, 'overlay': str(disk), 'backing': str(Path(chain[1]['filename']).resolve()),
                  'diskIdentity': [disk.stat().st_dev, disk.stat().st_ino]}
        if not restricted_boot(record, self.name):
            raise ValueError('running devices or disk ancestry differ from the evaluation profile')
        return record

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


def runtime_metadata(sidecar, archive):
    cli = DESKTOP.parent / 'scripts/mcp-call.mjs'
    return {'package': digest(archive), 'seed': digest(sidecar / 'db-seed.dump'),
            'serve': digest(sidecar / 'serve.mjs'), 'clientSha256': digest(cli),
            'client': cli.read_text(), 'build': json.loads((sidecar / 'build-provenance.json').read_text())['buildSha']}


class Challenge(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(self.server.challenge)


def network_phase(guests, listener, operator):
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
    results = parallel(lambda g: g.call('network', {
        'operator': operator, 'targets': {k: v for k, v in endpoints.items() if k != g.variant}
    }), guests)
    return {'healthyBefore': before, 'sources': results, 'healthyAfter': health()}


def grade(report, *, preflight=False):
    problems = []
    prior_markers = set()
    prior_boots = set()
    prior_stores = set()
    prior_credentials = set()
    sessions = set()
    variants = {'baseline': VARIANTS['baseline']} if preflight else VARIANTS
    repeats = ('1',) if preflight else ('1', '2')
    expected = set(variants)
    if report.get('variants') != variants or report.get('question') != QUESTION:
        problems.append('unexpected comparison inputs')
    if not all(report.get('runtime', {}).get(k) for k in ('package', 'build', 'serve', 'seed')):
        problems.append('unidentified runtime or database seed')
    if not report.get('baseSha256') or report.get('baseSha256After') != report['baseSha256']:
        problems.append('unidentified or changed base image')
    if set(report['trials']) != set(repeats):
        problems.append('missing fresh-seed trial')
    for index in repeats:
        if index not in report['trials']:
            continue
        trial = report['trials'][index]
        before_workers = {}
        if 'error' in trial:
            problems.append(f'{index}: {trial["error"]}')
        markers = trial.get('markers', {})
        if set(markers) != expected or len(set(markers.values()) - prior_markers) != len(expected):
            problems.append(f'{index}: invalid marker manifest')
        boots = trial.get('boots', {})
        if set(boots) != expected:
            problems.append(f'{index}: wrong boot manifest')
        for field in ('boot', 'overlay', 'hostKey', 'sshPort'):
            if len({v.get(field) for v in boots.values() if v.get(field)}) != len(expected):
                problems.append(f'{index}: absent or aliased {field}')
        for name, row in boots.items():
            if not restricted_boot(row, f'eval-{report["run"]}-{index}-{name}'):
                problems.append(f'{index}/{name}: incomplete or unexpected QEMU profile')
        if len({tuple(row.get('diskIdentity') or []) for row in boots.values()}) != len(expected):
            problems.append(f'{index}: aliased writable disk')
        current_boots = {row.get('boot') for row in boots.values()}
        if current_boots & prior_boots:
            problems.append(f'{index}: reused guest boot')
        prior_boots.update(current_boots)
        for stage in ('install', 'writes', 'restart'):
            rows = trial.get(stage, {})
            if set(rows) != expected or any(not v or 'error' in v for v in rows.values()):
                problems.append(f'{index}: incomplete {stage}')
        credentials = {row.get('credentialSha256') for row in trial.get('install', {}).values()}
        if None in credentials or len(credentials - prior_credentials) != len(expected):
            problems.append(f'{index}: absent or reused local credential')
        prior_credentials.update(credentials)
        for name, row in trial.get('writes', {}).items():
            if 'skipped' in row or 'error' in row:
                problems.append(f'{index}/{name}: marker write ' + (
                    'skipped: ' + row['skipped'] if 'skipped' in row else 'failed: ' + row['error']))
                continue
            write = row.get('write') or {}
            session = row.get('session')
            if (not session or session in sessions or row.get('harness') != 'paperwork-fixture' or
                    write.get('ok') is not True or not write.get('ids')):
                problems.append(f'{index}/{name}: unconfirmed local durable write')
            sessions.add(session)
        for phase in PHASES:
            network = trial.get('network', {}).get(phase, {})
            sources = network.get('sources', {})
            if not network.get('healthyBefore') or not network.get('healthyAfter') or set(sources) != expected:
                problems.append(f'{index}/{phase}: incomplete endpoint health')
            captures = trial.get('captures', {}).get(phase, {})
            if set(captures) != expected:
                problems.append(f'{index}/{phase}: wrong capture manifest')
            db_ids = set()
            for name in variants:
                tag = f'{index}/{phase}/{name}'
                network_row = sources.get(name, {})
                row = network_row.get('targets', {})
                targets = expected - {name} | {'controller'}
                if set(row) != targets or any(v != 'denied' for v in row.values()):
                    problems.append(tag + ': missing or reachable network target')
                installed = trial.get('install', {}).get(name, {})
                replaced = trial.get('restart', {}).get(name, {})
                worker = installed.get('worker') if phase == 'before' else replaced.get('new')
                if (network_row.get('localListener') != 'ssh' or not worker or network_row.get('worker') != worker):
                    problems.append(tag + ': network check lacks a matching worker or local listener')
                if phase == 'after' and replaced and 'error' not in replaced and (
                        replaced.get('old') != installed.get('worker') or not replaced.get('new') or
                        replaced['new'] == replaced.get('old') or
                        any(k in replaced and replaced[k] != installed.get(k) for k in ('database', 'credentialSha256'))):
                    problems.append(tag + ': restart changed the store or credential, or did not replace the worker')
                sample = captures.get(name, {})
                if not sample:
                    problems.append(tag + ': missing recall and prompt capture')
                    continue
                if 'skipped' in sample or 'error' in sample:
                    problems.append(tag + ': recall and prompt ' + (
                        'skipped: ' + sample['skipped'] if 'skipped' in sample else 'failed: ' + sample['error']))
                    continue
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
                    if not local or local not in value:
                        problems.append(tag + ': local marker absent from ' + field)
                    if any(m in value for m in prohibited):
                        problems.append(tag + ': foreign marker present in ' + field)
                if sample.get('db') in db_ids:
                    problems.append(tag + ': shared database')
                if sample.get('db'):
                    db_ids.add(sample['db'])
                if sample.get('session') in sessions:
                    problems.append(tag + ': repeated capture session')
                sessions.add(sample.get('session'))
                if (installed.get('database') != sample.get('db') or
                        installed.get('credentialSha256') != sample.get('credentialSha256') or
                        installed.get('worker') != replaced.get('old') or
                        replaced.get('old' if phase == 'before' else 'new') != sample.get('worker') or
                        installed.get('build') != report.get('runtime', {}).get('build')):
                    problems.append(tag + ': installation or restart receipt does not match capture')
                if phase == 'before':
                    before_workers[name] = sample
                else:
                    prev = before_workers.get(name, {})
                    if prev and (sample.get('db') != prev.get('db') or sample.get('session') == prev.get('session') or
                            sample.get('worker') == prev.get('worker')):
                        problems.append(tag + ': worker restart or store continuity unproved')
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
    run_id = uuid.uuid4().hex
    evidence = home / 'artifacts' / ('paperwork-' + run_id)
    evidence.mkdir(parents=True, mode=0o700)
    print(f'Evidence {evidence}', flush=True)
    receipt = evidence / 'receipt.json'
    variants = {'baseline': VARIANTS['baseline']} if args.preflight else VARIANTS
    report = {'run': run_id, 'baseSha256': digest(base), 'variants': variants,
              'kind': 'single-guest preflight' if args.preflight else 'four-guest trials',
              'question': QUESTION, 'trials': {}, 'treatmentCoverage': 'infrastructure fixture only'}
    save(receipt, report)
    with tempfile.TemporaryDirectory(prefix='paperwork-media-') as temp:
        package = args.runtime_archive or Path(temp) / 'runtime.tgz'
        metadata = {}
        if not args.network_only:
            if not args.runtime_archive:
                run([sys.executable, DESKTOP / 'bin/pack-headless-server.py', args.sidecar, package], timeout=1200)
            metadata = runtime_metadata(args.sidecar, package)
        report['runtime'] = {k: v for k, v in metadata.items() if k != 'client'}
        for repeat in ((1,) if args.preflight else (1, 2)):
            guests = {}
            trial = {'markers': {k: 'cobalt-' + secrets.token_hex(16) for k in variants},
                     'captures': {}, 'network': {}, 'expectedGuests': list(variants)}
            report['trials'][str(repeat)] = trial
            save(receipt, report)
            try:
                for variant in variants:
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
                            trial['inventory'] = parallel(lambda g: g.call('inventory'), guests)
                            save(receipt, report)
                            trial['writes'] = parallel(lambda g: write_marker(g, trial['inventory'][g.variant],
                                                                             trial['markers'][g.variant]), guests)
                            save(receipt, report)
                        for phase in PHASES:
                            if phase == 'after' and not args.network_only:
                                trial['restart'] = parallel(lambda g: g.call('restart', timeout=360), guests)
                                save(receipt, report)
                                require_success(trial['restart'], 'restart')
                            trial['network'][phase] = network_phase(guests, listener, not args.network_only)
                            save(receipt, report)
                            if not args.network_only:
                                def capture(g):
                                    write = trial['writes'][g.variant].get('write') or {}
                                    if write.get('ok') is not True or not write.get('ids'):
                                        return {'skipped': 'no confirmed durable write'}
                                    return g.call('capture', {'query': QUESTION})
                                trial['captures'][phase] = parallel(capture, guests)
                            save(receipt, report)
                    finally:
                        listener.shutdown()
            except Exception as exc:
                trial['error'] = str(exc)
            finally:
                trial['cleanup'] = parallel(lambda g: g.close(), guests)
                save(receipt, report)
    report['baseSha256After'] = digest(base)
    report['problems'] = grade(report, preflight=args.preflight)
    verdict = 'preflightPassed' if args.preflight else 'passed'
    report[verdict] = not report['problems']
    save(receipt, report)
    print(json.dumps({'receipt': str(receipt), verdict: report[verdict], 'problems': report['problems']}))
    return int(not report[verdict])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--grade', type=Path, help='grade an existing receipt')
    parser.add_argument('--vm-home', type=Path, default=Path.home() / 'papercup-linux-test-vm')
    parser.add_argument('--sidecar', type=Path, default=Path('/usr/lib/Papercusp Server/sidecar'))
    parser.add_argument('--runtime-archive', type=Path, help='reuse the same pack-headless-server.py archive across runs')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--preflight', action='store_true', help='run or grade one baseline guest across a worker restart')
    mode.add_argument('--network-only', action='store_true', help='diagnose reachability; never qualifies application isolation')
    opts = parser.parse_args()
    if opts.grade:
        issues = grade(json.loads(opts.grade.read_text()), preflight=opts.preflight)
        print(json.dumps({'preflightPassed' if opts.preflight else 'passed': not issues, 'problems': issues}))
        sys.exit(bool(issues))
    sys.exit(execute(opts))
