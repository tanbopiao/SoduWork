import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

function fixture(fetch, browser = {}) {
  const source = fs.readFileSync(new URL('../src/api.js', import.meta.url), 'utf8')
    .replace(/^import .*$/m, '').replace(/export /g, '')
  const sandbox = { fetch, AbortController, AbortSignal, URL, URLSearchParams, FormData, Event,
    tx: text => text, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    window: { setTimeout: fn => setTimeout(fn, 20), clearTimeout, dispatchEvent() {} }, ...browser }
  vm.runInNewContext(source + '\nglobalThis.testAPI = {call, upload, uploadForm, download, api, getToken, setToken, getUser, setUser};', sandbox)
  return sandbox.testAPI
}
test('headers do not end the timeout; JSON, upload, form, health and downloads recover after body stalls', async () => {
  let stall = true, aborted = 0
  const transport = fixture(async (_path, options) => {
    const body = () => stall ? new Promise((_resolve, reject) => options.signal.addEventListener('abort', () => {
      aborted++; reject(Object.assign(Error('deadline'), { name: 'AbortError' }))
    }, { once: true })) : Promise.resolve('{"ok":true}')
    return { ok: true, status: 200, text: body, blob: body }
  })
  const calls = [() => transport.call('GET', '/fixture'), () => transport.api.health(),
    () => transport.upload('/fixture', new Blob(['data'])), () => transport.uploadForm('/fixture', new FormData()),
    () => transport.download('/fixture', 'file'), () => transport.api.downloadSkillSubmission('id', 'checksum', '', 'name')]
  for (const call of calls) await assert.rejects(call(), /请求超时/)
  assert.equal(aborted, calls.length)
  stall = false
  assert.equal((await transport.call('GET', '/fixture')).ok, true)
})
test('HTTP errors and authentication expiry retain existing handling', async () => {
  const unauthorized = fixture(async () => ({ status: 401, ok: false, text: () => { throw Error('must not read'); } }))
  await assert.rejects(unauthorized.call('GET', '/fixture'), /登录已失效/)
  const failed = fixture(async () => ({ status: 409, ok: false, text: async () => '{"detail":"conflict"}', headers: new Headers() }))
  await assert.rejects(failed.call('POST', '/fixture', {}), error => error.status === 409 && error.message === 'conflict')
})

test('successful malformed JSON fails instead of acknowledging a save', async () => {
  for (const text of ['<html>proxy login page</html>', '{"saved":']) {
    const transport = fixture(async () => ({ status: 200, ok: true, text: async () => text }));
    const rejected = error => error.code === 'INVALID_JSON_RESPONSE' && error.status === 200;
    await assert.rejects(transport.call('PUT', '/fixture', { title: 'save' }), rejected);
    await assert.rejects(transport.uploadForm('/fixture', new FormData()), rejected);
    await assert.rejects(transport.api.health(), rejected);
  }
  const success = fixture(async () => ({ status: 200, ok: true, text: async () => '{"saved":true}' }));
  assert.equal((await success.call('PUT', '/fixture', {})).saved, true);
  const empty = fixture(async () => ({ status: 204, ok: true, text: async () => '' }));
  assert.equal(await empty.call('DELETE', '/fixture'), null);
  const errorPage = fixture(async () => ({ status: 502, ok: false, headers: new Headers(), text: async () => '<html>upstream error</html>' }));
  await assert.rejects(errorPage.call('GET', '/fixture'), error => error.status === 502);
});

test('skill submission download discards stale bodies and stale 401s after account changes', async () => {
  for (const status of [200, 401]) {
    const events = []
    let respond
    const downloadResponse = new Promise(resolve => { respond = resolve })
    const transport = fixture((_path, options) => {
      assert.equal(options.headers.Authorization, 'Bearer first-account')
      return downloadResponse
    }, {
      URL: { createObjectURL() { assert.fail('A stale response must never start a download') } },
      window: { setTimeout, clearTimeout, dispatchEvent: event => events.push(event.type) },
    })
    transport.setToken('first-account')
    const pending = transport.api.downloadSkillSubmission('submission', 'checksum', '', 'Example')
    transport.setToken('second-account')
    transport.setUser({ id: 'second' })
    respond({ status, ok: status === 200, blob: async () => new Blob(['first account']) })
    await assert.rejects(pending, error => error.code === 'AUTH_CONTEXT_CHANGED')
    assert.equal(transport.getToken(), 'second-account')
    assert.equal(transport.getUser().id, 'second')
    assert.deepEqual(events, [])
  }
})

test('skill submission download clears the current expired session', async () => {
  const events = []
  const transport = fixture(async () => ({ status: 401, ok: false }), {
    window: { setTimeout, clearTimeout, dispatchEvent: event => events.push(event.type) },
  })
  transport.setToken('expired')
  transport.setUser({ id: 'admin' })
  await assert.rejects(transport.api.downloadSkillSubmission('id', 'checksum', 'file.txt', 'Example'), /登录已失效/)
  assert.equal(transport.getToken(), '')
  assert.equal(transport.getUser(), null)
  assert.deepEqual(events, ['soduwork-hub-unauth'])
})

test('skill submission download retains query parameters, filenames and URL cleanup', async () => {
  const links = [], requests = [], revoked = []
  const file = new Blob(['fixture'])
  const transport = fixture(async (path, options) => {
    requests.push({ path, authorization: options.headers.Authorization })
    return { status: 200, ok: true, blob: async () => file }
  }, {
    URL: {
      createObjectURL(blob) { assert.equal(blob, file); return 'blob:fixture' },
      revokeObjectURL: url => revoked.push(url),
    },
    document: {
      createElement: () => ({ click() { links.push([this.href, this.download]) }, remove() {} }),
      body: { appendChild() {} },
    },
    setTimeout(callback, delay) { assert.equal(delay, 30000); callback() },
  })
  transport.setToken('fixture-admin')
  await transport.api.downloadSkillSubmission('item/a', 'abc', '', 'Example')
  await transport.api.downloadSkillSubmission('item/a', 'abc', 'docs/a b.txt', 'Example')
  const endpoint = '/api/v1/admin/capabilities/skill-submissions/item%2Fa/download?'
  assert.deepEqual(requests, [
    { path: endpoint + 'checksum=abc&path=', authorization: 'Bearer fixture-admin' },
    { path: endpoint + 'checksum=abc&path=docs%2Fa+b.txt', authorization: 'Bearer fixture-admin' },
  ])
  assert.deepEqual(links, [['blob:fixture', 'Example.skill'], ['blob:fixture', 'a b.txt']])
  assert.deepEqual(revoked, ['blob:fixture', 'blob:fixture'])
})
