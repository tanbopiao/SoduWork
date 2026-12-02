'use strict';
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path'), vm = require('node:vm');
const { EventEmitter } = require('node:events');
const { randomBytes } = require('node:crypto');
const archive = require('../main/conversation/zip-archive');
const { createPickFolderHandler } = require('../main/pi-session/mate-message-ipc');

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'soduwork-zip-worker-'));
  t.after(() => {
    assert.equal(path.dirname(path.resolve(root)), path.resolve(os.tmpdir()));
    fs.rmSync(root, { recursive: true, force: true });
  });
  return root;
}

test('real worker keeps the event loop responsive and preserves archive bytes and website detection', async t => {
  const root = fixture(t);
  fs.writeFileSync(path.join(root, 'index.html'), '<h1>site</h1>');
  fs.writeFileSync(path.join(root, 'payload.bin'), randomBytes(8 * 1024 * 1024));
  const expected = archive.createZip(root);
  let ticks = 0;
  const timer = setInterval(() => ticks++, 5);
  try {
    const result = await archive.createZipAsync(root);
    assert.deepEqual(Buffer.from(result.base64, 'base64'), expected.data);
    assert.equal(result.website, true); assert.equal(result.files, 2);
    assert.ok(ticks > 0, 'file reads, compression and CRC must not monopolize the main event loop');
  } finally { clearInterval(timer); }
});

test('worker excludes junctions/dependencies and propagates missing, empty and size-limit failures', async t => {
  const root = fixture(t), outside = fixture(t);
  await assert.rejects(archive.createZipAsync(path.join(root, 'absent')), /ENOENT/);
  await assert.rejects(archive.createZipAsync(root), /no shareable files/);
  fs.writeFileSync(path.join(outside, 'private.txt'), 'must not be shared');
  fs.symlinkSync(outside, path.join(root, 'linked'), process.platform === 'win32' ? 'junction' : 'dir');
  fs.mkdirSync(path.join(root, 'node_modules'));
  fs.writeFileSync(path.join(root, 'node_modules', 'ignored.js'), 'ignored');
  fs.writeFileSync(path.join(root, 'visible.txt'), 'shared');
  const result = await archive.createZipAsync(root);
  assert.equal(result.files, 1); assert.equal(result.website, false);
  fs.writeFileSync(path.join(root, 'too-large.bin'), Buffer.alloc(archive.MAX_BYTES + 1));
  await assert.rejects(archive.createZipAsync(root), /24 MB/);
});

test('worker includes files at the depth boundary and rejects deeper folders explicitly', async t => {
  const root = fixture(t);
  const boundary = path.join(root, ...Array.from({ length: 12 }, (_, i) => 'level-' + i));
  fs.mkdirSync(boundary, { recursive: true });
  fs.writeFileSync(path.join(root, 'index.html'), '<h1>site</h1>');
  fs.writeFileSync(path.join(boundary, 'required.js'), 'window.fixtureLoaded = true;');
  const complete = await archive.createZipAsync(root);
  assert.equal(complete.files, 2);
  assert.equal(complete.website, true);
  const deeper = path.join(boundary, 'deeper');
  fs.mkdirSync(deeper);
  fs.writeFileSync(path.join(deeper, 'required.js'), 'must not be silently omitted');
  await assert.rejects(archive.createZipAsync(root), /nested more than 12 levels/);
});

test('native folder picker reports a depth failure instead of a successful incomplete website', async t => {
  const root = fixture(t);
  const deeper = path.join(root, ...Array.from({ length: 13 }, (_, i) => 'level-' + i));
  fs.mkdirSync(deeper, { recursive: true });
  fs.writeFileSync(path.join(root, 'index.html'), '<h1>site</h1>');
  fs.writeFileSync(path.join(deeper, 'required.js'), 'must not be silently omitted');
  const handler = createPickFolderHandler({ BrowserWindow: { fromWebContents: () => null },
    dialog: { showOpenDialog: async () => ({ filePaths: [root] }) }, shareArchive: archive });
  const result = await handler({ sender: {} });
  assert.equal(result.ok, false);
  assert.match(result.reason, /nested more than 12 levels/);
  assert.equal(result.data, undefined);
});

test('normalized source path collisions fail before ZIP bytes reach folder sharing',
  { skip: process.platform === 'win32' }, async t => {
    const cases = [
      ['same member', ['a/b.txt', 'a\\b.txt']],
      ['file before child', ['a', 'a\\b.txt']],
      ['child before file', ['a/b/c.txt', 'a\\b']],
      ['directory alias', ['a/b/c.txt', 'a\\b/c.txt']],
    ];
    for (const [label, names] of cases) await t.test(label, async () => {
      const root = fixture(t);
      for (const [index, name] of names.entries()) {
        const filename = path.join(root, name);
        fs.mkdirSync(path.dirname(filename), { recursive: true });
        fs.writeFileSync(filename, 'distinct source ' + index);
      }
      const reject = error => error.code === 'ZIP_PATH_COLLISION' && /rename/i.test(error.message);
      assert.throws(() => archive.createZip(root), reject, label);
      await assert.rejects(archive.createZipAsync(root), reject, label);
      const handler = createPickFolderHandler({ BrowserWindow: { fromWebContents: () => null },
        dialog: { showOpenDialog: async () => ({ filePaths: [root] }) }, shareArchive: archive });
      const refused = await handler({ sender: {} });
      assert.equal(refused.ok, false, label);
      assert.match(refused.reason, /rename/i);
      assert.equal(refused.data, undefined, 'an ambiguous archive must not become a selectable attachment');
      fs.renameSync(path.join(root, names[1]), path.join(root, 'renamed.txt'));
      const retry = await handler({ sender: {} });
      assert.equal(retry.ok, true, label + ' can be retried after renaming');
      assert.equal(retry.files, 2);
      assert.equal(Buffer.from(retry.data, 'base64').readUInt32LE(0), 0x04034b50);
    });
  });

test('unambiguous normalized paths still share complete bytes',
  { skip: process.platform === 'win32' }, async t => {
    const root = fixture(t);
    const contents = [['a/b.txt', 'nested'], ['a\\c.txt', 'literal'], ['报告.txt', 'Unicode report']];
    for (const [name, text] of contents) {
      const filename = path.join(root, name);
      fs.mkdirSync(path.dirname(filename), { recursive: true }); fs.writeFileSync(filename, text);
    }
    const sync = archive.createZip(root), worker = await archive.createZipAsync(root);
    assert.equal(sync.files, contents.length);
    assert.deepEqual(Buffer.from(worker.base64, 'base64'), sync.data);
    const { inflateRawSync } = require('node:zlib');
    const entries = []; let at = 0;
    while (sync.data.readUInt32LE(at) === 0x04034b50) {
      const size = sync.data.readUInt32LE(at + 18), length = sync.data.readUInt16LE(at + 26);
      const begin = at + 30 + length + sync.data.readUInt16LE(at + 28), payload = sync.data.subarray(begin, begin + size);
      entries.push([sync.data.toString('utf8', at + 30, at + 30 + length),
        (sync.data.readUInt16LE(at + 8) === 8 ? inflateRawSync(payload) : payload).toString()]);
      at = begin + size;
    }
    assert.deepEqual(new Map(entries), new Map(contents.map(([name, text]) => [name.replace(/\\/g, '/'), text])));
  });

function controlledPool() {
  const workers = [];
  class Worker extends EventEmitter {
    constructor() { super(); workers.push(this); }
    unref() {}
  }
  const ctx = { require: id => id === 'node:worker_threads' ? { Worker, isMainThread: true } : require(id),
    module: { exports: {} }, __filename: 'worker-fixture', setTimeout, clearTimeout, Buffer };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../main/conversation/zip-archive-worker.js'), 'utf8'), ctx);
  return { create: ctx.module.exports.create, workers };
}

test('pool bounds active and queued workers; cancellation never frees a still-running native worker slot', async () => {
  const { create, workers } = controlledPool(), abort = new AbortController();
  const jobs = [create('active', { signal: abort.signal }), ...Array.from({ length: 9 }, (_, i) => create('job-' + i))];
  jobs.forEach(job => job.catch(() => {}));
  assert.equal(workers.length, 2);
  await assert.rejects(create('overflow'), error => error.code === 'ZIP_BUSY');
  abort.abort(); await assert.rejects(jobs[0], error => error.code === 'ABORT_ERR');
  assert.equal(workers.length, 2);
  for (let i = 0; i < 10; i++) {
    workers[i].emit('message', { result: { base64: '', files: 1 } });
    assert.equal(workers.length, Math.min(10, i + 2), 'slot remains occupied until exit');
    workers[i].emit('exit', 0);
  }
  await Promise.allSettled(jobs);
  assert.equal(workers.length, 10);
});

test('native folder picker uses worker metadata and cancels when its owner closes', async () => {
  const owner = new EventEmitter(); owner.isDestroyed = () => false;
  const handler = createPickFolderHandler({ BrowserWindow: { fromWebContents: () => owner },
    dialog: { showOpenDialog: async () => ({ filePaths: ['folder'] }) },
    shareArchive: { createZipAsync: async (root, { signal }) => {
      assert.equal(root, 'folder');
      return new Promise((_resolve, reject) => signal.addEventListener('abort', () =>
        reject(Object.assign(Error('canceled'), { code: 'ABORT_ERR' }))));
    } } });
  const result = handler({ sender: {} }); await Promise.resolve();
  owner.emit('closed');
  assert.equal((await result).canceled, true); assert.equal(owner.listenerCount('closed'), 0);
});

test('queued and already-canceled jobs do not start workers or consume future slots', async () => {
  const { create, workers } = controlledPool(), abort = new AbortController();
  const first = create('one'), second = create('two');
  const queued = create('queued', { signal: abort.signal });
  abort.abort(); await assert.rejects(queued, error => error.code === 'ABORT_ERR');
  await assert.rejects(create('canceled', { signal: abort.signal }), error => error.code === 'ABORT_ERR');
  workers[0].emit('message', { result: {} }); workers[0].emit('exit', 0);
  workers[1].emit('message', { result: {} }); workers[1].emit('exit', 0);
  await Promise.all([first, second]); assert.equal(workers.length, 2);
});

test('native folder picker returns the existing transport shape without scanning twice', async () => {
  const handler = createPickFolderHandler({ BrowserWindow: { fromWebContents: () => null },
    dialog: { showOpenDialog: async () => ({ filePaths: ['folder'] }) },
    shareArchive: { createZipAsync: async () => ({ name: 'folder.zip', size: 3, files: 2,
      base64: 'YWJj', website: true }) } });
  const result = await handler({ sender: {} });
  assert.equal(result.ok, true); assert.equal(result.data, 'YWJj'); assert.equal(result.files, 2);
  assert.equal(result.website, true); assert.equal(result.preview.status, 'zip_only');
});
