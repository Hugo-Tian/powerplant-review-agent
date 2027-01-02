<script setup>
import { computed, nextTick, onActivated, onDeactivated, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { streamReview } from './liveReview.js'
import ThermalRoutes from './components/ThermalRoutes.vue'
import routeSamples from '../../data/synthetic/thermal_routes.json'
import EmergencyRecipients from './components/EmergencyRecipients.vue'
import {
  confirmEmergency, explainPrediction, fetchDispatchOverview, fetchLlmStatus, fetchOrders,
  fetchProfile, getAgentReview, getDispatch, predict, recordBehavior, registerUser,
  runAgentFocus, runAgentReview, runDispatch, runPush, submitFeedback, updateUser,
} from './api.js'
import ScoreGauge from './components/ScoreGauge.vue'
import LearningView from './components/LearningView.vue'
import DutyView from './components/DutyView.vue'
import ConsultPanel from './components/ConsultPanel.vue'
import { DEMO_TEMPLATES, PLANT_PROFILES, shortUnitRole } from './roster.js'
import sampleRequests from '../../data/synthetic/predict_requests.json'

const modeParam = new URLSearchParams(location.search).get('thermal')
const recording = ['replay', 'live'].includes(modeParam) ? modeParam : null
const profiles = PLANT_PROFILES
const profileMap = Object.fromEntries(profiles.map(p => [p.user_id, p]))
// 方案 B 双视角：dispatch = 值班调度台（默认），inbox = 专工收件箱，duty = 值班台，learn = 学习与评估
const view = ref('dispatch')
const userId = ref(profiles[0].user_id)
const profile = computed(() => profiles.find(p => p.user_id === userId.value))

// 值班调度台（全局整单视角）
const allOrders = ref([])
const dispatchOverview = ref(null)
const dispatchFilter = ref('all') // all | pending_emergency | unreviewed | pushed
const dispatchSearch = ref('')
const dispatchPage = ref(1)
const dispatchSelectedId = ref(recording === 'live' ? sessionStorage.getItem('thermal.review') : null)
if (recording === 'live') watch(dispatchSelectedId, id => {
  if (id) sessionStorage.setItem('thermal.review', id)
  else sessionStorage.removeItem('thermal.review')
})

// 专工收件箱（单专工视角）
const rows = ref([])
const learned = ref(null)
const inboxScope = ref('mine') // mine | all
const search = ref('')
const status = ref('all')
const sorting = ref('score')
const page = ref(1)
const selectedId = ref(null)

const PAGE = 10
const llm = ref(null)
const loading = ref(false)
const busy = ref(false)
const live = recording === 'live'
const activity = ref(null)
const autoStatus = ref('')
function reviewCreated(id) {
  if (!activity.value) return runDispatch(id, 'multi_tiered')
  const active = activity.value
  return streamReview(id, 'multi_tiered', event => {
    active.events.push(event)
    if (event.kind === 'escalation') refreshOverview()
  })
}
const error = ref('')
const notice = ref('')
const progress = ref(null)
const reviewer = ref('值班人员')

const modal = ref(null)
const modalKind = ref('confirm')
const modalError = ref('')
const target = ref(null)
const form = reactive({
  comment: '', score: 0, type: 'personal',
  title: '', content: '', level: '普通', defect_status: 'present', unit: '#1',
  autoDispatch: true,
})

const explanations = reactive({})
const agentRuns = reactive({})
const agentBatch = ref(null)
const agentLimit = ref(10)
const dispatchRuns = reactive({})
const dispatchMode = ref('multi_tiered')
const dispatchModes = {
  multi_tiered: '按风险分层（推荐）',
  single: '单主审',
  primary_verified: '主审加独立校验',
  multi_full: '全量岗位专家',
}
const laneLabels = {
  green: '绿灯 · 规则免调',
  yellow: '黄灯 · 单主审',
  red: '红灯 · 多专家复核',
}
const types = { emergency: '紧急推送', personal: '个性化推送', device_group: '同类设备推送' }
const statuses = { pending: '待确认', confirm: '已确认', correct: '已修改' }
const dimensions = { device_type: '设备类型', behavior: '行为兴趣', role: '岗位职责', manufacturer: '厂家匹配' }
const tagSources = { llm: '大模型', merged: '规则与 TF-IDF', rule: '规则', tfidf: 'TF-IDF' }
const recClass = { push: 'go', no_push: 'stop', needs_human: 'ask' }
const confLabel = { low: '把握低', medium: '把握中等', high: '把握高' }
const reviewLabel = {
  agreed: '复核智能体同意调查结论',
  agreed_after_revision: '退回修改一次后，复核智能体同意',
  challenged: '复核智能体仍有异议，结论已降级为需人工判断',
  skipped: '未经复核',
}
const engineLabel = {
  openjiuwen: '（openJiuwen ReActAgent 驱动）',
  openjiuwen_team: '（openJiuwen 多智能体：理解 → 调查 → 复核）',
}

let rosterReady = false
async function ensureAllProfilesRegistered() {
  if (rosterReady) return
  await Promise.all(profiles.map(async p => {
    const saved = await registerUser(p)
    if (!saved?.name && p.name) {
      await updateUser(p).catch(() => {})
    }
  }))
  rosterReady = true
}
function recipientDisplay(rc) {
  const local = profileMap[rc.user_id]
  return shortUnitRole(
    {
      user_id: rc.user_id,
      name: rc.name || local?.name || '',
      role: rc.role || local?.role || '',
      responsible_units: rc.responsible_units?.length ? rc.responsible_units : (local?.responsible_units || []),
    },
  )
}
async function createSample(tpl) {
  await openModal('create', null)
  applyTemplate(tpl)
}

function showSample(row) {
  dispatchFilter.value = 'all'
  dispatchSearch.value = ''
  selectDispatchOrder(row)
}

function applyTemplate(tpl) {
  form.title = tpl.title
  form.content = tpl.content
  form.defect_status = tpl.defect_status
  form.level = tpl.level
  form.unit = tpl.unit
}

const orderDispatches = computed(() => dispatchOverview.value?.order_dispatches || {})
const suspectedList = computed(() => dispatchOverview.value?.suspected || [])
const supplements = reactive({})
const selectedAlert = computed(() => suspectedList.value.find(s => s.run_id === selectedReview.value?.run_id))
const myAlerts = computed(() => {
  const entries = Object.entries(dispatchOverview.value?.emergency_inbox || {})
  return new Map(entries.filter(([, d]) => d.status !== 'rejected' && d.recipient_ids.includes(userId.value)))
})
const unscoredAlerts = computed(() => {
  const scored = new Set(rows.value.map(r => r.order.event_id))
  return Array.from(myAlerts.value).filter(([id]) => !scored.has(id))
})
function alertLabel(alert) {
  if (alert.status === 'pending') return '疑似紧急预警 · 待值班核对'
  return alert.first_ids?.includes(userId.value) ? '已确认紧急' : '紧急补发'
}

function summaryFor(eventId) {
  const live = dispatchRuns[eventId]
  const activeRun = live?.pending_review ?? live
  if (activeRun?.people) {
    const orch = activeRun.orchestration || {}
    return {
      run_id: activeRun.run_id,
      mode: orch.mode || (activeRun.engine === 'openjiuwen_order' ? 'single' : activeRun.engine),
      lane: orch.lane,
      escalated_from: orch.escalated_from,
      delivery: activeRun.delivery,
      level: activeRun.level,
      filed_level: activeRun.filed_level,
      urgency_level: activeRun.urgency?.level,
      push_count: activeRun.push_count ?? 0,
      needs_human_count: activeRun.needs_human?.length || 0,
      pending_emergency: activeRun.suspected_emergency?.status === 'pending',
      emergency_status: activeRun.suspected_emergency?.status,
      critic_triggered: !!orch.critic_triggered,
      recipients: activeRun.people.map(p => ({
        user_id: p.user_id,
        name: p.name || profileMap[p.user_id]?.name || '',
        role: p.role,
        responsible_units: profileMap[p.user_id]?.responsible_units || [],
        decision: p.decision,
        decision_label: p.decision_label,
        should_push: Boolean(p.push || p.should_push || p.decision === 'must' || p.decision === 'reference'),
        pending_emergency: !!p.pending_emergency,
        by_policy: !!p.by_policy,
      })),
    }
  }
  return orderDispatches.value[eventId] || null
}

function pushedRecipients(eventId) {
  const s = summaryFor(eventId)
  if (!s) return []
  const ids = s.delivery?.status === 'rejected' ? [] : s.delivery?.recipient_ids || []
  return (s.recipients || []).filter(r => r.should_push || r.pending_emergency || ids.includes(r.user_id))
    .map(r => ({ ...r, alert: ids.includes(r.user_id) ? s.delivery.status : null }))
}

function levelOf(row) {
  const s = summaryFor(row.order.event_id)
  return s?.level || row.latest_prediction.display_result || row.latest_prediction.effective_level || row.order.level || '待确认'
}

// ── 值班调度台派生数据 ──
const dispatchSelected = computed(() => allOrders.value.find(r => r.order.event_id === dispatchSelectedId.value))
const dispatchStats = computed(() => {
  const total = allOrders.value.length
  let dispatched = 0
  let pendingEmergency = 0
  let unreviewed = 0
  for (const r of allOrders.value) {
    const s = summaryFor(r.order.event_id)
    if (!s) {
      unreviewed++
    } else {
      dispatched++
      if (s.pending_emergency) pendingEmergency++
    }
  }
  return { total, dispatched, pendingEmergency, unreviewed }
})
const dispatchFiltered = computed(() => {
  const term = dispatchSearch.value.trim().toLowerCase()
  return allOrders.value.filter(r => {
    const s = summaryFor(r.order.event_id)
    if (dispatchFilter.value === 'pending_emergency' && !s?.pending_emergency) return false
    if (dispatchFilter.value === 'unreviewed' && s) return false
    if (dispatchFilter.value === 'pushed' && (!s || !s.push_count)) return false
    if (term && !`${r.order.title} ${r.order.event_id} ${r.order.content}`.toLowerCase().includes(term)) return false
    return true
  })
})
const dispatchPageCount = computed(() => Math.max(1, Math.ceil(dispatchFiltered.value.length / PAGE)))
const dispatchPageRows = computed(() => dispatchFiltered.value.slice((dispatchPage.value - 1) * PAGE, dispatchPage.value * PAGE))
watch([dispatchSearch, dispatchFilter], () => { dispatchPage.value = 1 })

// ── 专工收件箱派生数据 ──
const needsReview = r => r.effective_result.review_status === 'pending' && !!r.latest_prediction.triage?.needs_review
const agentPending = computed(() => rows.value.filter(r => needsReview(r) && !r.agent_review).length)
function myDispatchFor(eventId) {
  const s = summaryFor(eventId)
  const recipient = s?.recipients?.find(p => p.user_id === userId.value)
  const alert = myAlerts.value.get(eventId)
  if (alert) return { ...recipient, alert: true, decision_label: alertLabel(alert), should_push: true }
  return recipient || null
}
function isPushedToMe(row) {
  const my = myDispatchFor(row.order.event_id)
  return Boolean(my?.alert || (my?.should_push && !my.pending_emergency))
}
const mineCount = computed(() => rows.value.filter(isPushedToMe).length + unscoredAlerts.value.length)
const filtered = computed(() => {
  const term = search.value.trim().toLowerCase()
  const result = rows.value.filter(r => {
    if (inboxScope.value === 'mine' && !isPushedToMe(r)) return false
    if (status.value !== 'all' && (status.value === 'focus' ? !needsReview(r) : r.effective_result.review_status !== status.value)) return false
    if (term && !`${r.order.title} ${r.order.event_id} ${r.order.content}`.toLowerCase().includes(term)) return false
    return true
  })
  if (sorting.value === 'score') result.sort((a, b) => b.effective_result.score - a.effective_result.score)
  result.sort((a, b) => Number(myAlerts.value.has(b.order.event_id)) - Number(myAlerts.value.has(a.order.event_id)))
  return result
})
const pageCount = computed(() => Math.max(1, Math.ceil(filtered.value.length / PAGE)))
const pageRows = computed(() => filtered.value.slice((page.value - 1) * PAGE, page.value * PAGE))
const selected = computed(() => pageRows.value.find(r => r.order.event_id === selectedId.value) ?? pageRows.value[0])
watch(pageCount, count => { page.value = Math.min(page.value, count) })
const pending = computed(() => rows.value.filter(r => r.effective_result.review_status === 'pending').length)
const focusCount = computed(() => rows.value.filter(needsReview).length)
const urgentPending = computed(() => rows.value.filter(r => r.effective_result.review_status === 'pending' && r.effective_result.push_type === 'emergency').length)
const reviewed = computed(() => rows.value.length - pending.value)
const topInterests = computed(() => {
  const p = learned.value?.profile
  if (!p) return []
  return [
    ...Object.entries(p.device_interests), ...Object.entries(p.fault_interests),
    ...Object.entries(p.keyword_interests), ...Object.entries(p.mfr_interests),
  ].sort((a, b) => b[1] - a[1]).slice(0, 6)
})
watch([search, status, sorting, inboxScope], () => { page.value = 1 })

const formatScore = value => Number(value).toFixed(4)
const formatTime = value => new Date(value).toLocaleString('zh-CN', { hour12: false })
const percent = value => `${Math.round(value * 100)}%`

// 当前右侧详情面板对应的整单审核记录
const activeOrderRow = computed(() => (view.value === 'dispatch' ? dispatchSelected.value : selected.value))
const latestReview = computed(() => activeOrderRow.value && dispatchRuns[activeOrderRow.value.order.event_id])
const selectedReview = computed(() => latestReview.value?.pending_review ?? latestReview.value)
const selectedReason = computed(() => {
  const unit = selected.value?.order.unit_no
  const relation = unit && profile.value.responsible_units.includes(unit) ? 'own_unit' : 'other_units'
  return selectedReview.value?.roles?.[profile.value.role]?.result?.decisions?.[relation]?.reason
})
const canDispatch = computed(() => llm.value?.enabled || dispatchMode.value === 'multi_tiered'
  || (activeOrderRow.value?.latest_prediction?.defect_review?.status ?? activeOrderRow.value?.order.defect_status) === 'absent')

function scopeLabel(role, rel, row) {
  const people = selectedReview.value?.people?.filter(p => p.role === role && p.relation === rel) || []
  if (people.some(p => p.pending_emergency)) return '待值班确认'
  if (people.some(p => p.by_policy)) return '按紧急规程必须推送'
  const label = { must: '必须推送', reference: '可作参考', none: '不推送' }[row.decision] || '需人工判断'
  return row.reason ? `${label} ${row.reason}` : label
}

let overviewVersion = 0
async function refreshOverview() {
  const version = ++overviewVersion
  try {
    const overview = await fetchDispatchOverview()
    if (version !== overviewVersion) return
    dispatchOverview.value = overview
    // 另一位值班人员可能已处理预警。旧详情中的确认按钮也必须同步失效。
    for (const [id, cached] of Object.entries(dispatchRuns)) {
      if (cached?.status === 'loading') continue
      const latest = orderDispatches.value[id]
      const current = cached?.pending_review ?? cached
      if (!latest || (current?.run_id === latest.run_id &&
          current?.suspected_emergency?.status === latest.emergency_status)) continue
      delete dispatchRuns[id]
      if (activeOrderRow.value?.order.event_id === id) fetchDispatchDetail(id)
    }
  } catch (e) {
    if (version === overviewVersion) error.value = '调度状态未能同步，请刷新列表。' + e.message
  }
}
async function refreshProfile() {
  try { learned.value = await fetchProfile(userId.value) } catch { learned.value = null }
}

// 刷新时让服务端的整单结论取代旧详情，即使值班决定沿用了同一个运行编号。
let detailVersion = 0
async function load({ clearNotice = false } = {}) {
  loading.value = true
  error.value = ''
  if (clearNotice) notice.value = ''
  try {
    await ensureAllProfilesRegistered()
    const [globalItems, userItems] = await Promise.all([
      fetchOrders(null),
      fetchOrders(userId.value),
    ])
    await Promise.all([refreshOverview(), refreshProfile()])
    detailVersion++
    for (const [id, run] of Object.entries(dispatchRuns)) {
      if (run?.status !== 'loading') delete dispatchRuns[id]
    }
    allOrders.value = globalItems
    rows.value = userItems
    if (!dispatchSelected.value) {
      const first = recording === 'replay' && allOrders.value.find(r => r.order.title === routeSamples[0].title)
      dispatchSelectedId.value = (first || allOrders.value[0])?.order.event_id ?? null
    }
    dispatchPage.value = Math.min(dispatchPage.value, dispatchPageCount.value)
    page.value = Math.min(page.value, pageCount.value)
  } catch (e) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

async function changeProfile() {
  rows.value = []
  inboxScope.value = 'mine'
  selectedId.value = null
  page.value = 1
  await load({ clearNotice: true })
}

function openOrder(eventId) {
  view.value = 'dispatch'
  dispatchFilter.value = 'all'
  dispatchSearch.value = eventId
  dispatchSelectedId.value = eventId
}

function selectDispatchOrder(row) {
  dispatchSelectedId.value = row.order.event_id
}

function selectInboxOrder(row) {
  selectedId.value = row.order.event_id
  recordBehavior({ user_id: userId.value, action_type: 'detail', event_id: row.order.event_id })
    .then(refreshProfile).catch(() => {})
}

function openSimilar(eventId) {
  const row = rows.value.find(r => r.order.event_id === eventId)
  if (!row) return
  if (!filtered.value.includes(row)) {
    inboxScope.value = 'all'
    status.value = 'all'
    search.value = ''
  }
  nextTick(() => {
    const index = filtered.value.indexOf(row)
    if (index < 0) return
    page.value = Math.floor(index / PAGE) + 1
    selectInboxOrder(row)
  })
}

watch(activeOrderRow, row => {
  const id = row?.latest_prediction.prediction_id
  if (view.value === 'inbox' && row?.agent_review && id && !agentRuns[id]) {
    agentRuns[id] = { status: 'loading' }
    getAgentReview(id).then(r => { agentRuns[id] = r }).catch(() => { delete agentRuns[id] })
  }
  const eid = row?.order.event_id
  if (eid) fetchDispatchDetail(eid)
})

function fetchDispatchDetail(eid) {
  if (!(eid in dispatchRuns)) {
    dispatchRuns[eid] = null
    const version = detailVersion
    getDispatch(eid).then(r => {
      if (version === detailVersion && dispatchRuns[eid] === null) dispatchRuns[eid] = r
    }).catch(() => {
      if (version === detailVersion && dispatchRuns[eid] === null) delete dispatchRuns[eid]
    })
  }
}

async function dispatchOrder(row, modeOverride = null) {
  const eid = row.order.event_id
  const mode = modeOverride || dispatchMode.value
  const previous = dispatchRuns[eid]
  dispatchRuns[eid] = { status: 'loading' }
  try {
    const result = await runDispatch(eid, mode)
    if (previous?.people && !result.people) throw new Error(result.error || result.note || '审核失败')
    dispatchRuns[eid] = result
    await refreshOverview()
    return result
  } catch (e) {
    dispatchRuns[eid] = previous?.people ? previous : { status: 'error', error: e.message }
    error.value = e.message
    return null
  }
}

async function decideEmergency(eventId, runId, confirmed) {
  busy.value = true
  error.value = ''
  try {
    const out = await confirmEmergency(eventId, {
      confirmed,
      additional_user_ids: confirmed ? supplements[runId] || [] : [],
      run_id: runId,
      reviewer: reviewer.value.trim() || '值班人员',
    })
    dispatchRuns[eventId] = out
    notice.value = confirmed
      ? `已确认紧急，站内补发 ${out.delivery?.new_ids.length || 0} 人，已预警人员不重复发送。`
      : '已解除站内预警，保留常规审核结果。'
    await refreshOverview()
  } catch (e) {
    error.value = `确认失败：${e.message}`
    dispatchRuns[eventId] = await getDispatch(eventId).catch(() => dispatchRuns[eventId])
    await refreshOverview()
  } finally {
    busy.value = false
  }
}

async function importSamples() {
  busy.value = true
  error.value = ''
  notice.value = ''
  await ensureAllProfilesRegistered()
  const existing = new Set(rows.value.map(r => r.order.event_id))
  const missing = sampleRequests.filter(r => !existing.has(r.order.event_id))
  progress.value = { done: 0, total: missing.length }
  let failure = ''
  try {
    const queue = [...missing]
    let stop = null
    const worker = async () => {
      while (queue.length && !stop) {
        const item = queue.shift()
        try {
          await predict({ order: item.order, user_id: userId.value })
          progress.value.done++
        } catch (e) {
          stop = stop || e
        }
      }
    }
    await Promise.all(Array.from({ length: 4 }, worker))
    if (stop) throw stop
    inboxScope.value = 'all'
    notice.value = missing.length ? `已为${profile.value.role}导入并预测 ${missing.length} 条模拟工单。` : '当前岗位的模拟工单已全部导入，无需重复导入。'
  } catch (e) {
    failure = `已完成 ${progress.value.done} 条，其余尚未导入。${e.message} 再次导入会跳过已有工单。`
  } finally {
    progress.value = null
    await load()
    if (failure) error.value = failure
    busy.value = false
  }
}

async function repush() {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const summary = (await runPush(userId.value)).users[0]
    notice.value = `已按最新画像重新评分 ${summary.scored} 条工单，其中 ${summary.saved} 条结果有变化（重新进入待确认）。`
  } catch (e) {
    error.value = e.message
  } finally {
    await load()
    busy.value = false
  }
}

async function explain(row) {
  const id = row.latest_prediction.prediction_id
  explanations[id] = { status: 'loading' }
  try {
    explanations[id] = await explainPrediction(id)
  } catch (e) {
    explanations[id] = { status: 'error', error: e.message }
  }
}

async function investigate(row) {
  const id = row.latest_prediction.prediction_id
  agentRuns[id] = { status: 'loading' }
  try {
    agentRuns[id] = await runAgentReview(id)
    row.agent_review = { ...agentRuns[id] }
  } catch (e) {
    agentRuns[id] = { status: 'error', error: e.message }
  }
}

async function preReviewFocus() {
  busy.value = true
  error.value = ''
  notice.value = ''
  const total = Math.max(1, Math.min(Math.round(Number(agentLimit.value) || 1), agentPending.value))
  agentLimit.value = total
  agentBatch.value = { done: 0, total, stop: false }
  const all = []
  try {
    while (!agentBatch.value.stop && all.length < total) {
      const out = await runAgentFocus(userId.value, Math.min(2, total - all.length))
      all.push(...out.reviewed)
      agentBatch.value.done = all.length
      if (!out.reviewed.length || !out.remaining) break
    }
    const count = rec => all.filter(r => r.recommendation === rec).length
    notice.value = `审核助手预审了 ${all.length} 条重点审核工单：建议推送 ${count('push')} 条，建议不推送 ${count('no_push')} 条，需人工判断 ${count('needs_human')} 条。` +
      (agentPending.value - all.length > 0 ? `还有 ${agentPending.value - all.length} 条重点工单未预审。` : '')
  } catch (e) {
    error.value = `已预审 ${all.length} 条后出错：${e.message}`
  } finally {
    agentBatch.value = null
    await load()
    busy.value = false
  }
}
watch(agentPending, n => {
  if (!agentBatch.value) agentLimit.value = Math.max(1, Math.min(agentLimit.value || 10, n || 1))
})

async function adoptAgent(row) {
  const run = agentRuns[row.latest_prediction.prediction_id]
  const agrees = Math.abs(run.suggested_score - row.latest_prediction.score) <= 0.05
  await openModal(agrees ? 'confirm' : 'correct', row)
  if (!agrees) form.score = run.suggested_score
  form.comment = `审核助手建议：${run.summary}`
}

async function openModal(kind, row = selected.value) {
  target.value = row ? { predictionId: row.latest_prediction.prediction_id, title: row.order.title } : null
  modalKind.value = kind
  modalError.value = ''
  form.comment = ''
  form.score = row?.effective_result.score ?? 0
  form.type = row?.effective_result.push_type ?? 'personal'
  form.title = ''
  form.content = ''
  form.level = '普通'
  form.defect_status = 'present'
  form.unit = '#1'
  form.autoDispatch = true
  await nextTick()
  modal.value.showModal()
}

async function save() {
  modalError.value = ''
  busy.value = true
  autoStatus.value = ''
  let saved = false
  let createdEventId = null
  try {
    if (modalKind.value === 'create') {
      await ensureAllProfilesRegistered()
      const orderPayload = {
        event_id: `MANUAL-${crypto.randomUUID()}`,
        title: form.title.trim(),
        content: form.content.trim(),
        level: form.defect_status === 'absent' ? null : (form.level || null),
        defect_status: form.defect_status,
        unit_no: form.unit || null,
      }
      if (live && form.autoDispatch) {
        notice.value = ''
        error.value = ''
        activity.value = { order: orderPayload, events: [], completed: 0, total: profiles.length, intake: null }
        modal.value.close()
        window.scrollTo(0, 0)
      }
      // 先为全部在册专工计算初筛分（第 1 个岗位触发工单理解，其余岗位直接命中缓存 ~30ms）
      autoStatus.value = `正在为全部 ${profiles.length} 个在册岗位计算初筛匹配分…`
      let firstResult = null
      for (const [index, p] of profiles.entries()) {
        autoStatus.value = `正在进行岗位初筛 · ${index + 1} / ${profiles.length}`
        const res = await predict({ order: orderPayload, user_id: p.user_id })
        if (!firstResult) firstResult = res
        if (activity.value) {
          activity.value.completed = index + 1
          activity.value.intake = firstResult.analysis
        }
      }
      createdEventId = firstResult.event_id
      dispatchSelectedId.value = createdEventId
      selectedId.value = createdEventId
      saved = true
      modal.value.close()

      // 若开启自动派审，自动跑「按风险分层」路由与智能体复核
      if (form.autoDispatch && (llm.value?.enabled || form.defect_status === 'absent')) {
        autoStatus.value = '正在按风险分层自动路由与复核接收范围…'
        dispatchRuns[createdEventId] = { status: 'loading' }
        const run = await reviewCreated(createdEventId)
        dispatchRuns[createdEventId] = run
        if (activity.value && run?.people) {
          activity.value.result = run
          if (run.status === 'error' || run.error) error.value = '部分审核未完成，请查看审核记录并人工核对。'
        } else if (run?.people) {
          const laneTxt = run.orchestration?.escalated_from === 'yellow' ? '黄道转红道' : laneLabels[run.orchestration?.lane] || '按风险分层'
          const pushedNames = run.people.filter(p => p.push || p.should_push || p.decision === 'must' || p.decision === 'reference').map(p => recipientDisplay(p))
          const susTxt = run.suspected_emergency?.status === 'pending' ? `，已站内预警 ${run.delivery?.recipient_ids.length || 0} 人，待值班核对` : ''
          notice.value = `工单已保存并完成自动派审（${laneTxt}）：建议推送 ${pushedNames.length ? pushedNames.join('、') : '0 人'}${susTxt}。`
        } else {
          notice.value = `工单已完成全岗位初筛，自动派审未执行：${run?.note || run?.error || '请检查大模型配置'}。`
        }
      } else {
        notice.value = `工单已保存并完成全部 ${profiles.length} 位在册专工的初筛预测。`
      }
    } else {
      const body = { action: modalKind.value, reviewer: reviewer.value.trim() || '专工', comment: form.comment.trim() }
      if (modalKind.value === 'correct') {
        body.corrected_score = Number(form.score)
        body.corrected_push_type = form.type
      }
      const feedback = await submitFeedback(target.value.predictionId, body)
      notice.value = modalKind.value === 'confirm' ? '已确认原模型结果，反馈已保存。' : '人工修改已保存，原模型结果保留在历史中。'
      if (feedback?.weight_update?.status === 'updated') {
        notice.value += (feedback.weight_update.role || '全局') + '的四维权重已更新，下次匹配生效。'
      }
      saved = true
      modal.value.close()
    }
  } catch (e) {
    if (saved) {
      delete dispatchRuns[createdEventId]
      error.value = `工单已保存，但自动派审失败：${e.message}`
    } else if (activity.value) {
      error.value = '初筛中断，请刷新核对工单。' + e.message
    } else {
      modalError.value = e.message
    }
  } finally {
    autoStatus.value = ''
    busy.value = false
  }
  if (saved) {
    const saveError = error.value
    await load()
    if (saveError && !error.value) error.value = saveError
    if (createdEventId) {
      dispatchSelectedId.value = createdEventId
      selectedId.value = createdEventId
    }
  }
  activity.value = null
}

let alertTimer
let active = false
onActivated(() => { active = true })
onDeactivated(() => { active = false })
onMounted(() => {
  load()
  alertTimer = setInterval(() => {
    if (active && !document.hidden && (view.value === 'inbox' || view.value === 'dispatch')) refreshOverview()
  }, 10000)
  fetchLlmStatus().then(v => { llm.value = v }).catch(() => {})
})
onUnmounted(() => clearInterval(alertTimer))
</script>

<template>
  <div class="shell">
    <nav class="rail" aria-label="主导航">
      <a class="brand" href="/" aria-label="工单推送首页">
        <svg viewBox="0 0 40 40" aria-hidden="true"><rect x="3" y="3" width="34" height="34" rx="3" /><path d="M22 7 12 22h8l-2 11 10-15h-8z" /></svg>
        <span>工单推送<small>电厂智能派审</small></span>
      </a>
      <slot name="plant" />
      <div class="nav-items">
        <button :aria-current="view === 'dispatch' ? 'page' : null" @click="view = 'dispatch'">
          <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 4h14M3 10h14M3 16h9" /></svg>
          <span>值班调度台</span>
          <em v-if="dispatchStats.pendingEmergency" class="nav-badge">{{ dispatchStats.pendingEmergency }}</em>
        </button>
        <button :aria-current="view === 'inbox' ? 'page' : null" @click="view = 'inbox'">
          <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 6l7 5 7-5M3 5h14v10H3z" /></svg>
          <span>专工收件箱</span>
        </button>
        <button :aria-current="view === 'duty' ? 'page' : null" @click="view = 'duty'">
          <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 3 2 17h16zM10 8v4M10 14.5v.5" /></svg>
          <span>值班台</span>
          <em v-if="suspectedList.length" class="nav-badge">{{ suspectedList.length }}</em>
        </button>
        <button :aria-current="view === 'learn' ? 'page' : null" @click="view = 'learn'">
          <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 16 8 10l3 3 6-8" /></svg>
          <span>学习与评估</span>
        </button>
      </div>
      <div class="lamp-box" :class="{ on: llm?.enabled }">
        <span class="lamp" aria-hidden="true"></span>
        <p v-if="recording === 'replay' && !llm?.enabled">本地回放<small>不发起在线调用</small></p>
        <p v-else>{{ llm?.enabled ? '大模型在线' : '大模型未启用' }}<small>{{ llm?.enabled ? llm.model : '仅规则 + TF-IDF' }}</small></p>
      </div>
      <a class="docs-link" href="/docs" target="_blank" rel="noreferrer">接口文档</a>
    </nav>

    <main>
      <header class="topbar">
        <div>
          <h1>{{ ({ dispatch: '值班调度台', inbox: '专工收件箱', duty: '值班台', learn: '学习与评估' })[view] }}</h1>
          <p v-if="!live || view !== 'dispatch'">{{ ({
            dispatch: '工单入库自动全岗位初筛并按风险分层派审，直接展示推给谁；你只需处理疑似紧急或疑点工单。',
            inbox: '专工视角：只看推送给你的工单与依据，直接确认或修改反馈，无需操作底层调度。',
            duty: '集中确认疑似紧急、运行值班长班次报告与批量查漏推多推。',
            learn: '用专工反馈结果检验模型，校准岗位四维权重与画像。',
          })[view] }}</p>
        </div>
        <div v-if="view === 'dispatch'" class="topbar-actions">
          <span v-if="live">{{ llm?.enabled ? llm.model + ' · 在线审核' : llm ? '模型未连接' : '读取模型配置…' }}</span>
          <span v-else class="role-badge">在册专工：{{ profiles.length }} 人（4 专业 × #1/#2、#3/#4 机组）</span>
          <button :class="{primary: !live}" @click="openModal('create', null)" :disabled="busy || loading || (live && !llm)">新建工单并自动派审</button>
        </div>
        <label v-else-if="view === 'inbox' || view === 'learn'" class="role-picker">当前岗位
          <select v-model="userId" @change="changeProfile" :disabled="busy || loading" aria-label="当前岗位">
            <option v-for="p in profiles" :key="p.user_id" :value="p.user_id">{{ p.responsible_units.join('/') }} {{ p.role }} · {{ p.name }}（模拟）</option>
          </select>
        </label>
      </header>

      <!-- ════════════════════ 视图 1：值班调度台（默认主视角） ════════════════════ -->
      <template v-if="view === 'dispatch'">
        <ThermalRoutes v-if="recording" :orders="allOrders" :summaries="orderDispatches"
          :current="dispatchSelected?.order.event_id" :review="selectedReview" :profiles="profileMap"
          :busy="busy || loading || !!activity || (live && !llm)" :activity="activity" :mode="recording" :online="llm?.enabled"
          @select="showSample" @create="createSample" />
        <section v-else class="annunciator annunciator-4" aria-label="全局工单派审概况">
          <button class="cell" @click="dispatchFilter = 'all'"><span>全部工单</span><strong>{{ dispatchStats.total }}</strong></button>
          <button class="cell green" @click="dispatchFilter = 'pushed'"><span>已自动派审</span><strong>{{ dispatchStats.dispatched }}</strong></button>
          <button class="cell red" :class="{ lit: dispatchStats.pendingEmergency }" @click="dispatchFilter = 'pending_emergency'" :disabled="!dispatchStats.pendingEmergency">
            <span>待值班确认（疑似紧急）</span><strong>{{ dispatchStats.pendingEmergency }}</strong>
          </button>
          <button class="cell amber" :class="{ lit: dispatchStats.unreviewed }" @click="dispatchFilter = 'unreviewed'" :disabled="!dispatchStats.unreviewed">
            <span>尚未派审</span><strong>{{ dispatchStats.unreviewed }}</strong>
          </button>
        </section>

        <div v-if="autoStatus && !activity" class="import-progress" role="status"><progress></progress><span>{{ autoStatus }}</span></div>
        <div v-if="error" class="message error" role="alert">{{ error }} <button @click="load()" :disabled="busy || loading">重新加载</button></div>
        <div v-if="notice" class="message success" role="status">{{ notice }}</div>

        <!-- 置顶：待值班确认的疑似紧急工单（无需切页直接拍板） -->
        <section v-if="suspectedList.length" class="urgent-banner" aria-label="待值班确认紧急工单">
          <div class="urgent-banner-head">
            <strong>需值班人员确认（{{ suspectedList.length }} 条疑似紧急）</strong>
            <span class="fine">先预警本机组及已匹配的跨机组专工。确认时只补发漏推人员，限站内收件箱。</span>
          </div>
          <div v-for="s in suspectedList" :key="s.event_id" class="urgent-item">
            <button v-if="recording === 'replay' && dispatchSelectedId !== s.event_id" class="link-title"
              @click="dispatchSelectedId = s.event_id">{{ s.title }} · 已站内预警 {{ s.notified?.length || 0 }} 人 · 点击核对名单</button>
            <template v-else>
            <div class="urgent-info">
              <button class="link-title" @click="dispatchSelectedId = s.event_id">{{ s.title }}</button>
              <span class="fine">原填 {{ s.filed_level || '未填' }} → 复核 {{ s.review_level || s.level }}</span>
              <p v-if="s.duty_evidence">命中组合风险：“{{ s.duty_evidence }}”</p>
              <p v-else-if="s.urgency_span">原文依据：“{{ s.urgency_span }}”</p>
              <EmergencyRecipients :alert="s" v-model="supplements[s.run_id]" />
            </div>
            <div class="row-actions">
              <button class="primary" @click="decideEmergency(s.event_id, s.run_id, true)" :disabled="busy">确认为紧急</button>
              <button @click="decideEmergency(s.event_id, s.run_id, false)" :disabled="busy">不是紧急</button>
            </div>
            </template>
          </div>
        </section>

        <div v-if="!live || (allOrders.length && !activity)" class="workbench">
          <section class="queue" aria-label="全局工单派审队列">
            <div class="queue-head">
              <h2>工单派审列表 <span>{{ dispatchFiltered.length }}</span></h2>
              <button class="text-button" @click="load({ clearNotice: true })" :disabled="busy || loading">{{ loading ? '加载中…' : '刷新列表' }}</button>
            </div>
            <div class="filters">
              <input v-model="dispatchSearch" type="search" placeholder="搜索工单标题、编号或内容" aria-label="搜索工单" />
              <select v-model="dispatchFilter" aria-label="派审筛选">
                <option value="all">全部工单</option>
                <option value="pending_emergency">待值班确认（疑似紧急）</option>
                <option value="pushed">已建议推送</option>
                <option value="unreviewed">尚未派审</option>
              </select>
            </div>
            <div v-if="loading && !allOrders.length" class="empty">正在读取工单…</div>
            <div v-else-if="!allOrders.length" class="empty">
              <h3>还没有工单</h3>
              <p>点击右上角「新建工单并自动派审」，系统将自动完成全岗位初筛与按风险分层审核，并直接显示应推送给谁。</p>
              <button class="primary" @click="openModal('create', null)" :disabled="busy">新建工单并自动派审</button>
            </div>
            <div v-else-if="!dispatchFiltered.length" class="empty"><h3>没有符合条件的工单</h3><button @click="dispatchSearch = ''; dispatchFilter = 'all'">清除筛选</button></div>
            <div v-else class="table-scroll"><table>
              <thead><tr><th>工单</th><th>推送给谁</th><th>路由 / 状态</th><th><span class="sr-only">操作</span></th></tr></thead>
              <tbody>
                <tr v-for="row in dispatchPageRows" :key="row.order.event_id" :class="[summaryFor(row.order.event_id)?.pending_emergency ? 'emergency' : row.effective_result.push_type, { selected: dispatchSelectedId === row.order.event_id }]">
                  <td class="order-cell">
                    <div class="order-meta">
                      <span class="level" :class="{ urgent: levelOf(row) === '紧急', raised: levelOf(row) !== row.order.level }">{{ levelOf(row) }}</span>
                      <span class="eid">{{ row.order.event_id }}</span>
                    </div>
                    <button class="order-title" @click="selectDispatchOrder(row)">{{ row.order.title }}</button>
                    <small>{{ row.order.unit_no || '机组未填写' }}，原填：{{ row.order.defect_status === 'absent' ? '无缺陷' : (row.order.level || '未指定') }}</small>
                  </td>
                  <td class="recipients-col">
                    <template v-if="summaryFor(row.order.event_id)">
                      <div class="recipient-chips">
                        <span v-for="rc in pushedRecipients(row.order.event_id)" :key="rc.user_id" class="rc-chip" :class="{ urgent: rc.pending_emergency || rc.by_policy, ref: rc.decision === 'reference' }">
                          {{ recipientDisplay(rc) }} · {{ rc.alert === 'pending' ? '已预警' : rc.alert === 'confirmed' ? '已发紧急通知' : rc.pending_emergency ? '待确认' : rc.decision === 'reference' ? '参考' : '必推' }}
                        </span>
                        <span v-if="!pushedRecipients(row.order.event_id).length" class="rc-chip none">无需推送（0 人）</span>
                      </div>
                      <small v-if="summaryFor(row.order.event_id).needs_human_count" class="cell-line warn-text">{{ summaryFor(row.order.event_id).needs_human_count }} 个岗位待人工核对</small>
                    </template>
                    <div v-else class="row-actions">
                      <span class="rc-chip unreviewed">尚未派审</span>
                      <button class="mini-btn" @click="dispatchOrder(row, 'multi_tiered')" :disabled="busy || (!llm?.enabled && row.order.defect_status !== 'absent')">立即派审</button>
                    </div>
                  </td>
                  <td>
                    <template v-if="summaryFor(row.order.event_id)">
                      <span class="lane-badge" :class="summaryFor(row.order.event_id).lane || 'mode'">
                        {{ laneLabels[summaryFor(row.order.event_id).lane] || dispatchModes[summaryFor(row.order.event_id).mode] || '已审核' }}
                      </span>
                      <small v-if="summaryFor(row.order.event_id).escalated_from === 'yellow'" class="cell-line hot-text">黄道 → 红道联审</small>
                      <small v-if="summaryFor(row.order.event_id).pending_emergency" class="cell-line hot-text">待值班确认紧急</small>
                      <small v-else-if="summaryFor(row.order.event_id).critic_triggered" class="cell-line">已触发防漏推复核</small>
                    </template>
                    <span v-else class="fine">仅初筛</span>
                  </td>
                  <td>
                    <button class="text-button" @click="selectDispatchOrder(row)">查看依据</button>
                  </td>
                </tr>
              </tbody>
            </table></div>
            <footer class="pagination">
              <span>第 {{ dispatchPage }} / {{ dispatchPageCount }} 页，共 {{ dispatchFiltered.length }} 条</span>
              <div><button @click="dispatchPage--" :disabled="dispatchPage <= 1">上一页</button><button @click="dispatchPage++" :disabled="dispatchPage >= dispatchPageCount">下一页</button></div>
            </footer>
          </section>

          <!-- 右侧：值班调度详情面板（以整单“推给谁”为核心，手动换模式收进折叠区） -->
          <aside class="faceplate" aria-label="工单派审详情">
            <template v-if="dispatchSelected">
              <header class="fp-head">
                <span class="eid">{{ dispatchSelected.order.event_id }} · {{ dispatchSelected.order.unit_no || '机组未填' }}</span>
                <h2>{{ dispatchSelected.order.title }}</h2>
                <p class="order-content">{{ dispatchSelected.order.content || '未填写正文' }}</p>
              </header>

              <section class="fp-section agent top-dispatch" aria-label="这条工单推给谁">
                <h3>整单推送结论（推给谁）</h3>
                <template v-if="selectedReview?.people">
                  <p v-if="latestReview.pending_review" class="message warning">重新审核后仍有未处理的紧急记录。下方显示待确认的原审核，确认操作仅针对该记录。</p>
                  <div class="dispatch-meta-row">
                    <span v-if="selectedReview.orchestration?.lane" class="lane-badge" :class="selectedReview.orchestration.lane">{{ laneLabels[selectedReview.orchestration.lane] }}</span>
                    <span v-if="selectedReview.orchestration?.mode" class="fine">模式：{{ dispatchModes[selectedReview.orchestration.mode] || selectedReview.orchestration.mode }}</span>
                  </div>
                  <div v-if="selectedReview.orchestration?.escalated_from === 'yellow'" class="message warning">
                    <b>黄道发现疑似紧急 → 红道联审</b>
                    <p>初审依据 · {{ selectedReview.yellow_review?.urgency?.level_span || selectedReview.urgency?.level_span || '待核实' }}</p>
                    <p>独立校验 · {{ selectedReview.orchestration.veto_verified ? selectedReview.orchestration.veto_level : '待核实' }}</p>
                    <p v-if="selectedReview.error">{{ selectedReview.error }}</p>
                    <p v-else-if="selectedReview.orchestration.joint_status === 'running'">联审进行中，站内预警已先行处理。</p>
                  </div>
                  <p v-if="selectedReview.orchestration?.critic_triggered" class="fine">已复核 · {{ selectedReview.orchestration.critic_reason }}</p>
                  <p>推送等级 <b>{{ selectedReview.level || '无已确认等级' }}</b> · 审核建议 <b>{{ selectedReview.urgency?.level || '无已确认等级' }}</b></p>
                  <p v-if="selectedReview.urgency?.reason" class="fine">{{ selectedReview.urgency.reason }}</p>
                  <p v-if="selectedReview.urgency?.level_span" class="fine">原文：“{{ selectedReview.urgency.level_span }}”</p>

                  <div v-if="selectedReview.suspected_emergency?.status === 'pending'" class="message warning">
                    <p>疑似紧急，请核实风险并检查漏推人员。仅向新增人员补发站内通知。</p>
                    <EmergencyRecipients v-if="selectedAlert" :alert="selectedAlert" v-model="supplements[selectedReview.run_id]" />
                    <p v-if="selectedReview.suspected_emergency.duty_evidence">原文中有多项风险同时出现，请值班人员核实“{{ selectedReview.suspected_emergency.duty_evidence }}”。</p>
                    <p v-if="selectedReview.suspected_emergency.local_priority_suggestion">本地判级建议紧急，原文依据：“{{ selectedReview.suspected_emergency.local_priority_suggestion.evidence }}”。</p>
                    <div class="row-actions">
                      <button class="primary" @click="decideEmergency(dispatchSelected.order.event_id, selectedReview.run_id, true)" :disabled="busy">确认为紧急</button>
                      <button @click="decideEmergency(dispatchSelected.order.event_id, selectedReview.run_id, false)" :disabled="busy">不是紧急</button>
                    </div>
                  </div>
                  <p v-else-if="selectedReview.suspected_emergency?.reviewer" class="fine">{{ selectedReview.suspected_emergency.reviewer }} 已{{ selectedReview.suspected_emergency.status === 'confirmed' ? '确认为紧急' : '判定为不紧急' }}。</p>
                  <p v-if="selectedReview.fast_path?.triggered" class="fine">已按紧急规程将本机组 {{ selectedReview.fast_path.people.length }} 人列为必须推送。</p>

                  <div v-if="selectedReview.questions?.length" class="message warning">
                    <b>待值班人员核实</b><ul><li v-for="q in selectedReview.questions" :key="q">{{ q }}</li></ul>
                  </div>

                  <div v-for="(r, role) in selectedReview.roles" :key="role" class="team-block">
                    <b>{{ role }}</b>
                    <ul v-if="r.result">
                      <li v-for="(d, rel) in r.result.decisions" :key="rel">{{ rel === 'own_unit' ? '本机组' : '其他机组' }} · {{ scopeLabel(role, rel, d) }}</li>
                      <li v-for="e in r.result.evidence" :key="e.fact" class="fine">{{ e.fact }} <em v-if="e.unverified_quote">引文待核实</em><em v-else-if="e.unverified">数字待核实</em></li>
                    </ul>
                    <p v-if="r.error" class="fine">需人工核对 · {{ r.error }}</p>
                  </div>

                  <ul v-if="selectedReview.missed?.length || selectedReview.extra?.length" class="dispatch">
                    <li v-for="m in selectedReview.missed" :key="'m'+m.user_id" class="missed">可能漏推 · {{ m.name }}（{{ m.role }}，{{ m.relation_label }}）</li>
                    <li v-for="m in selectedReview.extra" :key="'e'+m.user_id" class="extra">可能多推 · {{ m.name }}（{{ m.role }}，{{ m.relation_label }}）</li>
                  </ul>
                  <p class="fine">共 {{ selectedReview.people.length }} 人，建议推送 {{ selectedReview.push_count }} 人，{{ selectedReview.needs_human?.length || 0 }} 人待核对。</p>

                  <details v-if="selectedReview.steps?.length" class="trace">
                    <summary>工具调用 · {{ selectedReview.tool_calls }} 次</summary>
                    <ol><li v-for="(step, i) in selectedReview.steps" :key="i"><b>{{ step.label }}</b> <span>{{ step.summary }}</span></li></ol>
                  </details>
                </template>
                <p v-else-if="selectedReview?.status === 'loading'" class="agent-loading">正在按风险分层复核紧急程度和接收范围…</p>
                <template v-else>
                  <p class="fine">{{ selectedReview?.error || selectedReview?.note || '该工单尚未执行整单派审。' }}</p>
                  <button class="primary" @click="dispatchOrder(dispatchSelected, 'multi_tiered')" :disabled="busy || (!llm?.enabled && dispatchSelected.order.defect_status !== 'absent')">一键按风险分层派审</button>
                </template>

                <!-- 折叠区：供评委对比 4 种模式 / 手动重审 / 多专业会诊 -->
                <details class="advanced-box">
                  <summary>模式对照与手动重审（评委实验区）</summary>
                  <div class="advanced-inner">
                    <label>审核模式
                      <select v-model="dispatchMode" :disabled="selectedReview?.status === 'loading'">
                        <option v-for="(label, mode) in dispatchModes" :key="mode" :value="mode">{{ label }}</option>
                      </select>
                    </label>
                    <button @click="dispatchOrder(dispatchSelected)" :disabled="busy || !canDispatch">{{ selectedReview?.people ? '重新审核工单' : '审核工单接收范围' }}</button>
                  </div>
                  <ConsultPanel :event-id="dispatchSelected.order.event_id" :enabled="!!llm?.enabled" :busy="busy" />
                </details>
              </section>

              <section v-if="dispatchSelected.latest_prediction.defect_review" class="fp-block ai-review">
                <h3>工单理解：{{ dispatchSelected.latest_prediction.display_result }}</h3>
                <p>缺陷：{{ { present: '有缺陷', absent: '无缺陷', unknown: '待确认' }[dispatchSelected.latest_prediction.defect_review.status] }}；建议优先级：{{ dispatchSelected.latest_prediction.priority_review?.suggested_priority || '不适用／待确认' }}</p>
                <p>{{ dispatchSelected.latest_prediction.priority_review?.reason || dispatchSelected.latest_prediction.defect_review.reason }}</p>
                <small>填报优先级：{{ dispatchSelected.order.level || '未指定' }}</small>
              </section>

              <section v-if="dispatchSelected.latest_prediction.analysis?.states?.length" class="fp-block" aria-label="功能状态">
                <h3>功能状态（工单理解）</h3>
                <ul class="state-list">
                  <li v-for="s in dispatchSelected.latest_prediction.analysis.states" :key="s.object + s.span" :class="'state-' + s.severity">
                    <b>{{ { failed: '失效', degraded: '劣化', normal: '正常' }[s.severity] }}</b> {{ s.object }}：“{{ s.span }}”
                  </li>
                </ul>
              </section>
            </template>
            <div v-else class="empty"><p>选择一条工单，查看推送去向与智能体查证依据。</p></div>
          </aside>
        </div>
      </template>

      <!-- ════════════════════ 视图 2：专工收件箱（精简专工视角，隐藏调度操作） ════════════════════ -->
      <template v-else-if="view === 'inbox'">
        <section v-if="unscoredAlerts.length" class="urgent-banner" aria-label="未评分的紧急通知">
          <article v-for="[id, alert] in unscoredAlerts" :key="id" class="urgent-info">
            <strong>{{ alertLabel(alert) }} · {{ alert.title }}</strong>
            <p>{{ id }} · {{ alert.content }}</p>
          </article>
        </section>
        <section class="annunciator" aria-label="当前岗位工单概况">
          <div class="cell"><span>推给我的</span><strong>{{ mineCount }}</strong></div>
          <div class="cell"><span>全部记录待反馈</span><strong>{{ pending }}</strong></div>
          <button class="cell amber" :class="{ lit: focusCount }" @click="inboxScope = 'all'; status = 'focus'" :disabled="!focusCount">
            <span>需重点审核</span><strong>{{ focusCount }}</strong>
          </button>
          <div class="cell red" :class="{ lit: urgentPending }"><span>紧急记录待反馈</span><strong>{{ urgentPending }}</strong></div>
          <div class="cell green"><span>已确认或修改</span><strong>{{ reviewed }}</strong></div>
        </section>

        <section class="profile-strip" aria-label="当前用户画像">
          <div class="profile-meta">
            <strong>{{ profile.role }}的画像</strong>
            <span v-if="learned">近 30 天 {{ learned.behavior_count }} 条行为，{{ formatTime(learned.computed_at) }} 更新</span>
            <span v-else>画像暂不可用</span>
          </div>
          <ul class="interest-bars">
            <li v-for="[code, value] in topInterests" :key="code"><span>{{ code }}</span><i :style="{ '--v': value }"></i><b>{{ value.toFixed(2) }}</b></li>
          </ul>
          <div class="strip-actions">
            <button @click="repush" :disabled="busy || loading || !rows.length">按最新画像重新推送</button>
          </div>
        </section>

        <div class="actions">
          <button @click="importSamples" :disabled="busy || loading">{{ progress ? `正在导入 ${progress.done}/${progress.total}` : '导入模拟工单（320 条）' }}</button>
          <button v-if="agentBatch" @click="agentBatch.stop = true" :disabled="agentBatch.stop">{{ agentBatch.stop ? '正在停止…' : `停止预审（${agentBatch.done}/${agentBatch.total}）` }}</button>
          <div v-else class="agent-batch" :title="llm?.enabled ? '' : '配置大模型后可用'">
            <label>预审<input v-model.number="agentLimit" type="number" min="1" :max="Math.max(1, agentPending)" step="1" aria-label="预审条数" :disabled="busy || loading || !llm?.enabled || !agentPending" />条</label>
            <button @click="preReviewFocus" :disabled="busy || loading || !llm?.enabled || !agentPending">复核本人的重点推送（待审 {{ agentPending }}）</button>
          </div>
        </div>
        <div v-if="agentBatch" class="import-progress"><progress :value="agentBatch.done" :max="agentBatch.total || 1"></progress><span>审核助手正在逐条调查，已完成 {{ agentBatch.done }} / {{ agentBatch.total }} 条，每条约 10 秒。可以随时停止，已完成的结果会保留。</span></div>
        <div v-if="progress" class="import-progress" role="status"><progress :value="progress.done" :max="progress.total || 1"></progress><span>正在计算并保存推送结果，请保持页面打开。</span></div>
        <div v-if="error" class="message error" role="alert">{{ error }} <button @click="load()" :disabled="busy || loading">重新加载</button></div>
        <div v-if="notice" class="message success" role="status">{{ notice }}</div>

        <div class="workbench">
          <section class="queue" aria-label="专工工单队列">
            <div class="queue-head">
              <h2>{{ profile.role }}收件箱 <span>{{ filtered.length }}</span></h2>
              <div class="scope-tabs">
                <button :class="{ active: inboxScope === 'mine' }" @click="inboxScope = 'mine'">推给我的（{{ mineCount }}）</button>
                <button :class="{ active: inboxScope === 'all' }" @click="inboxScope = 'all'">全部记录（{{ rows.length }}）</button>
                <button class="text-button" @click="load({ clearNotice: true })" :disabled="busy || loading">{{ loading ? '加载中…' : '刷新列表' }}</button>
              </div>
            </div>
            <div class="filters">
              <input v-model="search" type="search" placeholder="搜索工单标题、编号或内容" aria-label="搜索工单" />
              <select v-model="status" aria-label="审核状态"><option value="all">全部状态</option><option value="focus">需重点审核</option><option value="pending">待确认</option><option value="confirm">已确认</option><option value="correct">已修改</option></select>
              <select v-model="sorting" aria-label="排序方式"><option value="score">按当前匹配分</option><option value="time">按最近预测</option></select>
            </div>
            <div v-if="loading && !rows.length" class="empty">正在读取工单…</div>
            <div v-else-if="!error && unscoredAlerts.length && !filtered.length && inboxScope === 'mine'" class="empty">
              <h3>紧急通知已在上方列出</h3>
              <p>当前没有其他符合条件的已评分工单。</p>
            </div>
            <div v-else-if="!rows.length" class="empty"><h3>{{ error ? '工单暂时无法读取' : '这个岗位还没有推送工单' }}</h3><p>{{ error ? '检查服务连接后，点击重新加载。' : '在「值班调度台」新建工单自动派审，或在此导入模拟工单查看排序。' }}</p></div>
            <div v-else-if="!filtered.length" class="empty">
              <h3>{{ inboxScope === 'mine' ? '当前没有推送给你的工单' : '没有符合条件的工单' }}</h3>
              <button @click="inboxScope = 'all'; search = ''; status = 'all'">查看全部记录</button>
            </div>
            <div v-else class="table-scroll"><table>
              <thead><tr><th>工单</th><th class="score-col">我的匹配分</th><th>调度 / 反馈</th><th><span class="sr-only">操作</span></th></tr></thead>
              <tbody>
                <tr v-for="row in pageRows" :key="row.order.event_id" :class="[row.effective_result.push_type, { selected: selected === row }]">
                  <td class="order-cell">
                    <div class="order-meta">
                      <span class="level" :class="{ urgent: levelOf(row) === '紧急', raised: levelOf(row) !== row.order.level }">{{ levelOf(row) }}</span>
                      <span class="eid">{{ row.order.event_id }}</span>
                      <span v-if="needsReview(row)" class="focus-dot" title="需重点审核">需重点审核</span>
                    </div>
                    <button class="order-title" @click="selectInboxOrder(row)">{{ row.order.title }}</button>
                    <small>{{ row.order.unit_no || '机组未填写' }}，{{ row.order.device_type_name || '设备见正文' }}</small>
                  </td>
                  <td class="score-col">
                    <strong class="score">{{ formatScore(row.effective_result.score) }}</strong>
                    <ScoreGauge :score="row.effective_result.score" :type="row.effective_result.push_type" />
                    <small>{{ types[row.effective_result.push_type] }}</small>
                  </td>
                  <td>
                    <span v-if="myDispatchFor(row.order.event_id)" class="rc-chip" :class="{ urgent: myDispatchFor(row.order.event_id).alert || myDispatchFor(row.order.event_id).pending_emergency, none: !myDispatchFor(row.order.event_id).should_push && !myDispatchFor(row.order.event_id).pending_emergency }">
                      调度：{{ myDispatchFor(row.order.event_id).alert ? myDispatchFor(row.order.event_id).decision_label : myDispatchFor(row.order.event_id).pending_emergency ? '待确认' : myDispatchFor(row.order.event_id).decision_label }}
                    </span>
                    <span class="status" :class="row.effective_result.review_status">{{ statuses[row.effective_result.review_status] }}</span>
                  </td>
                  <td>
                    <div class="row-actions">
                      <button @click="openModal('confirm', row)" :disabled="busy || loading">确认</button>
                      <button @click="openModal('correct', row)" :disabled="busy || loading">修改</button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table></div>
            <footer class="pagination"><span>第 {{ page }} / {{ pageCount }} 页，共 {{ filtered.length }} 条</span><div><button @click="page--" :disabled="page <= 1">上一页</button><button @click="page++" :disabled="page >= pageCount">下一页</button></div></footer>
          </section>

          <!-- 右侧：极简专工详情面板（仅看个人依据与反馈，无调度按钮） -->
          <aside class="faceplate" aria-label="专工工单详情">
            <template v-if="selected">
              <header class="fp-head">
                <span class="eid">{{ selected.order.event_id }}</span>
                <h2>{{ selected.order.title }}</h2>
                <p class="order-content">{{ selected.order.content || '未填写正文' }}</p>
              </header>

              <section class="fp-score" :class="selected.effective_result.push_type">
                <div class="fp-score-row">
                  <strong>{{ formatScore(selected.effective_result.score) }}</strong>
                  <span>{{ selected.effective_result.source === 'human' ? '反馈结果' : '初筛建议' }} · {{ types[selected.effective_result.push_type] }}<small>{{ selected.effective_result.source === 'human' ? `人工修正，模型原始分 ${formatScore(selected.latest_prediction.score)}` : '模型建议，置信度未校准' }}</small></span>
                </div>
                <ScoreGauge size="panel" :score="selected.effective_result.score" :type="selected.effective_result.push_type" :original="selected.latest_prediction.score" />
                <div class="inbox-cta">
                  <button class="primary" @click="openModal('confirm', selected)" :disabled="busy || loading">确认（推得对）</button>
                  <button @click="openModal('correct', selected)" :disabled="busy || loading">修改并反馈</button>
                </div>
              </section>

              <section v-if="myDispatchFor(selected.order.event_id)" class="fp-block ai-review">
                <h3>值班调度结论：对你 · {{ myDispatchFor(selected.order.event_id).alert ? myDispatchFor(selected.order.event_id).decision_label : myDispatchFor(selected.order.event_id).pending_emergency ? '待值班确认紧急' : myDispatchFor(selected.order.event_id).decision_label }}</h3>
                <p v-if="selectedReason">{{ selectedReason }}</p>
              </section>

              <section v-if="selected.latest_prediction.triage?.needs_review" class="fp-block amber">
                <h3>为什么需要重点审核</h3>
                <ul><li v-for="reason in selected.latest_prediction.triage.reasons" :key="reason">{{ reason }}</li></ul>
              </section>

              <section class="fp-section">
                <h3>评分构成</h3>
                <div class="dims">
                  <div v-for="(label, key) in dimensions" :key="key" class="dim">
                    <span>{{ label }}</span><i :style="{ '--v': selected.latest_prediction.breakdown[key] }"></i><b>{{ selected.latest_prediction.breakdown[key].toFixed(2) }}</b>
                  </div>
                </div>
                <ul class="reasons"><li v-for="reason in selected.latest_prediction.push_reasons" :key="reason">{{ reason }}</li></ul>
              </section>

              <section class="fp-section">
                <h3>相似历史工单</h3>
                <ol v-if="selected.latest_prediction.similar?.length" class="similar">
                  <li v-for="s in selected.latest_prediction.similar" :key="s.event_id">
                    <button @click="openSimilar(s.event_id)" :disabled="!rows.some(r => r.order.event_id === s.event_id)">{{ s.title }}</button>
                    <span class="sim">{{ percent(s.similarity) }}</span>
                    <small v-if="s.human_outcome">你的审核：{{ s.human_outcome.latest.action === 'correct' ? `改为 ${Number(s.human_outcome.latest.corrected_score).toFixed(2)}` : '确认' }}<template v-if="s.human_outcome.latest?.comment">，{{ s.human_outcome.latest.comment }}</template></small>
                    <small v-else>你还没审核过这条</small>
                  </li>
                </ol>
                <p v-else class="fine">预测时没有找到足够相似的历史工单。</p>
              </section>

              <section class="fp-section">
                <details class="advanced-box">
                  <summary>个人审核助手与 AI 解读</summary>
                  <div class="advanced-inner">
                    <button v-if="selected.latest_prediction.triage?.needs_review" @click="investigate(selected)" :disabled="!llm?.enabled || busy">复核这条个人推送</button>
                    <button v-if="explanations[selected.latest_prediction.prediction_id]?.status !== 'ok'" @click="explain(selected)"
                            :disabled="!llm?.enabled || explanations[selected.latest_prediction.prediction_id]?.status === 'loading'">
                      {{ explanations[selected.latest_prediction.prediction_id]?.status === 'loading' ? '正在生成…' : '生成 AI 解读' }}
                    </button>
                  </div>
                  <template v-if="agentRuns[selected.latest_prediction.prediction_id]?.status === 'ok' || agentRuns[selected.latest_prediction.prediction_id]?.status === 'incomplete'">
                    <div class="verdict-row" :class="recClass[agentRuns[selected.latest_prediction.prediction_id].recommendation]">
                      <strong>{{ agentRuns[selected.latest_prediction.prediction_id].recommendation_label }}</strong>
                      <span v-if="agentRuns[selected.latest_prediction.prediction_id].suggested_score != null">建议分 {{ agentRuns[selected.latest_prediction.prediction_id].suggested_score.toFixed(2) }}</span>
                      <span>{{ confLabel[agentRuns[selected.latest_prediction.prediction_id].confidence] }}</span>
                    </div>
                    <p class="agent-summary">{{ agentRuns[selected.latest_prediction.prediction_id].summary }}</p>
                    <button v-if="selected.effective_result.review_status === 'pending' && agentRuns[selected.latest_prediction.prediction_id].recommendation !== 'needs_human'" class="primary" @click="adoptAgent(selected)" :disabled="busy">按建议审核</button>
                  </template>
                  <template v-if="explanations[selected.latest_prediction.prediction_id]?.status === 'ok'">
                    <p class="explain">{{ explanations[selected.latest_prediction.prediction_id].explanation }}</p>
                  </template>
                </details>
              </section>

              <section v-if="selected.latest_feedback" class="fp-block green">
                <h3>{{ statuses[selected.effective_result.review_status] }}，审核人 {{ selected.latest_feedback.reviewer }}</h3>
                <p>{{ selected.latest_feedback.comment || '确认原模型结果' }}</p>
                <small>{{ formatTime(selected.latest_feedback.created_at) }}</small>
              </section>

              <section class="fp-section">
                <h3>预测与反馈记录 <span class="fine">{{ selected.history.length }} 次预测</span></h3>
                <details v-for="(entry, index) in [...selected.history].reverse()" :key="entry.result.prediction_id" :open="index === 0" class="history-entry">
                  <summary>{{ formatTime(entry.result.predicted_at) }} <span>{{ formatScore(entry.result.score) }}</span></summary>
                  <div v-for="review in entry.feedback" :key="review.feedback_id" class="history-review">
                    <strong>{{ review.action === 'confirm' ? '确认原结果' : '人工修改' }}，{{ review.reviewer }}</strong>
                    <p v-if="review.action === 'correct'">修正分数：{{ review.corrected_score == null ? '沿用原值' : formatScore(review.corrected_score) }}，{{ review.corrected_push_type ? types[review.corrected_push_type] : '沿用原类型' }}</p>
                    <p>{{ review.comment || '无备注' }}</p><small>{{ formatTime(review.created_at) }}</small>
                  </div>
                  <p v-if="!entry.feedback.length" class="fine">尚无人工反馈</p>
                </details>
              </section>
            </template>
            <div v-else class="empty"><p>选择一条工单，查看推送依据并提交反馈。</p></div>
          </aside>
        </div>
      </template>

      <DutyView v-else-if="view === 'duty'" :reviewer="reviewer" :llm="llm" @update:reviewer="reviewer = $event" @open="openOrder" @decided="(eid, run) => { dispatchRuns[eid] = run; refreshOverview() }" />
      <LearningView v-else :key="profile.role" :role="profile.role" :reviewer="reviewer" :llm="llm" @update:reviewer="reviewer = $event" @changed="load()" />

      <footer class="page-footer">本地演示，数据保存在 SQLite 中。模拟工单与画像均为虚构，匹配分不是概率，不向电厂现场发送通知。</footer>
    </main>

    <dialog ref="modal" @cancel="busy && $event.preventDefault()" aria-labelledby="dialog-title">
      <form @submit.prevent="save">
        <div class="modal-heading"><h2 id="dialog-title">{{ modalKind === 'create' ? '新建工单并自动派审' : modalKind === 'confirm' ? '人工确认' : '修改推送结果' }}</h2><button type="button" class="close" @click="modal.close()" :disabled="busy" aria-label="关闭弹窗">×</button></div>
        <template v-if="modalKind === 'create'">
          <p v-if="live" class="fine">{{ llm?.enabled ? '仅限合成工单。保存后将调用在线模型。' : '当前模型未连接。' }}</p>
          <p v-else class="fine">保存后将自动为全部 {{ profiles.length }} 位在册专工（#1/#2 与 #3/#4 机组）计算初筛分，并自动按风险分层判断推送给谁。</p>
          <div v-if="!live" class="template-bar">
            <span class="fine">一键填演示样例：</span>
            <button v-for="tpl in (recording ? routeSamples : DEMO_TEMPLATES)" :key="tpl.label" type="button" class="tpl-btn" @click="applyTemplate(tpl)">{{ tpl.label }}</button>
          </div>
          <label>工单标题<input v-model="form.title" required maxlength="500" placeholder="例如：#1机汽轮机房内高厂变母线桥架接头测温偏高" /></label>
          <label>工单正文<textarea v-model="form.content" maxlength="20000" rows="4" placeholder="填写设备、异常现象等原始信息"></textarea></label>
          <div class="form-grid">
            <label>缺陷判断<select v-model="form.defect_status"><option value="present">有缺陷</option><option value="unknown">待确认</option><option value="absent">无缺陷（正常）</option></select></label>
            <label>填报优先级<select v-model="form.level" :disabled="form.defect_status === 'absent'"><option value="">未指定</option><option>普通</option><option>高</option><option>紧急</option></select></label>
            <label>机组<select v-model="form.unit"><option value="">未填写</option><option>#1</option><option>#2</option><option>#3</option><option>#4</option></select></label>
          </div>
          <label class="auto-check">
            <input type="checkbox" v-model="form.autoDispatch" />
            <span>按风险分层自动派审（绿道不追加整单模型复核）</span>
          </label>
        </template>
        <template v-else>
          <p class="modal-order">{{ target?.title }}</p>
          <p v-if="modalKind === 'confirm'" class="fine">确认表示接受这次预测的原模型结果；此前的人工修正仍会保留在历史中。</p>
          <label>审核人<input v-model="reviewer" required maxlength="200" /></label>
          <div v-if="modalKind === 'correct'" class="form-grid"><label>修正匹配分（0–1）<input v-model="form.score" required type="number" min="0" max="1" step="0.0001" /></label><label>推送类型<select v-model="form.type"><option v-for="(label, value) in types" :key="value" :value="value">{{ label }}</option></select></label></div>
          <label>{{ modalKind === 'correct' ? '修改理由（必填）' : '确认备注（选填）' }}<textarea v-model="form.comment" :required="modalKind === 'correct'" maxlength="2000" rows="3"></textarea></label>
        </template>
        <p v-if="modalError" class="message error" role="alert">{{ modalError }}</p>
        <p v-if="autoStatus" aria-live="polite">{{ autoStatus }}</p>
        <div class="modal-actions"><button type="button" @click="modal.close()" :disabled="busy">取消</button><button class="primary" type="submit" :disabled="busy">{{ busy ? '正在处理…' : modalKind === 'create' ? (form.autoDispatch ? '保存并自动派审' : '保存并预测') : modalKind === 'confirm' ? '确认并保存' : '保存修改' }}</button></div>
      </form>
    </dialog>
  </div>
</template>
