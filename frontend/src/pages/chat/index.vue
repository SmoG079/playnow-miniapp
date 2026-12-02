<script setup lang="ts">
import {notificationTime} from '../../domain/notifications';
import {ref,watch,computed} from 'vue';
import { onShareAppMessage,onShow,onHide,onUnload,onReachBottom} from '@dcloudio/uni-app';
import MainHeader from '../../components/MainHeader.vue';
import AppShell from '../../components/AppShell.vue';
import Photo from '../../components/Photo.vue';
import {request} from '../../services/api';
import {getConversations,type Conversation} from '../../services/messages';
import {openPage} from '../../utils/navigation';
import {useSession} from '../../stores/session';
import {useInbox} from '../../stores/inbox';
import { enableActivitySharing, homeShare } from "../../utils/share";

// #ifdef MP-WEIXIN
onShow(() => enableActivitySharing(false));
onShareAppMessage(homeShare);
// #endif
const session=useSession(),inbox=useInbox(),unread=computed(()=>inbox.systemUnread),latest=ref<any>(null),conversations=ref<Conversation[]>([]),error=ref('');
const clearingUnread = ref(false);
async function clearUnread() {
 if (clearingUnread.value || !inbox.total) return;
 clearingUnread.value = true;
 try { await inbox.readAll(); }
 catch { uni.showToast({ title: '暂时无法清除未读，请重试', icon: 'none' }); }
 finally { clearingUnread.value = false; }
}
let visible=false,version=0,loading=false,page=1,more=false,timer:ReturnType<typeof setTimeout>|undefined;
function stop(){visible=false;version++;clearTimeout(timer);}
onHide(stop);onUnload(stop);
watch(()=>session.user?.id,()=>{version++;conversations.value=[];latest.value=null;if(visible)void load();});
async function load(append=false){
 if(!visible||!session.loggedIn||loading)return;
 const turn=version;loading=true;
 try{
  const next=append?page+1:1;
  const [,notification,threads]=await Promise.all([inbox.refresh(),request<any>('/users/me/notifications?page=1&page_size=1'),getConversations(next)]);
  if(turn!==version||!visible)return;
  latest.value=notification.items?.[0]||null;conversations.value=append?[...conversations.value,...threads.items]:threads.items;page=next;more=conversations.value.length<(threads.total||0);error.value='';
 }catch{if(turn===version)error.value='消息暂时无法加载，请稍后重试';}
 finally{loading=false;if(visible){clearTimeout(timer);if(turn!==version)void load();else timer=setTimeout(()=>void load(),10000);}}
}
onShow(()=>{visible=true;if(!session.loggedIn){conversations.value=[];latest.value=null;return;}void load();});
onReachBottom(()=>{if(more)void load(true);});
</script>
<template>
 <AppShell active="chat"><MainHeader title="消息">
  <template #actions>
   <button v-if="session.loggedIn" class="clear-unread" aria-label="将全部消息标为已读"
    :disabled="!inbox.total || clearingUnread" @click="clearUnread"><view class="broom-icon" aria-hidden="true" /></button>
  </template>
 </MainHeader><view class="content main-content">
  <view v-if="!session.loggedIn" class="empty-state"><text class="muted">登录后即可与球友私信沟通</text><wd-button @click="session.requireLogin('/pages/chat/index')">登录</wd-button></view>
  <template v-else>
   <view class="conv-item" @click="openPage('/pages/chat/system')">
    <wd-badge :value="unread" :max="99" :hidden="unread===0" :top="2" :right="2" border><view class="conv-avatar system"><wd-icon name="notification" size="24px" color="#fff" /></view></wd-badge>
    <view class="conv-body"><view class="row between"><text class="strong">系统通知</text><text class="muted small">{{ notificationTime(latest?.created_at) }}</text></view><text class="muted line-clamp">{{ latest?.title || '活动与审核结果将在此推送' }}</text></view>
   </view>
   <view v-for="c in conversations" :key="c.id" class="conv-item direct-conversation" @click="openPage('/pages/chat/conversation?id='+c.id)">
    <wd-badge :value="inbox.unreadFor(c.id)" :max="99" :hidden="inbox.unreadFor(c.id)===0" :top="2" :right="2" border><Photo :src="c.peer.avatar_url" width="46px" height="46px" round /></wd-badge>
    <view class="conv-body"><view class="row between"><text class="strong peer-name">{{ c.peer.nickname }}</text><text class="muted small">{{ notificationTime(c.last_message_at) }}</text></view><text class="muted line-clamp">{{ c.last_message || '开始聊天' }}</text><text class="conversation-post">{{ c.activity.title }}</text></view>
   </view>
   <view v-if="error" class="list-error"><text>{{ error }}</text><text @click="load()">重试</text></view>
   <view v-else-if="!conversations.length" class="empty-state message-empty"><wd-icon name="message" size="42px" color="#147553" /><text class="section-title">和球友聊聊下一场球</text><text class="muted">在约球详情点击「发消息」即可联系发起人</text></view>
  </template>
 </view></AppShell>
</template>
<style scoped>
.clear-unread{display:flex;align-items:center;justify-content:center;flex:none;margin-left:auto;width:44px;height:44px;border-radius:50%;color:var(--playnow-brand)}
.clear-unread[disabled]{opacity:.4}
.broom-icon{position:relative;width:18px;height:24px;transform:rotate(28deg)}
.broom-icon::before{content:'';position:absolute;left:8px;top:0;width:3px;height:13px;border-radius:3px;background:currentColor}
.broom-icon::after{content:'';position:absolute;left:1px;top:11px;width:17px;height:12px;background:currentColor;clip-path:polygon(36% 0,64% 0,100% 100%,72% 100%,63% 65%,58% 100%,38% 100%,38% 65%,26% 100%,0 100%)}
.conv-item{display:flex;align-items:center;gap:12px;padding:20px 0;background:transparent;border-bottom:1px solid var(--playnow-card-border);border-radius:0;margin-bottom:0}.conv-avatar{width:46px;height:46px;border-radius:50%;display:flex;align-items:center;justify-content:center}.system{background:var(--playnow-brand)}.conv-body{flex:1;min-width:0;display:flex;flex-direction:column;gap:4px}.conv-body .row{gap:8px}.small{white-space:nowrap;font-size:12px}.peer-name{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.conversation-post{font-size:12px;color:var(--playnow-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.list-error{display:flex;justify-content:center;gap:12px;padding:16px;font-size:12px;color:var(--playnow-muted)}.list-error text:last-child{color:var(--playnow-brand)}
</style>
