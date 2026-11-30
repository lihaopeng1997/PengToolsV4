export interface DailyWeekItem {
  date: string
  md?: string | null
  label: string
  short: string
  done: boolean
  is_today?: boolean | null
  state: 'done' | 'today' | 'missed' | 'upcoming' | string
  count?: number | null
  summary?: string | null
}

export interface DashboardStats {
  req_open?: number | null
  req_trend?: string | null
  daily_done?: number | null
  daily_total?: number | null
  daily_note?: string | null
  daily_missed?: number | null
  daily_today_done?: boolean | null
  daily_today_count?: number | null
  daily_today_summary?: string | null
  daily_today_date?: string | null
  daily_pending?: boolean | null
  daily_week?: DailyWeekItem[] | null
  monthly_release_total?: number | null
  monthly_release_done?: number | null
  completed_total?: number | null
  display_monthly_release_total?: number | null
  display_monthly_release_done?: number | null
  real_monthly_release_total?: number | null
  real_monthly_release_done?: number | null
  is_demo?: boolean | null
}

export interface DashboardRelease {
  version?: string | null
  total?: number | null
  done?: number | null
  percent?: number | null
  days_left?: number | null
  date_text?: string | null
  countdown_state?: 'future' | 'today' | 'overdue' | 'unset' | string | null
  target_date?: string | null
  is_demo?: boolean | null
}

export interface MonthlyReleaseTask {
  id?: string | null
  code?: string | null
  title?: string | null
  system?: string | null
  status?: string | null
  test_points?: string | null
  actual_release_date?: string | null
  actual_online_date?: string | null
  done?: boolean | null
  nav?: number | null
  is_demo?: boolean | null
}

export interface DashboardRecentItem {
  id?: string | null
  code?: string | null
  title?: string | null
  system?: string | null
  actual_release_date?: string | null
  actual_online_date?: string | null
  test_points?: string | null
  status?: 'run' | 'rev' | 'ok' | string | null
  status_label?: string | null
  color?: string | null
  done?: boolean | null
  nav?: number | null
  is_demo?: boolean | null
}

export interface DashboardChecklistItem {
  t: string
  color?: string | null
  mini?: string | null
}

export interface DashboardToolItem {
  i: number
  zh: string
  ds?: string | null
  icon: string
  grad?: string | null
}

export interface DashboardProgressStage {
  key: string
  label: string
  count: number
}

export interface DashboardProgressItem {
  id?: string | null
  code?: string | null
  title?: string | null
  system?: string | null
  kind?: string | null
  status?: string | null
  group?: string | null
  stage?: number | null
  test_points?: string | null
  next_action?: string | null
  updated_at?: string | null
  is_demo?: boolean | null
}

export interface DashboardBoardItem {
  id: string
  code?: string | null
  title?: string | null
  system?: string | null
  status?: string | null
  group: string
  priority?: string | null
  tp_done?: number | null
  tp_total?: number | null
  actual_release_date?: string | null
  online_month?: string | null
  is_current_month?: boolean | null
  next_action?: string | null
  updated_at?: string | null
  is_demo?: boolean | null
}

export interface DashboardProgress {
  stages?: DashboardProgressStage[] | null
  paused?: number | null
  active_total?: number | null
  active?: DashboardProgressItem[] | null
  board?: DashboardBoardItem[] | null
  online_month?: number | null
  current_month?: string | null
}

export interface DashboardBriefingFocusItem {
  id: string
  title: string
  reason_tag: string
  reason_tone?: 'danger' | 'warn' | 'info' | 'primary' | string
}

export interface DashboardBriefingSnapshot {
  enabled?: boolean
  time?: string
  weekdays_only?: boolean
  ai_enabled?: boolean
  headline?: string
  local_summary?: string
  local_bullets?: string[]
  month_total?: number
  month_done?: number
  month_open?: number
  month_percent?: number
  active_total?: number
  overdue_count?: number
  imminent_count?: number
  tp_incomplete_count?: number
  risk_count?: number
  ai_text?: string
  ai_model?: string
  ai_time?: string
  top_focus?: DashboardBriefingFocusItem[]
}

export interface TestPoint {
  id: string
  text: string
  done: boolean
}

export interface RequirementDetail {
  id: string
  code: string
  title: string
  status: string
  group: string
  group_label: string
  stage: number
  priority: string
  category: string
  kind: string
  systems: string[]
  system: string
  actual_release_date: string
  test_points: TestPoint[]
  tp_done: number
  tp_total: number
  next_action: string
  has_local_dir: boolean
  svn_url: string
  updated_at: string
  description: string
}

/** 看板/光谱共用的阶段定义（高对比鲜明语义色，与 Prism 晴空紫主色调和谐区分）。 */
export const STAGE_DEFS = [
  { key: 'analysis', label: '分析', color: '#2563EB', bg: '#DBEAFE' },
  { key: 'develop', label: '开发', color: '#6C58D9', bg: '#EDE9FE' },
  { key: 'testing', label: '测试', color: '#D97706', bg: '#FEF3C7' },
  { key: 'release', label: '待上线', color: '#0891B2', bg: '#CFFAFE' },
  { key: 'online', label: '本月上线', color: '#059669', bg: '#D1FAE5' },
] as const

export type StageKey = typeof STAGE_DEFS[number]['key']

export interface MonthlyWorkLogItem {
  text: string
  field: 'completed' | 'notes' | 'issues' | 'tomorrow' | string
  tag?: string | null
  index: number
}

export interface MonthlyWorkLog {
  date: string
  count: number
  summary: string
  lines: string[]
  items?: MonthlyWorkLogItem[] | null
  issues?: string | null
  tomorrow?: string | null
}

export interface DashboardSummary {
  username?: string | null
  greeting?: string | null
  date_line?: string | null
  is_demo?: boolean | null
  stats?: DashboardStats | null
  release?: DashboardRelease | null
  recent?: DashboardRecentItem[] | null
  checklist?: DashboardChecklistItem[] | null
  tools?: DashboardToolItem[] | null
  monthly_release_tasks?: MonthlyReleaseTask[] | null
  monthly_logs?: MonthlyWorkLog[] | null
  progress?: DashboardProgress | null
  briefing?: DashboardBriefingSnapshot | null
}
