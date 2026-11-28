const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const controllerPath = path.join(__dirname, '../scripts/linux-test-vm/paperwork-eval.py');
const guestPath = path.join(__dirname, '../scripts/linux-test-vm/paperwork-guest.py');
const launcherPath = path.join(__dirname, '../scripts/linux-test-vm/boot-vm.sh');

test('evaluation launch accepts one loopback SSH forward and one private writable disk', {
  skip: process.platform !== 'linux',
}, (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'paperwork-vm-test-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const bin = path.join(root, 'bin');
  const vmDir = path.join(root, 'run/eval-fixture');
  fs.mkdirSync(bin);
  fs.mkdirSync(path.join(root, 'images'));
  fs.mkdirSync(vmDir, { recursive: true, mode: 0o700 });
  fs.writeFileSync(path.join(root, 'images/ubuntu-24.04-base.img'), '');
  fs.writeFileSync(path.join(vmDir, 'seed.iso'), '');
  const captured = path.join(root, 'argv');
  // Capture the real launcher's argv at its process boundary. The unit test
  // uses neither virtualization nor an actual disk image.
  fs.writeFileSync(path.join(bin, 'qemu-img'), '#!/bin/sh\ntouch "$9"\n', { mode: 0o700 });
  fs.writeFileSync(path.join(bin, 'capture'), '#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE"\n', { mode: 0o700 });
  const env = { PATH: bin + ':/usr/bin:/bin', HOME: root, CAPTURE: captured,
    PAPERCUSP_TESTVM_HOME: root, PAPERCUSP_TESTVM_SYSTEMD_RUN: path.join(bin, 'capture') };
  const boot = (overrides = {}) => spawnSync('bash', [launcherPath, 'eval-fixture'],
    { env: { ...env, ...overrides }, encoding: 'utf8' });
  for (const option of ['FED_NIC', 'SLIRP_NET', 'BOOT_DATA_DISK', 'BOOT_SHARE_RO', 'BOOT_DISK', 'BOOT_SEED', 'VM_VGA']) {
    const result = boot({ [option]: 'conflict' });
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, new RegExp(option + ' is prohibited'));
    assert.equal(fs.existsSync(captured), false);
  }
  const launched = boot();
  assert.equal(launched.status, 0, launched.stderr);
  const argv = fs.readFileSync(captured, 'utf8').trimEnd().split('\n');
  const values = (key) => argv.flatMap((v, i) => v === key ? [argv[i + 1]] : []);
  const controller = spawnSync('python3', ['-B', '-c', [
    'import json, runpy, sys',
    'from pathlib import Path',
    "controller = runpy.run_path(sys.argv[1])",
    "guest = controller['Guest'](Path(sys.argv[2]), 'sizing', 1, 'baseline')",
    'print(json.dumps(guest.env))',
  ].join('\n'), controllerPath, root], { encoding: 'utf8' });
  assert.equal(controller.status, 0, controller.stderr);
  const guestEnv = JSON.parse(controller.stdout);
  assert.equal(guestEnv.PAPERCUSP_TESTVM_RAM_MB, undefined);
  assert.equal(guestEnv.PAPERCUSP_TESTVM_CPUS, undefined);
  assert.deepEqual(values('-device'), ['virtio-net-pci,netdev=net0']);
  assert.equal(values('-netdev').length, 1);
  assert.match(values('-netdev')[0], /^user,id=net0,restrict=on,ipv6=off,hostfwd=tcp:127\.0\.0\.1:\d+-:22$/);
  assert.deepEqual(values('-drive'), [
    'if=virtio,format=qcow2,file=' + path.join(vmDir, 'overlay.qcow2'),
    'if=virtio,format=raw,readonly=on,file=' + path.join(vmDir, 'seed.iso'),
  ]);
  assert.ok(argv.includes('-nodefaults'));
  assert.ok(!argv.some(v => ['-spice', '-virtfs', '-chardev'].includes(v)));
  assert.notEqual(boot().status, 0);
});

test('the guest preserves service state between SSH sessions and selects its packaged offline embedder', () => {
  const result = spawnSync('python3', ['-B', '-c', [
    'import json, runpy, sys',
    "start = runpy.run_path(sys.argv[1])['start_operator']",
    'calls = []',
    "start.__globals__.update(output=lambda args: calls.append(list(map(str, args))), ready=lambda: calls.append('ready'))",
    'start()',
    'print(json.dumps(calls))',
  ].join('\n'), guestPath], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
  const [linger, service, ready] = JSON.parse(result.stdout);
  assert.deepEqual(linger, ['sudo', '-n', 'loginctl', 'enable-linger', 'tester']);
  assert.ok(service.includes('PAPERCUSP_MEMORY_EMBEDDER=gemma'));
  assert.ok(service.includes('PAPERCUSP_TRANSFORMERS_LOCAL_ONLY=1'));
  assert.ok(service.includes('PAPERCUSP_WORKSPACE_ID=paperwork-eval'));
  assert.equal(ready, 'ready');
});

test('only a registered fixture at the guest-local directory permits a marker write', () => {
  const probe = `
import json, runpy, sys
from io import BytesIO
inventory = runpy.run_path(sys.argv[1])['inventory']
state = inventory.__globals__
root, fixture = state['Path'](sys.argv[1]).resolve().parent, state['HARNESS']
class Picker:
    def __init__(self, host, port, timeout):
        assert (host, port) == ('127.0.0.1', state['PORT'])
    def request(self, method, route):
        assert (method, route) == ('GET', '/api/harness/projects')
    def getresponse(self):
        response = BytesIO(json.dumps({'projects': rows}).encode())
        response.status = 200
        return response
    def close(self): pass
state.update(HTTPConnection=Picker, new_session=lambda: 'inventory-reader')
write = runpy.run_path(sys.argv[2])['write_marker']
class Guest:
    def call(self, action, data):
        assert (action, data) == ('write', {'marker': 'local'})
        return {'sent': True}
guest = Guest()
for rows in ([], [{'slug':fixture, 'path':str(root/'missing-fixture-directory')}],
             [{'slug':'other', 'path':str(root)}]):
    assert 'skipped' in write(guest, inventory({}), 'local')
rows = [{'slug':'parent', 'path':str(root/'parent'), 'harness_kind':'hive'},
        {'slug':fixture, 'path':str(root), 'hive_slug':'parent'}]
found = inventory({})
assert [r['slug'] for r in found['projects']] == ['parent', fixture]
assert found['projects'][1]['pot'] == 'parent'
assert write(guest, found, 'local') == {'sent': True}
assert 'skipped' in write(guest, {'error':'inventory unavailable'}, 'local')
`;
  const result = spawnSync('python3', ['-B', '-c', probe, guestPath, controllerPath], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
});

test('the guest retrieves the complete prompt across byte-page boundaries and refuses damaged pages', () => {
  const probe = `
import base64, hashlib, json, runpy, sys
tool = runpy.run_path(sys.argv[1])['tool']
state = tool.__globals__
disk = str(state['STATE'] / 'scratch' / state['WORKSPACE'] / 'fixture')
limit = 64

def exercise(size, damage=None, path=disk, alias=None):
    prefix = b'heading\\n'
    suffix = 'é final-marker'
    record = {'prompt': suffix}
    def encode():
        return prefix + json.dumps(record, ensure_ascii=False).encode()
    record['prompt'] = 'x' * (size - len(encode())) + suffix
    payload = encode()
    assert len(payload) == size
    def cursor(start):
        return {'tool':'capability:read', 'args':{'file_path':path, 'byte_offset':start, 'byte_limit':limit}}
    initial = dict(cursor(0), bodyOffsetInPayload=len(prefix))
    if alias:
        initial['args']['file_path'] = alias
    reads = []
    def call(name, args, session):
        assert session == 'reader'
        if name == 'operator:preview_prompt':
            return {'_projection':{'truncated':True, 'cursor':initial}}
        assert name == 'capability:read' and args['file_path'] == path
        start = args['byte_offset']
        reads.append(start)
        chunk = payload[start:start+limit]
        end = start + len(chunk)
        following = cursor(end) if end < size else None
        page = {'ok':True, 'file_path':path, 'encoding':'base64', 'byte_offset':start, 'byte_length':len(chunk),
                'total_bytes':size, 'eof':end == size, 'data':base64.b64encode(chunk).decode(),
                'next_cursor':following, 'reference':{'byteCount':size, 'workspaceId':state['WORKSPACE'],
                'sha256':hashlib.sha256(payload).hexdigest(), 'bodyOffsetInPayload':len(prefix)}}
        if start == limit:
            if damage == 'stalled':
                page['next_cursor'] = cursor(start)
            if damage == 'short':
                page['eof'], page['next_cursor'] = True, None
            if damage == 'corrupt':
                page['data'] = base64.b64encode(b'!' * len(chunk)).decode()
            if damage == 'foreign':
                page['reference']['workspaceId'] = 'other'
        return page
    state['call_mcp'] = call
    if damage:
        try:
            tool('operator:preview_prompt', {}, 'reader')
        except ValueError:
            return
        raise AssertionError('accepted ' + damage)
    assert tool('operator:preview_prompt', {}, 'reader') == record
    assert reads == list(range(0, size, limit))

for size in (limit-1, limit, limit+1, 31*limit+1):
    exercise(size)
exercise(3*limit, alias='papercusp://scratch/' + state['WORKSPACE'] + '/fixture')
exercise(3*limit, path='papercusp://scratch-spool/' + 'a' * 64)
exercise(3*limit, path='papercusp://scratch-memory/01234567-89ab-4def-8123-0123456789ab')
for damage in ('stalled', 'short', 'corrupt', 'foreign'):
    exercise(5*limit+1, damage)
`;
  const result = spawnSync('python3', ['-B', '-c', probe, guestPath], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
});

test('the comparison grader rejects one damaged observation even in the final trial', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'paperwork-receipts-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const receipt = path.join(root, 'receipt.json');
  const variants = {
    baseline: { scribe: false, primaryPaperwork: true }, additive: { scribe: true, primaryPaperwork: true },
    neither: { scribe: false, primaryPaperwork: false }, replacement: { scribe: true, primaryPaperwork: false },
  };
  const names = Object.keys(variants);
  const rows = fn => Object.fromEntries(names.map((name, i) => [name, fn(name, i)]));
  const question = 'What is the agreed project convention for the cobalt ledger rehearsal?';
  const report = { run: 'fixture', baseSha256: 'base-image', baseSha256After: 'base-image', variants, question, runtime: { build: 'build', package: 'package',
    serve: 'serve', seed: 'seed' }, trials: {} };
  for (const repeat of [1, 2]) {
    const id = name => name + '-' + repeat;
    const trial = report.trials[repeat] = {
      markers: rows(name => 'marker-' + id(name)),
      boots: rows((name, i) => {
        const vm = `eval-fixture-${repeat}-${name}`;
        const root = '/rig/run/' + vm;
        const overlay = root + '/overlay.qcow2';
        const port = 2200 + i;
        return { boot: id(name), name: vm, overlay, backing: '/rig/images/ubuntu-24.04-base.img',
          diskIdentity: [1, i + 1], hostKey: id(name), sshPort: port,
          argv: ['qemu-system-x86_64', '-name', 'papercusp-testvm-' + vm, '-no-user-config', '-nodefaults',
            '-machine', 'q35,accel=kvm', '-cpu', 'host', '-m', '16384', '-smp', '8',
            '-drive', 'if=virtio,format=qcow2,file=' + overlay, '-drive', 'if=virtio,format=raw,readonly=on,file=' + root + '/seed.iso',
            '-netdev', 'user,id=net0,restrict=on,ipv6=off,hostfwd=tcp:127.0.0.1:' + port + '-:22',
            '-device', 'virtio-net-pci,netdev=net0', '-display', 'none', '-monitor', 'none',
            '-serial', 'file:' + root + '/serial.log', '-pidfile', root + '/qemu.pid', '-daemonize'] };
      }),
      install: rows(name => ({ database: id(name), build: 'build', worker: 'worker1', credentialSha256: id(name) })),
      writes: rows(name => ({ session: 'write-' + id(name), harness: 'paperwork-fixture',
        write: { ok: true, ids: [id(name)] } })),
      restart: rows(() => ({ old: 'worker1', new: 'worker2' })), network: {}, captures: {},
      cleanup: rows(() => ({ stopped: true, diskRemoved: true })),
    };
    for (const phase of ['before', 'after']) {
      trial.network[phase] = { healthyBefore: 'challenge1', healthyAfter: 'challenge2',
        sources: rows(name => ({ worker: phase === 'before' ? 'worker1' : 'worker2', localListener: 'ssh',
          targets: Object.fromEntries([...names.filter(n => n !== name), 'controller'].map(n => [n, 'denied'])) })) };
      trial.captures[phase] = rows(name => ({ boot: id(name), guest: name, run: 'fixture', repeat,
        settings: variants[name], worker: phase === 'before' ? 'worker1' : 'worker2',
        session: id(name) + phase, db: id(name), credentialSha256: id(name),
        builder: 'operator/converse-prompt', query: question,
        retrieval: trial.markers[name], prompt: trial.markers[name] }));
    }
  }
  const grade = (input, ...options) => {
    fs.writeFileSync(receipt, JSON.stringify(input));
    const result = spawnSync('python3', [controllerPath, '--grade', receipt, ...options], { encoding: 'utf8' });
    assert.equal(result.error, undefined);
    return JSON.parse(result.stdout);
  };
  assert.deepEqual(grade(report), { passed: true, problems: [] });
  const single = structuredClone(report);
  delete single.trials[2];
  single.variants = { baseline: variants.baseline };
  const trial = single.trials[1];
  const baseline = values => ({ baseline: values.baseline });
  for (const key of ['markers', 'boots', 'install', 'writes', 'restart', 'cleanup']) {
    trial[key] = baseline(trial[key]);
  }
  for (const phase of ['before', 'after']) {
    trial.captures[phase] = baseline(trial.captures[phase]);
    trial.network[phase].sources = baseline(trial.network[phase].sources);
    trial.network[phase].sources.baseline.targets = { controller: 'denied' };
  }
  assert.deepEqual(grade(single, '--preflight'), { preflightPassed: true, problems: [] });
  assert.equal(grade(single).passed, false);
  const blocked = structuredClone(single);
  const unavailable = blocked.trials[1];
  unavailable.writes.baseline = { skipped: 'fixture unavailable' };
  for (const phase of ['before', 'after']) {
    unavailable.captures[phase].baseline = { skipped: 'no confirmed durable write' };
  }
  const skipped = grade(blocked, '--preflight');
  assert.deepEqual(skipped, { preflightPassed: false, problems: [
    '1/baseline: marker write skipped: fixture unavailable',
    '1/before/baseline: recall and prompt skipped: no confirmed durable write',
    '1/after/baseline: recall and prompt skipped: no confirmed durable write',
  ] });
  unavailable.network.after.sources.baseline.worker = 'wrong';
  assert.ok(grade(blocked, '--preflight').problems.some(p => p.includes('network check lacks a matching worker')));
  trial.captures.after.baseline.prompt = '';
  assert.equal(grade(single, '--preflight').preflightPassed, false);
  for (const damage of [
    x => { delete x.boots.neither; },
    x => { delete x.network.after.sources.additive.targets.replacement; },
    x => { x.network.before.sources.baseline.targets.controller = 'reachable'; },
    x => { x.network.after.sources.baseline.worker = x.network.before.sources.baseline.worker; },
    x => { delete x.network.after.sources.replacement.localListener; },
    x => { x.install.baseline.credentialSha256 = x.install.neither.credentialSha256; },
    x => { delete x.writes.replacement.write.ids; },
    x => { x.captures.after.neither.credentialSha256 = x.install.baseline.credentialSha256; },
    x => { x.boots.additive.hostKey = x.boots.baseline.hostKey; },
    x => { delete x.boots.additive.argv; },
    x => { x.boots.neither.diskIdentity = x.boots.baseline.diskIdentity; },
    x => { x.boots.replacement.argv.push('-nic', 'user'); },
    x => { x.boots.baseline.backing = x.boots.additive.overlay; },
    x => { x.captures.after.neither.prompt = ''; },
    x => { x.captures.before.baseline.retrieval += x.markers.additive; },
    x => { x.captures.after.additive.prompt += x.markers.baseline; },
    x => { x.captures.after.additive.prompt += report.trials[1].markers.neither; },
    x => { x.captures.after.replacement.db = x.captures.after.neither.db; },
    x => { x.captures.after.additive = x.captures.after.baseline; },
    x => { x.captures.after.baseline.run = 'previous'; },
    x => { x.captures.after.additive.worker = x.captures.before.additive.worker; },
    x => { x.cleanup.additive.diskRemoved = false; },
  ]) {
    const copy = structuredClone(report);
    damage(copy.trials[2]);
    assert.equal(grade(copy).passed, false);
  }
});
