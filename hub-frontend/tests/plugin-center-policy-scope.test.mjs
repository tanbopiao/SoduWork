import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import test from 'node:test'
import { transform } from 'esbuild'
import { catalogPlugin } from '../src/plugin-locales.js'
import { pluginIssues } from '../src/screens/plugin-catalog-model.js'
import { createComponentHarness } from './helpers/react-harness.mjs'

const source = new URL('../src/screens/PluginCenter.jsx', import.meta.url)
const policy = { category: 'general', installation: 'available', featured: false, coverUrl: '' }
const saved = { ...policy, installation: 'not_available' }
const deferred = () => {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

async function fixture(t, detailGate) {
  const items = ['a', 'b'].map(id => ({ id, name: id, orgId: 'fixture-org', catalogPolicy: { ...policy },
    versions: [{ id: id + '-v1', manifest: {}, enabled: true, trustState: 'approved' }] }))
  const api = {
    pluginGovernance: async () => ({ items: structuredClone(items), queues: {} }),
    pluginCategories: async () => ({ items: [] }),
    pluginRuns: async () => ({ items: [] }),
    pluginDetail: async id => {
      if (id === 'b' && detailGate) await detailGate.promise
      return structuredClone(items.find(item => item.id === id))
    },
  }
  // Only host the parent: child rendering, dialogs and styles are covered by
  // browser checks. Exercise the real navigation effects and save callbacks.
  const { code } = await transform(await fs.readFile(source, 'utf8'), { loader: 'jsx', format: 'cjs' })
  const dependencies = Object.fromEntries([...code.matchAll(/require\("([^"]+)"\)/g)].map(([, name]) => [name, {}]))
  Object.assign(dependencies, {
    '../api.js': { api, can: () => true },
    '../plugin-locales.js': { catalogPlugin },
    '../ui.jsx': { Icon: 'Icon', Loading: 'Loading', takeNav: () => null },
    './plugin-catalog-model.js': { pluginIssues },
    './PluginCatalogIndex.jsx': { __esModule: true, default: 'PluginCatalogIndex' },
    './PluginDetailDrawer.jsx': { __esModule: true, default: 'PluginDetailDrawer' },
    './PluginDetailWorkspace.jsx': { __esModule: true, default: 'PluginDetailWorkspace' },
  })
  // Let the shared host provide the real locale maps and translator.
  delete dependencies['../i18n.js']
  const page = await createComponentHarness(source, { dependencies })
  t.after(() => page.unmount())
  page.render(); await page.flush()
  const index = () => page.nodes(node => node.type === 'PluginCatalogIndex')[0]
  const workspace = () => page.nodes(node => node.type === 'PluginDetailWorkspace')[0]
  async function open(id) {
    page.act(() => index().props.onSelect(id)); await page.flush()
  }
  function close() {
    page.act(() => page.nodes(node => node.type === 'PluginDetailDrawer')[0].props.onClose())
  }
  return { page, index, workspace, open, close }
}

test('a late catalog save updates its original list entry without replacing another open plugin policy', async t => {
  const f = await fixture(t)
  await f.open('a')
  const response = deferred()
  const completion = response.promise.then(f.workspace().props.actions.catalogPolicyChanged)
  f.close(); await f.open('b')
  const before = f.workspace().props.plugin
  response.resolve(saved); await completion; await f.page.flush()
  assert.equal(f.workspace().props.plugin, before, 'B must keep its own detail and draft baseline')
  assert.deepEqual(f.index().props.items.map(item => item.catalogPolicy), [saved, policy])
})

test('a catalog save still updates the current plugin detail and its list entry', async t => {
  const f = await fixture(t)
  await f.open('a')
  f.page.act(() => f.workspace().props.actions.catalogPolicyChanged(saved))
  assert.deepEqual(f.workspace().props.plugin.catalogPolicy, saved)
  assert.deepEqual(f.index().props.items.map(item => item.catalogPolicy), [saved, policy])
})

test('a completed save after close updates its catalog entry while another detail is loading', async t => {
  const detail = deferred()
  const f = await fixture(t, detail)
  await f.open('a')
  const complete = f.workspace().props.actions.catalogPolicyChanged
  f.close(); await f.open('b')
  assert.equal(f.workspace(), undefined)
  f.page.act(() => complete(saved))
  assert.equal(f.workspace(), undefined, 'A completion must not install a detail during B loading')
  assert.deepEqual(f.index().props.items.map(item => item.catalogPolicy), [saved, policy])
  detail.resolve(); await f.page.flush()
  assert.equal(f.workspace().props.plugin.id, 'b')
  assert.deepEqual(f.workspace().props.plugin.catalogPolicy, policy)
})
