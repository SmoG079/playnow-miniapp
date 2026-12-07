<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { onShareAppMessage, onLoad, onShow, onHide, onUnload, onReachBottom, onPullDownRefresh } from "@dcloudio/uni-app";
import AppShell from "../../components/AppShell.vue";
import ActivityCard from "../../components/ActivityCard.vue";
import { request, type PageResult } from "../../services/api";
import { useSession } from "../../stores/session";
import { openPage } from "../../utils/navigation";
import { localTime, teamName, getTournament, tournamentGroupName } from "../../services/tournaments";
import { activityQuery, registrationLabel } from "../../domain/my-activities";
import { activityPollDelay } from "../../domain/activity-polling";
import { enableActivitySharing, homeShare } from "../../utils/share";

// #ifdef MP-WEIXIN
onShow(() => enableActivitySharing(false));
onShareAppMessage(homeShare);
// #endif
const session = useSession();
const kinds = [
  { value: "all", label: "全部" },
  { value: "tournament", label: "比赛" },
  { value: "post", label: "约球" },
] as const;
type ActivityKindFilter = typeof kinds[number]["value"];
const relation = ref("joined"), kind = ref<ActivityKindFilter>("all"), phase = ref("all"), keyword = ref("");
const kindLabel = computed(() => kind.value === "all" ? "活动" : kind.value === "tournament" ? "比赛" : "约球");
const hasFilters = computed(() => kind.value !== "all" || phase.value !== "all" || !!keyword.value.trim());
const items = ref<any[]>([]), page = ref(1), more = ref(true), loading = ref(false), failed = ref(false);
const failureMessage = ref("活动暂时无法加载");
const expanded = ref<number | null>(null), personal = ref<any>(null), personalLoading = ref(false), personalError = ref("");
const phaseOptions = computed(() => [{value:"all",label:"全部"},{value:"open",label:"报名中"},...(kind.value !== "post" ? [{value:"registration_closed",label:"等待开始"},{value:"ongoing",label:"比赛进行中"}] : []),{value:"ended",label:"已结束"}, ...(relation.value === "joined" ? [{value:"review",label:"待审核"}] : [])]);
let visible = false, loadVersion = 0, detailVersion = 0, refreshing = false;
let searchTimer: ReturnType<typeof setTimeout> | undefined, refreshTimer: ReturnType<typeof setTimeout> | undefined;
onLoad(q => { if (q?.relation === "published") relation.value = "published"; });
async function load(append = false, silent = false) {
  if (!visible || (append && (loading.value || !more.value))) return;
  const version = ++loadVersion, userId = session.user?.id;
  if (!silent) loading.value = true;
  const nextPage = append ? page.value + 1 : 1;
  try {
    const result = await request<PageResult<any>>(activityQuery(kind.value,relation.value,phase.value,keyword.value,nextPage));
    if (version !== loadVersion || !visible || session.user?.id !== userId) return;
    items.value = append ? [...items.value,...result.items] : result.items;
    page.value = nextPage; more.value = items.value.length < (result.total || 0); failed.value = false;
    if (expanded.value != null && !items.value.some(r => r.id === expanded.value)) { expanded.value = null; personal.value = null; detailVersion++; }
  } catch (error: any) {
    if (version === loadVersion && visible) {
      failed.value = true;
      failureMessage.value = error.statusCode === 404 ? "活动查询服务尚未更新，请稍后重试" : (error.message || "活动加载失败");
      if (!silent) uni.showToast({title:failureMessage.value,icon:"none"});
    }
  } finally { if (version === loadVersion) { loading.value = false; if (!refreshing) scheduleRefresh(); } }
}
function reset() {
  clearTimeout(searchTimer); expanded.value = null; personal.value = null; detailVersion++; items.value = []; more.value = true; void load();
}
function selectRelation(value: string) { if (relation.value === value) return; relation.value = value; phase.value = "all"; reset(); }
function selectPhase(value: string) { if (phase.value === value) return; phase.value = value; reset(); }
function selectKind(value: ActivityKindFilter) {
  if (kind.value === value) return;
  kind.value = value;
  phase.value = "all";
  reset();
}
watch(keyword, () => { clearTimeout(searchTimer); searchTimer = setTimeout(reset,300); });
async function loadPersonal(silent = false) {
  if (expanded.value == null) return;
  const id = expanded.value, version = ++detailVersion, userId = session.user?.id;
  if (!silent) personalLoading.value = true;
  try {
    const detail = await getTournament(id);
    if (!visible || version !== detailVersion || expanded.value !== id || session.user?.id !== userId) return;
    const provisional = !detail.draw_published && !!detail.participant_preview;
    if (provisional) { detail.teams = detail.participant_preview!.teams; detail.matches = detail.participant_preview!.matches; }
    const position = provisional ? detail.participant_preview?.my_draw : detail.my_draw;
    const mine = detail.teams.find(team => team.user_ids?.includes(userId || ""));
    personal.value = { ...detail, my_draw: position, provisional, personalTeam: mine, personalMatches: position?.matches || [] };
    personalError.value = "";
  } catch (error:any) { if (version === detailVersion && visible) personalError.value = error.message || "对阵暂时无法加载"; }
  finally { if (version === detailVersion) personalLoading.value = false; }
}
function showPersonal(item: any) {
  if (expanded.value === item.id) { expanded.value = null; personal.value = null; detailVersion++; return; }
  expanded.value = item.id; personal.value = null; personalError.value = ""; void loadPersonal();
}
function matchResult(match:any) {
  const id = personal.value?.personalTeam?.id || personal.value?.my_draw?.team_id;
  if(match.status === "bye") return "轮空晋级";
  if(match.winner_id) return `${match.score || ""} · ${match.winner_id === id ? "胜" : "负"}${match.walkover ? "（弃权）" : ""}`;
  return match.is_draw ? `${match.score || ""} · 平局` : match.score || "待比赛";
}
function opponent(match:any) {
  const id = personal.value?.personalTeam?.id || personal.value?.my_draw?.team_id;
  return teamName(personal.value?.teams || [],match.team_a_id === id ? match.team_b_id : match.team_a_id,personal.value?.registrations || []);
}
async function closeActivity(item:any) {
  const result = await uni.showModal({ title: item.kind === "tournament" ? "关闭比赛" : "关闭约球", content: "关闭后停止报名，活动将从广场移除。", editable:item.kind === "tournament", placeholderText:"请填写关闭原因" });
  if (!result.confirm) return;
  const reason = (result.content || "").trim();
  if (item.kind === "tournament" && !reason) return uni.showToast({title:"请填写关闭原因",icon:"none"});
  try {
    await request(item.kind === "tournament" ? `/tournaments/${item.id}/cancel` : `/posts/${item.id}/close`,{method:"POST",data:item.kind === "tournament" ? {reason} : undefined});
    await load();
  } catch (error:any) { uni.showToast({title:error.message || "关闭失败，请重试",icon:"none"}); }
}
function stop() { visible=false; loadVersion++; detailVersion++; clearTimeout(searchTimer); clearTimeout(refreshTimer); refreshTimer=undefined; loading.value=false; }
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer=undefined;
  if (!visible || !session.loggedIn) return;
  refreshTimer=setTimeout(async () => {
    if (!visible) return;
    if (refreshing || loading.value) { scheduleRefresh(); return; }
    refreshing=true;
    try { if (page.value === 1) await load(false,true); await loadPersonal(true); }
    finally { refreshing=false; scheduleRefresh(); }
  },activityPollDelay(items.value));
}
onShow(async () => {
  stop(); visible=true;
  if (!session.requireLogin("/pages/profile/my-activities")) return;
  try { await session.fetchUser(); await load(); }
  catch { failed.value=true; }
  scheduleRefresh();
});
onHide(stop);onUnload(stop);onReachBottom(() => load(true));
onPullDownRefresh(() => load().finally(() => uni.stopPullDownRefresh()));
</script>
<template>
  <AppShell back title="我的活动"><view class="content list-content my-activities">
    <view class="activity-search"><wd-search v-model="keyword" placeholder="搜索活动名称或编号" hide-cancel placeholder-left @search="reset" /></view>
    <view class="relation-tabs"><button :class="{selected:relation === 'joined'}" @click="selectRelation('joined')">我参加的</button><button :class="{selected:relation === 'published'}" @click="selectRelation('published')">我发布的</button></view>
    <view class="kind-options" aria-label="活动类型">
      <button v-for="option in kinds" :key="option.value" class="filter-pill"
        :class="{ selected: kind === option.value }" :aria-pressed="kind === option.value"
        @click="selectKind(option.value)">{{ option.label }}</button>
    </view>
    <view class="activity-filters"><view class="phase-wrap"><scroll-view scroll-x class="phase-scroll"><view class="phase-options"><button v-for="option in phaseOptions" :key="option.value" class="filter-pill" :class="{selected:phase === option.value}" @click="selectPhase(option.value)">{{ option.label }}</button></view></scroll-view><view class="phase-fade" /></view></view>
    <ActivityCard v-for="item in items" :key="item.id" :item="item" :kind="item.kind" @open="openPage(`/pages/common/${item.kind === 'tournament' ? 'tournament' : 'post'}-detail?id=${item.id}`)">
      <view v-if="(relation === 'joined' && (item.registration || item.kind === 'tournament')) || (relation === 'published' && item.can_manage)" class="activity-card-extras">
      <view v-if="relation === 'joined' && item.registration" class="registration-line"><text class="registration-state" :class="{pending:registrationLabel(item) === '待审核'}">{{ registrationLabel(item) }}</text><text v-if="item.registration.review_reason" class="muted small">{{ item.registration.review_reason }}</text></view>
      <view class="row activity-actions"><wd-button v-if="relation === 'joined' && item.kind === 'tournament'" size="small" variant="text" @click="showPersonal(item)">{{ expanded === item.id ? '收起我的对阵' : '我的分组与对阵' }}</wd-button><template v-if="relation === 'published' && item.can_manage"><wd-button size="small" variant="text" @click="openPage(`/pages/profile/applications?kind=${item.kind}`)">处理报名</wd-button><wd-button v-if="item.kind === 'tournament' && item.phase !== 'ended'" size="small" variant="text" @click="openPage(`/pages/publish/tournament-create?id=${item.id}`)">编辑比赛</wd-button><wd-button v-if="item.phase !== 'ended'" size="small" variant="plain" @click="closeActivity(item)">关闭{{ item.kind === 'tournament' ? '比赛' : '约球' }}</wd-button></template></view>
      <view v-if="expanded === item.id" class="personal-detail"><text v-if="personalLoading" class="muted small">正在加载对阵…</text><view v-else-if="personalError"><text class="muted small">{{ personalError }}</text><wd-button size="small" variant="text" @click="loadPersonal()">重试</wd-button></view><template v-else-if="personal"><text class="muted small">{{ personal.provisional ? '临时预览 · 正式对阵以发布签表为准' : ('签表 v' + personal.published_version) }}</text><text class="strong small">{{ personal.my_draw ? `${tournamentGroupName(personal.my_draw.group_no, personal.config?.format === "gold_silver")} · ${personal.my_draw.half}` : item.registration.requested_group ? `第 ${item.registration.requested_group} 组 · 待发布签表` : '自动分组 · 待发布签表' }}</text><view v-for="match in personal.personalMatches" :key="match.key" class="personal-match"><text>第 {{ match.round_no }} 轮 · 对手：{{ opponent(match) }}</text><text class="muted small">{{ matchResult(match) }} · {{ localTime(match.scheduled_at) }} · {{ match.court || '待排场' }}</text></view><text v-if="!personal.personalMatches.length" class="muted small">报名确认并完成抽签后，可查看自己的对阵。</text></template></view>
      </view>
    </ActivityCard>
    <view v-if="failed" class="empty-state"><text class="muted">{{ failureMessage }}</text><wd-button size="small" @click="load()">重试</wd-button></view><wd-empty v-else-if="!loading && !items.length"
      :tip="keyword.trim() || phase !== 'all' ? '当前筛选无结果' : `暂无${relation === 'published' ? '发布' : '参加'}的${kindLabel}`">
      <template v-if="hasFilters" #bottom>
        <button class="empty-type-action" @click="kind = 'all'; phase = 'all'; keyword = ''; reset()">清除筛选</button>
      </template>
    </wd-empty><text v-if="loading" class="muted loading-text">正在加载…</text>
  </view></AppShell>
</template>
<style scoped>
.relation-tabs button,
.kind-options .filter-pill,
.phase-options .filter-pill,
.empty-type-action {
  display: flex;
  align-items: center;
  justify-content: center;
  text-align: center;
}
.empty-type-action{margin:16px auto 0;background:transparent;min-height:44px;font-size:14px;color:var(--playnow-brand)}
.kind-options{display:flex;gap:8px;margin-bottom:10px}
.kind-options button{flex:1;margin:0;min-height:44px;padding:10px;font-size:14px;line-height:22px}
.kind-options button::after,.empty-type-action::after{border:0}

.activity-search{overflow:hidden;border:1px solid var(--playnow-card-border);border-radius:var(--playnow-card-radius);background:white;margin-bottom:22px}.relation-tabs{display:flex;padding:4px;border:1px solid var(--playnow-card-border);border-radius:12px;background:#fff;margin-bottom:16px}.relation-tabs button{flex:1;border:0;background:transparent;font-size:15px;font-weight:600;color:var(--playnow-muted);min-height:44px;line-height:24px;padding:10px 8px;margin:0;border-radius:9px}.relation-tabs button::after,.phase-options button::after{border:0}.relation-tabs button.selected{background:var(--playnow-brand);color:white}.activity-filters{display:flex;align-items:center;gap:10px;margin-bottom:20px}.phase-wrap{flex:1;min-width:0;position:relative;overflow:hidden}.phase-scroll{width:100%;white-space:nowrap}.phase-options{padding-right:20px}.phase-fade{position:absolute;top:0;right:0;bottom:0;width:18px;background:linear-gradient(90deg,rgba(245,247,246,0),var(--playnow-bg));pointer-events:none}.phase-options{display:flex;gap:8px}.phase-options button{flex-shrink:0;margin:0;min-height:44px;padding:11px 12px;font-size:13px;line-height:20px}.filter-pill.selected{background:#e8f1eb;border-color:var(--playnow-brand);color:var(--playnow-brand)}.registration-line{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:0;border-top:1px solid var(--playnow-card-border);padding-top:12px}.registration-state{font-size:13px;color:var(--playnow-brand)}.registration-state.pending{color:#9e7935}.activity-actions{justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:8px}.activity-actions:empty{display:none}.personal-detail{border-top:1px solid var(--playnow-card-border);margin-top:12px;padding-top:12px;display:flex;flex-direction:column;gap:8px}.personal-match{padding-top:10px;font-size:13px;line-height:1.6}.personal-match text{display:block}.loading-text{display:block;text-align:center;padding:20px}
</style>

<style scoped>
.activity-card-extras { padding: 0 16px 14px; }
</style>
