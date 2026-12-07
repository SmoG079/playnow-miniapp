<script setup lang="ts">
import UtrVerifiedTag from "../../components/UtrVerifiedTag.vue";
import { utrStatus } from "../../services/utr";
import ChoiceSelect from "../../components/ChoiceSelect.vue";
import { paymentLabel, registrationNotice } from "../../domain/activity-payment";
import ParticipantIdentity from "../../components/ParticipantIdentity.vue";
import { cardState } from "../../domain/activity-card";
import { drawBlockReason } from "../../domain/draw-readiness";
import { computed, reactive, ref, nextTick } from "vue";
import TournamentEntryTeams from "../../components/TournamentEntryTeams.vue";
import {
  onLoad,
  onShow,
  onHide,
  onUnload,
  onShareAppMessage,
  onShareTimeline,
} from "@dcloudio/uni-app";
import { sharedActivityId } from "../../services/activity-sharing";
import ActivityFacts from "../../components/ActivityFacts.vue";
import { cardSchedule } from "../../domain/activity-card";
import ActivityShare from "../../components/ActivityShare.vue";
import { activityShare, chatShare, DEFAULT_ACTIVITY_COVER, enableActivitySharing, isTimelinePreview, guideToMiniProgram } from "../../utils/share";
import AppShell from "../../components/AppShell.vue";
import ClubJoinCard from "../../components/ClubJoinCard.vue";
import ContactActions from "../../components/ContactActions.vue";
import TournamentDrawEditor from "../../components/TournamentDrawEditor.vue";
import TournamentTieRanking from "../../components/TournamentTieRanking.vue";
import TournamentBracket from "../../components/TournamentBracket.vue";
import TournamentSchedulePreview from "../../components/TournamentSchedulePreview.vue";
import {
  buildSchedulePreview,
  personalDraw,
  roundLabel,
} from "../../services/tournament-preview";
import { request } from "../../services/api";
import { SUPPORT_PHONE } from "../../config";
import { isRemoteImage } from "../../services/media";
import { payTournament } from "../../services/payment";
import { useSession } from "../../stores/session";
import { tournamentPollDelay } from "../../domain/activity-polling";
import {
  getTournament,
  command,
  localTime,
  utcInput,
  teamName,
  tournamentGroupName,
  formatNames,
  disciplineNames,
  type Tournament,
  type Match,
  type Registration,
  type EntryTeam,
} from "../../services/tournaments";
const s = useSession(),
  id = ref(0),
  t = ref<Tournament | null>(null),
  busy = ref(false),
  tab = ref("intro"),
  error = ref(""),
  invite = ref(""),
  popup = ref(false),
  edit = ref<"result" | "schedule">("result"),
  selected = ref<Match | null>(null),
  mineOnly = ref(false);
const registrationPaymentNotice = computed(() =>
  registrationNotice(t.value?.entry_fee, t.value?.payment_method || "online"),
);
const galleryImages = computed(() => {
  const sources = [t.value?.cover_image, ...(t.value?.images ?? [])];
  const images = sources
    .filter((source): source is string => typeof source === "string")
    .map(source => source.trim())
    .filter(source => isRemoteImage(source) || source.startsWith("/static/"));
  return [...new Set(images)];
});
function previewGallery(image: string) {
  uni.previewImage({
    current: image,
    urls: galleryImages.value,
    fail: () => uni.showToast({ title: "暂时无法预览图片", icon: "none" }),
  });
}
/** The organiser cannot call or message themselves. */
const organizerPublicId = computed<string | null>(() => {
  const current = t.value;
  if (!current) return null;
  // Older backends only expose `organizer_user_id`, already a public id.
  if (current.organizer_public_id) return current.organizer_public_id;
  return typeof current.organizer_user_id === "string" ? current.organizer_user_id : null;
});
const viewerIsOrganizer = computed(
  () => !!organizerPublicId.value && organizerPublicId.value === s.user?.id,
);
/** Public ID of the registered player receiving the activity notification. */
function registrationContactId(r: Registration) {
  if (r.user_public_id) return r.user_public_id;
  return typeof r.user_id === "string" ? r.user_id : null;
}
const showCancelledRecords = ref(false);
const cancelledRegistrations = computed(() => (t.value?.registrations||[]).filter(r=>r.status==="cancelled" || r.admission==="cancelled"));
const managementRegistrations = computed(() => (t.value?.registrations||[]).filter(r=>showCancelledRecords.value || !(r.status==="cancelled" || r.admission==="cancelled")));
const adjustingDraw = ref(false);
async function saveDrawAdjustment(data:any) {
  try { await run("draw/adjust",data); adjustingDraw.value=false; uni.showToast({title:"调整已保存，请重新发布",icon:"none"}); }
  catch(e:any) { uni.showModal({title:"保存调整失败",content:e.message||"请刷新后重试",showCancel:false}); }
}
const previewOpen = ref(false),
  schedulePreview = ref<ReturnType<typeof buildSchedulePreview> | null>(null);
let refreshTimer: ReturnType<typeof setTimeout> | undefined;
let refreshing = false;
let visible = false;
let loadVersion = 0;
const myPosition = computed(() =>
  personalDraw(
    t.value?.teams?.length
      ? t.value.teams
      : t.value?.participant_preview?.teams || [],
    t.value?.matches?.length
      ? t.value.matches
      : t.value?.participant_preview?.matches || [],
    s.user?.id,
    t.value?.config?.format === "gold_silver",
  ),
);
const registration = reactive({
  entry_team_id: null as number | null,
  entry_seat: null as number | null,
  requested_group: 0,
  gender: "" as "" | "male" | "female",
});
const form = reactive({
  winner: 0,
  reason: "",
  is_draw: false,
  walkover: false,
  court: "",
  date: "",
  time: "",
});
const scoreSets = ref([{ a: "", b: "" }]);
const scoreError = ref("");
const scheduleError = ref("");
const utrSyncText = (match: Match) => {
  const sync = match.utr_sync;
  if (!sync) return "";
  const labels: Record<string, string> = {
    draft:"比分已保存，尚未提交 UTR",
    queued:"待同步 UTR", reporting:"正在提交 UTR",
    report_unknown:"正在核对 UTR 回执", confirm_unknown:"正在核对 UTR 确认状态",
    report_retry:"待补处理 UTR 赛果", confirm_retry:"待补处理 UTR 确认",
    report_refused:"比分已保存，待 UTR 同步", confirm_refused:"比分已保存，待 UTR 确认",
    wait_login:"比分已保存，等待 UTR 同步", needs_review:"比分已保存，待核对 UTR 赛果",
    confirmed:"UTR 赛果已确认", local_only:"比分仅记录在 PlayNow",
  };
  return labels[sync.status] || `UTR 逐人确认 · ${sync.confirmed ?? 0}/${sync.players ?? 0}`;
};
const retryableUtrStatuses = ["report_refused", "confirm_refused", "report_unknown", "confirm_unknown", "wait_login"];
async function submitUtrDraft(match: Match) {
  const token = match.utr_sync?.draft_token;
  const version = t.value?.draw_version;
  if (!token || !version || busy.value) return;
  if (!(await confirm(`确认将比分 ${match.score} 提交 UTR？提交后该比分将锁定。`))) return;
  try {
    const result = await run(`matches/${match.id}/utr-submit`, { expected_version: version, draft_token: token });
    if (result) uni.showToast({ title: "已提交，后台处理中", icon: "none" });
  } catch (error) {
    uni.showModal({ title: "提交未完成", content: error instanceof Error ? error.message : "请刷新后核对比分状态", showCancel: false });
  }
}
async function retryUtrResult(match: Match) {
  try {
    const result = await run(`matches/${match.id}/utr-retry`);
    if (result) uni.showToast({ title: "已加入 UTR 处理队列", icon: "none" });
  } catch {
    await load();
  }
}
function readScore(score?: string) {
  const sets = (score || "").trim().split(/\s+/).map(part => /^(\d{1,3}):([0-9]{1,3})$/.exec(part));
  return sets.every(Boolean) ? sets.map(part => ({ a: part![1], b: part![2] })) : [{ a: "", b: "" }];
}
const mine = computed(() => t.value?.my_registration),
  cfg = computed(() => t.value?.config);
const stateNames: Record<string, string> = {
  active: "正式名额",
  waitlisted: "候补",
  review: "待审核",
  expired: "名额已过期",
  cancelled: "已取消",
  rejected: "未通过审核",
  pending: "待处理",
  approved: "审核通过",
  paid: "已支付",
  none: "免费",
  verified: "已核验",
  unverified: "历史付款待核验",
  confirmed: "已确认",
  offline: "线下付款",
  registered: "报名中",
  processing: "退款处理中",
  success: "退款成功",
  failed: "退款失败",
  abnormal: "退款异常",
  closed: "退款关闭",
};
const overallRanks = computed<Tournament["rankings"]>(() => t.value?.overall_rankings || []);
const goldSilverRanks = computed(() => [2, 3].map(group => ({
  group,
  rows: (t.value?.rankings || []).filter(row => row.group_no === group)
    .sort((a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity)),
})));
function matchStage(match: Match) {
  if (t.value?.config?.format !== "gold_silver") return `第 ${match.round_no} 轮`;
  const label = roundLabel(t.value.matches, match, true);
  return match.group_no === 2 || match.group_no === 3
    ? tournamentGroupName(match.group_no, true) + label : label;
}
const rankingGroups = computed(() => {
  const event = t.value;
  if (!event) return [];
  const groups = new Map<number, (Tournament["rankings"][number] & { teamName: string })[]>();
  for (const row of event.rankings || []) {
    const group = groups.get(row.group_no) || [];
    group.push({ ...row, teamName: teamName(event.teams, row.team_id, event.registrations) });
    groups.set(row.group_no, group);
  }
  return [...groups].map(([number, rows]) => ({ number, rows,
    key: JSON.stringify([event.draw_version, ...rows.map(({ team_id, points, tie_unresolved }) => [team_id, points, tie_unresolved])]),
    needsConfirmation: rows.some(row => row.tie_unresolved) &&
      event.matches.filter(match => match.group_no === number).every(match => match.status === "completed"),
  }));
});
const tieGroup = ref<number>();
const canConfirmTies = computed(() => Boolean(t.value?.can_manage && t.value.draw_published &&
  !["finished", "cancelled"].includes(t.value.status)));
const firstTieGroup = computed(() => rankingGroups.value.find(group => group.needsConfirmation));
function placeLabel(rank: number | null) {
  const label = rank === 1 ? "冠军" : rank === 2 ? "亚军" : rank === 3 ? "季军" : `第 ${rank} 名`;
  return overallRanks.value.filter(row => row.rank === rank).length > 1 ? "并列" + label : label;
}
const shownMatches = computed(() => {
  const ms: Match[] = t.value?.matches?.length
    ? t.value.matches
    : t.value?.participant_preview?.matches || [];
  return mineOnly.value
    ? ms.filter((m) =>
        [m.team_a_id, m.team_b_id].some((i) =>
          t.value?.teams
            .find(team => team.id === i)
            ?.user_ids?.some(userId => userId === s.user?.id),
        ),
      )
    : ms;
});
const canJoin = computed(
  () =>
    !mine.value ||
    ["cancelled", "expired", "rejected"].includes(mine.value.admission || ""),
);
const canReopenRegistration = computed(() => {
  const event = t.value;
  return !!event && event.status === "open" && !event.draw_version
    && Date.now() < new Date(utcInput(event.end_time)).getTime() && registrationLocked.value;
});
const registrationDeadlinePassed = computed(() => {
  const event = t.value;
  return !!event && Date.now() >= new Date(utcInput(event.registration_deadline || event.start_time)).getTime();
});
const requiresCheckin = computed(() => t.value?.checkin_required ?? t.value?.config?.checkin_required ?? true);
const registrationLocked = computed(() => !!t.value?.roster_frozen || !!t.value?.registration_closed || registrationDeadlinePassed.value);
const cancelUnavailableReason = computed(() => {
  const event = t.value;
  if (!event) return "";
  if (event.status === "finished" || event.status === "cancelled") return "赛事已结束，无法取消报名";
  if (event.roster_frozen || event.draw_version) return "参赛名单已锁定，请联系组织者";
  const deadline = event.cancellation_deadline
    ? new Date(utcInput(event.cancellation_deadline)).getTime()
    : new Date(utcInput(event.start_time)).getTime() - 60 * 60 * 1000;
  return Date.now() >= deadline ? "已过自助取消截止时间，请联系组织者" : "";
});
const title = computed(() =>
  !s.loggedIn
    ? "登录后报名"
    : !canJoin.value
      ? stateNames[mine.value?.admission || ""] || "已报名"
      : !t.value?.can_register
        ? "报名已关闭"
        : Number(t.value.entry_fee) > 0
          ? `报名 ¥${t.value.entry_fee}`
          : "立即报名",
);
async function load() {
  const version = ++loadVersion;
  try {
    const result = await getTournament(id.value);
    if (version !== loadVersion || !visible) return;
    t.value = result;
    error.value = "";
    if (previewOpen.value) showSchedulePreview();
  } catch (e) {
    if (version !== loadVersion || !visible) return;
    error.value = "赛事加载失败，请重试";
  } finally {
    if (version === loadVersion) scheduleRefresh();
  }
}
onLoad((q) => {
  id.value = Number(sharedActivityId(q));
  enableActivitySharing();
  invite.value = String(q?.invite || "");
  void s.fetchUser().catch(() => {});
});
function stopRefresh() {
  visible = false;
  loadVersion++;
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = undefined;
}
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = undefined;
  const delay = tournamentPollDelay(t.value);
  if (!visible || !id.value || delay === null) return;
  const lockedUntil = t.value?.can_manage && t.value.draw_locked_until;
  const untilDraw = lockedUntil ? Date.parse(utcInput(lockedUntil)) - Date.now() : 0;
  refreshTimer = setTimeout(async () => {
    if (!visible) return;
    if (busy.value || refreshing || adjustingDraw.value) { scheduleRefresh(); return; }
    refreshing = true;
    try {
      await load();
    } finally {
      refreshing = false;
    }
  }, untilDraw > 0 ? Math.min(delay, untilDraw + 100) : delay);
}
onShow(() => {
  stopRefresh();
  visible = true;
  if (id.value) void load();
});
onHide(stopRefresh);
onUnload(stopRefresh);
function showSchedulePreview() {
  if (!cfg.value || !t.value) return;
  try {
    schedulePreview.value = buildSchedulePreview(
      cfg.value,
      t.value.max_participants,
      t.value.start_time,
      t.value.end_time,
    );
    const live = t.value.matches.length ? t.value : t.value.participant_preview;
    if (live?.matches.length) {
      schedulePreview.value = {
        ...schedulePreview.value,
        teams: live.teams,
        matches: live.matches,
        total_matches: live.matches.filter((m) => m.status !== "bye").length,
        rounds: Math.max(...live.matches.map((m) => m.round_no)),
        knockout_preview: undefined,
        note: t.value.draw_published ? "当前正式赛程，比分自动更新" : "临时对阵，正式对阵以发布签表为准",
      };
    }
    previewOpen.value = true;
  } catch (e: any) {
    uni.showToast({ title: e.message || "无法生成预览", icon: "none" });
  }
}
async function changeGroup(group: number) {
  await run("group", { requested_group: group });
}

onShareAppMessage((event) => chatShare(activityShare("tournament", id.value, t.value?.title, t.value?.cover_image,
  event.from === "button" && event.target?.dataset?.shareKind === "partner" ? mine.value?.invite_token || undefined : undefined)));
onShareTimeline(() => {
  const { title, query, imageUrl } = activityShare("tournament", id.value, t.value?.title, t.value?.cover_image);
  return { title, query, imageUrl };
});
function name(ident?: number | null) {
  return teamName(
    t.value?.teams?.length
      ? t.value.teams
      : t.value?.participant_preview?.teams || [],
    ident,
    t.value?.registrations || [],
  );
}
async function run(
  path: string,
  data?: unknown,
  method: "POST" | "PUT" = "POST",
) {
  if (busy.value) return;
  busy.value = true;
  try {
    const result = await command(id.value, path, data, method);
    await load();
    return result;
  } finally {
    busy.value = false;
  }
}
async function reason(message: string) {
  const r = await uni.showModal({
    title: message,
    editable: true,
    placeholderText: "填写原因",
    content: "",
  });
  return r.confirm ? r.content?.trim() : undefined;
}
async function confirm(message: string) {
  return (await uni.showModal({ title: "确认操作", content: message })).confirm;
}
function joinFromButton() {
  void join().catch(error => uni.showToast({ title:error.message || "报名失败，请重试", icon:"none" }));
}
async function join() {
  if (
    !s.requireLogin(
      `/pages/common/tournament-detail?id=${id.value}${invite.value ? "&invite=" + invite.value : ""}`,
    )
  )
    return;
  if (!t.value?.can_register || !canJoin.value) return;
  if (cfg.value?.pairing === 'fixed' && !registration.entry_team_id) {
    tab.value = 'players';
    await nextTick();
    uni.pageScrollTo({selector:'.entry-roster',duration:250});
    uni.showToast({title:'请选择队伍中的空位报名',icon:'none'});
    return;
  }
  if (cfg.value?.discipline === "mixed" && !registration.gender) {
    uni.showToast({ title: "请选择报名性别", icon: "none" });
    return;
  }
  if (t.value.utr_certified) {
    const account = await utrStatus();
    if (!account.bound) {
      const fields = {...registration};
      uni.navigateTo({
        url: "/pages/common/utr-connect",
        events: { utrBound: () => {
          Object.assign(registration, fields);
          void join().catch(error => uni.showToast({title:error.message || "报名失败，请重试", icon:"none"}));
        } },
      });
      return;
    }
  }
  const conflicts = await request<{id:number; title:string; start_time:string; end_time:string}[]>(`/tournaments/${id.value}/registration-conflicts`);
  if (conflicts.length && !(await confirm("时间冲突：\n" + conflicts.map(x => `${x.title}（${localTime(x.start_time)} — ${localTime(x.end_time)}）`).join("\n") + "\n仍要报名吗？"))) return;
  if (!(await confirm(registrationPaymentNotice.value))) return;
  const r = await run("register", {
    requested_group: registration.requested_group,
    gender: registration.gender || null,
    entry_team_id: registration.entry_team_id,
    entry_seat: registration.entry_seat,
  });
  registration.entry_team_id = registration.entry_seat = null;
  if (r?.payment === "pending") await pay();
}
async function chooseEntrySeat(team: EntryTeam, seat: EntryTeam['seats'][number]) {
  if (!s.requireLogin(`/pages/common/tournament-detail?id=${id.value}`)) return;
  if (seat.occupied || busy.value || !t.value?.can_register) return;
  try {
    if (!canJoin.value) {
      if (await confirm(`更换到第${team.group_no}组${team.position}队？原有搭档关系会解除。`)) {
        await run('team-seat',{entry_team_id:team.id,entry_seat:seat.seat});
      }
      return;
    }
    registration.entry_team_id = team.id;
    registration.entry_seat = seat.seat;
    registration.requested_group = team.group_no;
    if (seat.gender) registration.gender = seat.gender;
    await join();
  } catch(e:any) {
    uni.showToast({title:e.message || '报名失败，请重试',icon:'none'});
    await load();
  } finally { registration.entry_team_id = registration.entry_seat = null; }
}
async function pay() {
  busy.value = true;
  try {
    await payTournament(id.value);
    uni.showToast({ title: "支付确认中", icon: "none" });
    await command(id.value, "payment-status");
    await load();
  } finally {
    busy.value = false;
  }
}
async function cancelReg(r: Registration) {
  const why = await reason(t.value?.payment_method === "offline" ? "取消报名（线下费用请与组织者协商）" : "取消报名（截止前全额退）");
  if (!why) return;
  try {
    await run(`registrations/${r.id}/cancel`, { reason: why });
    uni.showToast({ title: "已取消报名", icon: "none" });
  } catch (e: any) {
    await refundFailure(e);
  }
}
async function review(r: Registration, approved: boolean) {
  const why = await reason(approved ? "通过报名审核" : "拒绝报名");
  if (why) await run(`registrations/${r.id}/review`, { reason: why, approved });
}
async function accept() {
  if (!s.requireLogin()) return;
  try {
    if (canJoin.value) {
      const spot = await request<{entry_team_id:number;entry_seat:number}>(`/tournaments/${id.value}/invitations/${invite.value}`);
      const team = t.value?.entry_teams.find(team=>team.id === spot.entry_team_id);
      const seat = team?.seats.find(seat=>seat.seat === spot.entry_seat);
      if (!team || !seat) throw new Error('队伍席位已变化，请刷新后重试');
      await chooseEntrySeat(team,seat);
      if (mine.value?.entry_team_id === team.id) invite.value = '';
      return;
    }
    await run(`invitations/${invite.value}/accept`);
    invite.value = "";
    uni.showToast({ title: "搭档已确认", icon: "success" });
  } catch(e:any) {
    uni.showToast({title:e.message || '无法加入搭档队伍',icon:'none'});
  }
}
async function draw(stage = "initial") {
  if(stage === "initial" && drawBlockReason(t.value)) {
    uni.showModal({title:"暂不能抽签",content:drawBlockReason(t.value),showCancel:false});return;
  }
  if (t.value?.can_draw_early && !t.value.roster_frozen && !(await confirm("正式报名已满。生成签表将同时关闭报名并冻结参赛名单，确定继续？"))) return;
  if (t.value?.draw_stage === "knockout") stage = "knockout";
  let why = "";
  if (
    t.value?.draw_version &&
    (stage === "initial" || t.value.draw_stage === "knockout")
  ) {
    why = (await reason("重新抽签并发布（保留历史版本）")) || "";
    if (!why) return;
  }
  const redrawing =
    !!t.value?.draw_version &&
    (stage === "initial" || t.value.draw_stage === "knockout");
  const hasResults =
    redrawing && t.value?.matches.some((m) => m.status === "completed");
  if (
    hasResults &&
    !(await confirm(
      "重新抽签会归档当前结果并发布新的签表，旧签表与比分保留在历史版本中。确定继续？",
    ))
  )
    return;
  try {
    const r = await run("draw", {
      archive_results: !!hasResults,
      publish: redrawing,
      stage,
      reason: why,
      expected_version: t.value?.draw_version || 0,
      idempotency_key: `draw-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    });
    if (r?.overflows)
      uni.showModal({ title: "需调整排场", content: r.note, showCancel: false });
  } catch (err) {
    uni.showModal({
      title: redrawing ? "重新抽签失败" : "生成抽签失败",
      content:
        err instanceof Error && err.message
          ? err.message
          : "抽签失败，请稍后重试",
      showCancel: false,
      confirmText: "知道了",
    });
  }
}
async function reopenRegistration() {
  const message = registrationDeadlinePassed.value && t.value
    ? `重新开放报名后，报名截止将延至赛事结束（${localTime(t.value.end_time)}）。确认开放？`
    : "重新开放报名并解除名单冻结？抽签前可继续补充参赛者。";
  if (!(await confirm(message))) return;
  try { await run("reopen-registration"); }
  catch(e:any) { uni.showModal({title:"重新开放报名失败",content:e.message||"请刷新后重试",showCancel:false}); }
}
async function publish() {
  if (await confirm("发布后所有用户将看到当前正式签表"))
    await run("draw/publish", { expected_version: t.value?.draw_version });
}
function openEdit(m: Match, mode: "result" | "schedule") {
  selected.value = m;
  edit.value = mode;
  scoreSets.value = readScore(m.score);
  scoreError.value = "";
  scheduleError.value = "";
  Object.assign(form, {
    winner: m.winner_id || 0,
    reason: "",
    is_draw: m.is_draw || false,
    walkover: m.walkover || false,
    court: m.court || cfg.value?.courts[0] || "",
    date: localTime(m.scheduled_at || t.value?.start_time).slice(0, 10),
    time: localTime(m.scheduled_at || t.value?.start_time).slice(11),
  });
  popup.value = true;
}
async function submitEdit() {
  if (edit.value === "result") {
    scoreError.value = "";
    if (!form.walkover && scoreSets.value.some(set => !/^[0-9]{1,3}$/.test(set.a) || !/^[0-9]{1,3}$/.test(set.b))) {
      scoreError.value = "请填写每盘双方的数字比分";
      return;
    }
    if (t.value?.utr_certified && !form.walkover && !form.is_draw) {
      for (const [index, set] of scoreSets.value.entries()) {
        const a = Number(set.a), b = Number(set.b);
        if (Math.min(a, b) === 3 && Math.max(a, b) === 4) {
          scoreError.value = `第 ${index + 1} 盘不能以 4:3 或 3:4 结束。四局制打到 3:3 后不能仅领先一局完赛。`;
          return;
        }
        if (Math.min(a, b) === 5 && Math.max(a, b) === 6) {
          scoreError.value = `第 ${index + 1} 盘不能以 6:5 结束。5:5 后须领先两局，6:6 时进入抢七。`;
          return;
        }
      }
    }
    const score = form.walkover ? "" : scoreSets.value.map(set => `${Number(set.a)}:${Number(set.b)}`).join(" ");
    try { await run(
      `matches/${selected.value?.id}/result`,
      {
        expected_version: t.value?.draw_version,
        winner_id: form.is_draw ? null : form.winner,
        is_draw: form.is_draw,
        score,
        walkover: form.walkover,
        reason: form.reason,
      },
      "PUT",
    ); } catch (error: any) {
      scoreError.value = error.message || "比分保存失败";
      return;
    }
  } else {
    scheduleError.value = "";
    const start = new Date(`${form.date}T${form.time}:00+08:00`);
    if (!form.court || !Number.isFinite(start.getTime())) {
      scheduleError.value = "请选择场地、日期和开始时间";
      return;
    }
    try {
      const result = await run(`matches/${selected.value?.id}/schedule`, {
        expected_version: t.value?.draw_version,
        court: form.court,
        start_time: start.toISOString(),
      }, "PUT");
      if (result?.duration_adjusted) uni.showToast({ title: "排场已保存，预计时长已缩短", icon: "none" });
    } catch (error) {
      scheduleError.value = error instanceof Error ? error.message : "排场保存失败，请重试";
      return;
    }
  }
  popup.value = false;
}
async function reset(m: Match) {
  const why = await reason("撤销比赛结果");
  if (why)
    await run(`matches/${m.id}/reset`, {
      expected_version: t.value?.draw_version,
      reason: why,
    });
}
async function verifyLegacy(r: Registration) {
  const why = await reason("核验历史报名资格（不生成收款记录）");
  if (why) await run(`registrations/${r.id}/verify-payment`, { reason: why });
}
async function refund(r: Registration) {
  const why = await reason("管理员全额退款");
  if (!why) return;
  try {
    await run(`registrations/${r.id}/refund`, { reason: why });
    uni.showToast({ title: "退款已受理", icon: "none" });
  } catch (e: any) {
    await refundFailure(e, true);
  }
}
/** Shared failure dialog: players get the organizer hotline, managers get the reason. */
async function refundFailure(e: any, manage = false) {
  const detail = String(e?.message || "").replace(/^退款失败：/, "").trim();
  const asManager = manage || t.value?.can_manage;
  await uni.showModal({
    title: "退款失败",
    content: asManager
      ? `${detail || "微信未受理退款"}。请到微信商户平台核对后重试。`
      : `退款失败，联系管理员：${SUPPORT_PHONE}`,
    showCancel: false,
  });
}
async function cancelEvent() {
  const why = await reason("取消整个赛事并全额退款");
  if (!why || !(await confirm("所有参赛名额将取消，已支付订单将原路退款"))) return;
  try {
    const result: any = await run("cancel", { reason: why });
    if (result?.refund_failed) {
      await uni.showModal({
        title: "部分退款失败",
        content: `${result.refund_failed} 笔报名退款未成功，已保留报名并通知你处理，请到微信商户平台核对后重试。`,
        showCancel: false,
      });
    }
  } catch (e: any) {
    await refundFailure(e, true);
  }
}
async function finish() {
  if (await confirm("确认所有比赛已完成并结束赛事？"))
    await run("finish", { expected_version: t.value?.draw_version });
}
async function openTieRanking(group: number) {
  tieGroup.value = group;
  tab.value = "ranking";
  await nextTick();
  uni.pageScrollTo({ selector: "#tournament-rankings", duration: 220 });
}
async function saveTieRanking(group: number, teamIds: number[]) {
  try {
    await run("tie-order", {
      expected_version: t.value?.draw_version,
      group_no: group,
      team_ids: teamIds,
      reason: "管理员确认同分排名",
    });
    tieGroup.value = undefined;
    uni.showToast({ title: "排名已确认", icon: "success" });
  } catch (error) {
    uni.showModal({ title: "无法确认排名", content: error instanceof Error ? error.message : "请刷新赛事后重试", showCancel: false });
  }
}
</script>
<template>
  <AppShell back title="赛事详情">
    <view v-if="error" class="content empty-state">
      <wd-icon name="info-circle" size="44px" color="#728178" />
      <text class="section-title">赛事信息加载失败</text>
      <text class="muted">请检查网络后重新加载</text>
      <wd-button size="small" @click="load">重新加载</wd-button>
    </view>
    <template v-else-if="t">
      <swiper
        v-if="galleryImages.length"
        class="tournament-cover"
        :indicator-dots="galleryImages.length > 1"
        indicator-color="rgba(0, 0, 0, .45)"
        indicator-active-color="#fff"
      >
        <swiper-item v-for="(image, index) in galleryImages" :key="image">
          <button class="gallery-photo" :aria-label="'查看第 ' + (index + 1) + ' 张赛事图片'" @click="previewGallery(image)">
            <Photo :src="image" :fallback="DEFAULT_ACTIVITY_COVER" />
            <text class="gallery-preview-label">
              查看图片<template v-if="galleryImages.length > 1"> {{ index + 1 }} / {{ galleryImages.length }}</template>
            </text>
          </button>
        </swiper-item>
      </swiper>
      <Photo v-else width="100%" height="230px" :src="DEFAULT_ACTIVITY_COVER" mode="aspectFit" />
      <view class="content tournament-content"
        ><text class="page-title">{{ t.title }}</text
        ><view class="activity-meta">
          <text class="activity-meta-id">活动编号 #{{ t.id }}</text>
          <text>已报名 {{ t.current_participants }}/{{ t.max_participants }} 人</text>
        </view
        ><view class="tournament-tags"><text class="tag">{{ t.checkin_open && t.phase === "ended" ? "赛程处理中" : cardState(t, null, "tournament").label }}</text
        ><text class="tag">{{
          cfg
            ? formatNames[cfg.format] + " · " + disciplineNames[cfg.discipline]
            : "赛事"
        }}</text><UtrVerifiedTag v-if="t.utr_certified" /></view
        ><ActivityFacts :schedule="cardSchedule({start_time:t.start_time,end_time:t.end_time},'tournament').dateLabel + ' ' + cardSchedule({start_time:t.start_time,end_time:t.end_time},'tournament').timeLabel" :name="t.location_name || '地点名称待补充'" :address="t.address" :can-navigate="t.latitude != null && t.longitude != null" @navigate="uni.openLocation({latitude:Number(t.latitude),longitude:Number(t.longitude),name:t.location_name,address:t.address})" />
        <view v-if="myPosition" class="list-card"
          ><text class="strong"
            >我的比赛：{{ tournamentGroupName(myPosition.groupNo, cfg?.format === 'gold_silver') }} ·
            {{ myPosition.half }}</text
          ><text class="muted">{{
            t.draw_version
              ? "签表 v" + t.draw_version
              : "临时对阵预览，正式对阵以发布签表为准"
          }}</text
          ><view v-for="m in myPosition.matches" :key="m.key" class="my-match"
            ><text
              >{{
                m.team_a_id === myPosition.team.id ||
                m.team_b_id === myPosition.team.id
                  ? name(
                      m.team_a_id === myPosition.team.id
                        ? m.team_b_id
                        : m.team_a_id,
                    )
                  : "待晋级后确定对手"
              }}
              ·
              {{ m.status === "bye" ? "轮空晋级" : m.score || "待比赛" }}</text
            ><text class="muted"
              >{{ matchStage(m) }} · {{ localTime(m.scheduled_at) }} ·
              {{ m.court || "待排场" }}</text
            ></view
          ><wd-button size="small" variant="plain" @click="tab = 'bracket'"
            >查看我的比赛</wd-button
          ></view
        >
        <wd-button v-if="cfg" block variant="plain" @click="showSchedulePreview"
          >预览赛程结构</wd-button
        >
        <wd-tabs v-model="tab"
          ><wd-tab title="介绍" name="intro">
            <view class="pane intro-pane">
              <view class="intro-section"><text class="intro-heading">赛事介绍</text><text class="intro-copy">{{ t.description || '欢迎报名参加本次赛事' }}</text></view>
              <view v-if="t.prizes.length" class="intro-section prizes-section">
                <text class="intro-heading">奖项设置</text>
                <view v-for="(prize,i) in t.prizes" :key="i" class="prize-row">
                  <view class="prize-name"><wd-icon name="trophy" size="16px" color="var(--playnow-brand)" /><text>{{ prize.name }}</text></view>
                  <text v-if="prize.description" class="prize-description">{{ prize.description }}</text>
                </view>
              </view>
              <view v-if="galleryImages.length" class="intro-section">
                <text class="intro-heading">赛事图片</text>
                <view class="gallery">
                  <button v-for="(image, index) in galleryImages" :key="image" class="gallery-photo"
                    :aria-label="'查看第 ' + (index + 1) + ' 张赛事图片'" @click="previewGallery(image)">
                    <image class="gallery-full" :src="image" mode="widthFix" lazy-load />
                    <text class="gallery-preview-label">点击查看大图</text>
                  </button>
                </view>
              </view>
              <view v-if="t.club_id" class="intro-section"
                ><text class="intro-heading">俱乐部</text>
                <ClubJoinCard :club-id="t.club_id" :name="t.club_name" :city="t.club_city" :logo="t.club_logo || t.club_avatar" :owner-name="t.organizer_nickname" /><text v-if="t.contact_name" class="intro-copy">联系人：{{ t.contact_name }}</text></view
              >
              <view class="intro-section"
                ><text class="intro-heading">组织者</text>
                <view class="organizer-card"
                  ><Photo :src="t.organizer_avatar" width="44px" height="44px" round fallback="/static/tennis.jpg" /><view class="organizer-copy"
                    ><text class="organizer-name">{{ t.organizer_nickname || '球友' }}</text
                    ><text class="organizer-type">{{ t.club_id ? '赛事主办' : '活动发起人' }}</text></view
                  ><ContactActions
                    v-if="!viewerIsOrganizer"
                    size="large"
                    :activity-id="Number(t.id)"
                    :phone="t.organizer_phone || (t.club_id ? t.contact_phone : null)"
                    :redirect="`/pages/common/tournament-detail?id=${id}`"
                  /></view></view
              >
              <view class="intro-section registration-section"><text class="intro-heading">报名须知</text><text v-if="t.utr_certified" class="intro-copy">报名需绑定本人 UTR 账号。比分将提交 UTR，是否计入评级以 UTR 为准。</text><text class="intro-copy">NTRP 等级：{{ t.level_required || '不限' }}</text><text class="intro-copy">报名截止：{{ localTime(t.registration_deadline) }}</text><text class="intro-copy">抽签开放：{{ localTime(t.cancellation_deadline) }}</text><text class="intro-copy">自助取消及退款截止：{{ localTime(t.cancellation_deadline) }}</text><text class="intro-copy">付款方式：{{ paymentLabel(t.entry_fee, t.payment_method || 'online') }}</text><text class="muted small">{{ Number(t.entry_fee) <= 0 ? '本次比赛免费参加。' : t.payment_method === 'offline' ? '报名无需线上支付，费用由组织者线下收取；退费请与组织者协商。' : '退款截止前可申请全额原路退款，截止后无法自助退款。主办方取消赛事全退。' }}</text></view>
            </view>
          </wd-tab>
          <wd-tab title="参与者" name="players"><view class="pane">
            <TournamentEntryTeams :teams="t.entry_teams" :ungrouped="cfg?.ungrouped_display" :selectable="cfg?.pairing === 'fixed' && t.can_register && !t.roster_frozen" :my-user-id="s.user?.id" :busy="busy" @select="chooseEntrySeat" />
          </view></wd-tab>
          <wd-tab title="赛程" name="bracket"
            ><view class="pane"
              ><text class="muted">{{
                t.draw_published ? "正式签表" : "待发布；管理员看到的为抽签草稿"
              }}</text
              ><wd-button v-if="t.can_adjust_draw && !adjustingDraw" variant="plain" :disabled="busy" @click="adjustingDraw=true">调整对位</wd-button>
              <TournamentDrawEditor v-if="adjustingDraw" :tournament="t" :busy="busy" @cancel="adjustingDraw=false" @save="saveDrawAdjustment" />
              <TournamentBracket
                :teams="
                  t.teams?.length
                    ? t.teams
                    : t.participant_preview?.teams ||
                      t.bracket_preview?.teams ||
                      []
                "
                :matches="
                  t.matches?.length
                    ? t.matches
                    : t.participant_preview?.matches ||
                      t.bracket_preview?.matches ||
                      []
                "
                :registrations="t.registrations"
                :gold-silver="cfg?.format === 'gold_silver'"
                :my-user-id="s.user?.id" /></view
          ></wd-tab>
          <wd-tab title="排名" name="ranking"
            ><view id="tournament-rankings" class="pane"
              ><template v-if="cfg?.format === 'gold_silver'">
                <view v-if="t.overall_champion_id" class="split-champion">
                  <text>总冠军</text><text>{{ name(t.overall_champion_id) }}</text>
                </view>
                <view v-for="section in goldSilverRanks" :key="section.group" class="split-ranking">
                  <text class="split-ranking-title" :class="section.group === 2 ? 'gold' : 'silver'">{{ tournamentGroupName(section.group, true) }}</text>
                  <text v-if="!section.rows.length" class="split-ranking-pending">组内决赛结束后公布排名</text>
                  <view v-for="row in section.rows" :key="row.team_id" class="split-placing">
                    <text class="placing-rank">{{ placeLabel(row.rank) }}</text><text class="placing-name">{{ name(row.team_id) }}</text>
                  </view>
                </view>
              </template><view v-else-if="overallRanks.length" class="overall-ranking">
                <text class="section-title">总排名</text>
                <view v-for="r in overallRanks" :key="r.team_id" class="placing">
                  <text class="placing-rank">{{ placeLabel(r.rank) }}</text>
                  <text class="placing-name">{{ name(r.team_id) }}</text>
                </view>
              </view>
              <template v-else>
                <text v-if="!rankingGroups.length" class="muted">比赛开始后生成排名</text>
                <template v-for="group in rankingGroups" :key="group.number">
                  <TournamentTieRanking v-if="canConfirmTies && group.needsConfirmation && tieGroup === group.number"
                    :key="group.key" :rows="group.rows" :busy="busy"
                    @cancel="tieGroup=undefined" @save="saveTieRanking(group.number, $event)" />
                  <view v-else class="list-card">
                    <text class="section-title">第 {{ group.number }} 组</text>
                    <view v-for="r in group.rows" :key="r.team_id" class="placing group-placing">
                      <text class="placing-rank">{{ r.rank ? `第 ${r.rank} 名` : "待定" }}</text>
                      <text class="placing-name">{{ r.teamName }}</text>
                      <text v-if="r.points != null" class="muted">{{ r.points }} 分</text>
                    </view>
                    <wd-button v-if="canConfirmTies && group.needsConfirmation" size="small" variant="plain"
                      :disabled="busy" @click="openTieRanking(group.number)">确认同分排名</wd-button>
                    <text v-else-if="group.needsConfirmation" class="muted">同分顺序待管理员确认</text>
                  </view>
                </template>
              </template></view
            ></wd-tab
          ></wd-tabs
        >
        <view v-if="mine" class="list-card"
          ><view class="registration-heading">
            <text class="registration-title">我的报名</text>
            <text class="registration-badge">{{ stateNames[mine.admission || ""] }}</text>
          </view>
          <text class="muted"
            >报名组别：{{
              mine.requested_group
                ? "第 " + mine.requested_group + " 组"
                : "自动分组"
            }}</text
          ><ChoiceSelect
            v-if="cfg && cfg.pairing !== 'fixed' && cfg.group_count > 1 && !t.roster_frozen && !canJoin && !mine.partner_user_id"
            :model-value="mine.requested_group || 0" title="更换参赛组" :disabled="busy"
            :options="[{value:0,label:'自动分组'},...(t.registration_groups || []).map(g=>({value:g.group_no,label:'第 '+g.group_no+' 组',description:g.reserved+'/'+g.capacity+' 人已占位'}))]"
            @change="changeGroup(Number($event))" />
          <text class="muted"
            >{{ stateNames[mine.approval || ""] }} ·
            {{ stateNames[mine.payment || ""] }}</text
          ><text v-if="mine.seat_expires_at" class="muted"
            >支付期限：{{ localTime(mine.seat_expires_at) }}</text
          ><text v-if="mine.review_reason" class="muted"
            >审核说明：{{ mine.review_reason }}</text
          ><text v-if="mine.refund_status" class="muted">{{
            stateNames[mine.refund_status] || mine.refund_status
          }}</text>
          <view v-if="requiresCheckin" class="check-in-section">
            <text class="registration-title">签到</text>
            <text class="check-in-status" :class="{ 'is-checked-in': mine.checked_in_at }">
              {{ mine.checked_in_at ? "已签到 · " + localTime(mine.checked_in_at) : "未签到" }}
            </text>
            <text v-if="!mine.checked_in_at && !t.checkin_open" class="check-in-note">开赛前 30 分钟开放</text>
          </view>
          <view class="choices registration-card-actions">
            <view v-if="requiresCheckin && t.checkin_open && mine.status === 'confirmed' && mine.admission === 'active' && !mine.checked_in_at" class="check-in-action">
              <wd-button size="mini" variant="soft" :loading="busy" @click="run(`registrations/${mine.id}/check-in`)">签到</wd-button>
            </view>
            <wd-button
              v-if="mine.payment === 'pending' && mine.admission === 'active'"
              size="small"
              :loading="busy"
              @click="pay"
              >去支付</wd-button
            ><wd-button
              v-if="mine.payment === 'pending'"
              size="small"
              variant="plain"
              @click="run('payment-status')"
              >刷新支付状态</wd-button
            ><view v-if="!canJoin" class="cancel-registration-action">
              <wd-button size="mini" type="danger" variant="plain" :disabled="busy || !!cancelUnavailableReason"
                @click="cancelReg(mine)">取消报名</wd-button>
            </view></view
          >
          <text v-if="!canJoin && cancelUnavailableReason" class="check-in-note cancellation-note">{{ cancelUnavailableReason }}</text>
          <template
            v-if="
              cfg?.pairing === 'fixed' &&
              cfg &&
              !t.roster_frozen &&
              !canJoin
            "
            ><text class="muted">{{
              mine.partner_user_id
                ? "搭档已确认"
                : cfg.pairing === "fixed"
                  ? "待确认搭档"
                  : "随机搭档，抽签时配对"
            }}</text
            ><view class="choices"
              ><button
                v-if="mine.invite_token"
                open-type="share"
                data-share-kind="partner"
                class="share-button"
              >
                分享搭档邀请
              </button></view
            ></template
          >
        </view>
        <view v-if="invite" class="list-card"
          ><text>你收到一个搭档邀请。双方须各自完成报名；费用按本次比赛的付款方式处理。</text
          ><wd-button block :loading="busy" @click="accept"
            >确认搭档邀请</wd-button
          ></view
        >
        <view v-if="canJoin && t.can_register && cfg?.pairing !== 'fixed'" class="list-card"
          ><ChoiceSelect v-if="cfg && cfg.group_count > 1" v-model="registration.requested_group" title="参赛组" :options="[
            {value:0,label:'自动分组',description:'由系统安排组别，抽签保持已确定的组别。'},
            ...(t.registration_groups || []).map(g=>({value:g.group_no,label:'第 '+g.group_no+' 组',description:g.reserved+'/'+g.capacity+' 人已占位'}))
          ]" />
          <ChoiceSelect v-if="cfg?.discipline === 'mixed'" v-model="registration.gender" title="报名性别" :options="[{value:'male',label:'男'},{value:'female',label:'女'}]" />
          </view
        >
        <view v-if="t.can_manage" class="manager"
          ><text class="section-title">赛事管理</text>
          <view class="choices manager-toolbar"
            ><wd-button
              v-if="!t.draw_version && !['finished', 'cancelled'].includes(t.status)"
              size="small"
              variant="plain"
              @click="
                uni.navigateTo({
                  url: '/pages/publish/tournament-create?id=' + id,
                })
              "
              >编辑配置</wd-button
            ><wd-button
              v-if="!registrationLocked"
              size="small"
              :loading="busy"
              @click="
                confirm('关闭报名并冻结名单？').then(
                  (ok) => ok && run('close-registration'),
                )
              "
              >关闭报名</wd-button
            ><wd-button v-if="canReopenRegistration" size="small" variant="plain" :loading="busy" @click="reopenRegistration">重新开放报名</wd-button><wd-button
              v-if="
                cfg &&
                (t.roster_frozen || t.can_draw_early) &&
                t.status !== 'finished' &&
                t.status !== 'cancelled'
              "
              size="small"
              :loading="busy"
              :disabled="!!drawBlockReason(t)"
              custom-class="draw-draft-button"
              @click="draw()"
              >{{ t.draw_version ? "重新抽签" : "抽签" }}</wd-button
            ><wd-button
              v-if="t.draw_version && !t.draw_published"
              size="small"
              :loading="busy"
              @click="publish"
              >发布正式签表</wd-button
            ><wd-button
              v-if="
                cfg?.format === 'groups_knockout' &&
                t.draw_stage === 'initial' &&
                t.draw_published
              "
              size="small"
              :loading="busy"
              @click="draw('knockout')"
              >生成晋级淘汰签表</wd-button
            ><wd-button
              v-if="canConfirmTies && firstTieGroup"
              size="small"
              variant="plain"
              @click="openTieRanking(firstTieGroup.number)"
              >确认同分排名</wd-button
            ><wd-button
              v-if="t.draw_version && t.status !== 'finished'"
              size="small"
              variant="plain"
              @click="finish"
              >结束赛事</wd-button
            ><wd-button
              v-if="t.status !== 'cancelled'"
              size="small"
              variant="plain"
              @click="cancelEvent"
              >取消赛事并退款</wd-button
            ></view
          >
          <view class="manager-status">
            <text v-if="requiresCheckin" class="check-in-note">未签到：{{ t.unchecked_count || 0 }} 人；全部参赛者签到后可抽签</text>
            <text v-if="(t.roster_frozen || t.can_draw_early) && (t.draw_locked_until || !t.unchecked_count) && drawBlockReason(t)" class="check-in-note">{{ drawBlockReason(t) }}</text>
          </view>
          <wd-button v-if="cancelledRegistrations.length" size="small" variant="text" @click="showCancelledRecords=!showCancelledRecords">{{ showCancelledRecords ? '收起取消记录' : '查看取消记录' }}（{{ cancelledRegistrations.length }}）</wd-button>
          <view v-for="r in managementRegistrations" :key="r.id" class="list-card"
            ><view class="registration-profile">
              <view class="registration-identity"><ParticipantIdentity :nickname="r.user_nickname" :avatar="r.user_avatar" :level="r.user_ntrp_level" /></view>
              <view class="registration-side">
                <text class="registration-badge">{{ stateNames[r.admission || ""] }}</text>
                <ContactActions
                  v-if="registrationContactId(r) !== s.user?.id"
                  :activity-id="Number(t.id)"
                  :user-id="!['cancelled', 'expired'].includes(r.admission || '') && r.status !== 'cancelled' && r.approval !== 'rejected' ? registrationContactId(r) : null"
                  :phone="r.user_phone || null"
                  :redirect="`/pages/common/tournament-detail?id=${id}`"
                />
              </view>
            </view><text class="muted"
              >{{ stateNames[r.approval || ""] }} ·
              {{ stateNames[r.payment || ""] }}</text
            ><view v-if="requiresCheckin" class="check-in-section">
              <text class="check-in-status" :class="{ 'is-checked-in': r.checked_in_at }">{{ r.checked_in_at ? "已签到" : "未签到" }}</text>
            </view            ><view class="choices registration-card-actions"
              >
              <view v-if="requiresCheckin && t.checkin_open && r.status === 'confirmed' && r.admission === 'active' && !r.checked_in_at" class="check-in-action">
                <wd-button size="mini" variant="soft" :loading="busy" @click="run(`registrations/${r.id}/check-in`)">代签到</wd-button>
              </view><wd-button
                v-if="r.payment === 'unverified'"
                size="small"
                variant="plain"
                @click="verifyLegacy(r)"
                >核验历史报名</wd-button
              ><template v-if="t.can_review && r.approval === 'pending'"
                ><wd-button size="small" @click="review(r, true)"
                  >通过</wd-button
                ><wd-button
                  size="small"
                  variant="plain"
                  @click="review(r, false)"
                  >拒绝</wd-button
                ></template
              ><wd-button
                v-if="['paid', 'verified'].includes(r.payment || '')"
                size="small"
                variant="plain"
                :disabled="r.refund_status === 'success'"
                @click="refund(r)"
                >{{ r.refund_status === "success" ? "已退款" : "全额退款" }}</wd-button
              ><view v-if="!t.draw_version && r.admission === 'active'" class="cancel-registration-action">
                <wd-button size="mini" type="danger" variant="plain" @click="cancelReg(r)">取消名额</wd-button>
              </view></view
            ></view
          >
          <view
            v-for="m in t.matches.filter((x) => x.status !== 'bye' && x.kind !== 'advance')"
            :key="m.key"
            class="list-card"
            ><text
              >#{{ m.id }} · {{ matchStage(m) }} ·
              {{ teamName(t.teams, m.team_a_id, t.registrations) }} vs
              {{ teamName(t.teams, m.team_b_id, t.registrations) }}</text
            ><text v-if="m.score">{{ m.score }}</text
            ><view class="choices"
              ><wd-button
                v-if="m.status === 'pending'"
                size="small"
                variant="plain"
                @click="openEdit(m, 'schedule')"
                >排场</wd-button
              ><wd-button
                v-if="t.draw_published && m.team_a_id && m.team_b_id"
                :disabled="!!m.utr_sync && !['draft','local_only'].includes(m.utr_sync.status)"
                size="small"
                @click="openEdit(m, 'result')"
                >{{
                  m.status === "completed" ? "修改比分" : "录入比分"
                }}</wd-button
              ><wd-button
                v-if="m.status === 'completed'"
                :disabled="!!m.utr_sync && !['draft','local_only'].includes(m.utr_sync.status)"
                size="small"
                variant="plain"
                @click="reset(m)"
                >撤销结果</wd-button
              ><wd-button v-if="m.utr_sync?.status === 'draft'" size="small" :disabled="busy" @click="submitUtrDraft(m)">比分提交UTR</wd-button
              ><button v-if="s.isPlatformAdmin && m.utr_sync && retryableUtrStatuses.includes(m.utr_sync.status)"
                class="utr-retry-action" :disabled="busy" @click="retryUtrResult(m)">补处理 UTR</button
              ><text v-if="m.utr_sync && (s.isPlatformAdmin || m.utr_sync.status === 'draft')" class="muted small">{{utrSyncText(m)}}</text></view
            ></view
          >
        </view> </view
      ><view class="fixed-action"
        ><text class="price large">¥{{ t.entry_fee || 0 }}/人</text
        ><view class="registration-actions"><ActivityShare kind="tournament" :id="id" :title="t.title" :schedule="localTime(t.start_time)" :place="t.address || t.city" :people="`最多 ${t.max_participants} 人`" :fee="Number(t.entry_fee)" /><wd-button v-if="isTimelinePreview()" @click="guideToMiniProgram">进入小程序报名</wd-button><wd-button v-else
          :disabled="
            !canJoin ||
            (!t.can_register && s.loggedIn) ||
            (Number(t.entry_fee) > 0 && t.payment_method !== 'offline' && !t.prepay_enabled)
          "
          :loading="busy"
          @click="joinFromButton"
          >{{
            Number(t.entry_fee) > 0 && t.payment_method !== 'offline' && !t.prepay_enabled
              ? "预付尚未开放"
              : title
          }}</wd-button
        ></view></view
      > </template
    ><view v-else class="page-loading"><wd-loading text="正在加载赛事信息" /></view>
    <wd-popup v-model="popup" position="bottom" closable
      ><view class="edit-popup">
        <text class="section-title">{{
          edit === "result"
            ? "录入比赛结果"
            : "安排场地与时间"
        }}</text>
        <template v-if="edit === 'result'"
          ><ChoiceSelect :model-value="form.winner || ''" title="胜者" :options="[selected?.team_a_id,selected?.team_b_id].filter(Boolean).map(teamId=>({value:teamId!,label:teamName(t?.teams || [],teamId,t?.registrations || [])}))" @update:model-value="form.winner=Number($event); form.is_draw=false" />
          <template v-if="!form.walkover">
            <text class="field-label">比分</text>
            <view class="score-row score-names">
              <text>{{ teamName(t?.teams || [], selected?.team_a_id, t?.registrations || []) }}</text>
              <text />
              <text>{{ teamName(t?.teams || [], selected?.team_b_id, t?.registrations || []) }}</text>
            </view>
            <view v-for="(set, index) in scoreSets" :key="index" class="score-set">
              <view class="score-row">
                <wd-input v-model="set.a" type="number" :maxlength="3" :placeholder="'第 ' + (index + 1) + ' 盘'" />
                <text aria-hidden="true">:</text>
                <wd-input v-model="set.b" type="number" :maxlength="3" :placeholder="'第 ' + (index + 1) + ' 盘'" />
              </view>
            </view>
            <view class="row between">
              <wd-button size="small" variant="text" :disabled="scoreSets.length >= (t?.utr_certified ? 3 : 16)" @click="scoreSets.push({a:'',b:''})">添加一盘</wd-button>
              <wd-button v-if="scoreSets.length > 1" size="small" variant="text" @click="scoreSets.pop()">移除末盘</wd-button>
            </view>
          </template>
          <text v-if="scoreError" class="score-error">{{ scoreError }}</text>
          <view
            v-if="selected?.kind === 'round_robin' && cfg?.allow_draw"
            class="switch-row"
            ><text>平局</text><wd-switch v-model="form.is_draw" /></view
          ><view class="switch-row"
            ><text>弃权</text><wd-switch v-model="form.walkover" /></view
        ></template>
        <template v-else
          ><ChoiceSelect v-model="form.court" title="场地" :options="(cfg?.courts || []).map(c=>({value:c,label:c}))" />
          <picker
            mode="date"
            :value="form.date"
            @change="form.date = $event.detail.value"
            ><view class="picker-field">{{ form.date }}</view></picker
          ><picker
            mode="time"
            :value="form.time"
            @change="form.time = $event.detail.value"
            ><view class="picker-field">{{ form.time }}</view></picker
          ><text v-if="scheduleError" class="score-error" role="alert">{{ scheduleError }}</text></template
        >
        <text v-if="edit === 'result' && (!t?.utr_certified || selected?.status === 'completed')" class="field-label"
          >原因（修改结果时必填）</text
        ><wd-input v-if="edit === 'result' && (!t?.utr_certified || selected?.status === 'completed')" v-model="form.reason" />
        <view v-if="t?.utr_certified && edit === 'result'" class="muted small utr-tiebreak">
          {{form.walkover || form.is_draw ? '本结果仅记录在 PlayNow。' : '保存后可修改比分，确认无误后点击「比分提交UTR」。'}}
        </view><wd-button
          block
          :loading="busy"
          @click="submitEdit"
          >{{ edit === 'result' ? '保存比分' : '保存' }}</wd-button
        >
      </view></wd-popup
    >
    <wd-popup
      v-model="previewOpen"
      position="bottom"
      closable
      round
      root-portal
      :safe-area-inset-bottom="true"
      custom-style="height:88vh;"
      ><scroll-view scroll-y style="height: 88vh"
        ><TournamentSchedulePreview
          v-if="schedulePreview && cfg"
          :preview="schedulePreview"
          :registrations="t?.registrations || []"
          :my-user-id="s.user?.id"
          :config="cfg" /></scroll-view
    ></wd-popup>
  </AppShell>
</template>
<style scoped>
.utr-retry-action {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 32px;
  padding: 4px 10px;
  border: 1px solid var(--playnow-card-border);
  border-radius: var(--playnow-field-radius);
  color: var(--playnow-brand);
  font-size: 13px;
}
.score-row { display: grid; grid-template-columns: minmax(0, 1fr) 20px minmax(0, 1fr); align-items: center; gap: 8px; text-align: center; }
.score-names { font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.score-set { margin: 8px 0; }
.score-set :deep(.wd-input) { border: 1px solid var(--playnow-card-border); border-radius: 8px; padding: 8px; }
.score-error { display: block; color: #a12828; font-size: 13px; }
.overall-ranking { background: var(--playnow-surface); border: 1px solid var(--playnow-card-border); border-radius: var(--playnow-card-radius); padding: 16px; }
.placing { display: grid; grid-template-columns: 76px minmax(0, 1fr); align-items: center; gap: 12px; padding: 12px 0; border-top: 1px solid var(--playnow-card-border); }
.group-placing { grid-template-columns: 60px minmax(0, 1fr) auto; }
.placing-rank { color: var(--playnow-brand); font-size: 14px; font-weight: 650; }
.placing-name { overflow-wrap: anywhere; }
.tournament-tags { display:flex; flex-wrap:wrap; gap:8px; margin:12px 0; }
.organizer-profile{display:flex;align-items:center;gap:10px;min-width:0}.organizer-copy{display:flex;flex-direction:column;gap:5px;min-width:0}.organizer-name{font-size:16px;line-height:24px;font-weight:600;overflow-wrap:anywhere}.organizer-type{font-size:12px;line-height:18px;color:var(--playnow-muted)}

.fixed-action > .registration-actions{display:flex;flex-direction:row;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}

.pane.intro-pane{padding:20px 16px;border:1px solid #dce8ee;border-radius:14px;background:#fff}.intro-section{display:flex;flex-direction:column;gap:10px;padding:18px 0;border-top:1px solid #e6edf1}.intro-section:first-child{padding-top:0;border-top:0}.intro-section:last-child{padding-bottom:0}.intro-heading{display:block;font-size:16px;font-weight:700;color:var(--playnow-text);line-height:24px}.intro-copy{display:block;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.8;font-size:14px;color:var(--playnow-muted)}.prize-row{padding:14px;background:var(--playnow-brand-soft);border-left:3px solid var(--playnow-brand);border-radius:8px;display:flex;flex-direction:column;gap:8px}.prize-name{display:flex;align-items:center;gap:8px;font-size:15px;font-weight:700;line-height:22px;color:var(--playnow-brand)}.prize-description{display:block;white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px;line-height:1.8;color:var(--playnow-muted)}

.participant-avatars {
  display: flex;
  gap: 6px;
  margin-bottom: 8px;
}
.tournament-content {
  padding-top: 24px;
  padding-bottom: calc(140px + env(safe-area-inset-bottom));
}
.pane {
  padding: 16px 0;
}
.list-card {
  padding: 16px;
  background: #fff;
  border: 1px solid var(--playnow-card-border);
  border-radius: var(--playnow-card-radius);
  margin: 12px 0;
}
.choices {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 12px 0;
}
.muted {
  display: block;
  color: var(--playnow-muted);
  font-size: 13px;
  margin: 8px 0;
}
.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 0;
}
.body-copy {
  display: block;
  white-space: pre-wrap;
  margin: 12px 0;
}
.tournament-cover {
  height: 230px;
}
.gallery-photo {
  position: relative;
  display: block;
  width: 100%;
  margin: 0;
  padding: 0;
  border: 0;
  border-radius: 0;
  background: transparent;
}
.tournament-cover .gallery-photo {
  height: 100%;
}
.gallery-preview-label {
  position: absolute;
  right: 12px;
  bottom: 12px;
  padding: 4px 9px;
  border-radius: 6px;
  background: rgba(0, 0, 0, .72);
  color: #fff;
  font-size: 12px;
  line-height: 1.5;
}
.gallery {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
/* Full-width gallery: keep each photo's own aspect ratio instead of cropping it. */
.gallery .gallery-photo {
  overflow: hidden;
  border-radius: var(--playnow-card-radius);
  background: #eef1ef;
}
.gallery-full {
  display: block;
  width: 100%;
}
.organizer-card {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px;
  border: 1px solid var(--playnow-card-border);
  border-radius: var(--playnow-card-radius);
  background: var(--playnow-surface);
}
.manager {
  margin-top: 24px;
  padding-top: 20px;
  border-top: 1px solid #ddd;
}
.section-title {
  display: block;
  margin-bottom: 16px;
}
.share-button {
  font-size: 14px;
  margin: 0;
}
.utr-tiebreak { margin: 8px 0; }
.edit-popup {
  padding: 28px 20px;
  max-height: 80vh;
  overflow: auto;
}
</style>

<style scoped>
.registration-profile,.registration-heading{display:flex;align-items:center;justify-content:space-between;gap:12px}
.registration-profile>.registration-identity{flex:1;min-width:0}
.registration-title{font-size:14px;font-weight:650;color:var(--playnow-text)}
.registration-badge{flex-shrink:0;padding:3px 8px;border-radius:12px;background:var(--playnow-brand-soft);color:var(--playnow-brand-deep);font-size:12px}
.registration-side{display:flex;flex-direction:column;align-items:flex-end;gap:6px;flex:none}
.check-in-section{display:flex;flex-direction:column;align-items:flex-start;gap:6px;margin-top:12px;padding-top:12px;border-top:1px solid var(--playnow-card-border)}
.check-in-status,.check-in-note{font-size:13px;line-height:20px;color:var(--playnow-muted)}
.check-in-status.is-checked-in{color:var(--playnow-brand)}
.registration-card-actions{align-items:center}
.manager-toolbar{align-items:center}
.manager-status{display:flex;flex-direction:column;gap:4px}
.cancellation-note{display:block}
.check-in-action{--wot-button-height-mini:38px}
.cancel-registration-action{--wot-button-height-mini:32px}
</style>

<style scoped>
.split-champion,.split-ranking{border:1px solid var(--playnow-card-border);border-radius:14px;overflow:hidden;margin-bottom:12px}
.split-champion{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px;background:var(--playnow-brand-soft);color:var(--playnow-brand-deep);font-weight:650}
.split-ranking{background:#fff}
.split-ranking-title,.split-ranking-pending{display:block;padding:12px 14px}
.split-ranking-title{font-weight:650}
.split-ranking-title.gold{background:#fff4d7;color:#614509}
.split-ranking-title.silver{background:#eaf0f5;color:#354b5d}
.split-ranking-pending{color:var(--playnow-muted);font-size:13px}
.split-placing{display:flex;gap:14px;align-items:center;padding:12px 14px;border-top:1px solid #edf1ee}
</style>
