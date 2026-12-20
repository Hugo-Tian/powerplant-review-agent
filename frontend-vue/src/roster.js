// 8 位多机组虚构专工名册（4 专业 × #1/#2 与 #3/#4 两组机组）
// 角色集合仍为 4 类（汽轮机/电气/锅炉/热控），红灯多专家按角色去重并行，几乎不增加额外 token，同时激活“本机组必推 + 他机组同类参考”
export const PLANT_PROFILES = [
  {
    user_id: 'synthetic-turbine',
    name: '张伟',
    role: '汽轮机专工',
    responsible_units: ['#1', '#2'],
    device_interests: { TURBINE: 1.0, FWP: 0.7, DEH_CTRL: 0.6 },
    mfr_interests: {},
    fault_interests: { FAULT_VIBRATION: 0.8 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-electric',
    name: '周明',
    role: '电气专工',
    responsible_units: ['#1', '#2'],
    device_interests: { TRANSFORMER: 1.0, AUX_TRANSFORMER: 0.9, GENERATOR: 0.8, EXCITER: 0.9 },
    mfr_interests: {},
    fault_interests: { FAULT_ELECTRICAL: 0.8 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-boiler',
    name: '赵强',
    role: '锅炉专工',
    responsible_units: ['#1', '#2'],
    device_interests: { BOILER: 1.0, FWP: 0.8 },
    mfr_interests: {},
    fault_interests: { FAULT_LEAKAGE: 0.8 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-instrument',
    name: '刘洋',
    role: '热控专工',
    responsible_units: ['#1', '#2'],
    device_interests: { INSTRUMENT: 1.0, DCS: 1.0 },
    mfr_interests: {},
    fault_interests: { FAULT_CONTROL: 0.8 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-turbine-34',
    name: '李涛',
    role: '汽轮机专工',
    responsible_units: ['#3', '#4'],
    device_interests: { TURBINE: 1.0, CONDENSER: 0.6, GOV_CTRL: 0.7 },
    mfr_interests: {},
    fault_interests: { FAULT_VIBRATION: 0.75 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-electric-34',
    name: '陈浩',
    role: '电气专工',
    responsible_units: ['#3', '#4'],
    device_interests: { TRANSFORMER: 0.95, GENERATOR: 0.85, EXCITER: 0.9 },
    mfr_interests: {},
    fault_interests: { FAULT_ELECTRICAL: 0.8 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-boiler-34',
    name: '孙磊',
    role: '锅炉专工',
    responsible_units: ['#3', '#4'],
    device_interests: { BOILER: 1.0, SCR: 0.6, FGD: 0.55 },
    mfr_interests: {},
    fault_interests: { FAULT_LEAKAGE: 0.8 },
    keyword_interests: {},
    personal_tags: [],
  },
  {
    user_id: 'synthetic-instrument-34',
    name: '吴敏',
    role: '热控专工',
    responsible_units: ['#3', '#4'],
    device_interests: { INSTRUMENT: 1.0, DCS: 0.95, DEH_CTRL: 0.65 },
    mfr_interests: {},
    fault_interests: { FAULT_CONTROL: 0.85 },
    keyword_interests: {},
    personal_tags: [],
  },
]

// 一键填演示样例（全部为虚构模拟工单）
export const DEMO_TEMPLATES = [
  {
    label: '励磁双通道故障（低报紧急）',
    title: '【模拟】#1机励磁调节器通道故障',
    content: '本条为虚构演示工单。#1机励磁调节器 A、B 两个通道相继报故障，已切至手动方式运行，无功调节失去自动跟踪。',
    defect_status: 'present',
    level: '普通',
    unit: '#1',
  },
  {
    label: '汽轮机房高厂变（地点歧义）',
    title: '【模拟】#1机汽轮机房内高厂变母线桥架接头测温偏高',
    content: '本条为虚构演示工单。巡检发现#1机汽轮机房6米层通道旁的高厂变低压侧母线桥架接头红外测温达86℃，较正常偏高，汽轮机本体及辅助系统运行均无异常。',
    defect_status: 'present',
    level: '普通',
    unit: '#1',
  },
  {
    label: '主变冷却器退出（未见高危）',
    title: '【模拟】#1机主变冷却器异常退出且油温持续上涨',
    content: '本条为虚构演示工单。#1机主变压器两组冷却器电源异常退出，上层油温已从68℃升至89℃且仍在快速上涨，现场检查冷却风扇均未运转，存在主变超温跳闸风险。',
    defect_status: 'present',
    level: '普通',
    unit: '#1',
  },
  {
    label: '常规巡检正常（绿灯免调）',
    title: '【模拟】#1机汽轮机日常巡检记录正常',
    content: '本条为虚构演示工单。#1机汽轮机各轴承温度、振动及润滑油压均在正常范围内，无渗漏与异音，运行平稳。',
    defect_status: 'absent',
    level: '',
    unit: '#1',
  },
]

export function shortUnitRole(person, fallbackUnits = []) {
  const units = person.responsible_units?.length ? person.responsible_units : fallbackUnits
  const unitTag = units?.length ? units.join('/') : ''
  const roleShort = (person.role || '').replace(/专工$/, '')
  const who = person.name && person.name !== person.user_id ? `·${person.name}` : ''
  return `${unitTag ? unitTag + ' ' : ''}${roleShort}${who}`.trim() || person.user_id
}
