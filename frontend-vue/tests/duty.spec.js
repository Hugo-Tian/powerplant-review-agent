import { test, expect } from '@playwright/test'

test('offline duty desk can review no-defect records with risk conflicts', async ({ page }) => {
  await page.route('**/api/dispatch/overview', route => route.fulfill({
    json: { suspected: [], findings: [], decided: [], fast_path: [], order_dispatches: {}, todo: 3, offline_todo: 1 }
  }))
  await page.goto('/')
  await page.getByRole('button', { name: '值班台', exact: true }).click()
  await expect(page.getByRole('button', { name: '批量审核工单' })).toBeEnabled()
})

test('duty decision is tied to the displayed review even after a rerun', async ({ page }) => {
  const alert = { event_id: 'duty-1', run_id: 'alert-7', title: '待确认复核', duty_evidence: '双通道均故障，切至手动方式', would_notify: [], by_roles: [] }
  await page.route('**/api/dispatch/overview', route => route.fulfill({
    json: { suspected: [alert], findings: [], decided: [], fast_path: [], order_dispatches: {}, todo: 0 }
  }))
  await page.route('**/api/orders/duty-1/emergency-confirm', route => route.fulfill({ json: {} }))
  await page.goto('/')
  await page.getByRole('button', { name: '值班台' }).click()
  await expect(page.getByText(/双通道均故障，切至手动方式/)).toBeVisible()
  const sent = page.waitForRequest('**/api/orders/duty-1/emergency-confirm')
  await page.getByRole('button', { name: '确认为紧急' }).click()
  expect((await sent).postDataJSON().run_id).toBe('alert-7')
})

test('duty desk opens with empty states when nothing has been investigated', async ({ page }) => {
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto('/')
  await page.getByRole('button', { name: '值班台', exact: true }).click()
  await expect(page.getByRole('heading', { name: '值班台', level: 1 })).toBeVisible()
  await expect(page.getByRole('heading', { name: /待确认的疑似紧急/ })).toBeVisible()
  await expect(page.getByText('现在没有待确认的疑似紧急。')).toBeVisible()
  await expect(page.getByText('还没有发现漏推或多推。')).toBeVisible()
  await expect(page.getByText('还没有走过快速通道的工单。')).toBeVisible()
  await expect(page.getByRole('button', { name: '批量审核工单' })).toBeDisabled()
  await expect(page.getByRole('heading', { name: '值班长报告' })).toBeVisible()
  await expect(page.getByRole('button', { name: '值班长分析' })).toBeDisabled()
  await page.getByRole('button', { name: '值班调度台' }).click()
  await expect(page.getByRole('heading', { name: '值班调度台', level: 1 })).toBeVisible()
  expect(errors).toEqual([])
})

test('order review displays one tool trace, open questions and the affected roles', async ({ page, request }) => {
  const order = { event_id: 'single-review-ui', title: '轴承温度测点待核实', content: '读数升高，需核对测点。', level: '普通', unit_no: '#1' }
  const profile = { user_id: 'review-ui-test', role: '汽轮机专工', responsible_units: ['#1'] }
  expect((await request.post('/predict', { data: { order, profile } })).ok()).toBeTruthy()
  const orders = await (await request.get('/orders?user_id=review-ui-test')).json()
  await page.route('**/api/orders?*', route => route.fulfill({ json: orders }))
  const run = { engine: 'openjiuwen_order', status: 'partial', level: '普通', filed_level: '普通',
    urgency: { level: '普通', reason: '需要现场核对' },
    roles: { 热控专工: { status: 'incomplete', result: null, error: '测点未确认' } },
    people: [], push_count: 0, missed: [], extra: [], needs_human: [], tool_calls: 1, duration_ms: 140,
    questions: ['就地测量和远端测点读数是否一致？'],
    steps: [{ tool: 'get_order', label: '查看工单', summary: '已核对原始工单与测点', ok: true }] }
  await page.route('**/api/orders/single-review-ui/dispatch-review', route => route.fulfill({ json: run }))
  await page.route('**/api/llm/status', route => route.fulfill({ json: { enabled: true } }))
  await page.goto('/')
  await page.getByRole('button', { name: order.title }).click()
  const panel = page.getByRole('region', { name: '这条工单推给谁' })
  await expect(panel.getByText('热控专工', { exact: true })).toBeVisible()
  await expect(panel.getByText(run.questions[0])).toBeVisible()
  await panel.locator('summary').filter({ hasText: '工具调用' }).click()
  await expect(panel.getByText(run.steps[0].summary)).toBeVisible()
  // 展开评委实验对照区切换模式并重新审核
  await panel.locator('summary').filter({ hasText: '模式对照与手动重审' }).click()
  await page.route('**/api/orders/single-review-ui/multi-agent-review', route => route.fulfill({
    json: { ...run, orchestration: { mode: 'primary_verified', critic_triggered: false } },
  }))
  await panel.getByLabel('审核模式').selectOption('primary_verified')
  const sent = page.waitForRequest('**/api/orders/single-review-ui/multi-agent-review')
  await panel.getByRole('button', { name: '重新审核工单' }).click()
  expect((await sent).postDataJSON()).toEqual({ mode: 'primary_verified' })
  await expect(panel.getByText('模式：主审加独立校验')).toBeVisible()
  const pending = { ...run, run_id: 'older', suspected_emergency: { status: 'pending', would_notify: ['t'] },
    people: [{ user_id: 't', role: '汽轮机专工', pending_emergency: true, relation: 'own_unit' }],
    roles: { 汽轮机专工: { result: { decisions: { own_unit: { decision: 'none' } } } } } }
  await page.route('**/api/orders/single-review-ui/multi-agent-review', route => route.fulfill({ json: { ...run, pending_review: pending } }))
  await panel.getByRole('button', { name: '重新审核工单' }).click()
  await expect(panel.getByText(/本机组 · 待值班确认/)).toBeVisible()
  await page.route('**/api/orders/single-review-ui/emergency-confirm', route => route.fulfill({ json: run }))
  const confirmation = page.waitForRequest('**/api/orders/single-review-ui/emergency-confirm')
  await panel.getByRole('button', { name: '不是紧急' }).click()
  expect((await confirmation).postDataJSON().run_id).toBe('older')
})
