<script setup lang="ts">
import { notificationTime } from "../../domain/notifications";
import { ref, watch } from "vue";
import { onShow, onHide, onUnload, onReachBottom } from "@dcloudio/uni-app";
import AppShell from "../../components/AppShell.vue";
import {useInbox} from "../../stores/inbox";
import {useSession} from "../../stores/session";
import { request, type PageResult } from "../../services/api";
import { openPage } from "../../utils/navigation";
const items = ref<any[]>([]);
const locallyRead=new Set<number>(),session=useSession();
const inbox = useInbox();
let version=0,visible=false;
watch(()=>session.user?.id,owner=>{version++;items.value=[];locallyRead.clear();if(owner&&visible)void load();});
const page = ref(1);
const more = ref(true);
const loading = ref(false);
async function load(reset = true) {
  const turn=version;
  loading.value = true;
  try {
    const p = reset ? 1 : page.value;
    const r = await request<PageResult<any>>(
      `/users/me/notifications?page=${p}&page_size=20`,
    );
    if(turn!==version)return;
    for(const m of r.items||[]){if(m.is_read)locallyRead.delete(m.id);else if(locallyRead.has(m.id))m.is_read=true;}
    items.value = reset ? r.items || [] : [...items.value, ...r.items];
    page.value = p + 1;
    more.value = (r.items?.length || 0) === 20;
  } catch {
  } finally {
    loading.value = false;
  }
}
onShow(() => {visible=true;if(session.requireLogin("/pages/chat/system"))void load();});
onHide(()=>{visible=false;});onUnload(()=>{visible=false;version++;});
onReachBottom(() => more.value && load(false));
function restoreUnread(id: number) {
  locallyRead.delete(id);
  const notification = items.value.find(item => item.id === id);
  if (notification) notification.is_read = false;
}
async function read(m: any) {
  if (m.is_read) return;
  const turn=version;
  locallyRead.add(m.id);m.is_read=true;
  try {
    await inbox.readSystem(m.id);
  } catch (error: any) {
    if(turn!==version)return;
    restoreUnread(m.id);
    uni.showToast({ title: error?.message || "标记已读失败", icon: "none" });
  }
}
</script>
<template>
  <AppShell back title="系统通知"
    ><view class="chat-stream"
      ><view
        v-for="m in items"
        :key="m.id"
        class="bubble-row"
        @click="read(m)"
        ><view class="bubble" :class="{ unread: !m.is_read }"
          ><view class="notification-heading"><wd-badge is-dot :hidden="m.is_read" custom-class="notification-dot" :top="4" :right="4"><view class="notification-status-anchor" /></wd-badge><text class="bubble-title">{{ m.title }}</text></view
          ><text class="bubble-text">{{ m.content }}</text
          ><button v-if="m.ref_type === 'utr_score' && m.ref_id" class="notification-record"
            @click.stop="read(m); openPage(`/pages/common/tournament-detail?id=${m.ref_id}`)">查看比赛记录</button
          ><text class="bubble-time">{{ notificationTime(m.created_at,true) }}</text></view
        ></view
      ><wd-empty v-if="!loading && !items.length" tip="暂无系统通知" /></view
    ></AppShell
  >
</template>
<style scoped>
.chat-stream {
  padding: 0 var(--playnow-gutter);
  background: var(--playnow-bg);
  min-height: 100%;
}
.bubble-row {
  display: flex;
  align-items: flex-start;
  margin-bottom: 12px;
}
.bubble {
  width:100%;
  min-width:0;
  padding: 18px 16px;
  border-radius: var(--playnow-card-radius);
  border: 1px solid var(--playnow-card-border);
  border-left:3px solid transparent;
  background: #ffffff;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.bubble.unread {
  background: #eaf3ee;
  border-left: 3px solid var(--playnow-brand);
}
.bubble-title {
  font-size: 15px;
  font-weight: 500;
  color: #1f2a26;
}
.bubble-text {
  font-size: 13px;
  color: #5f5e5a;
  line-height: 1.5;
}
.bubble-time {
  font-size:12px;
  color: #a9a9a3;
  align-self: flex-end;
}
.notification-heading { display:flex;align-items:flex-start;gap:8px;min-width:0; }
.notification-status-anchor { width:8px;height:8px; }
:deep(.notification-dot) { flex:none;margin-top:7px; }
.bubble-title { flex:1;min-width:0;overflow-wrap:anywhere;line-height:1.5; }
.bubble-text { white-space:pre-wrap;overflow-wrap:anywhere; }
.notification-record { align-self:flex-start;min-height:36px;color:var(--playnow-brand);font-size:13px;text-align:center; }
</style>
