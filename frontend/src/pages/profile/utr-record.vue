<script setup lang="ts">
import { computed, ref } from "vue";
import { onShow, onHide, onUnload, onPullDownRefresh } from "@dcloudio/uni-app";
import AppShell from "../../components/AppShell.vue";
import InfoSheet from "../../components/InfoSheet.vue";
import MainHeader from "../../components/MainHeader.vue";
import Photo from "../../components/Photo.vue";
import { useSession } from "../../stores/session";
import { canAccessUtrRecord, getMyUtrMatches, getMyUtrRecord, refreshMyUtrRecord, utrValue, utrRank, UTR_SOURCE_NOTE, type UtrMatch, type UtrRecord } from "../../services/utr-record";
import { utrStatus, type UtrAccount } from "../../services/utr";
import { localTime } from "../../services/tournaments";
const session = useSession();
const ratingInfoOpen = ref(false);
const ntrpReference = [
  { ntrp: "2.0 / 2.5", utr: "1.0–3.5" },
  { ntrp: "3.0", utr: "3–4.5" },
  { ntrp: "3.5", utr: "3.5–5" },
  { ntrp: "4.0", utr: "4.5–6" },
];
const record = ref<UtrRecord | null>(null);
const loading = ref(true), denied = ref(false), error = ref("");
const account = ref<UtrAccount | null>(null), refreshing = ref(false);
const matches = ref<UtrMatch[]>([]);
const utrPlayerName = ref("");
const historyLoading = ref(false), historyError = ref(false), historyMore = ref(false);
const matchOutcome = { win: "获胜", loss: "失利", draw: "平局" };
let historyPage = 1;
const utrAction = computed(() => !account.value?.bound ? "绑定 UTR 账号" :
  account.value.session_ready ? "刷新 UTR 数据" : "重新登录 UTR");
let visible = false;
let syncAfterBindingFor: string | undefined;

function syncAfterBinding() {
  if (!visible || loading.value || !record.value || !syncAfterBindingFor || session.user?.id !== syncAfterBindingFor) return;
  syncAfterBindingFor = undefined;
  void refreshUtr();
}

function openUtrBinding() {
  const owner = session.user?.id;
  if (!session.loggedIn || !owner) return;
  uni.navigateTo({ url: "/pages/common/utr-connect", events: { utrBound: () => {
    syncAfterBindingFor = owner;
    syncAfterBinding();
  } } });
}

async function refreshUtr() {
  if (refreshing.value) return;
  refreshing.value = true;
  const current = version;
  const owner = session.user?.id;
  try {
    const state = await utrStatus().catch(() => null);
    if (current !== version || !session.loggedIn || session.user?.id !== owner) return;
    if (state && !state.session_ready) {
      openUtrBinding();
      return;
    }
    if (state) account.value = state;
    const next = await refreshMyUtrRecord();
    if (current === version && session.loggedIn && session.user?.id === owner) {
      record.value = next;
      uni.showToast({ title: next.refresh_deferred ? "已保留上次同步数据" : "UTR 数据已同步",
        icon: next.refresh_deferred ? "none" : "success" });
    }
  } catch {
    if (current === version) uni.showToast({ title: "已保留上次同步数据", icon: "none" });
  } finally {
    refreshing.value = false;
  }
}
const stats = computed(() => record.value);
const profile = computed(() => record.value ?? session.user);
const ratingRange = computed(() => stats.value?.rating_range);
const unsynced = computed(() => !stats.value || (!ratingRange.value && [stats.value.rating, stats.value.matches_played, stats.value.wins, stats.value.losses, stats.value.world_rank].every(value => value === null)));
const legacyRank = computed(() => !record.value?.utr_synced_at && record.value?.world_rank != null);
let version = 0;
function stop() { visible = false; version++; record.value = null; matches.value = []; ratingInfoOpen.value = false; }

async function loadHistory() {
  if (historyLoading.value) return;
  const current = version, owner = session.user?.id;
  const isCurrent = () => current === version && session.loggedIn && session.user?.id === owner;
  historyLoading.value = true;
  historyError.value = false;
  try {
    const result = await getMyUtrMatches(historyPage);
    if (!isCurrent()) return;
    matches.value = [...matches.value, ...result.items];
    utrPlayerName.value = result.player_name || "";
    historyMore.value = result.items.length > 0 && matches.value.length < result.total;
    historyPage++;
  } catch {
    if (isCurrent()) historyError.value = true;
  } finally {
    if (current === version) historyLoading.value = false;
  }
}
async function load() {
  const current = ++version;
  const isCurrent = (userId: string) => current === version && session.loggedIn && session.user?.id === userId;
  try {
    record.value = null;
    matches.value = [];
    utrPlayerName.value = "";
    historyPage = 1;
    historyLoading.value = historyError.value = historyMore.value = false;
    loading.value = true;
    denied.value = false;
    error.value = "";
    account.value = null;
    if (!session.requireLogin("/pages/profile/utr-record")) return;
    const user = await session.fetchUser();
    if (current !== version) return;
    if (!user) { error.value = "无法确认登录信息，请重新加载"; return; }
    if (!canAccessUtrRecord(user.role)) { denied.value = true; return; }
    const state = await utrStatus();
    if (!isCurrent(user.id)) return;
    account.value = state;
    if (!state.bound) return;
    void loadHistory();
    const result = await getMyUtrRecord();
    if (isCurrent(user.id) && canAccessUtrRecord(session.user?.role)) record.value = result;
  } catch (cause: any) {
    if (current !== version) return;
    if (cause.statusCode === 403) denied.value = true;
    else error.value = cause.message || "战绩暂时无法加载，请稍后重试";
  } finally {
    if (current === version) {
      loading.value = false;
      syncAfterBinding();
    }
  }
}
onShow(() => { visible = true; void load(); }); onHide(stop); onUnload(stop);
onPullDownRefresh(() => load().finally(() => uni.stopPullDownRefresh()));
</script>
<template>
  <AppShell><view class="utr-page"><MainHeader back title="我的 UTR 战绩" :context="false" />
    <view v-if="loading" class="utr-feedback"><wd-loading color="var(--playnow-brand)" /><text>正在加载战绩…</text></view>
    <view v-else-if="denied" class="utr-feedback"><wd-icon name="lock" size="38px" color="#71838e" /><text>仅系统管理员可查看</text></view>
    <view v-else-if="error" class="utr-feedback"><text>{{ error }}</text><wd-button size="small" @click="load">重新加载</wd-button></view>
    <template v-else-if="account">
      <view class="utr-hero">
        <view class="utr-player"><view class="utr-avatar"><Photo v-if="profile?.avatar_url" :src="profile.avatar_url" width="40px" height="40px" round /><text v-else>{{ (profile?.nickname || '球友').slice(0, 1) }}</text></view><view><text class="utr-player-name">{{ profile?.nickname || '网球爱好者' }}</text><text class="utr-player-sport">{{ utrPlayerName || '网球球员' }}</text></view></view>
        <view class="utr-rating-heading">
          <view class="utr-brand">UTR <text class="utr-brand-caption">Rating</text></view>
          <button class="utr-rating-help" role="button" aria-label="了解 UTR Rating" :aria-expanded="ratingInfoOpen" @click="ratingInfoOpen = true">
            <wd-icon name="question-circle" size="18px" />
          </button>
        </view>
        <view class="utr-rating-row">
          <view class="utr-primary-rating">
            <text class="utr-rating-number" :class="{ 'utr-rating-range': ratingRange }">{{ ratingRange || utrValue(stats?.rating, 2) }}</text>
            <text v-if="ratingRange" class="utr-ntrp-label">预估</text>
          </view>
          <view class="utr-ntrp"><text class="utr-ntrp-label">NTRP 等级</text><text class="utr-ntrp-value">{{ utrValue(profile?.ntrp_level, 1) }}</text></view>
        </view>
        <view class="utr-hero-footer"><text class="utr-source-brand">UTR 数据</text><text>我的球员档案</text></view>
      </view>
      <view class="utr-body">
        <view v-if="account?.enabled" class="utr-heading utr-refresh">
          <text class="utr-section-caption">{{ !account.bound ? '绑定后可同步本人 UTR 战绩' : record?.utr_synced_at ? '上次同步 · ' + localTime(record.utr_synced_at) : '尚未从 UTR 刷新' }}</text>
          <wd-button size="small" variant="plain" :loading="refreshing" @click="account.bound ? refreshUtr() : openUtrBinding()">{{ utrAction }}</wd-button>
        </view>
        <text v-if="unsynced" class="utr-unsynced">暂无已同步的 UTR 战绩</text>
        <view class="utr-heading"><text class="utr-section-title">比赛数据</text><text class="utr-section-caption">累计战绩</text></view>
        <view class="utr-stat-card"><view class="utr-total"><view><text class="utr-total-label">比赛总场次</text></view><view class="utr-count"><text class="utr-count-value">{{ utrValue(stats?.matches_played) }}</text><text class="utr-unit">场</text></view></view><view class="utr-winloss"><view class="utr-result"><view><text class="utr-result-label">获胜</text></view><view class="utr-count"><text class="utr-result-value">{{ utrValue(stats?.wins) }}</text><text class="utr-unit">场</text></view></view><view class="utr-result"><view><text class="utr-result-label utr-result-loss">失利</text></view><view class="utr-count"><text class="utr-result-value">{{ utrValue(stats?.losses) }}</text><text class="utr-unit">场</text></view></view></view></view>
        <view class="utr-heading utr-ranking-heading"><text class="utr-section-title">{{ legacyRank ? '世界排名' : 'World Activity Rank' }}</text><text class="utr-section-caption">年龄组 · {{ stats?.age_group || '—' }}</text></view>
        <view class="utr-ranking-card"><view class="utr-rank-symbol"><wd-icon name="trophy" size="23px" color="var(--playnow-brand)" /></view><view class="utr-rank-copy"><view class="utr-rank-number"><text v-if="stats?.world_rank !== null && stats?.world_rank !== undefined" class="utr-hash">#</text><text>{{ utrRank(stats?.world_rank) }}</text></view><text class="utr-rank-caption">{{ legacyRank ? '所在年龄段世界排名' : '所在年龄组的 UTR 活跃度排名' }}</text></view></view>
        <view v-if="account.bound" class="utr-history">
          <view class="utr-heading"><text class="utr-section-title">历史战绩</text><text class="utr-section-caption">PlayNow UTR 认证赛</text></view>
          <view v-if="matches.length" class="utr-stat-card">
            <navigator v-for="match in matches" :key="match.id" :url="`/pages/common/tournament-detail?id=${match.tournament_id}`" class="utr-match">
              <view class="utr-match-info">
                <text class="utr-match-opponent">{{ match.opponents.join(' / ') || '对手资料缺失' }}</text>
                <text class="utr-match-meta">{{ localTime(match.played_at).slice(0, 10) }} · {{ match.tournament_title }}</text>
              </view>
              <view class="utr-match-result">
                <text class="utr-match-score">{{ match.walkover ? '弃权' : match.score || '—' }}</text>
                <text class="utr-match-meta">{{ matchOutcome[match.outcome] }}</text>
              </view>
            </navigator>
          </view>
          <text v-if="!matches.length && !historyLoading && !historyError" class="utr-unsynced">暂无本平台已录分的 UTR 认证赛</text>
          <button v-if="historyLoading || historyMore || historyError" class="utr-history-more" :disabled="historyLoading" @click="loadHistory">
            {{ historyLoading ? '正在加载战绩…' : historyError ? '战绩加载失败，点击重试' : '查看更多战绩' }}
          </button>
        </view>
        <view class="utr-note"><view class="utr-note-heading"><wd-icon name="info-circle" size="13px" /><text>数据说明</text></view><text class="utr-note-copy">{{ legacyRank ? UTR_SOURCE_NOTE : "排名来自 UTR 档案的活跃度统计。" }}排名和Rating更新均存在延迟。</text></view>
        <view class="utr-page-footer"><text class="utr-footer-brand">PLAYNOW</text><text>每一次上场，都有记录。</text></view>
      </view>
    </template>
    <InfoSheet v-model="ratingInfoOpen" title="了解 UTR Rating">
      <view class="utr-rating-explanation">
        <text class="utr-explanation-lead">根据比赛成绩动态计算的网球水平积分</text>
        <text class="utr-explanation-copy">UTR 根据双方的评分差距预估赢局比例，再与实际比分对照。近期符合条件的赛果会加权计入，因此赢了比赛，评分也可能下降。</text>
      </view>
      <view class="utr-rating-comparison">
        <text class="utr-comparison-title">UTR 与 NTRP</text>
        <text class="utr-explanation-copy">NTRP 是美国网球协会（USTA）的水平分级，公开等级以 0.5 为一档。</text>
        <view class="utr-comparison-table" role="table" aria-label="NTRP 与 UTR 赛事参考区间">
          <view class="utr-comparison-row utr-comparison-header" role="row">
            <text role="columnheader">NTRP</text>
            <text role="columnheader">UTR 参考区间</text>
          </view>
          <view v-for="row in ntrpReference" :key="row.ntrp" class="utr-comparison-row" role="row">
            <text role="rowheader">{{ row.ntrp }}</text>
            <text role="cell">{{ row.utr }}</text>
          </view>
        </view>
        <text class="utr-comparison-note">分组参考资料为 UTR Sports 分组指南。</text>
        <text class="utr-comparison-note">初始 Rating 可能偏高。随着有效比赛增多，评分会逐步校准。</text>
      </view>
    </InfoSheet>
  </view></AppShell>
</template>
<style scoped>
.utr-page{min-height:100vh;background:var(--playnow-bg);color:var(--playnow-text);--wot-color-theme:var(--playnow-brand);--wot-primary-6:var(--playnow-brand);--wot-button-primary-bg-color:var(--playnow-brand);--wot-button-primary-border-color:var(--playnow-brand);}
.utr-page :deep(.main-header){margin-bottom:0;background:var(--playnow-brand-deep);border-bottom:0;}.utr-page :deep(.main-header .page-title),.utr-page :deep(.header-back){color:#fff;}
.utr-page :deep(.header-back){background:transparent;border:0;}
.utr-hero{padding:12px 20px 16px;background:var(--playnow-brand-deep);color:#fff;}.utr-player{display:flex;align-items:center;gap:10px;margin:0 0 23px;}.utr-avatar{display:flex;align-items:center;justify-content:center;flex:none;width:40px;height:40px;border:1px solid #316370;border-radius:50%;overflow:hidden;background:#173e46;color:#d5e9b5;font-size:17px;font-weight:600;}.utr-player-name{display:block;font-size:16px;font-weight:600;line-height:22px;}.utr-player-sport{display:block;font-size:12px;line-height:16px;letter-spacing:0;color:#92a5b0;margin-top:3px;}
.utr-rating-heading{display:flex;align-items:center;gap:1px;}.utr-brand{font-size:24px;color:#d5e9b5;line-height:28px;letter-spacing:.5px;}.utr-brand-caption{font-size:12px;letter-spacing:0;color:#a2b6c0;margin-left:6px;}
.utr-rating-row{display:flex;align-items:center;gap:15px;margin:13px 0 22px;}.utr-primary-rating{flex:1;min-width:0;}.utr-rating-number{display:block;font-family:'DIN Condensed','Arial Narrow',sans-serif;font-size:64px;font-weight:400;line-height:1.1;letter-spacing:-3px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;}.utr-ntrp{width:112px;flex:none;border-left:1px solid #384851;padding-left:20px;}.utr-ntrp-label{display:block;font-size:12px;color:#a9bec9;line-height:18px;}.utr-ntrp-value{display:block;font-size:41px;line-height:1.25;letter-spacing:-1.5px;color:#d5e9b5;margin-top:5px;font-variant-numeric:tabular-nums;}.utr-hero-footer{display:flex;justify-content:space-between;gap:10px;border-top:1px solid #26363f;padding-top:12px;color:#819ba9;font-size:12px;line-height:16px;}.utr-source-brand{color:#9ab8c5;font-size:12px;letter-spacing:0;}
.utr-body{padding:22px 16px 24px;}.utr-unsynced{display:block;padding:10px 12px;margin-bottom:18px;border:1px solid var(--playnow-card-border);border-radius:10px;background:#fff;color:var(--playnow-muted);font-size:12px;line-height:20px;}.utr-heading{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin-bottom:12px;}.utr-section-title{font-size:17px;font-weight:650;line-height:24px;}.utr-section-caption{font-size:12px;color:var(--playnow-muted);line-height:18px;}.utr-stat-card{overflow:hidden;border:1px solid var(--playnow-card-border);border-radius:var(--playnow-card-radius);background:#fff;}.utr-total{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:18px;}.utr-overline{display:block;font-size:12px;line-height:14px;letter-spacing:0;color:var(--playnow-muted);margin-bottom:5px;}.utr-total-label{font-size:14px;line-height:20px;}.utr-count{display:flex;align-items:baseline;gap:4px;min-width:0;}.utr-count-value{font-size:37px;font-weight:600;line-height:41px;letter-spacing:-1px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;}.utr-unit{font-size:12px;line-height:18px;color:var(--playnow-muted);}.utr-winloss{display:flex;padding:15px 0;background:#fbfdfe;border-top:1px solid var(--playnow-card-border);}.utr-result{flex:1;min-width:0;display:flex;align-items:center;justify-content:space-between;gap:8px;padding:0 18px;}.utr-result+.utr-result{border-left:1px solid var(--playnow-card-border);}.utr-result-label{display:block;font-size:12px;line-height:18px;}.utr-result-label::before{content:'';display:inline-block;width:5px;height:5px;border-radius:50%;margin-right:5px;background:var(--playnow-brand);vertical-align:middle;}.utr-result-loss::before{background:#c96667;}.utr-result-en{display:block;margin-left:10px;font-size:12px;line-height:14px;letter-spacing:1.2px;color:var(--playnow-muted);}.utr-result-value{font-size:28px;font-weight:600;line-height:34px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;}
.utr-ranking-heading{margin-top:24px;}.utr-ranking-card{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:19px 18px;border:1px solid var(--playnow-card-border);border-radius:var(--playnow-card-radius);background:#fff;}.utr-rank-symbol{display:flex;flex-direction:column;align-items:flex-start;gap:7px;flex:none;}.utr-rank-en{font-size:12px;line-height:14px;letter-spacing:0;color:var(--playnow-muted);}.utr-rank-copy{min-width:0;text-align:right;}.utr-rank-number{font-size:35px;font-weight:600;line-height:44px;letter-spacing:-1.5px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;}.utr-hash{font-size:20px;color:var(--playnow-brand);margin-right:3px;}.utr-rank-caption{display:block;font-size:12px;line-height:16px;color:var(--playnow-muted);margin-top:5px;}.utr-note{padding:13px 3px 0;color:var(--playnow-muted);}.utr-note-heading{display:flex;align-items:center;gap:5px;font-size:12px;line-height:18px;}.utr-note-copy{display:block;margin-top:5px;font-size:12px;line-height:1.85;overflow-wrap:anywhere;}.utr-page-footer{display:flex;align-items:center;justify-content:space-between;gap:10px;border-top:1px solid var(--playnow-card-border);margin-top:22px;padding-top:13px;color:var(--playnow-muted);font-size:12px;line-height:18px;}.utr-footer-brand{font-weight:600;letter-spacing:0;color:var(--playnow-text);}.utr-feedback{display:flex;flex-direction:column;align-items:center;gap:16px;padding:80px 20px;color:var(--playnow-muted);font-size:14px;line-height:24px;background:var(--playnow-bg);}
@media(max-width:350px){.utr-hero{padding:12px 16px 16px;}.utr-rating-row{gap:8px;}.utr-rating-number{font-size:56px;}.utr-ntrp{width:90px;padding-left:14px;}.utr-ntrp-value{font-size:36px;}.utr-ranking-card{padding:17px 13px;gap:7px;}.utr-rank-number{font-size:29px;}.utr-body{padding:20px 13px 24px;}.utr-result{padding:0 12px;}.utr-result-value{font-size:25px;}}
.utr-refresh{align-items:center;flex-wrap:wrap}.utr-refresh .utr-section-caption{flex:1;min-width:120px}
.utr-rating-number.utr-rating-range{font-size:clamp(25px,9vw,42px);letter-spacing:-1px;}
.utr-history{margin-top:24px;}
.utr-history .utr-unsynced{margin-bottom:0;}
.utr-match{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:14px 16px;}
.utr-match+.utr-match{border-top:1px solid var(--playnow-card-border);}
.utr-match-info{min-width:0;}
.utr-match-result{flex:none;max-width:42%;text-align:right;}
.utr-match-opponent,.utr-match-score{display:block;font-size:14px;font-weight:600;line-height:20px;overflow-wrap:anywhere;}
.utr-match-score{font-variant-numeric:tabular-nums;}
.utr-match-meta{display:block;font-size:12px;line-height:18px;color:var(--playnow-muted);margin-top:4px;overflow-wrap:anywhere;}
.utr-history-more{margin:8px 0 0;padding:10px 12px;min-height:44px;font-size:14px;line-height:24px;color:var(--playnow-brand);background:transparent;}
.utr-history-more::after{border:0;}
.utr-rating-help {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  margin: -8px 0;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: #d5e9b5;
  line-height: 1;
}
.utr-rating-help::after { border: 0; }
.utr-rating-help:active { background: rgba(255, 255, 255, .10); }
.utr-rating-explanation {
  border-left: 2px solid var(--playnow-brand);
  padding: 10px 12px;
  background: var(--playnow-bg);
}
.utr-explanation-lead {
  display: block;
  margin-bottom: 5px;
  font-size: 15px;
  line-height: 22px;
  color: var(--playnow-brand-deep);
  font-weight: 650;
}
.utr-explanation-copy {
  display: block;
  font-size: 13px;
  line-height: 21px;
  color: var(--playnow-muted);
}
.utr-rating-comparison { margin-top: 20px; }
.utr-comparison-title { display: block; margin-bottom: 4px; font-size: 16px; line-height: 24px; font-weight: 650; }
.utr-comparison-table {
  margin-top: 12px;
  overflow: hidden;
  border: 1px solid var(--playnow-card-border);
  border-radius: 10px;
}
.utr-comparison-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: center;
  min-height: 36px;
  padding: 0 10px;
  text-align: center;
  font-size: 14px;
  line-height: 20px;
  font-variant-numeric: tabular-nums;
}
.utr-comparison-row + .utr-comparison-row { border-top: 1px solid var(--playnow-card-border); }
.utr-comparison-header { background: var(--playnow-brand-soft); color: var(--playnow-brand-deep); font-size: 12px; font-weight: 650; }
.utr-comparison-note { display: block; margin-top: 8px; color: var(--playnow-muted); font-size: 12px; line-height: 18px; }
</style>
