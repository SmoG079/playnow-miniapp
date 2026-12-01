<template>
  <view class="utr-verified-tag">
    <image class="utr-verified-icon" src="/static/utr-verified.svg" mode="aspectFit" aria-hidden="true" />
    <text>UTR 认证赛</text>
  </view>
</template>

<style scoped>
.utr-verified-tag {
  display: inline-flex;
  align-items: center;
  flex: none;
  gap: 5px;
  padding: 3px 8px;
  border-radius: 4px;
  background: #edf7fb;
  color: #276da6;
  font-size: 12px;
  font-weight: 500;
  line-height: 18px;
  white-space: nowrap;
}
.utr-verified-icon {
  flex: none;
  width: 16px;
  height: 16px;
}
</style>
