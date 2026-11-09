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
  // 测试服务没有配置大模型：批量按岗位调查、值班长分析不可用
  await expect(page.getByRole('button', { name: '批量按岗位调查' })).toBeDisabled()
  await expect(page.getByRole('heading', { name: '值班长报告' })).toBeVisible()
  await expect(page.getByRole('button', { name: '值班长分析' })).toBeDisabled()
  await page.getByRole('button', { name: '推送工作台' }).click()
  await expect(page.getByRole('heading', { name: '推送工作台', level: 1 })).toBeVisible()
  expect(errors).toEqual([])
})
