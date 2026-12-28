<script setup>
import { computed, onActivated, onDeactivated, ref } from 'vue'
import { request } from '../api.js'
import EmergencyRecipients from './EmergencyRecipients.vue'
import WindFarm from './WindFarm.vue'

const tabs = ['风电派审台', '专工收件箱', '设备与职责']
const lanes = { green: '绿道', yellow: '黄道', red: '红道' }
const labels = { pending: '待确认', confirmed: '已确认紧急', rejected: '已解除预警' }
const board = ref(null)
const view = ref(tabs[0])
const form = ref({})
const selected = ref('')
const busy = ref(false)
const error = ref('')
const extras = ref([])
const user = ref('')
const reviewer = ref('模拟值班员')
const current = computed(() => board.value?.runs.find(r => r.event_id === selected.value))
const roster = computed(() => board.value?.roster || [])
const state = r => r.suspected_emergency.status
const route = r => r.lane_path.map(l => lanes[l]).join(' → ')
const pendingCount = computed(() => board.value?.runs.filter(r => state(r) === 'pending').length || 0)
const personName = p => p.zone + ' ' + p.role + ' · ' + p.name
const alert = computed(() => {
  const sent = new Set(current.value?.delivery?.recipient_ids)
  return { notified: roster.value.filter(p => sent.has(p.user_id)),
           additional_candidates: roster.value.filter(p => !sent.has(p.user_id)) }
})

function receipt(run, id) {
  if (state(run) !== 'rejected' && run.delivery?.recipient_ids.includes(id)) {
    if (state(run) === 'pending') return '疑似紧急预警'
    return run.delivery.first_ids.includes(id) ? '紧急已确认' : '紧急补发'
  }
  const decision = run.people.find(p => p.user_id === id)?.decision
  return { must: '必推', reference: '参考' }[decision]
}

const inbox = computed(() => board.value.runs.filter(r => receipt(r, user.value)))
function edit(sample) {
  const { unit_no, level, content } = sample
  form.value = { unit_no, level, content }
  selected.value = ''
  extras.value = []
}
function open(run) {
  edit(run.order)
  selected.value = run.event_id
  view.value = tabs[0]
}

let version = 0
let timer
async function refresh() {
  if (busy.value) return
  const seq = ++version
  try {
    const data = await request('/wind')
    if (seq !== version) return
    const first = !board.value
    const last = current.value?.run_id
    board.value = data
    if (first) {
      user.value = data.roster[0].user_id
      if (data.runs.length) open(data.runs[0])
      else edit(data.samples[0])
    } else if (last && last !== current.value?.run_id) {
      extras.value = []
    }
    error.value = ''
  } catch (e) {
    if (seq === version) error.value = e.message
  }
}

onActivated(() => {
  refresh()
  timer = setInterval(() => { if (!document.hidden) refresh() }, 15000)
})
onDeactivated(() => { clearInterval(timer); version++ })

async function save(path, payload) {
  if (busy.value) return
  version++
  busy.value = true
  error.value = ''
  try {
    const run = await request('/wind/reviews' + path, { method: 'POST', body: JSON.stringify(payload) })
    board.value.runs = [run, ...board.value.runs.filter(r => r.event_id !== run.event_id)]
    open(run)
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}
function decide(confirmed) {
  const run = current.value
  save('/' + run.event_id + '/confirm', {
    confirmed, run_id: run.run_id, reviewer: reviewer.value, additional_user_ids: confirmed ? extras.value : [],
  })
}
</script>

<template>
  <div class="shell wind">
    <nav class="rail" aria-label="风场导航">
      <div class="brand">
        <svg viewBox="0 0 40 40" aria-hidden="true">
          <path d="M19 37 20 16 5 24 16 15 18 15 20 1 22 15 35 24 21 17 22 37Z" />
        </svg>
        <span>风电工单<small>青岚风场 · 模拟</small></span>
      </div>
      <slot name="plant" />
      <div class="nav-items">
        <button v-for="tab in tabs" :key="tab" :aria-current="tab === view ? 'page' : null"
                @click="view = tab">{{ tab }}
          <em v-if="tab === tabs[0] && pendingCount" class="nav-badge">{{ pendingCount }}</em>
        </button>
      </div>
      <div class="lamp-box"><p>离线规则演示<small>合成数据 · 仅站内通知</small></p></div>
    </nav>

    <main>
      <header class="topbar">
        <div><h1>{{ view }}</h1><p>青岚风场 · 2 个分区，6 台风机，8 名模拟专工。仅演示规则分流，不调用大模型。</p></div>
        <button @click="refresh" :disabled="busy">刷新风场</button>
      </header>
      <p v-if="error" role="alert" class="message error">{{ error }}</p>
      <p v-if="!board && !error">正在读取风场名册…</p>
      <template v-if="board && view === tabs[0]">
        <div class="wind-title"><h2>选择风机</h2><span>切换风机可对比不同分区的接收人</span></div>
        <WindFarm :units="board.units" :selected="form.unit_no"
                  @select="id => !busy && edit({ ...form, unit_no: id })" />
        <div class="layout">
          <section class="panel">
            <h2>待审工单</h2>
            <div class="samples">
              <button v-for="s in board.samples" :key="s.title" :disabled="busy" @click="edit(s)"
                      :aria-pressed="s.content === form.content && s.unit_no === form.unit_no">{{ s.title }}</button>
            </div>
            <form @submit.prevent="save('', form)">
              <div class="pair">
                <label>风机编号<select v-model="form.unit_no" aria-label="风机编号" :disabled="busy" @change="edit(form)">
                  <option v-for="(zone, id) in board.units" :key="id" :value="id">{{ zone }} · {{ id }}</option>
                </select></label>
                <label>填报等级<select v-model="form.level" :disabled="busy" @change="edit(form)">
                  <option>普通</option><option>高</option><option>紧急</option>
                </select></label>
              </div>
              <label>工单原文<textarea required maxlength="800" rows="4" v-model="form.content"
                aria-label="工单原文" :disabled="busy" @input="selected = ''"></textarea></label>
              <button class="primary submit" :disabled="busy || !form.content.trim()">{{ busy ? '处理中…' : current ? '另存新单并派审' : '保存并派审' }}</button>
            </form>
          </section>
          <section class="panel" aria-label="风电审核结果" aria-live="polite">
            <div class="wind-title"><h2>审核结果</h2><b v-if="current">{{ current.zone }} · {{ current.order.unit_no }}</b></div>
            <template v-if="current">
              <div class="result" :class="current.lane_path.at(-1)">
                <strong>{{ route(current) }}</strong> · {{ labels[state(current)] || current.level }}
                <p>{{ current.reason }}</p>
              </div>
              <p v-if="!Object.keys(current.matches).length" class="warning">缺少风电设备依据，请值班人员核对。</p>
              <p v-for="(terms, role) in current.matches" :key="role"><b>{{ role }}</b>　{{ terms.join('、') }}</p>
              <p v-if="current.evidence.length"><b>原文线索</b>　{{ current.evidence.join('、') }}</p>
              <p v-if="current.experts.length"><b>复核岗位</b>　{{ current.experts.join('、') }}</p>
              <div v-if="state(current) === 'pending'" class="review">
                <EmergencyRecipients :alert="alert" :label="personName" v-model="extras" />
                <label>值班确认人<input v-model.trim="reviewer" maxlength="80" /></label>
                <div class="actions">
                  <button class="primary" :disabled="busy || !reviewer" @click="decide(true)">确认紧急并补发</button>
                  <button :disabled="busy || !reviewer" @click="decide(false)">解除预警</button>
                </div>
              </div>
              <template v-else>
                <p v-if="state(current) === 'confirmed'">首批预警 {{ current.delivery.first_ids.length }} 人，补发 {{ current.delivery.new_ids.length }} 人。</p>
                <p v-if="current.suspected_emergency.reviewer">值班确认人 · {{ current.suspected_emergency.reviewer }}</p>
                <div v-if="current.push_count" class="recipients">
                  <template v-for="p in roster" :key="p.user_id">
                    <p v-if="receipt(current, p.user_id)">{{ personName(p) }}<b>{{ receipt(current, p.user_id) }}</b></p>
                  </template>
                </div>
                <p v-else>{{ current.requires_human ? '暂未匹配接收人，需人工分派。' : '本次无需推送。' }}</p>
              </template>
            </template>
            <div v-else class="preview">
              <h3>{{ board.units[form.unit_no] }} · {{ form.unit_no }} 在册岗位</h3>
              <p v-for="p in roster.filter(p => p.responsible_units.includes(form.unit_no))" :key="p.user_id">
                {{ p.role }} <b>{{ p.name }}</b>
              </p>
              <small>保存并派审后，可核对原文依据、分流路径和实际收件人。</small>
            </div>
          </section>
        </div>
        <section class="panel history">
          <div class="wind-title"><h2>风场派审记录</h2><span>最近 50 单及更早的待确认预警</span></div>
          <p v-if="!board.runs.length">暂无风电记录，选择上方样例开始派审。</p>
          <button v-for="r in board.runs" :key="r.event_id" :disabled="busy" @click="open(r)"
                  :aria-pressed="r.event_id === selected">
            <b>{{ r.order.unit_no }}</b><span>{{ r.order.content }}</span>
            <strong>{{ labels[state(r)] || route(r) }}</strong>
          </button>
        </section>
      </template>
      <section v-else-if="board && view === tabs[1]" class="panel history" aria-label="风电收件列表">
        <label>风电收件岗位<select v-model="user" aria-label="风电收件岗位">
          <option v-for="p in roster" :key="p.user_id" :value="p.user_id">{{ personName(p) }}</option>
        </select></label>
        <p v-if="!inbox.length">当前岗位在最近 50 单及待确认预警中没有收件。</p>
        <button v-for="r in inbox" :key="r.event_id" @click="open(r)">
          <b>{{ r.order.unit_no }}</b><span>{{ r.order.content }}</span><strong>{{ receipt(r, user) }}</strong>
        </button>
      </section>
      <section v-else-if="board" class="panel">
        <h2>风电设备知识库</h2>
        <p>责任区内主责专业必推，另一区同专业参考。疑似紧急时先预警本机组全员和跨区匹配人员，确认时只补发新增对象。</p>
        <div v-for="(terms, role) in board.devices" :key="role" class="discipline">
          <h3>{{ role }}</h3><p>{{ terms.join('、') }}</p>
          <span v-for="p in roster.filter(p => p.role === role)" :key="p.user_id">{{ p.zone }} · {{ p.name }}</span>
        </div>
      </section>
    </main>
  </div>
</template>

<style scoped>
.wind { background:#edf2f2; --accent:#06696b; }
.brand path { fill:#77d9ce; }
.nav-items button[aria-current=page] { border-color:#6bd6ca; }
main { max-width:1560px; margin:0 auto; }
.topbar p, small, .wind-title span { color:#506773; font-size:13px; }
.wind-title, .preview p, .recipients p { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; }
.wind-title { margin-bottom:10px; }
h2 { font-size:17px; }
h3 { font-size:15px; }
.layout { display:grid; grid-template-columns:minmax(320px, 4fr) minmax(0, 5fr); gap:16px; margin:16px 0; }
.panel { padding:18px 20px; background:white; border:1px solid #cbd9da; border-radius:6px; min-width:0; overflow-wrap:anywhere; }
.panel p { margin-top:7px; }
.panel b, .history strong { color:#145e64; }
.samples,.pair { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin:12px 0; }
.samples button { padding:7px 4px; }
button[aria-pressed=true] { background:#e1f4f0; color:#005956; border-color:#36837e; }
label { display:grid; gap:4px; color:#375561; font-size:13px; font-weight:600; }
select, textarea, input { font-size:14px; font-weight:400; color:var(--ink); width:100%; background:white; }
button.primary { background:#076b6b; border-color:#076b6b; }
.submit { width:100%; margin-top:12px; }
.actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
.preview { margin:20px 0; }
.preview small { display:block; margin-top:18px; }
.preview p, .recipients p, .discipline { border-top:1px solid #e1eaea; padding:9px 0; }
.result { background:var(--green-bg); padding:10px 14px; border-left:4px solid var(--green); margin:12px 0; }
.result p { margin-top:2px; }
.result.yellow { background:var(--amber-bg); border-color:var(--amber); }
.result.red { background:#ffefea; border-color:var(--red); }
.review { margin-top:12px; border-top:1px solid var(--line); }
.history label { max-width:370px; margin-bottom:18px; }
.history button { display:grid; width:100%; grid-template-columns:65px minmax(0,1fr) auto; align-items:center;
  text-align:left; gap:12px; padding:12px 8px; border:0; border-top:1px solid var(--line-soft); }
.history button:hover { background:#e8f3f3; }
.history span { font-weight:400; }
.discipline { margin-top:15px; }
.discipline span { margin:8px 16px 0 0; color:#156064; display:inline-block; }
@media (max-width:1040px) {
  .layout { grid-template-columns: minmax(0,1fr); }
  .panel { padding:14px; }
  .history button { grid-template-columns:1fr auto; gap:4px; }
  .history button span { grid-row:2; grid-column:1/-1; }
}
@media (max-width:760px) { .lamp-box { display:none; } .topbar { gap:8px; } }
</style>
