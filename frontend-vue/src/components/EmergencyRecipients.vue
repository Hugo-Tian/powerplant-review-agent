<script setup>
defineProps({
  alert: { type: Object, required: true },
  label: {
    type: Function,
    default: p => [p.name || p.user_id, p.role, p.responsible_units?.join('/')].filter(Boolean).join(' · '),
  },
})
const selected = defineModel({ type: Array, default: () => [] })
</script>

<template>
  <div class="alert-roster">
    <p v-if="alert.notified?.length">已站内预警 {{ alert.notified.length }} 人 · {{ alert.notified.map(label).join('、') }}</p>
    <p v-else>暂无站内预警记录，请核对机组及在册人员。</p>
    <fieldset v-if="alert.additional_candidates?.length">
      <legend>核对漏推 · 确认紧急时补发</legend>
      <label v-for="p in alert.additional_candidates" :key="p.user_id">
        <input type="checkbox" v-model="selected" :value="p.user_id" />
        {{ label(p) }}
      </label>
      <p v-if="selected.length">已选 {{ selected.length }} 人，确认后只补发给 {{ alert.additional_candidates.filter(p => selected.includes(p.user_id)).map(p => p.name || p.user_id).join('、') }}。</p>
    </fieldset>
  </div>
</template>

<style scoped>
.alert-roster { margin: 8px 0; font-size: 13px; line-height: 1.6; overflow-wrap: anywhere; }
fieldset { border: 1px solid var(--line); border-radius: 6px; padding: 6px 10px; margin: 8px 0 0; min-width: 0; }
legend { font-weight: 600; padding: 0 4px; }
label { display: inline-flex; align-items: center; gap: 6px; padding: 4px 12px 4px 0; cursor: pointer; }
input { width: 16px; height: 16px; accent-color: var(--red); }
</style>
