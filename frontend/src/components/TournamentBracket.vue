<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  teamName,
  tournamentGroupName,
  localTime,
  type Team,
  type Match,
  type Registration,
} from "../services/tournaments";
import {
  bracketLayout,
  personalDraw,
  roundLabel,
} from "../services/tournament-preview";
const props = withDefaults(
  defineProps<{
    teams: Team[];
    matches: Match[];
    registrations?: Registration[];
    myUserId?: string;
    allGroups?: boolean;
    goldSilver?: boolean;
  }>(),
  { registrations: () => [], allGroups: false },
);
const group = ref(1);
const groups = computed(() =>
  [...new Set(props.matches.map((m) => m.group_no))].sort((a, b) => a - b),
);
const mineInfo = computed(() =>
  personalDraw(props.teams, props.matches, props.myUserId, props.goldSilver),
);
watch(
  [groups, () => mineInfo.value?.groupNo],
  ([available, mineGroup], [, priorMine]) => {
    if (!available.includes(group.value) || (mineGroup && mineGroup !== priorMine && group.value === (priorMine ?? 1))) {
      group.value = mineGroup || available[0] || 1;
    }
  },
  { immediate: true },
);
const displayed = computed(() =>
  props.allGroups ? groups.value : [group.value],
);
const layouts = computed(() =>
  displayed.value.map((g) => ({
    group: g,
    ...bracketLayout(props.matches, g),
  })),
);
function name(id?: number | null) {
  return teamName(props.teams, id, props.registrations);
}
function mine(id?: number | null) {
  return props.teams
    .find((t) => t.id === id)
    ?.user_ids?.includes(props.myUserId || "");
}
function sourceLabel(match: Match, side: "a" | "b") {
  const key = match[`source_${side}`];
  if (!key) return "轮空";
  const parent = props.matches.find(m => m.key === key);
  if (!props.goldSilver || !parent || parent.group_no === match.group_no)
    return match.source_outcome === "loser" ? "前置负者" : "前置胜者";
  return match.group_no === 4 ? `${tournamentGroupName(parent.group_no, true)}冠军`
    : `首轮第 ${parent.position + 1} 场${match.source_outcome === "loser" ? "败者" : "胜者"}`;
}
</script>
<template>
  <view class="bracket">
    <view v-if="mineInfo" class="my-position"
      ><text
        >我的签位：{{ tournamentGroupName(mineInfo.groupNo, goldSilver) }} ·
        {{ mineInfo.half }}</text
      ><wd-button
        size="small"
        variant="plain"
        @click="group = mineInfo.groupNo"
        >定位我的分组</wd-button
      ></view
    >
    <view v-if="groups.length > 1 && !allGroups" class="group-picker"
      ><wd-button
        v-for="g in groups"
        :key="g"
        size="small"
        :variant="g === group ? 'base' : 'plain'"
        @click="group = g"
        >{{ tournamentGroupName(g, goldSilver) }}</wd-button
      ></view
    >
    <text v-if="!matches.length" class="muted"
      >待管理员抽签，签位将在正式发布后显示</text
    >
    <view v-for="layout in layouts" :key="layout.group" class="group-section">
      <text v-if="allGroups" class="group-badge">{{ tournamentGroupName(layout.group, goldSilver) }}</text>
      <scroll-view scroll-x class="tree-scroll">
        <view class="round-labels" :style="{ width: layout.width + 'px' }"
          ><text v-for="r in layout.rounds" :key="r" class="round-title">{{
            roundLabel(
              matches,
              layout.nodes.find(
                (n) => n.match.round_no === r && n.match.kind !== "third_place",
              )!.match,
              goldSilver,
            )
          }}</text></view
        >
        <view
          class="tree"
          :style="{ width: layout.width + 'px', height: layout.height + 'px' }"
        >
          <view v-for="edge in layout.edges" :key="edge.key" class="connector">
            <view
              class="line horizontal"
              :style="{
                left: edge.x + 'px',
                top: edge.from + 'px',
                width: '25px',
              }"
            />
            <view
              class="line vertical"
              :style="{
                left: edge.x + 25 + 'px',
                top: Math.min(edge.from, edge.to) + 'px',
                height: Math.abs(edge.to - edge.from) + 'px',
              }"
            />
            <view
              class="line horizontal"
              :style="{
                left: edge.x + 25 + 'px',
                top: edge.to + 'px',
                width: edge.targetX - edge.x - 25 + 'px',
              }"
            />
          </view>
          <view
            v-for="node in layout.nodes"
            :key="node.match.key"
            class="match-card"
            :class="{
              mine: mine(node.match.team_a_id) || mine(node.match.team_b_id),
            }"
            :style="{ left: node.x + 'px', top: node.y + 'px' }"
          >
            <text class="match-label">{{
              node.match.kind === "third_place"
                ? "季军赛"
                : node.match.kind === "advance"
                  ? "轮空签位"
                : node.match.id
                  ? "场次 #" + node.match.id
                  : "对阵 " + (node.match.position + 1)
            }}</text>
            <view
              class="entrant"
              :class="{
                winner:
                  node.match.winner_id &&
                  node.match.winner_id === node.match.team_a_id,
              }"
              >{{ name(node.match.team_a_id)
              }}<text v-if="!node.match.team_a_id" class="source">{{
                " · " + sourceLabel(node.match, "a")
              }}</text></view
            >
            <view
              class="entrant"
              :class="{
                winner:
                  node.match.winner_id &&
                  node.match.winner_id === node.match.team_b_id,
              }"
              >{{ name(node.match.team_b_id)
              }}<text v-if="!node.match.team_b_id" class="source">{{
                " · " + sourceLabel(node.match, "b")
              }}</text></view
            >
            <text class="match-footer"
              >{{
                node.match.status === "bye"
                  ? "轮空晋级"
                  : node.match.kind === "advance" ? "待确定晋级队伍" : node.match.score || "待比赛"
              }}{{ node.match.is_draw ? " · 平局" : ""
              }}{{ node.match.walkover ? " · 弃权" : "" }}</text
            >
            <text v-if="node.match.court || node.match.scheduled_at" class="match-time">{{ node.match.court || "待排场" }} · {{ localTime(node.match.scheduled_at) }}</text>
          </view>
        </view>
      </scroll-view>
    </view>
  </view>
</template>
<style scoped>
.bracket {
  width: 100%;
}
.group-picker,
.my-position {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin: 16px 0;
}
.my-position {
  padding: 12px;
  background: var(--playnow-brand-soft);
  border: 1px solid var(--playnow-card-border);
  color: var(--playnow-brand);
  border-radius: 10px;
  font-size: 13px;
}
.group-section {
  padding: 20px 0;
  border-bottom: 1px solid var(--playnow-card-border);
}
.group-badge {
  display: inline-block;
  padding: 6px 12px;
  margin-bottom: 20px;
  background: var(--playnow-brand);
  color: #fff;
  border-radius: 8px;
  font-size: 13px;
  line-height: 20px;
  font-weight: 600;
}
.tree-scroll {
  width: 100%;
}
.round-labels {
  display: flex;
  padding-bottom: 20px;
}
.round-title {
  width: 210px;
  margin-right: 50px;
  flex-shrink: 0;
  text-align: center;
  color: #527260;
  font-size: 13px;
  line-height: 20px;
  font-weight: 600;
}
.tree {
  position: relative;
}
.match-card {
  position: absolute;
  box-sizing: border-box;
  width: 210px;
  height: 132px;
  border: 1px solid var(--playnow-card-border, var(--playnow-card-border));
  border-radius: var(--playnow-card-radius, 14px);
  background: #fff;
  color: var(--playnow-text);
  box-shadow: 0 2px 6px rgba(18,62,41,.035);
  overflow: hidden;
  z-index: 1;
}
.match-card.mine {
  border: 2px solid var(--playnow-brand);
  background: #f0f8f3;
}
.match-label {
  display: block;
  padding: 4px 10px;
  color: var(--playnow-muted);
  background: #f2f7f4;
  font-size:12px;
  line-height: 16px;
}
.entrant {
  height: 34px;
  box-sizing: border-box;
  padding: 7px 10px;
  border-top: 1px solid #e5eee8;
  font-size: 13px;
  line-height: 19px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.winner {
  color: var(--playnow-brand);
  font-weight: 700;
}
.source {
  font-size:12px;
  color: var(--playnow-muted);
}
.match-footer {
  display: block;
  font-size:12px;
  line-height: 16px;
  color: var(--playnow-brand);
  font-weight: 600;
  padding: 2px 10px;
}
.match-time { display: block; font-size:12px; line-height: 14px; color: var(--playnow-muted); padding: 0 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.line {
  position: absolute;
  background: #c6dace;
}
.horizontal {
  height: 1px;
}
.vertical {
  width: 1px;
}
.muted {
  display: block;
  font-size: 12px;
  color: var(--playnow-muted);
}
</style>
