<script setup>
import { ref, watch } from 'vue'
import { getConsult, runConsult } from '../api.js'

const props = defineProps({ eventId: String, enabled: Boolean, busy: Boolean })
const run = ref(null)
const state = ref('idle')  // idle | loading | error
const error = ref('')

const statusText = {
  ok: '会诊收敛', not_converged: '未收敛：先做现场检查', needs_info: '信息不足：请先补充',
  needs_safety_review: '需安全专工人工审核', error: '会诊失败',
}
const pct = v => `${Math.round((v || 0) * 100)}%`

watch(() => props.eventId, async id => {
  run.value = null; state.value = 'idle'; error.value = ''
  if (!id) return
  try { run.value = await getConsult(id) } catch { /* 没有会诊记录 */ }
}, { immediate: true })

async function consult() {
  state.value = 'loading'; error.value = ''
  try {
    const out = await runConsult(props.eventId)
    if (out.status === 'disabled' || out.status === 'unavailable') { error.value = out.note; state.value = 'error'; return }
    run.value = out; state.value = 'idle'
  } catch (e) { error.value = e.message; state.value = 'error' }
}
</script>

<template>
  <section class="fp-section agent consult" aria-label="多专业会诊">
    <h3>多专业会诊（原因、责任专业、安全措施、派工）</h3>
    <p v-if="state === 'loading'" class="agent-loading">接单员整理信息，机务 / 电气 / 热控专家独立诊断，有分歧时交叉质询…</p>
    <p v-else-if="state === 'error'" class="message error">会诊失败：{{ error }}</p>
    <template v-if="run && state !== 'loading'">
      <div class="team-block" :class="{ challenged: run.status !== 'ok' }">
        <b>{{ statusText[run.status] || run.status }}</b>
        <span v-if="run.intake?.disciplines?.length">召集：{{ run.intake.disciplines.join('、') }}（{{ run.intake.difficulty === 'simple' ? '简单' : '复杂' }}）</span>
      </div>
      <template v-if="run.status === 'needs_info'">
        <p>接单员认为信息不足，没有往下猜。请现场补充：</p>
        <ol class="consult-list"><li v-for="q in run.intake.missing_questions" :key="q">{{ q }}</li></ol>
      </template>
      <template v-else-if="run.conclusion">
        <h4>原因排序</h4>
        <ol class="consult-list">
          <li v-for="h in run.conclusion.ranked.slice(0, 3)" :key="h.discipline + h.cause">
            <b>{{ h.cause_name }}</b> <span class="fine">{{ h.discipline }} · 把握 {{ pct(h.confidence) }} · 排序分 {{ h.score }}</span>
            <span v-if="h.speculative" class="tag-warn">推测</span>
            <div v-if="h.score_reasons?.length" class="fine">{{ h.score_reasons.join('；') }}</div>
            <div v-for="e in h.evidence.slice(0, 2)" :key="e.tool + e.fact" class="fine">依据（{{ e.tool }}）：{{ e.fact }}</div>
          </li>
        </ol>
        <p v-if="run.conclusion.responsible">责任专业：<b>{{ run.conclusion.responsible }}</b></p>
        <template v-if="run.conclusion.field_checks?.length">
          <p>未能收敛，建议按顺序现场检查：</p>
          <ol class="consult-list"><li v-for="c in run.conclusion.field_checks" :key="c">{{ c }}</li></ol>
        </template>
        <details v-if="run.experts?.length">
          <summary>各专家独立诊断<template v-if="run.rebuttals?.length">与质询意见（{{ run.rebuttals.length }} 条）</template></summary>
          <ul class="consult-list">
            <li v-for="e in run.experts" :key="e.discipline">
              {{ e.discipline }}专家：{{ { mine: '本专业问题', not_mine: '不是本专业问题', uncertain: '不能确定' }[e.verdict] }}
              <span class="fine">{{ e.reason }}</span>
            </li>
            <li v-for="r in run.rebuttals" :key="r.by + r.target_cause + r.stance" class="fine">
              质询：{{ r.by }}专家{{ r.stance === 'oppose' ? '反驳' : '支持' }} {{ r.target_cause }}——{{ r.reason }}{{ r.evidence.length ? '' : '（无证据，不计入）' }}
            </li>
          </ul>
        </details>
      </template>
      <template v-if="run.safety">
        <h4>安全措施<span v-if="run.safety.needs_safety_engineer" class="tag-warn">需安全专工审核</span></h4>
        <p class="fine">作业类型：{{ run.safety.work_types.map(w => w.name).join('、') || '未判断出' }}</p>
        <ul class="consult-list checklist">
          <li v-for="m in run.safety.checklist" :key="m.code">{{ m.text }}</li>
        </ul>
        <p v-if="run.safety.veto" class="message warning">安全审核员否决：{{ run.safety.veto_reason }}</p>
      </template>
      <template v-if="run.dispatch">
        <h4>派工建议</h4>
        <p v-if="run.dispatch.primary">首选 <b>{{ run.dispatch.primary.name }}</b> <span class="fine">{{ run.dispatch.primary.reason }}</span></p>
        <p v-for="b in run.dispatch.backup" :key="b.user_id" class="fine">备选 {{ b.name }}：{{ b.reason }}</p>
        <p v-if="run.dispatch.estimated_hours" class="fine">相似案例消缺用时中位数约 {{ run.dispatch.estimated_hours }} 小时。{{ run.dispatch.note }}</p>
        <p v-else-if="!run.dispatch.primary" class="fine">{{ run.dispatch.note }}</p>
      </template>
      <p class="fine">{{ run.tool_calls }} 次工具调用，{{ (run.duration_ms / 1000).toFixed(1) }} 秒，{{ run.usage?.input_tokens + run.usage?.output_tokens }} token。只是建议，最终由值长确认；安全措施是本项目自编的简化规则，不是操作规程。</p>
      <button class="text-button" @click="consult" :disabled="busy">重新会诊</button>
    </template>
    <template v-else-if="state !== 'loading'">
      <p class="fine">像专业会诊一样分析这条缺陷：接单员判断信息是否足够、需要哪些专业；机务 / 电气 / 热控专家互不可见地独立诊断，有分歧时交叉质询；按证据强度给出原因排序和责任专业，安全审核员判断作业类型并生成安全措施，再按技能、班次和在手任务推荐检修人员。</p>
      <button @click="consult" :disabled="!enabled || busy">多专业会诊</button>
      <p v-if="!enabled" class="fine">配置大模型后可用。</p>
    </template>
  </section>
</template>
