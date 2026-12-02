import test from 'node:test'
import assert from 'node:assert/strict'
import { createComponentHarness } from './helpers/react-harness.mjs'
import * as appearance from '../src/client-appearance.js'

const deferred = () => { let resolve; const promise = new Promise(a => { resolve = a }); return { promise, resolve } }

test('device changes and close discard delayed history; hidden views do not poll', async t => {
  const originalDoc = globalThis.document, listeners = new Set(), requests = []
  const doc = globalThis.document = { hidden: false, addEventListener: (_, fn) => listeners.add(fn), removeEventListener: (_, fn) => listeners.delete(fn) }
  t.after(() => { globalThis.document = originalDoc })
  const page = await createComponentHarness(new URL('../src/screens/Clients.jsx', import.meta.url), {
    exportName: 'ClientDetail', privateExports: ['ClientDetail'], props: { client: { id: 'a' } }, dependencies: {
      '../api.js': { can: permission => permission === 'client.view', api: {
        clientDetail: async id => ({ id, config: {} }),
        clientUpdates: id => { const req = deferred(); requests.push({ ...req, id }); return req.promise },
      } },
      '../ui.jsx': { Icon: 'Icon', Modal: 'Modal', Confirm: 'Confirm', SelectMenu: 'SelectMenu', toast() {} },
      '../FilterControls.jsx': {}, '../ListPager.jsx': {}, './RunnerBoard.jsx': {}, './ClientAccessPolicy.jsx': {}, './MailSettings.jsx': {},
      './client-updates.css': {}, './execution-network.css': {}, '../client-appearance.js': appearance,
    },
  })
  page.render(); await page.flush(); assert.deepEqual(requests.map(x => x.id), ['a'])
  page.render({ client: { id: 'b' } }); await page.flush()
  assert.deepEqual(requests.map(x => x.id), ['a', 'b'])
  requests[0].resolve({ attempts: [{ id: 'stale-a' }] }); await page.flush()
  assert.equal(JSON.stringify(page.render()).includes('stale-a'), false)
  doc.hidden = true; listeners.forEach(fn => fn())
  requests[1].resolve({ attempts: [{ id: 'hidden-b' }] }); await page.flush()
  assert.equal(JSON.stringify(page.render()).includes('hidden-b'), false)
  doc.hidden = false; listeners.forEach(fn => fn()); await page.flush()
  assert.equal(requests.length, 3)
  page.unmount(); requests[2].resolve({ attempts: [{ id: 'unmounted' }] })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(listeners.size, 0)
})

test('the device fleet returns to the last available page when polling shrinks the results', async t => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const requests = []
  let total = 26
  const page = await createComponentHarness(new URL('../src/screens/Clients.jsx', import.meta.url), {
    exportName: 'DeviceFleet', privateExports: ['DeviceFleet'], dependencies: {
      '../api.js': { can: () => false, api: {
        clientsPage: async params => {
          requests.push(params)
          const items = params.page === 1 ? [{ id: 'remaining-device', name: 'Remaining device' }]
            : total === 26 ? [{ id: 'last-device', name: 'Last device' }] : []
          return { items, total, counts: { all: total, online: total } }
        },
      } },
      '../ui.jsx': { Icon: 'Icon' }, '../FilterControls.jsx': { FilterInput: 'input', FilterSelect: 'select' },
      '../ListPager.jsx': {}, './RunnerBoard.jsx': {}, './ClientAccessPolicy.jsx': {}, './MailSettings.jsx': {},
      './client-updates.css': {}, './execution-network.css': {}, '../client-appearance.js': appearance,
    },
  })
  t.after(() => page.unmount())
  page.render()
  t.mock.timers.tick(260)
  await page.flush()
  const pager = () => page.nodes(node => typeof node.props.onChange === 'function' && node.props.total === total)[0]
  page.act(() => pager().props.onChange(2))
  await page.flush()
  assert.match(JSON.stringify(page.render()), /Last device/)

  total = 25
  t.mock.timers.tick(15000)
  await page.flush()
  await page.flush()
  assert.deepEqual(requests.map(params => params.page), [1, 2, 2, 1])
  assert.match(JSON.stringify(page.render()), /Remaining device/)
  assert.equal(pager().props.page, 1)
})
