import type { ReviewReport } from "./evaluation"
import { fetchJson, postJson, putJson } from "./http"

export type ReviewEngine = "builtin" | "claude_code"

export interface ClaudeSettingsValues {
  engine: ReviewEngine
  account: string
  review_model: string
  verify_model: string
  effort: string
  report_small: boolean
  review_max_turns: number
  timeout_seconds: number
  polling_enabled: boolean
  polling_interval_seconds: number
  local_only: boolean
}

export type ClaudeSettingKey = keyof ClaudeSettingsValues

export interface ClaudeSettingsResponse {
  stored: {
    [K in ClaudeSettingKey]: ClaudeSettingsValues[K] | null
  }
  defaults: ClaudeSettingsValues
  effective: ClaudeSettingsValues
  source: Record<ClaudeSettingKey, "dashboard" | "config">
  facts: {
    auth_mode: "subscription" | "api_key"
    runner: "remote" | "local"
    concurrency: number
    model_aliases: string[]
    effort_values: string[]
    legal_url: string
    llm_backend: string
    github_app: boolean
  }
}

export interface ClaudeStatus {
  installed: boolean
  version: string
  logged_in: boolean
  auth_method: string
  auth_mode: "subscription" | "api_key"
  runner: "remote" | "local"
  error: string
  in_use: boolean
  pause: { until: number; message: string } | null
}

export interface PollingStatus {
  enabled: boolean
  interval_seconds: number
  last_round_at: number | null
  last_duration_seconds: number | null
  last_error: string
  repos_watched: number
  rate_limited_until: number | null
}

export interface RepoReviewEngine {
  engine: "" | ReviewEngine
  effective: ReviewEngine
  default: ReviewEngine
  platform: string
}

export interface ReviewJob {
  id: number
  platform: string
  owner: string
  repo: string
  pr_number: number
  pr_title: string
  pr_url: string
  author: string
  head_sha: string
  kind: string
  engine: string
  state: string
  reason_code: string
  reason: string
  attempts: number
  resume_at: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  cost_usd: number
  model_calls: number
  findings_drafted: number
  findings_posted: number
  created_at: number
  started_at: number
  finished_at: number
}

export interface ReviewFinding {
  id: number
  path: string
  line: number
  severity: string
  category: string
  title: string
  body: string
}

export type ReviewJobDetail = ReviewJob & {
  findings: ReviewFinding[] | null
  report: ReviewReport | null
}

export interface ReviewWindow {
  jobs: number
  states: Record<string, number>
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  cost_usd: number
  model_calls: number
}

export interface ReviewJobSummary {
  windows: Record<"24h" | "7d" | "30d", ReviewWindow>
  active: number
}

export const claudeApi = {
  getClaudeSettings: () =>
    fetchJson<ClaudeSettingsResponse>("/api/claude/settings"),

  saveClaudeSettings: (changes: Partial<ClaudeSettingsResponse["stored"]>) =>
    putJson<ClaudeSettingsResponse>("/api/claude/settings", changes),

  getClaudeStatus: () => fetchJson<ClaudeStatus>("/api/claude/status"),

  clearClaudePause: () =>
    postJson<{ jobs_due: number }>("/api/claude/pause/clear", {}),

  getPollingStatus: () => fetchJson<PollingStatus>("/api/polling/status"),

  getReviewEngine: (owner: string, repo: string) =>
    fetchJson<RepoReviewEngine>(`/api/repos/${owner}/${repo}/review-engine`),

  saveReviewEngine: (
    owner: string,
    repo: string,
    engine: RepoReviewEngine["engine"]
  ) =>
    putJson<RepoReviewEngine>(`/api/repos/${owner}/${repo}/review-engine`, {
      engine,
    }),

  listReviewJobs: (params: {
    state?: string
    repo?: string
    limit: number
    offset?: number
  }) => {
    const query = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) {
      if (value) query.set(key, String(value))
    }
    return fetchJson<{ jobs: ReviewJob[]; total: number }>(
      `/api/review-jobs?${query}`
    )
  },

  getReviewJobSummary: () =>
    fetchJson<ReviewJobSummary>("/api/review-jobs/summary"),

  getReviewJob: (id: string) =>
    fetchJson<ReviewJobDetail>(`/api/review-jobs/${encodeURIComponent(id)}`),

  retryReviewJob: (id: number) =>
    postJson<ReviewJob>(`/api/review-jobs/${id}/retry`, {}),
}
