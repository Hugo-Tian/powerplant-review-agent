import { test, expect } from '@playwright/test'

const order = { event_id: 'sync-ui', title: '模拟机组同步验证', content: '励磁双通道故障。', level: '普通', unit_no: '#1' }

async function setup(page, request) {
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
    return route.fulfill({ json: { suspected: [], order_dispatches: {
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

test('pending and excluded recipients have no actionable detail in their inbox', async ({ page, request }) => {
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
