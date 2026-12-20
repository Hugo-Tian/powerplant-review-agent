import { test, expect } from '@playwright/test'

test('priority form separates normal records and auto-dispatches across all rostered roles', async ({ page, request }) => {
  await page.goto('/')
  // 验证首次进入即自动注册全部 8 位多机组专工，无需手动逐个点选
  await expect.poll(async () => (await (await request.get('/users')).json()).map(u => u.user_id))
    .toEqual(expect.arrayContaining([
      'synthetic-boiler', 'synthetic-electric', 'synthetic-instrument', 'synthetic-turbine',
      'synthetic-boiler-34', 'synthetic-electric-34', 'synthetic-instrument-34', 'synthetic-turbine-34',
    ]))

  await page.getByRole('button', { name: '新建工单并自动派审' }).first().click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByLabel('填报优先级')).toContainText('普通')
  await expect(dialog.getByLabel('填报优先级')).toContainText('高')
  await expect(dialog.getByLabel('填报优先级')).not.toContainText('一般')
  await dialog.getByLabel('缺陷判断').selectOption('absent')
  await expect(dialog.getByLabel('填报优先级')).toBeDisabled()
  await dialog.getByLabel('工单标题').fill('新版正常记录验证')
  await dialog.getByLabel('工单正文').fill('汽轮机巡检运行正常，未发现异常。')
  await dialog.getByRole('button', { name: '保存并自动派审' }).click()

  // 一键全自动完成：全岗位预测 + 绿灯免调派审，无需手动滚动点击
  await expect(page.getByRole('status')).toContainText('完成自动派审')
  await page.getByRole('searchbox', { name: '搜索工单' }).fill('新版正常记录验证')
  const row = page.getByRole('row').filter({ hasText: '新版正常记录验证' })
  await expect(row).toHaveCount(1)
  await expect(row.getByText('无需推送（0 人）')).toBeVisible()
  await expect(row.getByText('绿灯 · 规则免调')).toBeVisible()

  // 切换到专工收件箱：验证隐藏了值班调度面板
  await page.getByRole('button', { name: '专工收件箱' }).click()
  await expect(page.getByRole('region', { name: '这条工单推给谁' })).toHaveCount(0)
})
