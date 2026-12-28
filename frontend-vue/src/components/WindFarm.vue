<script setup>
defineProps({ units: Object, selected: String })
defineEmits(['select'])
</script>

<template>
  <div class="farm" role="group" aria-label="风场分区，选择风机">
    <div v-for="zone in new Set(Object.values(units))" :key="zone" class="ridge">
      <b>{{ zone }}</b>
      <button v-for="id in Object.keys(units).filter(k => units[k] === zone)" :key="id"
              :aria-pressed="id === selected" @click="$emit('select', id)">
        <svg viewBox="0 0 80 78" aria-hidden="true">
          <path d="M38 71 39 30H41L42 71Z" fill="currentColor" />
          <g :transform="'rotate(' + (Number(id.slice(-1)) * 37) + ' 40 30)'">
            <path v-for="angle in [0,120,240]" :key="angle" :transform="'rotate(' + angle + ' 40 30)'"
                  d="M39 30 37.8 19 39.8 2Q40.2 0 40.6 2L41.5 22 41 30Z" fill="currentColor" />
          </g>
          <circle cx="40" cy="30" r="3.5" fill="currentColor" stroke="#e5f4f3"/>
          <path d="M18 72H62" stroke="currentColor" opacity=".55"/>
        </svg>
        {{ id }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.farm { display:grid; grid-template-columns:1fr 1fr; border:1px solid #b0cac9; border-radius:6px;
  background: linear-gradient(175deg,transparent 64%,#badbd84a 64%),linear-gradient(6deg,#c4e1dd 20%,transparent 20%),#edf6f5; }
.ridge { padding:10px 16px; display:flex; gap:8px; align-items:center; }
.ridge + .ridge { border-left:1px dashed #91b6b5; }
.ridge b { color:#395c65; padding-right:8px; white-space:nowrap; }
button { flex:1; background:transparent; color:#496c79; border:1px solid transparent; padding:5px; font:600 16px var(--num); }
button[aria-pressed=true] { color:#fff; background:#086e70; box-shadow:0 2px 6px #14373f20; }
button:hover:not([aria-pressed=true]) { background:#ffffffaa; }
svg { display:block; width:100%; height:70px; }
@media(max-width:920px) {
  .farm { grid-template-columns:1fr; }
  .ridge { padding:5px 10px; }
  .ridge + .ridge { border-left:0; border-top:1px dashed #91b6b5; }
  svg { height:36px; }
}
</style>
