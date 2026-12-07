<script setup lang="ts">
import { computed, ref, watch } from "vue";
import InfoSheet from "./InfoSheet.vue";
import { formatNames, formatDescriptions, type TournamentFormat } from "../services/tournaments";

const open = defineModel<boolean>({ required: true });
const props = defineProps<{ selected: TournamentFormat }>();
const active = ref<TournamentFormat>(props.selected);
const formatOptions = (Object.keys(formatNames) as TournamentFormat[]).map(value => ({ value, label: formatNames[value] }));
const activeFormat = computed(() => ({ label: formatNames[active.value], description: formatDescriptions[active.value] }));
watch(open, value => { if (value) active.value = props.selected; });
</script>

<template>
  <InfoSheet v-model="open" title="赛制介绍">
      <view class="format-tabs">
        <button v-for="option in formatOptions" :id="'guide-' + option.value" :key="option.value" :class="{selected: option.value === active}" :aria-pressed="option.value === active" @click="active = option.value">{{ option.label }}</button>
      </view>
      <view class="format-summary">
        <text class="format-name">{{ activeFormat.label }}</text>
        <text class="format-copy">{{ activeFormat.description }}</text>
      </view>
      <view v-if="active === 'gold_silver'" class="diagram split" aria-label="八人首轮后分金组和银组淘汰">
        <view class="diagram-start"><text>首轮</text><text class="node-note">8 人 · 4 场</text></view>
        <view class="split-lines"><view /><view /></view>
        <view class="diagram-columns">
          <view class="diagram-node gold"><text class="node-source">首轮 4 位胜者</text><text class="node-title">金组</text><text class="node-note">半决赛 → 决赛</text></view>
          <view class="diagram-node silver"><text class="node-source">首轮 4 位败者</text><text class="node-title">银组</text><text class="node-note">半决赛 → 决赛</text></view>
        </view>
        <view class="diagram-outcomes"><text>金组冠亚军</text><text>银组冠亚军</text></view>
        <text class="bronze-caption">若开启季军赛，两组各加一场。</text>
        <view class="overall-preview"><text class="overall-caption">可选总决赛</text><text>金组冠军 vs 银组冠军</text></view>
      </view>
      <view v-else-if="active === 'knockout'" class="diagram">
        <view class="simple-source"><text>A 对 B</text><text>C 对 D</text></view>
        <view class="branch-down"><view /><view /></view>
        <view class="diagram-start"><text>两场胜者进入决赛</text><text class="node-note">决赛胜者获得冠军</text></view>
      </view>
      <view v-else-if="active === 'round_robin'" class="diagram">
        <view class="round-grid">
          <view class="round-grid-row"><text></text><text>A</text><text>B</text><text>C</text></view>
          <view class="round-grid-row"><text>A</text><text class="empty">—</text><text class="play">交手</text><text class="play">交手</text></view>
          <view class="round-grid-row"><text>B</text><text class="empty">·</text><text class="empty">—</text><text class="play">交手</text></view>
          <view class="round-grid-row"><text>C</text><text class="empty">·</text><text class="empty">·</text><text class="empty">—</text></view>
        </view>
        <text class="diagram-foot">3 人示例 · 共 3 场</text>
      </view>
      <view v-else class="diagram">
        <view class="simple-source"><text>A 组循环赛</text><text>B 组循环赛</text></view>
        <view class="branch-down"><view /><view /></view>
        <view class="diagram-start"><text>各组优胜者晋级</text><text class="node-note">半决赛 → 决赛 → 冠军</text></view>
      </view>
  </InfoSheet>
</template>

<style scoped>
.format-tabs { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; }
.format-tabs button { margin:0; padding:0 8px; border:1px solid #e1e7e3; border-radius:9px; background:#fff; color:#42574b; min-height:36px; font-size:13px; line-height:34px; }
.format-tabs button::after { border:0; }
.format-tabs button.selected { color:#147553; background:#e8f1ec; border-color:#a9cdb9; font-weight:650; }
.format-summary { margin:16px 0 14px; }
.format-name,.format-copy { display:block; }
.format-name { font-size:17px; font-weight:650; line-height:25px; }
.format-copy { color:#536a5d; font-size:13px; line-height:21px; margin-top:3px; }
.diagram { background:#f5f7f6; border:1px solid #e1e7e3; border-radius:12px; padding:13px 12px; color:#20342b; font-size:13px; }
.diagram-start { width:152px; box-sizing:border-box; margin:0 auto; text-align:center; padding:6px 10px; border-radius:8px; border:1px solid #d9e6de; background:#fff; font-weight:650; }
.node-note { display:block; color:#536a5d; font-weight:400; font-size:11px; line-height:16px; }
.split-lines,.branch-down { display:flex; justify-content:center; align-items:stretch; height:15px; }
.split-lines view,.branch-down view { width:25%; box-sizing:border-box; border:1px solid #9fb2a7; border-bottom:0; margin-top:7px; }
.split-lines view:first-child,.branch-down view:first-child { border-right:0; border-top-left-radius:4px; }
.split-lines view:last-child,.branch-down view:last-child { border-left:0; border-top-right-radius:4px; }
.branch-down { transform:rotate(180deg); }
.diagram-columns,.diagram-outcomes,.simple-source { display:grid; grid-template-columns:1fr 1fr; gap:9px; }
.diagram-node { text-align:center; padding:6px; border:1px solid; border-radius:8px; }
.diagram-node.gold { background:#fff4d7; border-color:#e7ce8d; color:#614509; }
.diagram-node.silver { background:#eaf0f5; border-color:#cbd7e2; color:#354b5d; }
.node-source { display:block; font-size:11px; line-height:17px; }
.node-title { display:block; font-size:15px; font-weight:650; line-height:21px; }
.diagram-outcomes text { text-align:center; font-size:11px; line-height:23px; }
.overall-preview { display:flex; align-items:center; justify-content:space-between; padding:7px 9px; border:1px dashed #a8b9af; border-radius:7px; margin-top:3px; font-size:11px; color:#476054; }
.overall-caption { font-weight:650; }
.simple-source text { text-align:center; padding:10px 4px; border:1px solid #d9e6de; border-radius:8px; background:#fff; font-weight:550; }
.round-grid-row { display:grid; grid-template-columns:repeat(4,1fr); gap:3px; margin-bottom:3px; text-align:center; }
.round-grid-row text { padding:3px; color:#476054; font-weight:600; font-size:11px; }
.round-grid-row .play { background:#dceee3; border-radius:4px; }
.round-grid-row .empty { color:#6f8077; }
.diagram-foot { display:block; text-align:center; margin-top:8px; color:#536a5d; font-size:11px; }
.bronze-caption { display:block; text-align:center; font-size:11px; color:#536a5d; margin-bottom:4px; }
</style>
