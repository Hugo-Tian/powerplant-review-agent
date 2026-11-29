import { test, expect } from '@playwright/test'

test('duty desk opens with empty states when nothing has been investigated', async ({ page }) => {
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto('/')
  await page.getByRole('button', { name: '值班台' }).click()
  await expect(page.getByRole('heading', { name: '值班台', level: 1 })).toBeVisible()
  await expect(page.getByRole('heading', { name: /待确认的疑似紧急/ })).toBeVisible()
  await expect(page.getByText('现在没有待确认的疑似紧急。')).toBeVisible()
  await expect(page.getByText('还没有发现漏推或多推。')).toBeVisible()
  await expect(page.getByText('还没有走过快速通道的工单。')).toBeVisible()
  // 无模型时仍能查看工单审核信息。
  await expect(page.getByRole('button', { name: '批量审核工单' })).toBeDisabled()
  await expect(page.getByRole('heading', { name: '值班长报告' })).toBeVisible()
  await expect(page.getByRole('button', { name: '值班长分析' })).toBeDisabled()
  await page.getByRole('button', { name: '推送工作台' }).click()
  await expect(page.getByRole('heading', { name: '推送工作台', level: 1 })).toBeVisible()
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
  await page.goto('/')
  await page.getByRole('button', { name: order.title }).click()
  const panel = page.getByRole('region', { name: '这条工单推给谁' })
  await expect(panel.getByText('热控专工', { exact: true })).toBeVisible()
  await expect(panel.getByText(run.questions[0])).toBeVisible()
  await panel.locator('summary').filter({ hasText: '工具调用' }).click()
  await expect(panel.getByText(run.steps[0].summary)).toBeVisible()
})
