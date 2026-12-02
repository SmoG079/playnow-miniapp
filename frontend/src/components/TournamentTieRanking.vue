<script setup lang="ts">
import { getCurrentInstance, ref } from "vue";
import type { Tournament } from "../services/tournaments";

type Rank = Tournament["rankings"][number] & { teamName: string };
const props = defineProps<{ rows: Rank[]; busy: boolean }>();
const emit = defineEmits<{ save: [teamIds: number[]]; cancel: [] }>();
const rows = ref([...props.rows]);
const dragged = ref(-1);
const target = ref(-1);
const instance = getCurrentInstance();
let bounds: { top?: number; bottom?: number }[] = [];

function start(index: number) {
  if (props.busy) return;
  dragged.value = target.value = index;
  uni.createSelectorQuery().in(instance?.proxy).selectAll(".tie-row").boundingClientRect(rects => {
    bounds = (Array.isArray(rects) ? rects : []);
  }).exec();
}

function move(event: TouchEvent & { detail?: { touches?: ArrayLike<{ clientY: number }> } }) {
  const y = (event.detail?.touches?.[0] || event.touches?.[0])?.clientY;
  if (dragged.value < 0 || y == null) return;
  const index = bounds.findIndex(rect => rect.top != null && rect.bottom != null && rect.top <= y && y <= rect.bottom);
  const from = rows.value[dragged.value];
  const to = rows.value[index];
  target.value = to?.tie_unresolved && to.points === from.points ? index : dragged.value;
}

function cancelDrag() {
  dragged.value = target.value = -1;
  bounds = [];
}

function drop() {
  if (dragged.value >= 0 && target.value !== dragged.value && !props.busy) {
    const [row] = rows.value.splice(dragged.value, 1);
    rows.value.splice(target.value, 0, row);
  }
  cancelDrag();
}
</script>

<template>
  <view class="tie-editor">
    <text class="section-title">确认第 {{ rows[0]?.group_no }} 组排名</text>
    <text class="muted">拖动右侧手柄调整同分队伍的顺序。</text>
    <view v-for="(row, index) in rows" :key="row.team_id" class="tie-row"
      :class="{ 'tie-row-dragged': dragged === index, 'tie-row-target': target === index && dragged !== index }">
      <text class="tie-place">第 {{ index + 1 }} 名</text>
      <text class="tie-name">{{ row.teamName }}</text>
      <text class="tie-points">{{ row.points }} 分</text>
      <view v-if="row.tie_unresolved" class="tie-handle" aria-label="拖动调整排名"
        @touchstart.stop="start(index)" @touchmove.stop.prevent="move" @touchend.stop="drop" @touchcancel.stop="cancelDrag">☰</view>
      <view v-else class="tie-handle" />
    </view>
    <view class="tie-actions">
      <wd-button variant="plain" :disabled="busy" @click="emit('cancel')">取消</wd-button>
      <wd-button :loading="busy" :disabled="dragged >= 0" @click="emit('save', rows.map(row => row.team_id))">确认排名</wd-button>
    </view>
  </view>
</template>

<style scoped>
.tie-editor { display: flex; flex-direction: column; gap: 12px; background: var(--playnow-surface); border: 1px solid var(--playnow-card-border); border-radius: var(--playnow-card-radius); padding: 16px; }
.tie-row { display: flex; align-items: center; gap: 8px; min-height: 48px; border-bottom: 1px solid var(--playnow-card-border); }
.tie-place, .tie-points { font-size: 13px; flex: none; }
.tie-name { flex: 1; overflow-wrap: anywhere; }
.tie-handle { flex: none; width: 44px; line-height: 44px; text-align: center; color: var(--playnow-brand); touch-action: none; }
.tie-row-dragged { opacity: .45; }
.tie-row-target { background: #e6f5eb; }
.tie-actions { display: flex; justify-content: flex-end; gap: 8px; }
</style>
