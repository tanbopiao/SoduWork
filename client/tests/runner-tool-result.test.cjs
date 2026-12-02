'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const os = require('node:os');
const catalog = require('../main/agent-runtime/runtime-catalog');
const { createRunnerRuntimeAdapter, getRunnerSessionDetails } = require('../main/agent-runtime/runner-adapter');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

for (const adapterId of ['codex', 'dsh', 'qwen', 'opencode', 'codex-harness']) {
  test(adapterId + ' honors explicit tool results even when a successful command contains Error', async t => {
    const outcomes = [
      { tool: "$ErrorActionPreference = 'Stop'; Write-Output 'ok'", isError: false },
      { tool: 'stderr', isError: false },
      { tool: 'Run command', isError: true },
      { tool: 'error' }
    ];
    const rows = outcomes.flatMap((result, i) => [
      { seq: i * 2 + 1, kind: 'do', callId: String(i), tool: result.tool },
      { seq: i * 2 + 2, kind: 'out', callId: String(i), text: 'result', ...result }
    ]);
    const adapter = createRunnerRuntimeAdapter({ runtimeSpec: catalog.runtime(adapterId),
      modelConfig: { fetchModel: async () => ({ ok: true, model: { id: "fixture", key: "fixture" } }) },
      runnerRuntime: { async rpc(op) {
        if (op === 'job.session') return { ok: true, data: { status: 'done', items: rows } };
        return { ok: true, data: {} };
      } }
    });
    const session = await adapter.resumeSession({ native: { runner: { openOptions: {
      cwd: os.tmpdir(), resumePath: 'tool-outcome-' + adapterId
    } } } });
    t.after(() => session.dispose());
    const handle = getRunnerSessionDetails(session).handle;
    for (let n = 0; n < 300 && handle.snapshot().tools.length < outcomes.length; n++) await delay(10);
    assert.deepEqual(handle.snapshot().tools.map(tool => [tool.state, tool.isError]), [
      ['done', false], ['done', false], ['error', true], ['error', true]
    ]);
  });
}

test('resumed Harness2 errors show guidance while successful JSON and unknown diagnostics stay intact', async t => {
  const errors = require('../main/access-control/errors');
  const message = 'Model response timed out. Check the selected model service and retry.';
  const envelope = JSON.stringify({ name: 'Harness2Error', message, code: 'model_timeout', phase: 'dom1.a1' });
  const unknown = JSON.stringify({ name: 'ProviderError', message: 'Provider diagnostic', code: 'native_code' });
  const truncated = envelope.slice(0, -2);
  const rows = [
    { seq: 1, kind: 'out', tool: 'error', text: envelope },
    { seq: 2, kind: 'out', tool: 'output', text: envelope, isError: false },
    { seq: 3, kind: 'out', tool: 'error', text: unknown },
    { seq: 4, kind: 'out', tool: 'error', text: truncated },
    { seq: 5, kind: 'do', tool: 'request', callId: 'failed-request' },
    { seq: 6, kind: 'out', tool: 'request', callId: 'failed-request', text: envelope, isError: true },
  ];
  const adapter = createRunnerRuntimeAdapter({ runtimeSpec: catalog.runtime('kimi'),
    modelConfig: { fetchModel: async () => ({ ok: true, model: { id: 'fixture', key: 'fixture' } }) },
    runnerRuntime: { async rpc(op) {
      return { ok: true, data: op === 'job.session' ? { status: 'done', items: rows } : {} };
    } },
  });
  const session = await adapter.resumeSession({ native: { runner: { openOptions: {
    cwd: os.tmpdir(), resumePath: 'harness2-structured-errors',
  } } } });
  t.after(() => session.dispose());
  const handle = getRunnerSessionDetails(session).handle;
  for (let n = 0; n < 300 && handle.snapshot().tools.length < 5; n++) await delay(10);
  assert.deepEqual(handle.snapshot().tools.map(tool => [tool.result, tool.isError]), [
    [message, true], [envelope, false], [unknown, true], [truncated, true], [message, true],
  ]);
  assert.equal(errors.message(envelope), message);
  for (const raw of [unknown, truncated, '{"name":"Harness2Error","message":{}}',
    '{"name":"Harness2Error","message":""}', '{"name":"Harness2Error","message":"' + 'x'.repeat(65536) + '"}'])
    assert.equal(errors.message(raw), raw);
});

test('resumed ACP results enrich only the original occurrence of a reused call ID', async t => {
  const events = [
    { seq: 1, round: 1, kind: 'do', callId: 'read', tool: 'Read', arguments: { path: 'first.txt' } },
    { seq: 2, round: 1, kind: 'out', callId: 'read', text: '', isError: false },
    { seq: 3, round: 2, kind: 'user', text: 'Read again' },
    { seq: 4, round: 2, kind: 'do', callId: 'read', tool: 'Read', arguments: { path: 'second.txt' } },
    { seq: 5, round: 1, kind: 'out', callId: 'read', text: 'First file', isError: false },
    { seq: 6, round: 2, kind: 'out', callId: 'read', text: 'Second file', isError: false },
    { seq: 7, round: 2, kind: 'out', callId: 'read', text: '', isError: false },
  ];
  const adapter = createRunnerRuntimeAdapter({ runtimeSpec: catalog.runtime('kimi'),
    modelConfig: { fetchModel: async () => ({ ok: true, model: { id: 'fixture', key: 'fixture' } }) },
    runnerRuntime: { async rpc(op) {
      return { ok: true, data: op === 'job.session' ? { status: 'done', items: events } : {} };
    } },
  });
  const session = await adapter.resumeSession({ native: { runner: { openOptions: {
    cwd: os.tmpdir(), resumePath: 'acp-enriched-replay',
  } } } });
  t.after(() => session.dispose());
  const handle = getRunnerSessionDetails(session).handle;
  for (let n = 0; n < 300 && handle.snapshot().tools.length < 2; n++) await delay(10);
  assert.deepEqual(handle.snapshot().tools.map(tool => [tool.callId, tool.args.path, tool.state, tool.result]), [
    ['read', 'first.txt', 'done', 'First file'], ['read', 'second.txt', 'done', 'Second file'],
  ]);
});

test('live ACP results enrich an already ended tool in a later poll', async t => {
  let enriched = false;
  const events = [
    { seq: 1, kind: 'do', callId: 'read', tool: 'Read', arguments: { path: 'report.txt' } },
    { seq: 2, kind: 'out', callId: 'read', text: '', isError: false },
  ];
  const adapter = createRunnerRuntimeAdapter({ runtimeSpec: catalog.runtime('kimi'),
    modelConfig: { fetchModel: async () => ({ ok: true, model: { id: 'fixture', key: 'fixture' } }) },
    runnerRuntime: { async rpc(op) {
      if (op !== 'job.session') return { ok: true, data: {} };
      return { ok: true, data: { status: enriched ? 'done' : 'running',
        items: enriched ? [...events, { seq: 3, kind: 'out', callId: 'read', text: 'Report contents', isError: false }] : events } };
    } },
  });
  const session = await adapter.resumeSession({ native: { runner: { openOptions: {
    cwd: os.tmpdir(), resumePath: 'acp-enriched-live',
  } } } });
  t.after(() => session.dispose());
  const handle = getRunnerSessionDetails(session).handle;
  for (let n = 0; n < 300 && !handle.snapshot().tools.length; n++) await delay(10);
  assert.deepEqual(handle.snapshot().tools.map(tool => [tool.state, tool.result]), [['done', '']]);
  enriched = true;
  for (let n = 0; n < 300 && !handle.snapshot().tools.some(tool => tool.result); n++) await delay(10);
  assert.deepEqual(handle.snapshot().tools.map(tool => [tool.callId, tool.args.path, tool.result]),
    [['read', 'report.txt', 'Report contents']]);
});
