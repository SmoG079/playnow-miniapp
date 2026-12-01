import { request } from "./api";

export interface UtrAccount {
  enabled: boolean;
  bound: boolean;
  session_ready: boolean;
  player_id: string | null;
  signup_pending: boolean;
}
export interface UtrProgress {
  state?: string;
  next_step?: string | null;
  outcome?: string;
  verified?: boolean;
  sent?: boolean;
  bound: boolean;
  player_id?: string;
  resumed_existing?: boolean;
  code_remaining_seconds?: number;
  resend_in_seconds?: number;
  retry_after_seconds?: number | null;
}
export interface UtrOption { id: number; label: string; value?: string }
export interface UtrOptions {
  frequencyTypes: UtrOption[];
  matchTypes: UtrOption[];
  levelTypes: UtrOption[];
}

export const utrStatus = () => request<UtrAccount>("/utr/status", { preservePage: true });
export const utrRegistration = () => request<UtrProgress>("/utr/registration", { preservePage: true });
export const utrOptions = () => request<UtrOptions>("/utr/registration/options", { preservePage: true });
export const utrCommand = (path: string, data?: object) =>
  request<UtrProgress>("/utr/" + path, { method: "POST", data, preservePage: true });

export function utrRegistrationPasswordChecks(password: string) {
  return [
    { label: "8–100 个字符", met: password.length >= 8 && password.length <= 100 && !/[\r\n\u2028\u2029]/.test(password) },
    { label: "至少一个大写字母", met: /[A-Z]/.test(password) },
    { label: "至少一个小写字母", met: /[a-z]/.test(password) },
    { label: "至少一个数字", met: /[0-9]/.test(password) },
  ];
}

export function formatUtrProfile(values: { first_name?: string; last_name?: string; region?: string[] }) {
  return request<{ first_name?: string; last_name?: string; location?: string }>("/utr/registration/format", {
    method: "POST", data: values, preservePage: true,
  });
}

const surveyLabels: Record<keyof UtrOptions, Record<string, string>> = {
  frequencyTypes: {
    never: "目前不打，但想开始打网球", year: "每年几次", month: "每月几次",
    week: "每周几次", day: "大多数日子都打",
  },
  matchTypes: { none: "不打比赛", low: "1–5 场", medium: "6–25 场", high: "26 场及以上" },
  levelTypes: {
    dont_play: "目前不打，但想开始打网球", social: "社交或休闲网球（与朋友约球等）",
    club_team: "俱乐部组织的联赛", adult_tournaments: "成人锦标赛",
    adult_leagues: "成人联赛（赛季联赛、灵活赛程联赛等）", junior_tournament: "青少年锦标赛",
    high_school: "高中网球", other_college: "大学网球 · 其他", naia: "大学网球 · NAIA",
    d3_college: "大学网球 · D3", d2_college: "大学网球 · D2", d1_college: "大学网球 · D1",
    pro: "职业网球（ATP／WTA／PTT／ITF）",
  },
};

export function localizeUtrOptions(options: UtrOptions): UtrOptions {
  const localize = (key: keyof UtrOptions) =>
    options[key].map(option => ({ ...option, label: surveyLabels[key][option.value || ""] || option.label }));
  return { frequencyTypes: localize("frequencyTypes"), matchTypes: localize("matchTypes"), levelTypes: localize("levelTypes") };
}
