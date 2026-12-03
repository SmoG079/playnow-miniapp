import { request } from "./api";
export interface UtrStats {
  rating: number | null;
  matches_played: number | null;
  wins: number | null;
  losses: number | null;
  world_rank: number | null;
  age_group: string | null;
}
export interface UtrRecord extends UtrStats {
  rating_range?: string | null;
  refresh_deferred?: boolean | null;
  utr_synced_at?: string | null;
  nickname: string | null;
  avatar_url: string | null;
  ntrp_level: number | null;
}
export interface UtrMatch {
  id: number;
  tournament_id: number;
  tournament_title: string;
  played_at: string;
  opponents: string[];
  score: string | null;
  outcome: "win" | "loss" | "draw";
  walkover: boolean;
  utr_result_id?: string | null;
}
export const UTR_SOURCE_NOTE = "所有数据（包括世界排名）均来自 UTR 官网。世界排名仅代表所在年龄段在 UTR 系统中按积分排序产生的世界排名，不能严格代表真实水平差异。";

function miniProgramEnvironment() {
  try {
    return uni.getAccountInfoSync?.()?.miniProgram?.envVersion;
  } catch {
    return undefined;
  }
}

export function canAccessUtrRecord(role?: string) {
  const env = miniProgramEnvironment();
  return role === "platform_admin" || (!!role && (env === "trial" || env === "release"));
}

function utrRecordPath(refresh = false) {
  return `/users/me/utr-record${refresh ? "/refresh" : ""}${miniProgramEnvironment() === "trial" ? "?mini_program_env=trial" : ""}`;
}

export function getMyUtrMatches(page: number) {
  const trial = miniProgramEnvironment() === "trial" ? "&mini_program_env=trial" : "";
  return request<{ items: UtrMatch[]; total: number; player_name: string | null }>(
    `/users/me/utr-record/matches?page=${page}${trial}`,
  );
}

export function getMyUtrRecord() {
  return request<UtrRecord>(utrRecordPath());
}
export function refreshMyUtrRecord() {
  return request<UtrRecord>(utrRecordPath(true), {method:"POST", preservePage:true});
}
/** Null means unsynced; an actual zero is preserved. No rating or rank is inferred. */
export function utrValue(value: number | string | null | undefined, precision?: number): string {
  if (value === null || value === undefined || value === "") return "—";
  const number = Number(value);
  if (!Number.isFinite(number) || number < 0) return "—";
  return precision === undefined ? String(number) : number.toFixed(precision);
}
export function utrRank(value: number | null | undefined): string {
  const text = utrValue(value);
  return text === "—" ? text : text.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}
