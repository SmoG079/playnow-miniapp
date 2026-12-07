import { request } from "./api";
export type TournamentFormat = "knockout" | "round_robin" | "groups_knockout" | "gold_silver";
export type Discipline = "singles" | "doubles" | "mixed";
export interface TournamentConfig {
  format: TournamentFormat;
  discipline: Discipline;
  pairing: "random" | "fixed" | null;
  group_count: number;
  courts: string[];
  match_minutes: number;
  third_place: boolean;
  overall_final?: boolean;
  allow_draw: boolean;
  max_parallel: number | null;
  qualifiers_per_group: number;
  approval_required: boolean;
  checkin_required?: boolean;
  waitlist_enabled: boolean;
  ungrouped_display: boolean;
}
export const formatNames = {
  knockout: "淘汰赛",
  round_robin: "循环赛",
  groups_knockout: "循环接淘汰",
  gold_silver: "金银组淘汰赛",
};
export const formatDescriptions: Record<TournamentFormat, string> = {
  knockout: "每轮胜者晋级，直到决出冠军。",
  round_robin: "同组队伍循环交手，按成绩排名。",
  groups_knockout: "先打小组循环赛，各组排名靠前的队伍进入淘汰赛。",
  gold_silver: "首轮胜者进金组，败者进银组。轮空队伍进入金组，两组各自进行淘汰赛。",
};
const goldSilverGroupNames = ["首轮", "金组", "银组", "总决赛"];
export function tournamentGroupName(group: number, goldSilver = false): string {
  return (goldSilver ? goldSilverGroupNames[group - 1] : undefined) ?? `第 ${group} 组`;
}
export function goldSilverMatchCount(teams: number, thirdPlace = false, overallFinal = false): number | null {
  if (!Number.isInteger(teams) || teams < 2) return null;
  const silver = Math.floor(teams / 2);
  const gold = teams - silver;
  const bronze = thirdPlace ? Number(gold >= 4) + Number(silver >= 4) : 0;
  return silver + teams - 2 + bronze + Number(overallFinal);
}
export const disciplineNames = {
  singles: "单打",
  doubles: "双打",
  mixed: "混双",
};
export function defaultConfig(): TournamentConfig {
  return {
    format: "knockout",
    discipline: "singles",
    pairing: null,
    group_count: 1,
    courts: ["1号场地"],
    match_minutes: 30,
    third_place: false,
    allow_draw: false,
    max_parallel: null,
    qualifiers_per_group: 2,
    approval_required: false,
    checkin_required: false,
    waitlist_enabled: false,
    ungrouped_display: false,
  };
}
export interface Team {
  id: number;
  name: string;
  group_no: number;
  user_ids?: string[];
  origin_group?: number;
}
export interface Match {
  utr_sync?: { status: string; confirmed?: number; players?: number; draft_token?: string } | null;
  id?: number;
  key: string;
  group_no: number;
  round_no: number;
  position: number;
  kind: string;
  team_a_id?: number | null;
  team_b_id?: number | null;
  source_a?: string | null;
  source_b?: string | null;
  source_outcome?: string;
  winner_id?: number | null;
  status: string;
  score?: string;
  is_draw?: boolean;
  walkover?: boolean;
  court?: string;
  scheduled_at?: string;
  scheduled_end?: string;
}
export interface Registration {
  checked_in_at?: string | null;
  user_ntrp_level?: number | null;
  /** Registered player's public identifier for activity notifications. */
  user_public_id?: string;
  /** Only returned to the organiser, club admin or platform admin. */
  user_phone?: string | null;
  entry_team_id?: number | null;
  entry_seat?: number | null;
  requested_group?: number;
  id: number;
  user_id: string;
  user_nickname?: string;
  user_avatar?: string;
  status: string;
  admission?: string;
  approval?: string;
  payment?: string;
  gender?: string;
  partner_user_id?: string;
  invite_token?: string;
  review_reason?: string;
  seat_expires_at?: string;
  refund_status?: string;
}
export interface Tournament {
  utr_certified?: boolean;
  checkin_open?: boolean;
  checkin_required?: boolean;
  can_draw_early?: boolean;
  unchecked_count?: number;
  registration_count?: number;
  organizer_nickname?: string | null;
  organizer_avatar?: string | null;
  club_avatar?: string | null;
  /** Organizer's public identifier. */
  organizer_public_id?: string | null;
  /** Only returned to signed-in viewers. */
  organizer_phone?: string | null;
  organizer_user_id?: string | null;
  club_city?: string | null;
  club_logo?: string | null;
  entry_teams: EntryTeam[];
  phase?: string;
  level_required?: string | null;
  participants: Registration[];
  venue_id?: number | null;
  city?: string | null;
  latitude?: number | null;
  longitude?: number | null;
  id: number;
  club_id: number | null;
  club_name: string;
  title: string;
  description: string;
  description_template?: string;
  start_time: string;
  end_time: string;
  entry_fee: number;
  payment_method?: import("../domain/activity-payment").PaymentMethod;
  status: string;
  address: string;
  location_name: string;
  images: string[];
  contact_name: string;
  contact_phone: string;
  prizes: import("../domain/prizes").Prize[];
  auto_title: boolean;
  cover_image?: string;
  max_participants: number;
  current_participants: number;
  config: TournamentConfig | null;
  registration_deadline: string;
  registration_closed?: boolean;
  cancellation_deadline: string;
  roster_frozen: boolean;
  draw_version: number;
  published_version: number;
  draw_stage?: string;
  draw_published: boolean;
  can_manage: boolean;
  draw_block_reason: string;
  draw_locked_until?: string | null;
  can_adjust_draw?: boolean;
  draw_positions?: {group_no:number;position:number;team_id:number|null}[];
  can_review?: boolean;
  can_register: boolean;
  bracket_preview?: { teams: Team[]; matches: Match[] };
  my_draw?: { team_id: number; group_no: number; half: string; matches: Match[] } | null;
  participant_preview?: {
    my_draw?: { team_id: number; group_no: number; half: string; matches: Match[] } | null;
    teams: Team[];
    matches: Match[];
    note: string;
  } | null;
  prepay_enabled: boolean;
  registration_groups?: {
    group_no: number;
    capacity: number;
    reserved: number;
  }[];
  registrations: Registration[];
  my_registration?: Registration | null;
  teams: Team[];
  matches: Match[];
  rankings: {
    team_id: number;
    group_no: number;
    rank: number | null;
    points?: number;
    tie_unresolved: boolean;
  }[];
  overall_rankings?: Tournament["rankings"];
  overall_champion_id?: number | null;
  history: {
    version: number;
    stage: string;
    published: boolean;
    reason?: string;
  }[];
}
export interface EntryTeam {
  id: number;
  group_no: number;
  position: number;
  seats: { seat: number; occupied: boolean; gender: "male" | "female" | null;
    participant: { user_id: string; user_nickname?: string; user_avatar?: string; confirmed: boolean } | null }[];
}
export function utcInput(value: string): string {
  return /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : value + "Z";
}
export function localTime(value?: string): string {
  if (!value) return "待排场";
  const d = new Date(utcInput(value));
  // Explicit business timezone; avoid host/device timezone assumptions.
  const shanghai = new Date(d.getTime() + 8 * 3600000);
  return shanghai.toISOString().slice(0, 16).replace("T", " ");
}
export function teamName(
  teams: Team[],
  id?: number | null,
  regs: Registration[] = [],
): string {
  if (!id) return "待定";
  const t = teams.find((t) => t.id === id);
  return (
    t?.user_ids
      ?.map(
        (u) => regs.find((r) => r.user_id === u)?.user_nickname || "未设置昵称",
      )
      .join(" / ") ||
    t?.name ||
    "待定"
  );
}
export function validateConfig(
  c: TournamentConfig,
  people: number,
): string | undefined {
  if (!Number.isInteger(people) || people < 2 || people > 128)
    return "人数须为 2–128 的整数";
  if (c.format === "gold_silver" && c.group_count !== 1)
    return "金银组按首轮结果生成，无需预先分组";
  if (c.discipline !== "singles" && people % 2) return "双打人数必须为偶数";
  const teams = people / (c.discipline === "singles" ? 1 : 2);
  if (
    !Number.isInteger(c.group_count) ||
    c.group_count < 1 ||
    c.group_count > 16 ||
    teams / c.group_count < 2
  )
    return "每组至少需要两队";
  if (
    !c.courts.length ||
    c.courts.some((x) => !x.trim()) ||
    new Set(c.courts).size !== c.courts.length
  )
    return "场地名称不能为空或重复";
  if (
    c.format === "groups_knockout" &&
    (c.group_count < 2 ||
      c.qualifiers_per_group > Math.floor(teams / c.group_count))
  )
    return "请检查分组和晋级人数";
}
export function getTournament(id: number) {
  return request<Tournament>(`/tournaments/${id}`);
}
export function saveTournament(data: { prizes: import("../domain/prizes").Prize[]; [key: string]: unknown }, id = 0) {
  return request<Tournament>(id ? `/tournaments/${id}` : "/tournaments", { method: id ? "PUT" : "POST", data });
}
export function command<T = any>(
  id: number,
  path: string,
  data?: unknown,
  method: "POST" | "PUT" = "POST",
) {
  return request<T>(`/tournaments/${id}/${path}`, { method, data });
}
