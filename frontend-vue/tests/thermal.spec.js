import { test, expect } from '@playwright/test'

test('火电入口按原始填报建单，未派审不预置颜色', async ({ page }) => {
  await page.goto('/?thermal=live')
  const desk = page.getByRole('region', {name:'火电入口分级'})
  await expect(desk).toBeVisible()
  await expect(desk.getByText('待录入')).toHaveCount(3)
  for (const [label, level] of [['励磁双通道故障','普通'], ['汽轮机轴振偏高','高'], ['汽轮机日常巡检','']]) {
    await desk.getByRole('button', {name:new RegExp(label)}).click()
    const dialog = page.getByRole('dialog')
    await expect(dialog.getByLabel('填报优先级')).toHaveValue(level)
    await expect(dialog.getByLabel('工单正文')).toHaveValue(/虚构演示/)
    await dialog.getByRole('button', {name:level ? '取消':'保存并自动派审'}).click()
  }
  await expect(desk.getByText('绿道',{exact:true})).toBeVisible()
  await expect(desk.getByText('待录入')).toHaveCount(2)
  await expect(desk).toContainText('明确无缺陷')
  await expect(desk).toContainText('整单模型 0 次')
  await page.reload()
  await expect(desk).toContainText('明确无缺陷')
  await page.goto('/')
  await expect(desk).toHaveCount(0)
})

test('审核流缺少最终结果时，连接中断不重复发起派审', async ({page}) => {
  await page.route('**/multi-agent-review?stream=true', route => route.fulfill({
    status: 200, contentType: 'application/x-ndjson', body:'{"kind":"lane","lane":"green","reasons":["模拟"]}\\n'
  }))
  let count = 0
  page.on('request', r => { if(r.url().includes('multi-agent-review?stream=true')) count++ })
  await page.goto('/?thermal=live')
  await page.getByRole('button',{name:'新建工单并自动派审'}).first().click()
  const dialog=page.getByRole('dialog')
  await dialog.getByLabel('缺陷判断').selectOption('absent')
  await dialog.getByLabel('工单标题').fill('模拟流中断验证')
  await dialog.getByLabel('工单正文').fill('汽轮机运行正常，无缺陷。')
  await dialog.getByRole('button',{name:'保存并自动派审'}).click()
  await expect(page.getByRole('alert').first()).toContainText('审核连接中断')
  expect(count).toBe(1)
})
