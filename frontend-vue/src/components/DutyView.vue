<script setup>
import { computed, onMounted, ref } from 'vue'
import EmergencyRecipients from './EmergencyRecipients.vue'
import { confirmEmergency, fetchDispatchOverview, fetchShiftLatest, runDispatchFocus, runShiftReview } from '../api.js'

const props = defineProps({ reviewer: String, llm: Object })
const emit = defineEmits(['update:reviewer', 'open', 'decided'])
const reviewerName = computed({ get: () => props.reviewer, set: v => emit('update:reviewer', v) })

const data = ref(null)
const busy = ref('')
const error = ref('')
const notice = ref('')
const comments = ref({})
const supplements = ref({})
const batchLimit = ref(6)
const reviewable = computed(() => (props.llm?.enabled ? data.value?.todo : data.value?.offline_todo) || 0)
const batch = ref(null)
const shift = ref(null)
const shiftLimit = ref(20)
const typeOrder = { repeated: 0, duplicate: 1, escalate: 2, watch: 3 }
const shiftFindings = computed(() => [...(shift.value?.findings || [])].sort((a, b) => typeOrder[a.type] - typeOrder[b.type]))

const formatTime = v => v ? new Date(v).toLocaleString('zh-CN', { hour12: false }) : ''
const who = p => `${p.role || ''}${p.name && p.name !== p.user_id ? ' ' + p.name : ''}`.trim() || p.user_id
const people = list => list.map(who).join('、')

async function run(name, fn) {
  busy.value = name
  error.value = ''
  try { await fn() } catch (e) { error.value = e.message } finally { busy.value = '' }
}
const refresh = () => run('refresh', async () => {
  data.value = await fetchDispatchOverview()
  shift.value = await fetchShiftLatest().catch(() => null)
})
const reviewShift = () => run('shift', async () => {
  notice.value = ''
  shift.value = await runShiftReview(Math.max(2, Math.min(60, Math.round(Number(shiftLimit.value) || 20))))
  notice.value = `值班长分析了最近 ${shift.value.event_ids.length} 条工单，提出 ${shift.value.findings.length} 条发现。`
})

const decide = (s, confirmed) => run(`decide-${s.event_id}`, async () => {
  notice.value = ''
  const out = await confirmEmergency(s.event_id, { confirmed, run_id: s.run_id, reviewer: reviewerName.value.trim() || '值班人员',
                                                   additional_user_ids: confirmed ? supplements.value[s.run_id] || [] : [],
                                                   comment: (comments.value[s.event_id] || '').trim() })
  emit('decided', s.event_id, out)
  notice.value = confirmed
    ? `已确认“${s.title}”为紧急，站内补发 ${out.delivery?.new_ids.length || 0} 人，已预警人员不重复发送。`
    : `已解除“${s.title}”的站内预警，保留常规审核结果。`
  data.value = await fetchDispatchOverview()
})

async function batchDispatch() {
  const total = Math.max(1, Math.min(Math.round(Number(batchLimit.value) || 1), reviewable.value))
  batch.value = { done: 0, total, stop: false, missed: 0, extra: 0 }
  notice.value = ''
  await run('batch', async () => {
    // 每次最多 2 条，逐批请求，便于显示进度和随时停止
    while (!batch.value.stop && batch.value.done < total) {
      const out = await runDispatchFocus(Math.min(2, total - batch.value.done))
      batch.value.done += out.reviewed.length
      batch.value.missed += out.reviewed.reduce((n, r) => n + r.missed, 0)
      batch.value.extra += out.reviewed.reduce((n, r) => n + r.extra, 0)
      if (!out.reviewed.length || !out.remaining) break
    }
    notice.value = `已审核 ${batch.value.done} 条工单：发现可能漏推 ${batch.value.missed} 人次、可能多推 ${batch.value.extra} 人次。`
    data.value = await fetchDispatchOverview()
  })
  batch.value = null
}
onMounted(refresh)
</script>

<template>
  <div class="learn duty">
    <div class="learn-bar">
      <label>值班人员<input v-model="reviewerName" maxlength="200" aria-label="值班人员" /></label>
      <div class="row-buttons tight"><button class="text-button" @click="refresh" :disabled="!!busy">刷新</button></div>
    </div>
    <div v-if="error" class="message error" role="alert">{{ error }}</div>
    <div v-if="notice" class="message success" role="status">{{ notice }}</div>

    <section class="learn-section" aria-labelledby="s-title">
      <header>
        <h2 id="s-title">待确认的疑似紧急<span v-if="data?.suspected.length" class="count-badge">{{ data.suspected.length }}</span></h2>
        <p>疑似紧急先发站内预警。请核对原文和名单，勾选漏推专工后确认。已预警人员不重复发送。</p>
      </header>
      <p v-if="data && !data.suspected.length" class="empty-line">现在没有待确认的疑似紧急。</p>
      <article v-for="s in data?.suspected || []" :key="s.event_id" class="duty-card warning-card" :aria-label="`疑似紧急 ${s.title}`">
        <div class="duty-head">
          <button class="link-title" @click="emit('open', s.event_id)">{{ s.title }}</button>
          <span class="fine">{{ s.event_id }} · {{ s.unit_no || '机组未填' }} · {{ formatTime(s.created_at) }}</span>
        </div>
        <ul class="level-line">
          <li>填报等级 <b>{{ s.filed_level }}</b></li>
          <li>等级复核 <b>{{ s.review_level || s.level }}</b></li>
          <li>紧急程度智能体 <b class="hot">{{ s.urgency_level || '—' }}</b></li>
        </ul>
        <p v-if="s.duty_evidence">原文中有多项风险同时出现，请核实“{{ s.duty_evidence }}”。</p>
        <p v-if="s.urgency_span && s.urgency_span !== s.duty_evidence">原文依据：“{{ s.urgency_span }}”</p>
        <p v-if="s.urgency_reason" class="fine">{{ s.urgency_reason }}</p>
        <p v-if="s.local_priority_suggestion">本地判级建议紧急，原文依据：“{{ s.local_priority_suggestion.evidence }}”</p>
        <p v-for="r in s.by_roles" :key="r.span" class="fine">岗位代理上报：{{ r.level }}，原文“{{ r.span }}”</p>
        <p v-for="f in s.by_states || []" :key="f.object + f.span" class="fine">工单理解判为失效：{{ f.object }}，原文“{{ f.span }}”</p>
        <EmergencyRecipients :alert="s" v-model="supplements[s.run_id]" />
        <div class="row-buttons tight">
          <input v-model="comments[s.event_id]" class="comment" maxlength="200" placeholder="说明（可选）" :aria-label="`说明 ${s.event_id}`" />
          <button class="primary" @click="decide(s, true)" :disabled="!!busy">确认为紧急</button>
          <button @click="decide(s, false)" :disabled="!!busy">不是紧急</button>
        </div>
      </article>
    </section>

    <section class="learn-section" aria-labelledby="h-title">
      <header>
        <h2 id="h-title">值班长报告</h2>
        <p>把一个班次的工单放在一起看：同一机组的同一设备接连出问题、重复录入、结合上下文应升级的工单。只是建议，不会自动改等级或推送。</p>
      </header>
      <div class="row-buttons tight batch-row">
        <label>分析最近<input v-model="shiftLimit" type="number" min="2" max="60" aria-label="分析最近工单条数" />条工单</label>
        <button class="primary" @click="reviewShift" :disabled="!!busy || !llm?.enabled">{{ busy === 'shift' ? '值班长分析中…' : '值班长分析' }}</button>
      </div>
      <template v-if="shift">
        <p class="fine">{{ formatTime(shift.created_at) }} · {{ shift.event_ids.length }} 条工单 · {{ (shift.duration_ms / 1000).toFixed(1) }} 秒<template v-if="shift.summary"> · {{ shift.summary }}</template></p>
        <p v-if="!shiftFindings.length" class="empty-line">这个班次没有发现需要提醒的关联。</p>
        <article v-for="f in shiftFindings" :key="f.type + f.event_ids.join()" class="duty-card" :class="{ 'warning-card': f.type !== 'watch' }">
          <div class="duty-head"><b>{{ f.type_label }}</b><span class="fine">{{ f.unit_no }}</span></div>
          <p>{{ f.summary }}</p>
          <p>建议：{{ f.suggestion }}</p>
          <p class="fine">涉及：<template v-for="(e, i) in f.event_ids" :key="e">{{ i ? '、' : '' }}<button class="link-title" @click="emit('open', e)">{{ e }}</button></template></p>
        </article>
      </template>
    </section>

    <section class="learn-section" aria-labelledby="b-title">
      <header>
        <h2 id="b-title">工单审核</h2>
        <p>每张工单由一个智能体核对风险与所有在册岗位，对照候选名单找出漏推和多推。</p>
      </header>
      <div v-if="data" class="readouts">
        <div><strong>{{ data.todo }}</strong><span>有人被标为重点审核、尚未审核的工单</span></div>
        <div><strong>{{ data.dispatched }}</strong><span>已审核的工单</span></div>
      </div>
      <div class="row-buttons tight batch-row">
        <label>本次调查<input v-model="batchLimit" type="number" min="1" max="30" aria-label="本次调查条数" />条</label>
        <span v-if="!llm?.enabled && reviewable" class="fine">离线可核实 {{ reviewable }} 条无缺陷标记与风险线索冲突的工单。</span>
        <button class="primary" @click="batchDispatch" :disabled="!!busy || !reviewable">
          {{ batch ? `正在调查 ${batch.done} / ${batch.total}…` : '批量审核工单' }}
        </button>
        <button v-if="batch" class="text-button" @click="batch.stop = true">本批完成后停止</button>
      </div>
      <p v-if="!llm?.enabled" class="fine">其他工单需配置大模型后才能批量审核。</p>
    </section>

    <section class="learn-section" aria-labelledby="f-title">
      <header><h2 id="f-title">最近的调查发现</h2><p>工单审核与原候选名单不一致的地方，点工单标题到工作台查看详情和证据。</p></header>
      <p v-if="data && !data.findings.length" class="empty-line">还没有发现漏推或多推。</p>
      <table v-else-if="data" class="duty-table">
        <thead><tr><th>工单</th><th>等级</th><th>可能漏推</th><th>可能多推</th><th>时间</th></tr></thead>
        <tbody>
          <tr v-for="f in data.findings" :key="f.event_id">
            <td><button class="link-title" @click="emit('open', f.event_id)">{{ f.title }}</button></td>
            <td>{{ f.level }}</td>
            <td class="missed-cell">{{ people(f.missed) || '—' }}</td>
            <td>{{ people(f.extra) || '—' }}</td>
            <td class="fine">{{ formatTime(f.created_at) }}</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section class="learn-section" aria-labelledby="p-title">
      <header><h2 id="p-title">紧急快速通道记录</h2><p>等级为紧急时，按推送规程立即推送本机组各专业。</p></header>
      <p v-if="data && !data.fast_path.length" class="empty-line">还没有走过快速通道的工单。</p>
      <ul class="duty-list">
        <li v-for="f in data?.fast_path || []" :key="f.event_id">
          <button class="link-title" @click="emit('open', f.event_id)">{{ f.title }}</button>
          <span>通知 {{ people(f.people) }}</span>
          <span class="fine">{{ f.source === 'duty_confirmed' ? '值班人员确认' : '等级复核判为紧急' }} · {{ formatTime(f.created_at) }}</span>
        </li>
      </ul>
      <template v-if="data?.decided.length">
        <h3 class="sub-title">已处理的疑似紧急</h3>
        <ul class="duty-list">
          <li v-for="d in data.decided" :key="d.event_id">
            <button class="link-title" @click="emit('open', d.event_id)">{{ d.title }}</button>
            <span>{{ d.status === 'confirmed' ? '确认为紧急' : '判定不紧急' }}，{{ d.reviewer }}<template v-if="d.comment">：{{ d.comment }}</template></span>
            <span class="fine">{{ formatTime(d.created_at) }}</span>
          </li>
        </ul>
      </template>
    </section>
  </div>
</template>
