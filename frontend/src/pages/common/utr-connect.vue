<script setup lang="ts">
import { computed, getCurrentInstance, reactive, ref } from "vue";
import { onHide, onLoad, onShow, onUnload } from "@dcloudio/uni-app";
import AppShell from "../../components/AppShell.vue";
import { useSession } from "../../stores/session";
import { formatUtrProfile, localizeUtrOptions, utrCommand, utrOptions, utrRegistration, utrRegistrationPasswordChecks, utrStatus, type UtrOptions, type UtrProgress } from "../../services/utr";

type Step = "choose" | "login" | "signup" | "code" | "profile";
const session = useSession();
const instance = getCurrentInstance();
const step = ref<Step>("choose"), busy = ref(false), error = ref("");
const email = ref(""), password = ref(""), code = ref("");
const accountConsent = ref(false);
const passwordChecks = computed(() => utrRegistrationPasswordChecks(password.value));
const pending = ref(false), bound = ref(false), enabled = ref(true);
const options = ref<UtrOptions | null>(null), needsPlayer = ref(false);
const playerAction = ref<"create" | "claim" | null>(null), playerId = ref(""), claimConfirmed = ref(false);
const profile = reactive({ first_name:"", last_name:"", location:"", phone:"", gender:"", birthday:"" });
const survey = reactive({ age_started: null as number | null, frequency:0, matches_count:0, levels:[] as string[] });
const ageOptions = ["请选择", ...Array.from({length:99}, (_, index) => (index + 2) + " 岁")];
const region = ref<string[]>([]);
const directCounties = new Set(["省直辖县级行政区划", "自治区直辖县级行政区划", "直辖县级行政区划"]);
const needsDistrict = computed(() => directCounties.has(region.value[1]) && !region.value[2]);
const regionLabel = computed(() => region.value.filter(part => part && !directCounties.has(part) && !["市辖区","县"].includes(part)).join(" · "));
const formatting = ref(0);
const fieldErrors = reactive({first_name:"", last_name:"", location:""});
const locationPending = ref(false);
let locationVersion = 0;

async function formatName(field: "first_name" | "last_name") {
  const text = profile[field].trim();
  fieldErrors[field] = "";
  if (!text) return;
  const upper = text.toUpperCase();
  if (/^[A-Z]+(?:[ '\-][A-Z]+)*$/.test(upper)) {
    profile[field] = upper;
    return;
  }
  formatting.value++;
  try {
    const result = await formatUtrProfile({[field]:text});
    if (profile[field].trim() === text && result[field]) profile[field] = result[field];
  } catch (cause:any) {
    if (profile[field].trim() === text) fieldErrors[field] = cause.message || "姓名暂时无法转换，可以直接填写英文大写拼写。";
  } finally { formatting.value--; }
}

async function selectRegion(parts: string[]) {
  if (!Array.isArray(parts) || parts.length < 2) return;
  region.value = parts;
  profile.location = "";
  fieldErrors.location = "";
  const current = ++locationVersion;
  locationPending.value = !needsDistrict.value;
  if (!locationPending.value) return;
  try {
    const result = await formatUtrProfile({region:parts});
    if (current === locationVersion) profile.location = result.location || "";
  } catch (cause:any) {
    if (current === locationVersion) fieldErrors.location = cause.message || "城市暂时无法转换，请重新选择。";
  } finally {
    if (current === locationVersion) locationPending.value = false;
  }
}

async function loadOptions() {
  options.value = localizeUtrOptions(await utrOptions());
}
const codeSeconds = ref(0), resendSeconds = ref(0);
const codeNotice = ref("");
let codeDeadline = 0, resendDeadline = 0;
let timer: ReturnType<typeof setInterval> | undefined;
const registrationSteps = [
  { key:"signup", label:"账号" },
  { key:"code", label:"验证邮箱" },
  { key:"profile", label:"资料与问卷" },
];
const activeStepIndex = computed(() => registrationSteps.findIndex(item => item.key === step.value));
const maxBirthday = computed(() => {
  const today = new Date();
  today.setFullYear(today.getFullYear() - 18);
  return today.toISOString().slice(0, 10);
});
const statusText: Record<string,string> = {
  invalid:"验证失败：验证码有误，请重新输入。", expired:"验证失败：验证码已过期，请重发。",
  client_expired:"验证失败：请重新发送验证码。", tooSoon:"请在倒计时结束后重发。",
  dailyLimit:"UTR 已达到当日验证码发送上限。", locked:"验证暂时锁定，请稍后重试。",
  rate_limited:"UTR 操作过于频繁，请稍后重试。",
  outcome_unknown:"UTR 未确认这次操作。请先查看邮箱，再在当前页面重试。",
  verification_not_ready:"邮箱尚未验证，UTR 暂未开放发送验证码。请稍后点击「发送验证码」重试。",
  verification_wait_timeout:"UTR 官网网络异常，请稍后点击「发送验证码」重试。",
  official_step_required:"UTR 暂时未返回可继续的注册步骤，请稍后重试。",
  not_advanced:"UTR 尚未进入下一步，请稍后再次点击「完成注册并绑定」。",
};
function tick() {
  const left = (deadline:number) => Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
  codeSeconds.value = left(codeDeadline);
  resendSeconds.value = left(resendDeadline);
}
function applyClock(result:UtrProgress) {
  codeDeadline = Date.now() + (result.code_remaining_seconds || 0) * 1000;
  resendDeadline = Date.now() + (result.resend_in_seconds || 0) * 1000;
  tick();
}
function open(next:Step) {
  error.value = "";
  password.value = "";
  if (next === "choose" || next === "signup" || next === "login") accountConsent.value = false;
  step.value = next;
  uni.pageScrollTo({ scrollTop:0, duration:0 });
}
function finish() {
  const channel = (instance?.proxy as any)?.$scope?.getOpenerEventChannel?.();
  uni.navigateBack({ success: () => channel?.emit("utrBound") });
}
async function act(action:() => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try { await action(); }
  catch (cause:any) { error.value = cause?.message || "UTR 暂时无法处理，请重试"; }
  finally { busy.value = false; }
}
async function sendCode() {
  codeNotice.value = "正在等待 UTR 发送验证码…";
  let timeout: ReturnType<typeof setTimeout> | undefined;
  let result: UtrProgress;
  try {
    result = await Promise.race([
      utrCommand("registration/code"),
      new Promise<UtrProgress>(resolve => {
        timeout = setTimeout(() => resolve({ bound:false, outcome:"verification_wait_timeout" }), 10000);
      }),
    ]);
  } finally {
    clearTimeout(timeout);
    codeNotice.value = "";
  }
  applyClock(result);
  if (result.sent) code.value = "";
  if (result.verified) await advance(await utrRegistration());
  else if (result.sent || result.outcome === "alreadySent") codeNotice.value = "请查收 UTR 邮件并输入六位验证码。";
  else error.value = statusText[result.outcome || ""] || "UTR 尚未确认验证码已发送。";
}
function isEmailVerificationStep(result: UtrProgress) {
  return result.state === "email_verification_required" ||
    (result.state === "official_step_required" && result.next_step === "verify_email");
}
async function advance(result:UtrProgress, initial = step.value === "choose") {
  if (result.bound) { finish(); return; }
  if (result.state === "existing_account") {
    open("login");
    error.value = "这个邮箱已创建 UTR 账号。请登录绑定，继续完成球员档案。";
  } else if (isEmailVerificationStep(result)) {
    open("code");
    applyClock(result);
    if (result.resumed_existing) codeNotice.value = "可直接输入之前收到的验证码。";
    if (initial && !resendSeconds.value && !codeSeconds.value) await sendCode();
  } else if (result.state === "onboarding" || result.state === "input_required") {
    open("profile");
    needsPlayer.value = result.state === "input_required" || result.next_step === "create-player";
    if (!options.value) await loadOptions();
  } else {
    if (step.value === "signup" || step.value === "login") open("choose");
    error.value = statusText[result.state || ""] || statusText.official_step_required;
  }
}
function submitAccount() {
  if (!accountConsent.value) {
    error.value = "请先勾选同意 PlayNow 连接你的 UTR 账号。";
    return;
  }
  const signup = step.value === "signup";
  const address = email.value.trim();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(address) || address.length > (signup ? 50 : 100)) {
    error.value = "请输入有效的 UTR 邮箱地址。";
    return;
  }
  if (!password.value) {
    error.value = "请输入 UTR 密码。";
    return;
  }
  if (signup && passwordChecks.value.some(rule => !rule.met)) {
    error.value = "请按密码框下的要求设置密码。";
    return;
  }
  const body = { email:address, password:password.value, remember_login:true };
  password.value = "";
  return act(async () => {
    const result = await utrCommand(signup ? "registration" : "login", body).catch(cause => {
      const action = signup ? "注册" : "登录";
      throw new Error(`${action}失败：${cause?.message || "UTR 暂时无法处理，请稍后重试。"}`);
    });
    pending.value = !result.bound && result.state !== "existing_account";
    await advance(result, signup && !result.resumed_existing);
  });
}
function verify() {
  const value = code.value;
  return act(async () => {
    let result: UtrProgress | undefined;
    let verifyError = "";
    if (/^[0-9]{6}$/.test(value)) {
      try { result = await utrCommand("registration/verify", { code:value }); }
      catch (cause:any) { verifyError = cause?.message || "UTR 暂时无法验证，请稍后重试。"; }
    }

    const progress = await utrRegistration().catch(cause => {
      if (!result && !verifyError) throw cause;
      return undefined;
    });
    if (progress && (progress.bound || !isEmailVerificationStep(progress))) {
      code.value = "";
      codeNotice.value = "";
      await advance(progress);
      return;
    }

    const clock = progress || result;
    if (clock) applyClock(clock);
    if (result?.verified) {
      code.value = "";
      codeNotice.value = "UTR 已接受验证码。请再次点击「验证并继续」获取下一步。";
    } else if (result) {
      codeNotice.value = "";
      error.value = statusText[result.outcome || ""] || "UTR 尚未确认邮箱已验证。";
    } else {
      error.value = verifyError || "邮箱尚未验证，请输入邮件中的六位验证码。";
    }
  });
}
function submitProfile() {
  if (formatting.value || locationPending.value) return;
  if (![profile.first_name, profile.last_name].every(name => /^[A-Z]+(?:[ '\-][A-Z]+)*$/.test(name))) {
    error.value = "请检查并确认姓、名的英文大写拼写。";
    return;
  }
  if (needsPlayer.value && (!playerAction.value ||
      playerAction.value === "claim" && (!/^[1-9][0-9]{0,19}$/.test(playerId.value) || !claimConfirmed.value))) {
    error.value = "请选择创建档案，或核对并确认要认领的是本人档案。";
    return;
  }
  if (profile.phone && !/^1[0-9]{10}$/.test(profile.phone.trim())) {
    error.value = "请输入 11 位中国大陆手机号。";
    return;
  }
  if (!profile.first_name.trim() || !profile.last_name.trim() || !profile.location.trim() ||
      !profile.phone.trim() || !profile.birthday || !profile.gender ||
      !survey.frequency || !survey.matches_count ||
      !survey.levels.length || survey.age_started === null) {
    error.value = "请填完个人资料和网球问卷。";
    return;
  }
  return act(async () => {
    const result = await utrCommand("registration/complete", {
      profile:{...profile, region:region.value}, survey:{...survey},
      player_action:playerAction.value, player_id:playerAction.value === "claim" ? playerId.value : null,
    });
    await advance(result);
  });
}
function selectOption(field:"frequency" | "matches_count", index:number) {
  const entries = field === "frequency" ? options.value?.frequencyTypes : options.value?.matchTypes;
  survey[field] = entries?.[index - 1]?.id || 0;
}
onLoad(() => {
  if (!session.requireLogin("/pages/common/utr-connect")) return;
  void act(async () => {
    const state = await utrStatus();
    enabled.value = state.enabled;
    pending.value = state.signup_pending;
    bound.value = state.bound;
  });
});
onShow(() => { tick(); timer = setInterval(tick, 300); });
function stop() { clearInterval(timer); password.value = ""; }
onHide(stop);
onUnload(stop);
</script>

<template>
  <AppShell back title="UTR账号注册">
    <view class="content creation-form">
      <view v-if="activeStepIndex >= 0" class="registration-progress" aria-label="UTR 账号注册进度">
        <view
          v-for="(item, index) in registrationSteps"
          :key="item.key"
          class="registration-step"
          :class="{'is-current': index === activeStepIndex, 'is-complete': index < activeStepIndex}"
          :aria-label="item.label + (index === activeStepIndex ? '，当前步骤' : index < activeStepIndex ? '，已完成' : '，待完成')"
        >
          <view class="step-marker" aria-hidden="true">
            <view v-if="index < activeStepIndex" class="step-check" />
            <text v-else>{{index + 1}}</text>
          </view>
          <text class="step-label">{{item.label}}</text>
        </view>
      </view>
      <view v-if="step==='choose'" class="creation-section flow">
        <text v-if="!enabled" class="muted">UTR 接入暂未开放</text>
        <template v-else>
          <wd-button block @click="open('login')">{{bound ? '重新登录已绑定的 UTR 账号' : '已有账号，登录绑定'}}</wd-button>
          <wd-button v-if="!bound && !pending" block variant="plain" @click="open('signup')">没有账号，注册 UTR</wd-button>
          <wd-button v-if="pending" block variant="plain" :loading="busy" @click="act(async () => advance(await utrRegistration()))">继续上次注册</wd-button>
        </template>
      </view>
      <view v-if="step==='login' || step==='signup'" class="creation-section flow">
        <view class="field-label">UTR 邮箱</view><wd-input v-model="email" placeholder="请输入邮箱" :maxlength="step==='signup' ? 50 : 100" />
        <view class="field-label">UTR 密码</view><wd-input v-model="password" show-password placeholder="请输入密码" :maxlength="100" />
        <template v-if="step==='signup'">
          <view class="password-rules" aria-label="密码要求">
            <text v-for="rule in passwordChecks" :key="rule.label" :class="{ 'password-rule-met': rule.met }">{{ rule.met ? '✓ ' : '○ ' }}{{ rule.label }}</text>
            <text class="password-rule-note">特殊符号可选</text>
          </view>
        </template>
        <view class="utr-account-consent">
          <wd-checkbox v-model="accountConsent" :disabled="busy">同意 PlayNow 连接我的 UTR 账号</wd-checkbox>
          <text class="utr-consent-scope">读取 UTR Rating、查看球员档案并同步 UTR 比赛战绩。</text>
          <text class="utr-consent-scope">加密保存 UTR 邮箱和密码，用于会话失效后的自动重新登录。</text>
          <text class="utr-consent-scope">报名 UTR 认证赛后，授权 PlayNow 提交比分并代为确认赛果。</text>
        </view>
        <view v-if="error" class="utr-error account-error" role="alert">{{error}}</view>
        <wd-button block :loading="busy" :disabled="!accountConsent" @click="submitAccount">{{step==='signup' ? '注册并发送验证码' : '登录并绑定'}}</wd-button>
        <wd-button block variant="text" @click="open('choose')">返回账号选项</wd-button>
      </view>
      <view v-if="step==='code'" class="creation-section flow">
        <view class="creation-heading">输入六位验证码</view>
        <text class="muted">{{email ? '请查看 ' + email + ' 的收件箱' : '请查看注册邮箱的收件箱'}}</text>
        <wd-input v-model="code" type="number" :maxlength="6" placeholder="六位验证码" />
        <wd-button size="small" variant="text" :disabled="resendSeconds>0" :loading="busy" @click="act(sendCode)">{{resendSeconds ? resendSeconds + ' 秒后重发' : '发送验证码'}}</wd-button>
        <text v-if="codeNotice" class="muted small">{{codeNotice}}</text>
        <wd-button block :loading="busy" @click="verify">验证并继续</wd-button>
      </view>
      <template v-if="step==='profile'">
        <view class="creation-section">
          <view class="creation-heading">个人资料</view>
          <view class="form-two">
            <view><view class="field-label">姓</view><wd-input v-model="profile.last_name" :maxlength="50" placeholder="例如 欧阳" @blur="formatName('last_name')" /></view>
            <view><view class="field-label">名</view><wd-input v-model="profile.first_name" :maxlength="50" placeholder="例如 小明" @blur="formatName('first_name')" /></view>
          </view>
          <view class="muted small name-hint">支持输入中文，离开输入框后转为大写拼音。请核对拼写，多音字可直接修改。</view>
          <view v-if="fieldErrors.last_name || fieldErrors.first_name" class="utr-error" role="alert">{{fieldErrors.last_name || fieldErrors.first_name}}</view>
          <view class="field-label">出生日期（18 周岁及以上）</view><picker mode="date" :end="maxBirthday" :value="profile.birthday" @change="profile.birthday=String($event.detail.value)"><view class="picker-field">{{profile.birthday || '选择出生日期'}}</view></picker>
          <text class="muted small">未满 18 周岁可在 UTR 官网完成建档后回来登录绑定。</text>
          <view class="field-label">性别</view><picker :range="['女','男']" @change="profile.gender=['F','M'][Number($event.detail.value)]"><view class="picker-field">{{profile.gender === 'F' ? '女' : profile.gender === 'M' ? '男' : '请选择'}}</view></picker>
          <view class="field-label">所在省市</view>
          <picker mode="region" :level="needsDistrict ? 'region' : 'city'" :value="region" @change="selectRegion($event.detail.value)">
            <view class="picker-field">{{needsDistrict ? '请选择具体城市或县' : regionLabel || '选择省份和城市'}}</view>
          </picker>
          <view v-if="locationPending || profile.location" class="muted small name-hint">
            {{ locationPending ? '正在转换城市名称…' : '提交给 UTR 的城市名称 · ' + profile.location }}
          </view>
          <view v-if="fieldErrors.location" class="utr-error" role="alert">{{fieldErrors.location}}</view>
          <view class="field-label">手机号</view>
          <view class="phone-field"><text class="phone-prefix">+86</text><wd-input v-model="profile.phone" type="number" :maxlength="11" placeholder="请输入 11 位手机号" /></view>
        </view>
        <view class="creation-section">
          <view class="creation-heading">网球自评问卷</view>
          <view class="field-label">几岁开始打网球？</view>
          <picker :range="ageOptions" :value="survey.age_started === null ? 0 : survey.age_started - 1" @change="survey.age_started=Number($event.detail.value) ? Number($event.detail.value) + 1 : null">
            <view class="picker-field">{{survey.age_started === null ? '请选择' : survey.age_started + ' 岁'}}</view>
          </picker>
          <template v-if="options">
            <view class="field-label">打球频率</view><picker :range="['请选择', ...options.frequencyTypes.map(x=>x.label)]" :value="options.frequencyTypes.findIndex(x=>x.id===survey.frequency) + 1" @change="selectOption('frequency', Number($event.detail.value))"><view class="picker-field">{{options.frequencyTypes.find(x=>x.id===survey.frequency)?.label || '请选择'}}</view></picker>
            <view class="field-label">迄今打过多少场至少两盘的比赛？（含练习赛）</view><picker :range="['请选择', ...options.matchTypes.map(x=>x.label)]" :value="options.matchTypes.findIndex(x=>x.id===survey.matches_count) + 1" @change="selectOption('matches_count', Number($event.detail.value))"><view class="picker-field">{{options.matchTypes.find(x=>x.id===survey.matches_count)?.label || '请选择'}}</view></picker>
            <view class="field-label">打过哪些类型或水平的网球？（可多选）</view>
            <checkbox-group @change="survey.levels=$event.detail.value">
              <label v-for="level in options.levelTypes" :key="level.id" class="choice"><checkbox :value="String(level.id)" :checked="survey.levels.includes(String(level.id))" color="#147553" /><text>{{level.label}}</text></label>
            </checkbox-group>
          </template>
          <wd-button v-else size="small" :loading="busy" @click="act(loadOptions)">重新获取 UTR 问卷</wd-button>
        </view>
        <view v-if="needsPlayer" class="creation-section">
          <view class="creation-heading">选择 UTR 球员档案</view>
          <radio-group @change="playerAction=$event.detail.value === 'claim' ? 'claim' : 'create'">
            <label class="choice"><radio value="create" color="#147553" />创建新的球员档案</label>
            <label class="choice"><radio value="claim" color="#147553" />认领已有的本人档案</label>
          </radio-group>
          <template v-if="playerAction==='claim'">
            <view class="field-label">UTR 球员档案 ID</view><wd-input v-model="playerId" type="number" :maxlength="20" />
            <view class="switch-row consent"><text>我已核对 UTR 球员档案，确认属于本人</text><wd-switch v-model="claimConfirmed" /></view>
          </template>
        </view>
        <wd-button block :disabled="!options || formatting > 0 || locationPending" :loading="busy" @click="submitProfile">完成注册并绑定</wd-button>
      </template>
      <view v-if="step!=='login' && step!=='signup' && error" class="utr-error" role="alert">{{error}}</view>
    </view>
  </AppShell>
</template>
<style scoped lang="scss">
@use "../../styles/creation-form.scss";

.utr-account-consent {
  padding: 10px 12px 12px;
  border: 1px solid var(--playnow-card-border);
  border-radius: var(--playnow-field-radius);
  background: var(--playnow-bg);
}
.utr-consent-scope {
  display: block;
  margin-left: 26px;
  color: var(--playnow-muted);
  font-size: 13px;
  line-height: 20px;
}
.flow{display:flex;flex-direction:column;gap:10px}
.flow .field-label{margin:0}

.registration-progress {
  display:grid;
  grid-template-columns:repeat(3,minmax(0,1fr));
  margin-bottom:16px;
  padding:16px 8px 14px;
  border:1px solid var(--playnow-card-border);
  border-radius:var(--playnow-card-radius);
  background:var(--playnow-surface);
}

.registration-step {
  position:relative;
  display:flex;
  flex-direction:column;
  align-items:center;
  gap:8px;
  min-width:0;
  color:var(--playnow-muted);
  text-align:center;
}

.registration-step:not(:last-child)::after {
  position:absolute;
  top:15px;
  left:calc(50% + 24px);
  width:calc(100% - 48px);
  height:2px;
  border-radius:2px;
  background:var(--playnow-card-border);
  content:"";
}

.registration-step.is-complete:not(:last-child)::after {
  background:var(--playnow-brand);
}

.step-marker {
  display:flex;
  box-sizing:border-box;
  align-items:center;
  justify-content:center;
  width:32px;
  height:32px;
  border:1px solid var(--playnow-card-border);
  border-radius:50%;
  background:var(--playnow-bg);
  font-size:13px;
  font-weight:650;
}

.step-label {
  padding:0 2px;
  font-size:13px;
  line-height:18px;
}

.is-complete .step-marker {
  border-color:var(--playnow-brand-soft);
  background:var(--playnow-brand-soft);
  color:var(--playnow-brand);
}

.step-check {
  width:12px;
  height:7px;
  box-sizing:border-box;
  transform:translateY(-1px) rotate(-45deg);
  border:solid currentColor;
  border-width:0 0 2px 2px;
}

.is-current .step-marker {
  border-color:var(--playnow-brand);
  background:var(--playnow-brand);
  box-shadow:0 0 0 4px var(--playnow-brand-soft);
  color:white;
}

.is-current .step-label {
  color:var(--playnow-brand);
  font-weight:650;
}
.consent,.choice{gap:12px;align-items:center}
.choice{display:flex;min-height:44px}
.name-hint{margin-top:6px}
.utr-error{margin:12px 0;color:#a52b2b}
.account-error{margin:0}
.phone-field{display:flex;align-items:center;gap:12px}
.phone-prefix{flex:none;color:var(--playnow-muted);font-size:14px}
.phone-field :deep(.wd-input){flex:1;min-width:0}
.password-rules{display:flex;flex-wrap:wrap;gap:4px 12px;color:var(--playnow-muted);font-size:12px;line-height:18px}
.password-rule-met{color:var(--playnow-brand)}
.password-rule-note{flex-basis:100%}
</style>
