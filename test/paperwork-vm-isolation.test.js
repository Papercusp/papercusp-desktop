const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const rig = path.join(__dirname, '../scripts/linux-test-vm');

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
  const boot = (overrides = {}) => spawnSync('bash', [path.join(rig, 'boot-vm.sh'), 'eval-fixture'],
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
  const report = { run: 'fixture', variants, question, runtime: { build: 'build', package: 'package',
    serve: 'serve', seed: 'seed' }, trials: {} };
  for (const repeat of [1, 2]) {
    const id = name => name + '-' + repeat;
    const trial = report.trials[repeat] = {
      markers: rows(name => 'marker-' + id(name)),
      boots: rows((name, i) => ({ boot: id(name), overlay: '/disk/' + id(name), hostKey: id(name), sshPort: 2200 + i })),
      install: rows(name => ({ database: id(name), build: 'build' })), writes: rows(() => ({ write: true })),
      restart: rows(() => ({ old: 'worker1', new: 'worker2' })), network: {}, captures: {},
      cleanup: rows(() => ({ stopped: true, diskRemoved: true })),
    };
    for (const phase of ['before', 'after']) {
      trial.network[phase] = { healthyBefore: 'challenge1', healthyAfter: 'challenge2',
        sources: rows(name => Object.fromEntries([...names.filter(n => n !== name), 'controller'].map(n => [n, 'denied']))) };
      trial.captures[phase] = rows(name => ({ boot: id(name), guest: name, run: 'fixture', repeat,
        settings: variants[name], worker: phase === 'before' ? 'worker1' : 'worker2',
        session: id(name) + phase, db: id(name), builder: 'operator/converse-prompt', query: question,
        retrieval: trial.markers[name], prompt: trial.markers[name] }));
    }
  }
  const grade = input => {
    fs.writeFileSync(receipt, JSON.stringify(input));
    const result = spawnSync('python3', [path.join(rig, 'paperwork-eval.py'), '--grade', receipt], { encoding: 'utf8' });
    assert.equal(result.error, undefined);
    return JSON.parse(result.stdout);
  };
  assert.deepEqual(grade(report), { passed: true, problems: [] });
  for (const damage of [
    x => { delete x.boots.neither; },
    x => { delete x.network.after.sources.additive.replacement; },
    x => { x.network.before.sources.baseline.controller = 'reachable'; },
    x => { x.boots.additive.hostKey = x.boots.baseline.hostKey; },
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
