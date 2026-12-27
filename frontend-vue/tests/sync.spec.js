import { test, expect } from '@playwright/test'

const order = { event_id: 'sync-ui', title: '模拟机组同步验证', content: '励磁双通道故障。', level: '普通', unit_no: '#1' }

async function setup(page, request, early = false) {
  const profile = { user_id: 'sync-test', role: '电气专工', responsible_units: ['#1'] }
  expect((await request.post('/predict', { data: { order, profile } })).ok()).toBeTruthy()
  const orders = await (await request.get('/orders?user_id=sync-test')).json()
  await page.route('**/api/orders?*', route => route.fulfill({ json: orders }))
  let status = 'pending'
  function review() {
    const confirmed = status === 'confirmed'
    const people = [
      { user_id: 'synthetic-electric', role: '电气专工', decision: 'must' },
      { user_id: 'synthetic-boiler', role: '锅炉专工', decision: confirmed ? 'must' : null, pending_emergency: status === 'pending' },
      { user_id: 'synthetic-electric-34', role: '电气专工', decision: 'none' },
    ].map(p => ({ ...p, should_push: p.decision === 'must' }))
    return { run_id: 'stable', status: 'ok', level: confirmed ? '紧急' : '高', people, roles: {}, steps: [],
      push_count: confirmed ? 2 : 1, suspected_emergency: { status, would_notify: people.slice(0, 2) } }
  }
  await page.route('**/api/dispatch/overview', route => {
    const run = review()
    const delivery = { status, recipient_ids: ['synthetic-electric', 'synthetic-boiler'] }
    return route.fulfill({ json: { emergency_inbox: early ? { [order.event_id]: delivery } : {},
      suspected: early ? [{ ...order, run_id: run.run_id, notified: [{ user_id: 'synthetic-boiler', name: '赵强' }],
        additional_candidates: [{ user_id: 'synthetic-electric-34', name: '补发对象', role: '电气专工' }] }] : [], order_dispatches: {
      [order.event_id]: { level: run.level, run_id: run.run_id, push_count: run.push_count,
        recipients: run.people, pending_emergency: status === 'pending', emergency_status: status },
    } } })
  })
  await page.route('**/api/orders/sync-ui/dispatch-review', route => route.fulfill({ json: review() }))
  await page.goto('/')
  await expect(page.locator('aside').getByText('确认为紧急', { exact: true })).toBeVisible()
  return value => { status = value }
}

for (const status of ['confirmed', 'rejected']) {
  test('refresh updates cached decision after ' + status, async ({ page, request }) => {
    const decideElsewhere = await setup(page, request)
    decideElsewhere(status)
    await page.getByRole('button', { name: '刷新列表' }).click()
    await expect(page.locator('aside').getByText('确认为紧急', { exact: true })).toHaveCount(0)
    await expect(page.locator('tbody .rc-chip')).toHaveCount(status === 'confirmed' ? 2 : 1)
    await expect(page.locator('tbody .level')).toHaveText(status === 'confirmed' ? '紧急' : '高')
  })
}

test('polling removes stale confirmation actions after a decision elsewhere', async ({ page, request }) => {
  await page.clock.install()
  const decideElsewhere = await setup(page, request)
  decideElsewhere('confirmed')
  const updated = page.waitForResponse('**/api/dispatch/overview')
  await page.clock.fastForward(11000)
  await updated
  await expect(page.locator('aside').getByText('确认为紧急', { exact: true })).toHaveCount(0, { timeout: 3000 })
  await expect(page.locator('tbody .level')).toHaveText('紧急')
})

test('legacy pending records without delivery do not count as sent', async ({ page, request }) => {
  await setup(page, request)
  await page.getByRole('button', { name: '专工收件箱' }).click()
  const detail = page.getByLabel('专工工单详情')
  const select = page.getByRole('combobox', { name: '当前岗位' })
  for (const id of ['synthetic-electric-34', 'synthetic-boiler']) {
    await select.selectOption(id)
    await expect(page.getByRole('button', { name: '查看全部记录' })).toBeVisible()
    await expect(detail.getByRole('button', { name: '确认（推得对）' })).toHaveCount(0)
    await expect(detail).not.toContainText(order.title)
  }
  await select.selectOption('synthetic-electric')
  await expect(detail).toContainText(order.title)
  await page.getByRole('searchbox', { name: '搜索工单' }).fill('不存在的标题')
  await expect(detail).not.toContainText(order.title)
})

test('station alert reaches the pending specialist before duty confirmation', async ({ page, request }) => {
  await setup(page, request, true)
  await page.getByRole('button', { name: '专工收件箱' }).click()
  const select = page.getByRole('combobox', { name: '当前岗位' })
  await select.selectOption('synthetic-boiler')
  const detail = page.getByLabel('专工工单详情')
  await expect(detail).toContainText(order.title)
  await expect(detail).toContainText('疑似紧急预警')
  await select.selectOption('synthetic-electric-34')
  await expect(detail).not.toContainText(order.title)
})

test('duty confirmation submits the selected additional specialist and run ID', async ({ page, request }) => {
  await setup(page, request, true)
  await page.route('**/api/orders/sync-ui/emergency-confirm', route => route.fulfill({ json: {} }))
  const banner = page.getByLabel('待值班确认紧急工单')
  await banner.getByText(/补发对象/).click()
  const sent = page.waitForRequest('**/api/orders/sync-ui/emergency-confirm')
  await banner.getByRole('button', { name: '确认为紧急' }).click()
  expect((await sent).postDataJSON()).toMatchObject({
    run_id: 'stable', confirmed: true, additional_user_ids: ['synthetic-electric-34'],
  })
})
