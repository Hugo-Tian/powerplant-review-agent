<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
const props = defineProps(['cases','orders','profiles','current','activity','review','busy','online','recipients','added','mode','summaries'])
defineEmits(['create','select'])
const lanes = { green: '绿道', yellow: '黄道', red: '红道' }
const tone = { green: '规则处理', yellow: '单主审', red: '多专业联审' }
const selected = computed(() => props.orders.find(row => row.order.event_id === props.current))
const order = computed(() => props.activity?.order || selected.value?.order)
const result = computed(() => props.activity ? props.activity.result : props.review)
const events = computed(() => props.activity?.events || result.value?.review_events || [])
const intake = computed(() => props.activity ? props.activity.intake : result.value?.intake)
const routing = computed(() => events.value.filter(e => ['lane','escalation'].includes(e.kind)).at(-1))
const lane = computed(() => result.value?.orchestration?.lane || routing.value?.lane)
const reasons = computed(() => result.value?.orchestration?.lane_reasons || routing.value?.reasons || [])
const escalated = computed(() => routing.value?.kind === 'escalation' || result.value?.orchestration?.escalated_from === 'yellow')
const time = ms => (ms / 1000).toFixed(1) + ' 秒'
const elapsed = ref(0)
let clock
watch(() => props.activity, value => {
  clearInterval(clock)
  elapsed.value = 0
  if (!value) return
  const start = performance.now()
  clock = setInterval(() => { elapsed.value = performance.now() - start }, 200)
}, { immediate:true })
onUnmounted(() => clearInterval(clock))
const team = computed(() => {
  const roster = new Map()
  for (const e of events.value) {
    if (!e.agent) continue
    if (!roster.has(e.agent)) roster.set(e.agent, { name:e.agent.replace('专家:', '').replace('安全守门员','独立校验').replace('工单审核','单主审'), tools:[] })
    const row = roster.get(e.agent)
    if (e.kind === 'start') row.begin = e.ms
    if (e.kind === 'finish') row.end = e
    if (e.kind === 'tool') row.tools.push(e.label + (e.ok ? '' : '（失败）'))
    if (e.kind === 'model') row.usage = e.usage
  }
  return [...roster.values()]
})
const axis = computed(() => Math.max(1, events.value.at(-1)?.ms || 0, result.value?.duration_ms || 0))
function bar(agent) {
  const start = agent.begin || 0
  const end = agent.end?.ms ?? events.value.at(-1)?.ms ?? start
  return { marginLeft: 100 * start / axis.value + '%', width: 100 * (end - start) / axis.value + '%' }
}
const usage = computed(() => result.value?.usage || team.value.reduce((out,r) => {
  for (const key in out) out[key] += r.usage?.[key] || 0
  return out
}, {calls:0,input_tokens:0,output_tokens:0}))
const tokens = u => u?.input_tokens || u?.output_tokens ? (u.input_tokens + u.output_tokens).toLocaleString('en-US') + ' Token' : ''
const tools = computed(() => result.value?.tool_calls ?? team.value.reduce((n,r)=>n+r.tools.length,0))
const active = item => props.activity ? item.sample.title === order.value.title && item.sample.content === order.value.content : !!item.row && item.row.order.event_id === props.current
const color = item => active(item) && props.activity ? lane.value : item.lane
const alert = computed(() => result.value?.suspected_emergency?.status)
</script>

<template>
  <section class="console" aria-label="火电入口分级">
    <div class="register">
      <h2>火电演示工单 <small>合成数据</small></h2>
      <button v-for="(item,i) in cases" :key="item.sample.title" :disabled="busy"
        :aria-pressed="active(item)" :class="color(item)"
        @click="item.row ? $emit('select',item.row) : $emit('create',item.sample)">
        <span class="idx">0{{ i+1 }}</span>
        <span class="name">{{ item.sample.label }}<small>1 号机组 · {{ item.sample.level ? '填报' + item.sample.level : '无缺陷' }}</small></span>
        <b>{{ lanes[color(item)] || (active(item) && activity ? '初筛中' : item.row ? '待派审' : '待录入') }}{{ item.upgraded ? ' → 红道' : '' }}</b>
      </button>
    </div>
    <div v-if="!order" class="start">
      <h2>入口分级</h2>
      <div class="diagram">
        <strong>工单原文<br>岗位初筛</strong>
        <div class="paths">
          <div v-for="(label,key) in lanes" :key="key" :class="key"><b>{{ label }}路径</b><strong class="path-label">{{ tone[key] }}</strong><span>{{ {green:'明确无缺陷或常规匹配',yellow:'单一专业仍需判断',red:'风险信号、跨专业或信息冲突'}[key] }}</span></div>
        </div>
      </div>
      <p>选择左侧工单，核对原文后保存派审。</p>
    </div>
    <div v-else class="sheet" :class="lane" aria-live="polite">
      <div class="headline">
        <h2>{{ order.title.replace('【模拟】','') }}</h2>
        <strong v-if="activity && !result">本次已用 {{ time(elapsed) }}</strong>
        <strong v-else-if="result?.duration_ms != null">整单复核 {{ time(result.duration_ms) }}</strong>
      </div>
      <p class="original">{{ order.content.replace(/^本条为虚构演示工单。/,'') }}</p>
      <div class="line">
        <b>工单理解</b>
        <div v-if="intake?.status === 'ok'">
          {{ intake.model }} · {{ intake.cached ? '读取缓存' : intake.usage?.calls ? '模型已返回 ' + intake.usage.calls + ' 次' : '模型已返回' }} ·
          {{ tokens(intake.usage) }}　{{ time(intake.duration_ms || 0) }}
          <span v-if="activity">　岗位初筛 {{ activity.completed }} / {{ activity.total }}</span>
        </div>
        <div v-else-if="intake?.status === 'error'" class="warn">模型理解失败，规则回退</div>
        <div v-else>{{ !online ? '模型未启用' : activity && !intake ? '等待模型返回' : '暂无在线理解记录' }}</div>
      </div>
      <div class="line">
        <b>入口分级</b>
        <div v-if="lane"><strong class="route-name">{{ escalated ? '黄道转' : '' }}{{ lanes[lane] }} · {{ tone[lane] }}</strong>{{ reasons.join('，') }}</div>
        <div v-else>{{ activity ? '等待初筛结果' : '暂无入口结论' }}</div>
      </div>
      <div class="line" v-if="team.length">
        <b>审核过程<small v-if="team.length > 1">共用时间轴</small></b>
        <div class="agents">
          <div v-for="agent in team" :key="agent.name" class="reviewer">
            <strong>{{ agent.name }}</strong>
            <span :class="{warn: agent.end && !agent.end.ok}">{{ agent.end ? (agent.end.ok ? '已返回' : '待核对') : activity && !result ? '审核中' : '未完成' }}</span>
            <span class="rail-time" :title="'启动于 ' + time(agent.begin || 0) + (agent.end ? '，结束于 ' + time(agent.end.ms) : '')"><i :style="bar(agent)" :class="{running: !agent.end}"></i></span>
            <span>{{ agent.usage ? '模型 ' + agent.usage.calls + ' 次' : '' }}</span>
            <span>{{ [...new Set(agent.tools)].map(t => agent.tools.filter(v => t === v).length > 1 ? t + ' × ' + agent.tools.filter(v => t === v).length : t).join('、') }}</span>
            <span>{{ agent.end ? time(agent.end.duration_ms) : '' }}</span>
          </div>
        </div>
      </div>
      <div v-if="team.length || result?.usage" class="line">
        <b>整单统计</b>
        <div class="numbers"><span>整单模型 {{ usage.calls }} 次</span><span>工具 {{ tools }} 次</span>
          <span v-if="tokens(usage)" :title="'输入 ' + usage.input_tokens + '，输出 ' + usage.output_tokens">{{ tokens(usage) }}（入 {{ usage.input_tokens.toLocaleString('en-US') }} / 出 {{ usage.output_tokens.toLocaleString('en-US') }}）</span>
          <span v-if="lane === 'green' && !usage.calls">无追加复核</span>
        </div>
      </div>
      <div v-if="result?.people" class="line final">
        <b>推送结果</b>
        <div v-if="alert === 'pending'" class="warn">疑似紧急 · 首批站内预警 {{ result.delivery?.first_ids?.length ?? 0 }} 人，待值班核对</div>
        <div v-else-if="alert === 'confirmed'">已确认紧急 · 站内通知 {{ result.delivery?.recipient_ids?.length }} 人<span v-if="added.length">，补发 {{ added.length }} 人 · {{ added.join('、') }}</span></div>
        <div v-else-if="recipients.length">{{ recipients.join('　／　') }}</div>
        <div v-else>{{ result.status === 'ok' && result.push_count === 0 ? '保留记录，无需推送' : '请核对派审详情' }}</div>
      </div>
      <div v-else-if="result?.status === 'error'" class="warn">审核中断，请查看下方记录。</div>
    </div>
  </section>
</template>
<style scoped>
.console{display:grid;grid-template-columns:minmax(290px,29%) minmax(0,1fr);background:white;color:#163341;border:1px solid #bccdcf;border-radius:5px;margin-bottom:18px;font-size:15px;line-height:1.55;font-variant-numeric:tabular-nums;--tone:#536977}
.green{--tone:#087453}.yellow{--tone:#935700}.red{--tone:#af2532}
.register{border-right:1px solid #ccd7da;background:#f7f9f9}
.console h2{font-size:18px;font-weight:700;margin:0}
.register h2,.register button,.headline,.numbers{display:flex;align-items:center;justify-content:space-between;gap:10px}
.register h2{padding:16px 18px 14px}
.register button{border:0;border-top:1px solid #dce4e6;border-radius:0;background:none;text-align:left;color:inherit;padding:20px 16px;width:100%;min-height:89px;box-shadow:none}
.register button[aria-pressed=true],.register button:hover{background:#e4efee;box-shadow:inset 4px 0 var(--tone)}
.register button:disabled{opacity:1}.register button:focus:not(:focus-visible){outline:none}
.idx{color:#57717b;font:600 21px var(--num)}
.name{font-size:16px;font-weight:650;margin-right:auto}
.console small{display:block;color:#55707d;font-weight:400;font-size:13px;margin-top:3px}
.register b,.route-name,.paths b{color:var(--tone);font-size:16px}
.sheet,.start{padding:18px 24px;min-width:0;overflow-wrap:anywhere}
.headline strong{font-weight:550;font-size:14px;color:#496571}
.original{font-size:17px;line-height:1.75;margin:9px 0 16px}
.line{display:grid;grid-template-columns:86px 1fr;padding:10px 0;border-top:1px solid #e1e8e9;gap:6px}
.line>b{color:#48616e;font-size:14px}
.route-name{margin-right:14px}
.reviewer{display:grid;grid-template-columns:90px 55px minmax(90px,22%) 80px minmax(0,1fr) 62px;align-items:center;gap:7px;padding:6px 0;font-size:14px}
.rail-time{display:block;background:#e6eeef;height:8px;overflow:hidden}
.rail-time i{display:block;height:100%;background:#126f6c;min-width:2px}
.rail-time i.running{background:#ac6a12}
.reviewer+.reviewer{border-top:1px solid #e4ecee}
.reviewer span:last-child{text-align:right}
.numbers{justify-content:start;gap:20px;flex-wrap:wrap;color:#075e64;font-weight:650}
.final{font-weight:650;padding-bottom:2px}
.warn{color:#a13815}
.start p{color:#506776;margin:0}
.diagram{display:flex;align-items:center;gap:64px;margin:20px 0}
.diagram > strong{position:relative;padding:8px 14px 8px 0}
.diagram > strong:after,.paths div:before{content:'';height:1px;width:32px;background:#8da3aa;position:absolute;top:50%;left:100%}
.paths{flex:1}
.paths div{position:relative;padding:15px 0}
.paths div:before{left:-32px}
.paths div:after{content:'';position:absolute;left:-32px;top:0;bottom:0;border-left:1px solid #8da3aa}
.paths div:first-child:after{top:50%}
.paths div:last-child:after{bottom:50%}
.paths b{margin-right:24px;border-left:3px solid var(--tone);padding-left:12px}
.path-label{display:inline-block;min-width:125px}
.paths span{color:#536977}
@media(max-width:1400px){.paths span{display:block;padding-left:15px;font-size:13px}.paths div{padding:7px 0}}
@media(max-width:1230px){.console{grid-template-columns:1fr}.register{display:flex;border:0}.register h2{display:none}.register button{border-right:1px solid #dce4e6;min-height:70px;padding:10px}.sheet{padding:16px}}
@media(max-width:840px){.register{display:block}.register button{min-height:0}.name small{display:inline;margin-left:8px}.line{grid-template-columns:1fr}.reviewer{grid-template-columns:1fr 1fr 1fr}.rail-time{grid-column:1/-1;grid-row:2}.reviewer span:nth-last-child(2){grid-column:span 2}.paths b{display:block}.headline{flex-wrap:wrap}.numbers{gap:10px}.start{padding:14px}}
</style>