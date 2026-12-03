import { sessionContext } from "./session-context";
import { saveActivityDraft, readActivityDraft, clearActivityDraft } from "./activity-draft";
export const TOURNAMENT_DRAFT_KEY = "tournament_draft_cache";
export function saveTournamentDraft(owner: string, editId: number, value: any) {
  return saveActivityDraft("tournament", owner, editId, { ...value, titleDefaultApplied: true });
}

function restoreTitleDefault(value: any, editId: number) {
  if (editId || value?.titleDefaultApplied || !value?.form) return value;
  const hasTitle = typeof value.form.title === "string" && !!value.form.title.trim();
  if (hasTitle && typeof value.form.auto_title === "boolean") return value;
  return { ...value, form: { ...value.form, auto_title: !hasTitle } };
}

export function readTournamentDraft(owner: string, editId: number): any | null {
  const current = readActivityDraft("tournament", owner, editId);
  if (current) return restoreTitleDefault(current, editId);
  const cached = uni.getStorageSync(TOURNAMENT_DRAFT_KEY);
  if (!cached || cached.owner !== owner || cached.editId !== editId || cached.context !== sessionContext() || cached.expires <= Date.now()) return null;
  const value = restoreTitleDefault(cached.value, editId);
  if (saveTournamentDraft(owner, editId, value)) uni.removeStorageSync(TOURNAMENT_DRAFT_KEY);
  return value;
}
export function clearTournamentDraft(owner: string, editId: number) {
  clearActivityDraft("tournament", owner, editId);
  const cached = uni.getStorageSync(TOURNAMENT_DRAFT_KEY);
  if (cached?.owner === owner && cached.editId === editId && cached.context === sessionContext()) uni.removeStorageSync(TOURNAMENT_DRAFT_KEY);
}
