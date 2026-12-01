import { localTime, type Tournament } from "../services/tournaments";
export function drawBlockReason(t: Tournament | null): string {
  if (t?.draw_locked_until) return `自助取消及退款截止后可抽签（${localTime(t.draw_locked_until)}）`;
  if (t?.unchecked_count) return `还有${t.unchecked_count}位参赛者未签到`;
  return !t?.config || t.draw_stage === "knockout" ? "" : t.draw_block_reason;
}
