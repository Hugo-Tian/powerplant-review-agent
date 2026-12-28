<script setup>
import { ref, watch } from 'vue'
import Thermal from './App.vue'
import Wind from './components/WindView.vue'

const plant = ref(sessionStorage.getItem('demo.plant') === 'wind' ? 'wind' : 'thermal')
watch(plant, value => sessionStorage.setItem('demo.plant', value))
</script>

<template>
  <KeepAlive>
    <component :is="plant === 'wind' ? Wind : Thermal">
      <template #plant>
        <label class="plant-switch">电厂类型
          <select v-model="plant" aria-label="电厂类型">
            <option value="thermal">火电厂</option>
            <option value="wind">风电场</option>
          </select>
        </label>
      </template>
    </component>
  </KeepAlive>
</template>

<style>
.plant-switch { display: flex; align-items: center; gap: 8px; margin: 0 14px 20px; font-size: 12px; color: #c3d4dd; }
.plant-switch select { flex: 1; background: #243f4f; border-color: #496677; color: white; font-size: 14px; padding: 6px; }
.plant-switch select:focus-visible { outline-color: #ffce58; }
@media (max-width: 760px) {
  .plant-switch { margin: 0 0 0 auto; }
  .rail .nav-items { flex-basis: 100%; overflow-x: auto; }
  .rail .nav-items button { flex-shrink: 0; }
}
</style>
