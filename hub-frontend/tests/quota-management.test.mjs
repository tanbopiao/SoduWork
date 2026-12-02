import './helpers/chinese-locale.mjs'
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createComponentHarness } from './helpers/react-harness.mjs'
import * as model from '../src/screens/quota-model.js'
import english, { ja, ko } from '../src/locales/quota-management.js'
import { translateText as tx, setLocale, t } from '../src/i18n.js'

const choices = [{ provider: 'first', model: 'model/a', label: 'Model A' }, { provider: 'second', model: 'model/a', label: 'Model B' }]
const trial = { id: 'trial', name: '试用', description: '', period: 'once', durationDays: 7, totalLimit: 100000, models: [], restrictModels: false }
const standard = { ...trial, id: 'standard', name: 'Standard', period: 'monthly', totalLimit: 1000000 }
const config = { revision: 4, plans: [trial, standard], defaultLimit: null, models: choices }
const baseAllowance = { totalLimit: 1000, models: [], restrictModels: false }

test('allowances distinguish an explicit zero pause from unlimited and validate integers', () => {
  assert.equal(model.validateAllowance({ ...baseAllowance, totalLimit: 0 }, choices).totalLimit, 0)
  assert.equal(model.validateAllowance({ ...baseAllowance, totalLimit: null }, choices).totalLimit, null)
  for (const value of ['', '  ', false, -1, 1.5, Infinity, 10000000000001]) {
    assert.throws(() => model.validateAllowance({ ...baseAllowance, totalLimit: value }, choices), /整数/)
  }
  assert.equal(model.validateAllowance({ ...baseAllowance, totalLimit: '100000' }, choices).totalLimit, 100000)
})

test('models are keyed by provider and model; duplicates, missing models and an empty allow-list cannot save', () => {
  const rows = choices.map(row => ({ ...row, limit: '500' }))
  const next = model.validateAllowance({ ...baseAllowance, models: rows, restrictModels: true }, choices)
  assert.equal(next.models.length, 2)
  assert.equal(next.models[0].limit, 500)
  assert.equal('label' in next.models[0], false)
  assert.throws(() => model.validateAllowance({ ...baseAllowance, models: [rows[0], rows[0]] }, choices), /一条额度/)
  assert.throws(() => model.validateAllowance({ ...baseAllowance, models: [{ ...rows[0], model: 'deleted' }] }, choices), /可用的模型/)
  assert.throws(() => model.validateAllowance({ ...baseAllowance, restrictModels: true }, choices), /至少/)
  assert.throws(() => model.validateAllowance({ ...baseAllowance, models: [{ ...rows[0], limit: '' }] }, choices), /整数/)
})

test('trial stays a one-time positive allowance; monthly plan payload honors the backend duration bounds', () => {
  const next = model.validatePlan(trial, choices)
  assert.equal(next.durationDays, 7); assert.equal(next.totalLimit, 100000); assert.equal(next.period, 'once')
  for (const durationDays of [0, '', 366, 1.5]) assert.throws(() => model.validatePlan({ ...trial, durationDays }, choices), /365/)
  for (const totalLimit of [0, null]) assert.throws(() => model.validatePlan({ ...trial, totalLimit }, choices), /大于 0/)
  const monthly = model.validatePlan({ ...standard, period: 'once', durationDays: 0 }, choices)
  assert.equal(monthly.period, 'monthly'); assert.equal(monthly.durationDays, 7)
})

test('catalog saves preserve other plans, the legacy default and revision without writing model choices', () => {
  const changed = { ...standard, totalLimit: 2500000 }
  const body = model.replacePlan(config, changed)
  assert.deepEqual(body, { revision: 4, plans: [trial, changed], defaultLimit: null })
  assert.equal(config.plans[1].totalLimit, 1000000)
  const newPlan = { ...standard, id: 'custom' }
  assert.equal(model.replacePlan(config, newPlan).plans.length, 3)
})

test('individual assignments retain the assignment revision and do not issue a trial to an old account', () => {
  const member = { assignment: { revision: 8, hasTrial: false } }
  assert.deepEqual(model.validateAssignment(member, { mode: 'inherit' }, choices, 3), { revision: 8, catalogRevision: 3, mode: 'inherit' })
  assert.deepEqual(model.validateAssignment(member, { mode: 'plan', planId: 'standard' }, choices, 3), { revision: 8, catalogRevision: 3, mode: 'plan', planId: 'standard' })
  assert.throws(() => model.validateAssignment(member, { mode: 'plan', planId: 'trial' }, choices), /可分配/)
  assert.deepEqual(model.validateAssignment({ assignment: { revision: 9, hasTrial: true } }, { mode: 'plan', planId: 'trial' }, choices, 3), { revision: 9, mode: 'plan', planId: 'trial' })
  assert.deepEqual(model.validateAssignment(member, { mode: 'custom', custom: { ...baseAllowance, totalLimit: 0 } }, choices, 3), { revision: 8, mode: 'custom', custom: { ...baseAllowance, totalLimit: 0 } })
  assert.throws(() => model.validateAssignment(member, { mode: 'unknown' }, choices), /额度规则/)
})

test('usage displays a bounded progress bar without altering ledger totals', () => {
  const quota = { totalLimited: true, limit: 100, used: 340 }
  assert.equal(model.usagePercent(quota), 100); assert.equal(quota.used, 340)
  assert.equal(model.usagePercent({ totalLimited: true, limit: 0, used: 300 }), 0)
  assert.equal(model.usagePercent({ totalLimited: false, limit: 0, used: 300 }), 0)
})

test('quota copy is fully translated in all four locales and preserves placeholders', (context) => {
  context.after(() => setLocale('zh-CN'))
  const placeholders = value => [...value.matchAll(/\{\d+\}/g)].map(row => row[0]).sort()
  for (const [locale, messages] of [['en-US', english], ['ja-JP', ja], ['ko-KR', ko]]) {
    setLocale(locale)
    for (const [source, translated] of Object.entries(english)) {
      assert.ok(messages[source], locale + ': ' + source)
      assert.deepEqual(placeholders(messages[source]), placeholders(source))
      assert.equal(tx(source), messages[source])
      if (locale === 'en-US') assert.equal(tx(source), translated)
    }
    assert.notEqual(t('nav.quotas'), '额度管理')
  }
  setLocale('zh-CN'); assert.equal(tx('额度管理'), '额度管理')
})

test('quota validators preserve stable error keys for current-language presentation', (context) => {
  context.after(() => setLocale('zh-CN'))
  for (const [locale, messages] of [['zh-CN', null], ['en-US', english], ['ja-JP', ja], ['ko-KR', ko]]) {
    setLocale(locale)
    const expected = source => error => {
      assert.equal(error.message, source)
      assert.equal(tx(error.message), messages?.[source] || source)
      return true
    }
    assert.throws(() => model.validateAllowance({ ...baseAllowance, totalLimit: -1 }, choices),
      expected('请输入 0 到 10,000,000,000,000 的整数'))
    assert.throws(() => model.validateAllowance({ ...baseAllowance, restrictModels: true }, choices),
      expected('仅允许所列模型时，请至少添加一个模型'))
    assert.throws(() => model.validatePlan({ ...standard, name: ' ' }, choices),
      expected('请填写套餐名称，最多 60 字'))
    assert.throws(() => model.validateAssignment({ assignment: { revision: 1 } }, { mode: 'unknown' }, choices),
      expected('请选择额度规则'))
  }
})

const footerButtons = page => page.nodes(node => node.type === 'Modal')[0].props.foot.props.children
const fieldByLabel = (page, label) => page.nodes(node => node.type === 'label' && node.props.children?.[0]?.props.children === label)[0]?.props.children[1]

async function planHarness(overrides = {}, preview = () => ({})) {
  let currentConfig = structuredClone(config)
  const saves = [], notices = []
  const page = await createComponentHarness(new URL('../src/screens/QuotaEditors.jsx', import.meta.url), { exportName: 'PlanEditor', props: {}, dependencies: {
    '../api.js': { api: {
      saveQuotaPlans: async body => { saves.push(body); return { ...body, revision: body.revision + 1 } },
      quotaPlans: async () => currentConfig,
      ...overrides,
    } },
    '../ui.jsx': { Modal: 'Modal', SelectMenu: 'SelectMenu', toast: value => notices.push(value) },
    './QuotaImpactPreview.jsx': { useQuotaImpactPreview: preview, QuotaImpactPreview: 'ImpactPreview' },
    './QuotaAllowanceFields.jsx': { __esModule: true, default: 'AllowanceFields', TotalLimitField: 'TotalLimitField' },
    './quota-model.js': model,
  } })
  function props() { return { plan: trial, config: currentConfig, onConfig: next => { currentConfig = next; page.render(props()) }, onClose() {}, onSaved() {} } }
  page.render(props())
  return { page, saves, notices, updateConfig: value => { currentConfig = value; page.render(props()) } }
}

test('plan editor saves an edited trial with revision, full retained catalog, and no read-only choices', async () => {
  const { page, saves } = await planHarness()
  page.act(() => fieldByLabel(page, '试用有效天数').props.onChange({ target: { value: '14' } }))
  page.act(() => footerButtons(page)[1].props.onClick()); await page.flush()
  assert.equal(saves.length, 1); assert.equal(saves[0].plans[0].durationDays, 14)
  assert.equal(saves[0].revision, 4); assert.equal(saves[0].plans[1].id, 'standard')
  assert.equal('models' in saves[0], false)
  page.unmount()
})

test('plan edits require a preview of the current draft before saving', async () => {
  const { page } = await planHarness({}, ({ draft }) => draft.durationDays === '14' ? { pending: true } : { data: {} })
  assert.equal(footerButtons(page)[1].props.disabled, false)
  page.act(() => fieldByLabel(page, '试用有效天数').props.onChange({ target: { value: '14' } }))
  assert.equal(footerButtons(page)[1].props.disabled, true)
  assert.equal(page.nodes(node => node.type === 'ImpactPreview')[0].props.trial, true)
  page.unmount()
})

test('a transient preview failure allows a revision-checked plan save', async () => {
  const { page, saves } = await planHarness({}, () => ({ error: 'offline' }))
  assert.equal(footerButtons(page)[1].props.disabled, false)
  page.act(() => footerButtons(page)[1].props.onClick())
  await page.flush()
  assert.equal(saves[0].revision, config.revision)
  page.unmount()
})

test('preview ignores superseded results, retries failures and skips invalid drafts', async () => {
  const requests = []
  const props = { config, draft: trial, onConflict() {} }
  const page = await createComponentHarness(new URL('../src/screens/QuotaImpactPreview.jsx', import.meta.url), {
    exportName: 'useQuotaImpactPreview', props, dependencies: {
      '../api.js': { api: { previewQuotaPlan: body => new Promise((resolve, reject) => requests.push({ body, resolve, reject })) } },
      './quota-model.js': model,
    },
  })
  const settle = () => new Promise(resolve => setTimeout(resolve, 300))
  assert.ok(page.render().pending)
  await settle()
  const changed = { ...props, draft: { ...trial, totalLimit: '500' } }
  assert.ok(page.render(changed).pending)
  requests[0].resolve({ newLimit: 100000 })
  assert.ok((await page.flush()).pending)
  await settle()
  assert.equal(requests[1].body.plan.totalLimit, 500)
  requests[1].reject(Error('offline'))
  const failed = await page.flush()
  assert.equal(failed.error, 'offline')
  failed.retry()
  assert.ok(page.render().pending)
  await settle()
  requests[2].resolve({ newLimit: 500 })
  assert.equal((await page.flush()).data.newLimit, 500)
  assert.ok(page.render({ ...props, draft: { ...trial, totalLimit: '' } }).invalid)
  await settle()
  assert.equal(requests.length, 3)
  page.unmount()
})

test('monthly summaries distinguish full pauses and exhausted model caps, while trial edits apply to new users', async () => {
  const data = { affectedMembers: 3, previousLimit: 900, newLimit: 500, used: 750, remaining: 1000,
    pausedMembers: 1, modelLimitedMembers: 2, scopeLimited: true }
  const page = await createComponentHarness(new URL('../src/screens/QuotaImpactPreview.jsx', import.meta.url), {
    exportName: 'QuotaImpactPreview', props: { impact: { data } }, dependencies: { '../api.js': {}, './quota-model.js': model },
  })
  const terms = () => page.nodes(node => node.type === 'dt').map(node => node.props.children)
  assert.ok(terms().includes('调整后所有平台模型均暂停的成员'))
  assert.ok(terms().includes('仅部分模型额度耗尽的成员'))
  assert.ok(page.nodes(node => node.type === 'p').some(node => node.props.children.includes('所有已分配成员')))
  page.render({ impact: { data: { ...data, affectedMembers: 0, remaining: 500, reason: 'model_exhausted' } }, trial: true })
  assert.ok(terms().includes('新用户领取时可用（Tokens）'))
  assert.ok(page.nodes(node => node.type === 'span').some(node => node.props.children === '新用户领取后，平台模型请求将暂停。'))
  assert.equal(page.nodes(node => node.type === 'p').length, 0)
  page.unmount()
})

test('conflicts keep the draft, block blind retries and rebase just the edited plan after explicit reload', async () => {
  let first = true
  const latest = { ...config, revision: 9, plans: [{ ...trial, totalLimit: 150000 }, { ...standard, name: 'Changed by colleague' }] }
  const saved = []
  const { page } = await planHarness({
    saveQuotaPlans: async body => { if (first) { first = false; throw Object.assign(Error('conflict'), { status: 409 }) } saved.push(body); return { ...body, revision: 10 } },
    quotaPlans: async () => latest,
  })
  page.act(() => fieldByLabel(page, '套餐名称').props.onChange({ target: { value: 'My preserved draft' } }))
  page.act(() => footerButtons(page)[1].props.onClick()); await page.flush()
  assert.equal(footerButtons(page)[1].props.disabled, true)
  const feedback = page.nodes(node => typeof node.type === 'function' && node.type.name === 'EditorFeedback')[0]
  assert.equal(feedback.props.conflict, true)
  page.act(() => feedback.props.onRefresh()); await page.flush()
  assert.equal(fieldByLabel(page, '套餐名称').props.value, 'My preserved draft')
  assert.equal(footerButtons(page)[1].props.children, '覆盖此项并保存')
  page.act(() => footerButtons(page)[1].props.onClick()); await page.flush()
  assert.equal(saved[0].revision, 9); assert.equal(saved[0].plans[1].name, 'Changed by colleague')
  assert.equal(saved[0].plans[0].name, 'My preserved draft')
  page.unmount()
})

test('quota inputs are removed from user editing and login policy saves cannot change quotas', async () => {
  const users = fs.readFileSync(new URL('../src/screens/Users.jsx', import.meta.url), 'utf8')
  assert.doesNotMatch(users, /tokenQuota|quotaMode|quotaLimit/)
  const calls = []
  const page = await createComponentHarness(new URL('../src/screens/ClientAccessPolicy.jsx', import.meta.url), { dependencies: {
    '../api.js': { api: { clientAuthPolicy: async () => ({ allowSelfRegistration: true, defaultOrgId: '', defaultRoleId: '', tokenLimitEnabled: true, monthlyTokenLimit: 500 }), orgs: async () => [], roleOptions: async () => [], saveClientAuthPolicy: async value => { calls.push(value); return value } } },
    '../ui.jsx': { Icon: 'Icon', SelectMenu: 'SelectMenu', toast() {} }, './client-access-policy.css': {},
  } })
  page.render(); await page.flush()
  page.act(() => page.nodes(node => node.type === 'button' && node.props.children?.[1] === '保存策略')[0].props.onClick()); await page.flush()
  assert.deepEqual(calls, [{ allowSelfRegistration: true, defaultOrgId: '', defaultRoleId: '' }])
  page.unmount()
})

test('member search debounces requests, ignores stale responses and does not update after unmount', async () => {
  const pending = []
  const page = await createComponentHarness(new URL('../src/screens/QuotaMembers.jsx', import.meta.url), { props: { config, revision: 0 }, dependencies: {
    '../api.js': { api: { quotaMembers: args => new Promise(resolve => pending.push({ args, resolve })) } },
    '../FilterControls.jsx': { FilterSelect: 'FilterSelect' },
    '../ui.jsx': { Icon: 'Icon' }, './QuotaEditors.jsx': { MemberEditor: 'MemberEditor' }, './quota-model.js': model,
  } })
  page.render(); await new Promise(resolve => setTimeout(resolve, 20)); await page.flush()
  assert.equal(pending.length, 1); assert.equal(pending[0].args.limit, 50); assert.equal(pending[0].args.isActive, true)
  const input = () => page.nodes(node => node.type === 'input')[0]
  page.act(() => input().props.onChange({ target: { value: 'al' } }))
  page.act(() => input().props.onChange({ target: { value: 'alice' } }))
  await new Promise(resolve => setTimeout(resolve, 280)); await page.flush()
  assert.equal(pending.length, 2); assert.equal(pending[1].args.q, 'alice')
  pending[1].resolve({ items: [], total: 2 }); await page.flush()
  pending[0].resolve({ items: [], total: 999 }); await page.flush()
  assert.equal(page.nodes(node => node.props['aria-live'] === 'polite')[0].props.children, '共 2 位成员')
  page.act(() => input().props.onChange({ target: { value: 'bob' } }))
  await new Promise(resolve => setTimeout(resolve, 280)); page.unmount()
  pending[2].resolve({ items: [], total: 50 }); await new Promise(resolve => setImmediate(resolve))
})

test('refreshing a shrinking member list returns to its last valid filtered page', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const members = Array.from({ length: 101 }, (_, i) => ({
    id: String(i + 1), username: 'team-' + (i + 1), isActive: true, assignment: { mode: 'inherit' }, quota: {},
  }))
  let total = members.length
  const calls = []
  const api = { quotaMembers: async args => {
    calls.push(args)
    return { total, items: members.slice(0, total).slice(args.offset, args.offset + args.limit) }
  } }
  const page = await createComponentHarness(new URL('../src/screens/QuotaMembers.jsx', import.meta.url), {
    props: { config, revision: 0 }, dependencies: {
      '../api.js': { api }, '../FilterControls.jsx': { FilterSelect: 'FilterSelect' }, '../ui.jsx': { Icon: 'Icon' },
      './QuotaEditors.jsx': { MemberEditor: 'MemberEditor' }, './quota-model.js': model,
    },
  })
  t.after(() => page.unmount())
  const settle = async () => { t.mock.timers.tick(250); await page.flush() }
  const next = () => page.nodes(node => node.props['aria-label'] === '下一页')[0]
  const refresh = () => page.act(() => page.nodes(node => node.type === 'button' && node.props.children?.[1] === '刷新')[0].props.onClick())
  page.render()
  page.act(() => page.nodes(node => node.type === 'input')[0].props.onChange({ target: { value: 'team' } }))
  await settle()
  page.act(next().props.onClick); await settle()
  page.act(next().props.onClick); await settle()
  assert.equal(calls.at(-1).offset, 100)

  total = 60
  refresh(); await settle(); await settle()
  assert.deepEqual(calls.at(-1), { q: 'team', limit: 50, offset: 50, isActive: true })
  assert.equal(page.nodes(node => node.type === 'b' && node.props.children === 'team-60').length, 1)
  assert.equal(next().props.disabled, true)

  total = 0
  refresh(); await settle(); await settle()
  assert.deepEqual(calls.slice(-2).map(call => call.offset), [50, 0])
  assert.equal(page.nodes(node => node.props['aria-label'] === '上一页')[0].props.disabled, true)
  assert.equal(page.nodes(node => node.props.children === '没有匹配的成员').length, 1)
})

test('the member editor rejects invalid caps, saves a zero pause and retains unlimited as null', async () => {
  const calls = []
  const member = { id: 'alice', username: 'alice', displayName: 'Alice', assignment: { revision: 8, mode: 'custom', hasTrial: false, custom: baseAllowance }, quota: { totalLimited: true, limit: 1000, models: [] } }
  const page = await createComponentHarness(new URL('../src/screens/QuotaEditors.jsx', import.meta.url), { exportName: 'MemberEditor', props: { member, config, onClose() {}, onSaved() {} }, dependencies: {
    '../api.js': { api: { assignQuota: async (id, body) => { calls.push([id, body]); return { ok: true } } } },
    '../ui.jsx': { Modal: 'Modal', SelectMenu: 'SelectMenu', toast() {} },
    './QuotaAllowanceFields.jsx': { __esModule: true, default: 'AllowanceFields', TotalLimitField: 'TotalLimitField' },
    './QuotaImpactPreview.jsx': { useQuotaImpactPreview: () => ({}), QuotaImpactPreview: 'QuotaImpactPreview' },
    './quota-model.js': model,
  } })
  page.render()
  const edit = value => page.act(() => page.nodes(node => node.type === 'AllowanceFields')[0].props.onChange({ ...baseAllowance, totalLimit: value }))
  for (const value of ['', '-1', '1.5', '10000000000001']) {
    edit(value); page.act(() => footerButtons(page)[1].props.onClick()); await page.flush()
    assert.equal(calls.length, 0)
  }
  edit('0'); page.act(() => footerButtons(page)[1].props.onClick()); await page.flush()
  assert.deepEqual(calls[0], ['alice', { revision: 8, mode: 'custom', custom: { ...baseAllowance, totalLimit: 0 } }])
  edit(null); page.act(() => footerButtons(page)[1].props.onClick()); await page.flush()
  assert.equal(calls[1][1].custom.totalLimit, null)
  page.unmount()
})

test('only super administrators can edit platform quotas while scoped managers can view and assign', async t => {
  const scoped = { me: { isSuper: false, permissions: ['quota.manage'] } }
  const superAdmin = { me: { isSuper: true } }
  const page = await createComponentHarness(new URL('../src/screens/QuotaManagement.jsx', import.meta.url), {
    props: scoped,
    dependencies: {
      '../api.js': { api: { quotaPlans: async () => config } },
      '../ui.jsx': { Icon: 'Icon', Loading: 'Loading' },
      './QuotaMembers.jsx': { __esModule: true, default: 'QuotaMembers' },
      './QuotaEditors.jsx': { DefaultEditor: 'DefaultEditor', PlanEditor: 'PlanEditor' },
      './quota-management.css': {},
    },
  })
  t.after(() => page.unmount())
  const nodes = type => page.nodes(node => node.type === type)
  const button = label => nodes('button').find(node =>
    (node.props['aria-label'] || [node.props.children].flat().at(-1)) === label)
  const openTab = label => page.act(button(label).props.onClick)
  page.render()
  await page.flush()

  assert.ok(nodes('h3').some(node => node.props.children === standard.name))
  assert.equal(button('新建套餐'), undefined)
  assert.equal(button('编辑套餐：Standard'), undefined)
  assert.equal(nodes('small').some(node => node.props.children.includes('编辑套餐')), false)
  openTab('成员额度')
  assert.equal(nodes('QuotaMembers')[0].props.config, config)
  openTab('原有账号默认规则')
  assert.equal(nodes('strong')[0].props.children, '不限额')
  assert.equal(button('调整默认额度'), undefined)

  page.render(superAdmin)
  page.act(button('调整默认额度').props.onClick)
  assert.equal(nodes('DefaultEditor').length, 1)
  page.act(nodes('DefaultEditor')[0].props.onClose)
  openTab('套餐设置')
  assert.ok(button('新建套餐'))
  page.act(button('编辑套餐：Standard').props.onClick)
  assert.equal(nodes('PlanEditor')[0].props.plan, standard)
  page.render(scoped)
  assert.equal(nodes('PlanEditor').length, 0)
})

test('page refresh reloads member quotas without changing the catalog revision, search or open editor', async () => {
  const calls = []
  let member = { id: 'alice', username: 'alice', displayName: 'Alice', isActive: true,
    assignment: { revision: 8, mode: 'custom', hasTrial: false, custom: baseAllowance },
    quota: { totalLimited: true, limit: 1000, used: 1000, exceeded: true, models: [] } }
  const api = {
    quotaPlans: async () => structuredClone(config),
    quotaMembers: async args => { calls.push(args); return { items: [member], total: 1 } },
  }
  const page = await createComponentHarness(new URL('../src/screens/QuotaManagement.jsx', import.meta.url), { dependencies: {
    '../api.js': { api }, '../ui.jsx': { Icon: 'Icon', Loading: 'Loading' },
    './QuotaMembers.jsx': { __esModule: true, default: 'QuotaMembers' },
    './QuotaEditors.jsx': { DefaultEditor: 'DefaultEditor', PlanEditor: 'PlanEditor' },
    './quota-management.css': {},
  } })
  page.render(); await page.flush()
  page.act(() => page.nodes(node => node.props.id === 'qm-tab-members')[0].props.onClick())
  const memberProps = () => page.nodes(node => node.type === 'QuotaMembers')[0].props
  const members = await createComponentHarness(new URL('../src/screens/QuotaMembers.jsx', import.meta.url), { props: memberProps(), dependencies: {
    '../api.js': { api }, '../ui.jsx': { Icon: 'Icon' }, '../FilterControls.jsx': { FilterSelect: 'FilterSelect' },
    './QuotaEditors.jsx': { MemberEditor: 'MemberEditor' }, './quota-model.js': model,
  } })
  const settleMembers = async () => { await new Promise(resolve => setTimeout(resolve, 280)); await members.flush() }
  members.render(); await settleMembers()
  members.act(() => members.nodes(node => node.type === 'input')[0].props.onChange({ target: { value: 'alice' } }))
  await settleMembers()
  members.act(() => members.nodes(node => node.type === 'button' && node.props.className === 'admin-text-action')[0].props.onClick())
  const editing = members.nodes(node => node.type === 'MemberEditor')[0].props.member
  const before = calls.length
  member = { ...member, assignment: { ...member.assignment, revision: 9 },
    quota: { ...member.quota, limit: 1000000, exceeded: false } }
  page.act(() => page.nodes(node => node.type === 'header')[0].props.children[1].props.onClick())
  await page.flush()
  assert.equal(memberProps().config.revision, config.revision)
  members.render(memberProps()); await settleMembers()
  assert.equal(calls.length, before + 1, 'refresh must reload assignments independently of catalog edits')
  assert.equal(calls.at(-1).q, 'alice')
  assert.equal(members.nodes(node => node.type === 'input')[0].props.value, 'alice')
  assert.equal(members.nodes(node => node.props.className === 'qm-status ')[0].props.children, '\u53ef\u4f7f\u7528')
  assert.equal(members.nodes(node => node.type === 'MemberEditor')[0].props.member, editing,
    'an open editor must retain its draft snapshot and original conflict revision')
  members.unmount(); page.unmount()
})
