'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const catalog = require('../main/agent-runtime/runtime-catalog');
const { createRunnerRuntimeAdapter, getRunnerSessionDetails } = require('../main/agent-runtime/runner-adapter');
const artifacts = require('../main/conversation/artifact-runtime');

// Exercise native settlement and the chat's artifact index for each Runner adapter.
// Only the model transport is substituted. Both the workspace journal and files are real.
test('Runner settlement retains backdated linked files in the chat artifact index', async t => {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'runner-deliveries-')));
  t.after(() => fs.rmSync(root, { recursive: true, force: true, maxRetries: 5 }));
  for (const runtimeSpec of catalog.runnerRuntimes()) {
    await t.test(runtimeSpec.id, async () => {
      const cwd = path.join(root, runtimeSpec.id);
      fs.mkdirSync(cwd);
      const files = { 'meeting.md': '# Meeting\n', '报名表.csv': 'name,status\nGuest,confirmed\n' };
      const earlyTimestamp = new Date('2020-01-01T00:00:00Z');
      const oldFile = path.join(cwd, 'previous.csv');
      fs.writeFileSync(oldFile, 'previous turn\n');
      fs.utimesSync(oldFile, earlyTimestamp, earlyTimestamp);
      const app = { getPath: () => root };
      let runnerRef;
      const runnerRuntime = { async rpc(op) {
        if (op === 'runtime.models') return { ok: true, data: { ok: true, catalogAvailable: false, nativeDefaultAvailable: true, models: [] } };
        if (op === 'job.dispatch') {
          for (const [name, text] of Object.entries(files)) {
            const target = path.join(cwd, name);
            fs.writeFileSync(target, text);
            // Reproduce a filesystem clock behind the session clock without a timing race.
            fs.utimesSync(target, earlyTimestamp, earlyTimestamp);
          }
          fs.writeFileSync(path.join(cwd, 'format.js'), '// Format the exports.\n');
          return { ok: true, data: { ok: true, ref: runnerRef } };
        }
        if (op === 'job.session') return { ok: true, data: { ok: true, status: 'done', round: 1,
          items: [{ seq: 1, kind: 'say', text: '已交付 [会议纪要](meeting.md) 和 [报名表](报名表.csv)。参见[旧表](previous.csv)。' }] } };
        if (op === 'job.stop') return { ok: true, data: { ok: true } };
        throw Error('Unexpected Runner RPC ' + op);
      } };
      const adapter = createRunnerRuntimeAdapter({ app, runtimeSpec, runnerRuntime,
        modelConfig: { fetchModel: async () => ({ ok: true, model: { id: 'fixture', key: 'synthetic', baseUrl: 'http://model.invalid' } }) } });
      const session = await adapter.createSession({ native: { runner: { openOptions: { app, cwd, ref: 'delivery-' + runtimeSpec.id } } } });
      const handle = getRunnerSessionDetails(session).handle;
      runnerRef = handle.sessionId;
      try {
        const result = await session.send({ text: '请交付会议纪要和报名表。' }).completion;
        assert.equal(result.ok, true, result.reason);
        const index = await artifacts.snapshotAsync(handle);
        const delivered = index.items.filter(item => item.primary);
        assert.deepEqual(delivered.map(item => item.relative).sort(), Object.keys(files).sort());
        for (const item of delivered) {
          const opened = await artifacts.resolveAsync(handle, item.artifactId);
          assert.equal(fs.readFileSync(opened.path, 'utf8'), files[item.relative]);
        }
        const synchronous = handle.outputSnapshot().files.filter(item => item.changedInTurn);
        assert.deepEqual(synchronous.map(item => item.relative).filter(name => name !== 'format.js').sort(),
          Object.keys(files).sort());

        const replaced = '报名表.csv';
        const target = path.join(cwd, replaced);
        fs.writeFileSync(target, files[replaced].replace('Guest', 'Other'));
        fs.utimesSync(target, earlyTimestamp, earlyTimestamp);
        for (const scan of [handle.outputSnapshot(), await handle.outputSnapshotAsync()]) {
          assert.ok(scan.files.some(item => item.relative === 'meeting.md'));
          assert.ok(!scan.files.some(item => item.relative === replaced));
        }
      } finally { await session.dispose(); }
    });
  }
});
