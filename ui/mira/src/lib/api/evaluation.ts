import { fetchJson, putJson } from "./http"

export type Verdict = "valid" | "wrong" | "trivial"

export interface ReportFinding {
  id: string
  path: string
  line: number
  severity: string
  category: string
  title: string
  body: string
  suggestion: string
  verification: "confirmed" | "uncertain" | "not_checked"
  verification_reason: string
  verdict: Verdict | null
  note: string
}

export interface ReviewReport {
  findings?: ReportFinding[]
  rejected?: {
    path: string
    line: number
    title: string
    reason: string
  }[]
  skipped_files?: { path: string; reason: string }[]
  failed_files?: string[]
  turns?: number
  models?: string[]
  published?: boolean
}

export interface EvaluationRow {
  name: string
  reviews: number
  failures: number
  median_seconds: number | null
  tokens: number
  findings: number
  judged: number
  valid: number
  wrong: number
  trivial: number
  share_valid: number | null
}

export interface Evaluation {
  total: Omit<EvaluationRow, "name">
  weeks: EvaluationRow[]
  repos: EvaluationRow[]
}

export interface Comparison {
  bot: string
  inline: { path: string; line: number | null; body: string }[]
  general: { body: string }[]
  error: string
}

export const evaluationApi = {
  setVerdict: (
    jobId: number,
    findingId: string,
    verdict: Verdict | null,
    note: string
  ) =>
    putJson<{ verdict: Verdict | null; note: string }>(
      `/api/review-jobs/${jobId}/findings/${findingId}/verdict`,
      { verdict, note }
    ),

  getEvaluation: () => fetchJson<Evaluation>("/api/evaluation"),

  getComparison: (jobId: number) =>
    fetchJson<Comparison>(`/api/review-jobs/${jobId}/comparison`),
}
