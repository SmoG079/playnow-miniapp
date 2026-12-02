<script setup lang="ts">
import { paymentLabel, registrationNotice } from "../../domain/activity-payment";
import { requestPayment } from "../../services/payment";
import { registrationClosed } from "../../domain/activity-visibility";
import { computed, ref } from "vue";
import { onLoad, onPullDownRefresh, onShareAppMessage, onShareTimeline } from "@dcloudio/uni-app";
import { sharedActivityId } from "../../services/activity-sharing";
import ActivityFacts from "../../components/ActivityFacts.vue";
import { cardSchedule } from "../../domain/activity-card";
import ActivityShare from "../../components/ActivityShare.vue";
import { activityShare, chatShare, enableActivitySharing, isTimelinePreview, guideToMiniProgram } from "../../utils/share";
import AppShell from "../../components/AppShell.vue";
import { request } from "../../services/api";
import { SUPPORT_PHONE } from "../../config";
import { useSession } from "../../stores/session";
import { openPage } from "../../utils/navigation";
import { postLocation } from "../../domain/post-location";
import { postParticipants } from "../../domain/post-participants";
import ClubJoinCard from "../../components/ClubJoinCard.vue";
import ContactActions from "../../components/ContactActions.vue";
const s = useSession(),
  id = ref(""),
  post = ref<any>(null),
  postFailed = ref(false),
  postLoading = ref(true),
  commentsFailed = ref(false),
  comments = ref<any[]>([]),
  input = ref(""),
  reply = ref<any>(null),
  busy = ref(false),
  showRegs = ref(false);
const location = computed(() => postLocation(post.value || {}));
const participants = computed(() => post.value ? postParticipants(post.value) : []);
function openMeetingLocation() {
  const point = location.value;
  if (point.latitude == null || point.longitude == null) return;
  uni.openLocation({ latitude:Number(point.latitude), longitude:Number(point.longitude), name:point.title, address:point.address });
}
const owner = computed(() => post.value?.user_id === s.user?.id);
const registration = computed(() =>
  post.value?.registrations?.find(
    (r: any) =>
      r.user_id === s.user?.id && ["pending", "approved"].includes(r.status),
  ),
);
const full = computed(
  () =>
    post.value && post.value.registration_count + 1 >= post.value.max_players,
);
async function load() {
  if (postLoading.value && post.value) return;
  postLoading.value = true;
  postFailed.value = false;
  try {
    post.value = await request(`/posts/${id.value}`);
    await loadComments();
  } catch (e: any) {
    postFailed.value = true;
  } finally {
    postLoading.value = false;
  }
}
async function loadComments() {
  commentsFailed.value = false;
  try {
    comments.value = (await request<any>(`/posts/${id.value}/comments?page=1&page_size=50`)).items || [];
  } catch {
    commentsFailed.value = true;
  }
}
onLoad((q) => {
  id.value = sharedActivityId(q);
  enableActivitySharing();
  s.fetchUser()
    .catch(() => {})
    .finally(load);
});
onPullDownRefresh(() => load().finally(() => uni.stopPullDownRefresh()));
onShareAppMessage(() => chatShare(activityShare("post", id.value, post.value?.title, post.value?.images?.[0])));
onShareTimeline(() => {
  const { title, query, imageUrl } = activityShare("post", id.value, post.value?.title, post.value?.images?.[0]);
  return { title, query, imageUrl };
});
/** Players get the organizer hotline instead of a raw WeChat error code. */
function refundFailure(e: any) {
  if (e?.statusCode !== 502) {
    uni.showToast({ title: e?.message || "取消失败", icon: "none" });
    return;
  }
  uni.showModal({
    title: "退款失败",
    content: `退款失败，联系管理员：${SUPPORT_PHONE}`,
    showCancel: false,
  });
}
function cancelPending() {
  uni.showModal({title:"取消报名",content:"确定取消这次待支付的报名吗？",success:async (r) => {
    if (!r.confirm || busy.value) return;
    busy.value = true;
    try { await request(`/posts/${id.value}/register`, {method:"DELETE"}); await load(); }
    catch(e:any) { uni.showToast({title:e.message || "取消失败",icon:"none"}); }
    finally { busy.value = false; }
  }});
}
async function pay() {
  if (busy.value) return;
  busy.value = true;
  try {
    await requestPayment(await request(`/posts/${id.value}/pay`, {method:"POST"}));
    const result = await request<{payment:string;status:string}>(`/posts/${id.value}/payment-status`, {method:"POST"}).catch(() => null);
    uni.showToast({title:result?.payment === "paid" ? result.status === "pending" ? "支付成功，等待审核" : "报名成功" : "支付确认中，请稍后刷新",icon:"none"});
  } catch(e:any) {
    uni.showToast({title:e.cancelled ? "已取消支付，可稍后继续" : e.message || "支付失败",icon:"none"});
  } finally { busy.value = false; await load(); }
}
function action() {
  if (!s.requireLogin(`/pages/common/post-detail?id=${id.value}`)) return;
  if (busy.value) return;
  if (owner.value)
    return openPage(
      `/pages/publish/post-registration-approve?postId=${id.value}`,
    );
  if (registration.value?.payment === "pending") return pay();
  if (registration.value) {
    uni.showModal({
      title: "确认取消",
      content: Number(post.value.price) > 0 ? post.value.payment_method === "online" ? "确定取消报名吗？已在线支付的报名费将原路退回。" : "确定取消报名吗？线下已付费用请与组织者协商退还。" : "确定取消报名吗？",
      success: async (r) => {
        if (r.confirm) {
          try {
            await request(`/posts/${id.value}/register`, { method: "DELETE" });
            uni.showToast({ title: "已取消报名", icon: "none" });
            await load();
          } catch(e:any) { refundFailure(e); }
        }
      },
    });
    return;
  }
  if (full.value || post.value.status !== "open")
    return uni.showToast({ title: "当前活动不可报名", icon: "none" });
  if (registrationClosed(post.value,"post")) {
    uni.showToast({title:"约球报名已截止",icon:"none"});return;
  }
  if (!s.user?.phone)
    return openPage(
      `/pages/profile/edit?redirect=${encodeURIComponent("/pages/common/post-detail?id=" + id.value)}`,
    );
  uni.showModal({
    title: "确认报名",
    content: registrationNotice(post.value.price, post.value.payment_method),
    success: async (r) => {
      if (r.confirm) {
        if (busy.value) return;
        busy.value = true;
        try {
          const result = await request<{payment:string}>(`/posts/${id.value}/register`, {
            method: "POST",
            data: { message: "" },
          });
          if (result.payment === "pending") { busy.value = false; await pay(); return; }
          uni.showToast({
            title: post.value.approval_required ? "等待审核" : "报名成功",
            icon: "success",
          });
          await load();
        } catch(e:any) { uni.showToast({title:e.message || "报名失败",icon:"none"}); }
        finally { busy.value = false; }
      }
    },
  });
}
async function send() {
  const content = input.value.trim();
  if (!content || busy.value) return;
  if (!s.requireLogin(`/pages/common/post-detail?id=${id.value}`)) return;
  busy.value = true;
  try {
    await request(`/posts/${id.value}/comments`, {
      method: "POST",
      data: { content, parent_id: reply.value?.id || null },
    });
    input.value = "";
    reply.value = null;
    comments.value =
      (await request<any>(`/posts/${id.value}/comments?page=1&page_size=50`))
        .items || [];
  } finally {
    busy.value = false;
  }
}
function remove(c: any) {
  if (c.user_id !== s.user?.id && !owner.value) return;
  uni.showModal({
    title: "删除评论",
    content: "确定删除这条评论吗？",
    success: async (r) => {
      if (r.confirm) {
        await request(`/posts/${id.value}/comments/${c.id}`, {
          method: "DELETE",
        });
        load();
      }
    },
  });
}
</script>
<template>
  <AppShell back title="活动详情"
    ><template v-if="post"
      ><view v-if="post.images?.length" class="detail-photo"
        ><Photo
          width="100%"
          height="100%"
          :src="post.images[0]"
          fallback="/static/tennis.jpg"
          mode="aspectFill" /></view
      ><view class="content detail-content"
        ><view v-if="postFailed" class="row between section-head">
          <text class="muted small">刷新失败，当前显示上次加载的内容</text>
          <wd-button size="small" variant="text" @click="load">重试</wd-button>
        </view><view class="row gap8 section-head"
          ><text class="tag">{{ post.venue_id ? "订场约球" : "自由约球" }}</text
          ><text v-if="post.level_required" class="tag yellow"
            >NTRP {{ post.level_required }}</text
          ></view
        ><text class="page-title">{{ post.title }}</text
        ><view class="activity-meta">
          <text class="activity-meta-id">活动编号 #{{ post.id }}</text>
          <text>人数 {{ post.min_players }}–{{ post.max_players }} 人 · {{ (post.registration_count || 0) + 1 >= post.min_players ? "已成团" : "待成团" }}</text>
        </view><view class="payment-notice"><text>付款方式：{{ paymentLabel(post.price, post.payment_method) }}</text><text v-if="Number(post.price) > 0 && post.payment_method !== 'online'">报名费 ¥{{ Number(post.price).toFixed(2) }}/人，由组织者线下收取</text></view>
        <ActivityFacts :schedule="cardSchedule(post,'post').dateLabel + ' ' + cardSchedule(post,'post').timeLabel" :name="location.title" :address="location.address" :can-navigate="location.latitude != null && location.longitude != null" @navigate="openMeetingLocation" /><view class="row between section-head"
          ><text class="section-title">一起上场的球友</text
          ><view class="participant-entry" role="button" aria-label="查看已报名列表" @click="showRegs = true"
            ><text>报名表 {{ participants.length }}/{{ post.max_players }}</text><wd-icon name="arrow-right" size="16px" /></view
          ></view
        ><view class="participant-preview">
          <view v-for="person in participants.slice(0, 5)" :key="person.id" class="participant-thumb" role="button" :aria-label="person.nickname + '，查看已报名列表'" @click="showRegs = true">
            <Photo round width="48px" height="48px" :src="person.avatar" />
            <text class="participant-nickname">{{ person.nickname }}</text>
          </view>
        </view><view class="section-head"><text class="section-title">活动详情</text></view><view class="activity-description"><text class="body-copy">{{
          post.description || post.notes || "发起人暂未填写更多说明。"
        }}</text></view
        ><view v-if="post.club_id" class="section-head"><text class="section-title">俱乐部</text></view>
        <ClubJoinCard v-if="post.club_id" :club-id="post.club_id" :name="post.club_name" :city="post.club_city" :logo="post.club_logo || post.club_avatar" :owner-name="post.user_nickname" />
        <view class="section-head"><text class="section-title">组织者</text></view>
        <view class="organizer"
          ><Photo
            round
            width="44px"
            height="44px"
            :src="post.user_avatar"
            fallback="/static/tennis.jpg"
          /><view class="organizer-copy"
            ><text class="strong">{{ post.user_nickname || "球友" }}</text
            ><text class="muted small">活动发起人</text></view
          ><ContactActions
            size="large"
            :activity-id="Number(id)"
            :user-id="post.user_id !== s.user?.id ? post.user_id : null"
            :phone="post.user_phone || null"
            :redirect="`/pages/common/post-detail?id=${id}`"
          /></view
        ><view class="section-head"
          ><text class="section-title">评论</text></view
        ><view v-if="commentsFailed" class="row between">
          <text class="muted small">评论加载失败</text>
          <wd-button size="small" variant="text" @click="loadComments">重试</wd-button>
        </view><view
          v-for="c in comments"
          :key="c.id"
          class="comment"
          @longpress="remove(c)"
          @click="reply = { id: c.id, nickname: c.user_nickname }"
          ><text class="strong">{{ c.user_nickname || "球友" }}</text
          ><text v-if="c.reply_to_nickname" class="muted small">
            回复 {{ c.reply_to_nickname }}</text
          ><text class="body-copy">{{ c.content }}</text></view
        ><text v-if="reply" class="muted small"
          >回复 {{ reply.nickname }}
          <text class="link" @click.stop="reply = null">取消</text></text
        ><view class="comment-input"
          ><view class="comment-field">
            <wd-input v-model="input" :placeholder="reply ? '回复 ' + reply.nickname : '说点什么…'" />
          </view><wd-button size="small" :loading="busy" @click="send"
            >发送</wd-button
          ></view
        ></view
      ><view class="fixed-action"
        ><view
          ><text class="price large">¥{{ post.price || 0 }}</text
          ><text class="small muted">/ 人</text></view
        ><view class="registration-actions"><wd-button v-if="registration?.payment === 'pending'" variant="plain" :disabled="busy" @click="cancelPending">取消报名</wd-button><ActivityShare kind="post" :id="id" :title="post.title" :schedule="`${post.preferred_date} ${post.preferred_start}–${post.preferred_end}`" :place="post.address || post.city" :people="`${post.min_players}–${post.max_players} 人`" :fee="Number(post.price)" /><wd-button v-if="isTimelinePreview()" @click="guideToMiniProgram">进入小程序报名</wd-button><wd-button v-else
          :disabled="!owner && !registration && (full || post.status !== 'open' || registrationClosed(post,'post'))"
          @click="action"
          >{{
            !s.loggedIn ? "登录后报名" : owner
              ? "管理报名"
              : registration
                ? registration.payment === "pending" ? "支付报名费" : registration.status === "pending"
                  ? "待审核 · 取消"
                  : "已报名 · 取消"
                : registrationClosed(post,'post') ? "报名已截止"
                : full
                  ? "已满员"
                  : "报名参加"
          }}</wd-button
        ></view></view
      ><wd-popup v-model="showRegs" position="bottom" round closable safe-area-inset-bottom
        ><view class="participant-sheet">
          <text class="section-title">已报名（{{ participants.length }} 人）</text>
          <scroll-view scroll-y class="participant-list" :style="{ height: `min(60vh, ${participants.length * 73}px)` }">
            <view v-for="person in participants" :key="person.id" class="participant-row">
              <Photo round width="44px" height="44px" :src="person.avatar" />
              <text class="participant-fullname">{{ person.nickname }}</text>
              <text class="participant-status" :class="{ 'is-organizer': person.organizer }">{{ person.organizer ? '发起人' : '已报名' }}</text>
              <ContactActions
                v-if="!person.organizer && (owner || person.phone)"
                :activity-id="Number(id)"
                :user-id="person.id"
                :phone="person.phone"
                :redirect="`/pages/common/post-detail?id=${id}`"
              />
            </view>
          </scroll-view>
        </view></wd-popup></template
    ><view v-else-if="postFailed" class="content empty-state">
      <wd-icon name="info-circle" size="44px" color="#728178" />
      <text class="section-title">活动信息加载失败</text>
      <text class="muted">请检查网络后重新加载</text>
      <wd-button size="small" @click="load">重新加载</wd-button>
    </view>
    <view v-else class="page-loading"><wd-loading text="正在加载活动信息" /></view>
  </AppShell>
</template>

<style scoped>
.detail-content { padding-bottom: calc(140px + env(safe-area-inset-bottom)); }
.comment-field {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  background: var(--playnow-surface);
  border: 1px solid var(--playnow-card-border);
  border-radius: var(--playnow-field-radius);
}
.payment-notice{display:flex;flex-direction:column;gap:6px;margin:12px 0;font-size:13px;color:#69756c;line-height:22px}

.fixed-action > .registration-actions{display:flex;flex-direction:row;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}

.detail-facts .fact > .fact-icon { flex:0 0 22px; width:22px; align-items:center; }
</style>

<style scoped>
.activity-description { background:#fff; border:1px solid var(--playnow-card-border); border-radius:var(--playnow-card-radius); padding:20px 16px; margin-bottom:24px; }
.activity-description .body-copy { white-space:pre-wrap; }
.participant-entry{display:flex;align-items:center;gap:4px;color:var(--playnow-brand);font-size:14px;min-height:44px}
.participant-preview{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin:0 0 26px}
.participant-thumb{display:flex;flex-direction:column;align-items:center;gap:7px;min-width:0}
.participant-nickname{display:block;max-width:100%;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-size:13px;color:#78867f;line-height:20px}
.participant-sheet{padding:24px 20px 12px}
.participant-sheet>.section-title{display:block;padding-right:28px;margin-bottom:16px}
.participant-list{max-height:60vh}
.participant-row{display:flex;align-items:center;gap:12px;padding:14px 0;border-bottom:1px solid #eef1ef}
.participant-row:last-child{border-bottom:0}
.participant-fullname{flex:1;min-width:0;font-size:15px;line-height:1.5;overflow-wrap:anywhere;white-space:normal}
.participant-status{flex-shrink:0;font-size:12px;color:var(--playnow-muted)}
.participant-status.is-organizer{color:var(--playnow-brand);background:#edf8f1;padding:3px 8px;border-radius:12px}
</style>
