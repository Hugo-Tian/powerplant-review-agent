<script setup>
import { computed } from 'vue'
import LiveConsole from './LiveConsole.vue'
import samples from '../../../data/synthetic/thermal_routes.json'

const props = defineProps(['orders','summaries','current','review','busy','profiles','mode','online','activity'])
defineEmits(['select','create'])
const lanes = { green: '绿道', yellow: '黄道', red: '红道' }
const cases = computed(() => samples.map(sample => {
  const row = props.orders.find(({order:o}) =>
    o.title === sample.title && o.content === sample.content && o.unit_no === sample.unit &&
    (o.level || '') === sample.level && o.defect_status === sample.defect_status)
  const info = props.summaries[row?.order.event_id]
  const lane = info?.escalated_from || info?.lane
  return { sample, row, lane, upgraded: info?.escalated_from === 'yellow' }
}))
const route = computed(() => props.review?.orchestration)
const agents = computed(() => (route.value?.agents_invoked || []).map(id => {
  if (id === 'safety_veto') return '独立校验'
  if (id.startsWith('single:')) return '单主审'
  return id.replace('specialist:', '').replace(/专工$/, '')
}))
const recipients = computed(() => (props.review?.people || [])
  .filter(p => ['must','reference'].includes(p.decision))
  .map(p => [p.decision_label, p.name || props.profiles[p.user_id]?.name || p.user_id, p.role].join(' · ')))
const added = computed(() => {
  const delivery = props.review?.delivery
  return (delivery?.recipient_ids || []).filter(id => !delivery.first_ids?.includes(id))
    .map(id => props.profiles[id]?.name || id)
})
</script>
<template>
  <LiveConsole v-if="mode === 'live'" v-bind="props" :cases="cases" :recipients="recipients" :added="added"
    @select="$emit('select', $event)" @create="$emit('create', $event)" />
  <section v-else class="routes" aria-label="火电入口分级">
    <header>
      <strong>入口分级 <span>／ 火电 · 合成工单</span></strong>
      <span>{{ online ? '在线审核 · 保存将调用模型' : mode === 'replay' ? '真实审核记录回放 · 当前离线' : '离线 · 模型未连接' }}</span>
    </header>
    <div class="choices">
      <button v-for="({ sample, row, lane, upgraded }, i) in cases" :key="sample.title"
        :class="lane" :aria-pressed="!!row && current === row.order.event_id" :disabled="busy"
        @click="row ? $emit('select', row) : $emit('create', sample)">
        <span class="index">0{{ i + 1 }}</span>
        <span class="subject">{{ sample.label }}<small>{{ sample.level ? '填报' + sample.level : '填报无缺陷' }} · {{ row ? '查看依据' : '点击填单' }}</small></span>
        <b>{{ lanes[lane] || (row ? '待派审' : '待录入') }}{{ upgraded ? ' → 红道' : '' }}</b>
      </button>
    </div>
    <div v-if="current" class="evidence" aria-live="polite">
      <div><b>工单原文</b>{{ orders.find(r => r.order.event_id === current)?.order.content }}</div>
      <div v-if="route?.lane_reasons?.length"><b>入口依据</b>{{ route.lane_reasons.join(' · ') }}</div>
      <div v-if="route"><b>整单复核</b>{{ agents.join(' · ') || (route.lane === 'green' ? '沿用规则，不追加智能体' : '暂无智能体记录') }}
        <span v-if="review.usage?.calls != null">整单模型 {{ review.usage.calls }} 次</span>
        <span v-if="review.tool_calls != null">工具 {{ review.tool_calls }} 次</span>
        <span v-if="review.delivery?.first_ids?.length">首批预警 {{ review.delivery.first_ids.length }} 人</span>
        <span v-if="added.length">补发 {{ added.length }} 人 · {{ added.join('、') }}</span>
      </div>
      <div v-if="route && review.suspected_emergency?.status === 'pending'"><b>当前状态</b>疑似紧急，已先行站内预警，等待值班人员核对。</div>
      <div v-else-if="route && review.suspected_emergency?.status === 'confirmed'"><b>当前状态</b>值班已确认紧急，站内通知共 {{ review.delivery?.recipient_ids?.length }} 人。</div>
      <div v-else-if="route && recipients.length"><b>推送建议</b>{{ recipients.join('　／　') }}</div>
      <div v-else-if="route?.lane === 'green' && review.status === 'ok' && review.push_count === 0"><b>推送建议</b>保留记录，无需推送。</div>
    </div>
    <p v-else>点击样例核对原文，保存后由系统判定通道。入口颜色表示复核方式，与工单优先级分开显示。</p>
  </section>
</template>
<style scoped>
.routes { padding: 15px 18px; background: white; border: 1px solid var(--line); border-radius: 8px; margin-bottom: 14px; color: #183949; }
header { display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:5px; margin-bottom:12px; }
header strong { font-size:19px; }
header span, small, p { font-size:13px; color:#486373; font-weight:500; }
.choices { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; }
.choices button { --tone:#456270; --shade:#f3f7f9; display:flex; align-items:center; justify-content:flex-start; flex-wrap:wrap; gap:10px; padding:11px 14px; border:1px solid #c7d5db; border-left:5px solid var(--tone); border-radius:5px; background:#fff; text-align:left; color:#16313f; }
.choices .green { --tone:#007052; --shade:#edf9f3; }
.choices .yellow { --tone:#905500; --shade:#fff7db; }
.choices .red { --tone:#b12532; --shade:#fff1f1; }
.choices button:hover, .choices button[aria-pressed=true] { background:var(--shade); border-color:var(--tone); box-shadow:inset 0 0 0 1px var(--tone); }
.choices b, .index { font-size:19px; color:var(--tone); }
.choices b { margin-left:auto; }
.subject { font-size:16px; font-weight:700; }
small { display:block; margin-top:3px; }
.evidence { font-size:15px; line-height:1.8; margin-top:12px; overflow-wrap:anywhere; }
.evidence b { color:#496575; margin-right:14px; white-space:nowrap; }
.evidence span { display:inline-block; margin-left:16px; color:#005a70; font-weight:650; }
@media (max-width:1000px) { .choices { grid-template-columns:1fr; gap:6px; } .choices button {padding:6px;} small {display:inline; margin-left:10px;} }
</style>
