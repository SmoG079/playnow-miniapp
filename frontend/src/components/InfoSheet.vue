<script setup lang="ts">
const open = defineModel<boolean>({ required: true });
defineProps<{ title: string }>();
</script>

<template>
  <wd-popup v-model="open" position="bottom" round root-portal safe-area-inset-bottom :z-index="300">
    <view class="info-sheet" role="dialog" aria-modal="true" :aria-label="title">
      <view class="info-sheet-header">
        <text class="info-sheet-title">{{ title }}</text>
        <button class="info-sheet-close" hover-class="info-sheet-close-active"
          role="button" aria-label="关闭说明" @click="open = false">
          <wd-icon name="close" size="18px" />
        </button>
      </view>
      <scroll-view scroll-y class="info-sheet-scroll">
        <view class="info-sheet-content"><slot /></view>
      </scroll-view>
    </view>
  </wd-popup>
</template>

<style scoped>
.info-sheet {
  max-width: 520px;
  margin: 0 auto;
  color: var(--playnow-text);
  background: #fff;
}
.info-sheet-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px 12px 20px;
  border-bottom: 1px solid var(--playnow-card-border);
}
.info-sheet-title {
  font-size: 20px;
  line-height: 28px;
  font-weight: 650;
  overflow-wrap: anywhere;
}
.info-sheet-close {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 44px;
  height: 44px;
  padding: 0;
  margin: 0;
  border: 0;
  border-radius: 50%;
  background: var(--playnow-bg);
  color: var(--playnow-muted);
  line-height: 1;
}
.info-sheet-close::after { border: 0; }
.info-sheet-close-active { background: var(--playnow-brand-soft); }
.info-sheet-scroll { max-height: 64vh; }
.info-sheet-content { padding: 18px 20px 24px; }
</style>
