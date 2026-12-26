import type { FindingState } from "./findings"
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
  existing_code?: string
  // "" when the ledger has no row for it.
  ledger_id: string
  state: FindingState | ""
  pass?: string
}

export interface LeftOutFinding {
  path: string
  line: number
  title: string
  reason: string
}

export interface ReviewReport {
  findings?: ReportFinding[]
  rejected?: LeftOutFinding[]
  too_small?: LeftOutFinding[]
  tests_not_read?: string[]
  skipped_files?: { path: string; reason: string }[]
  failed_files?: string[]
  turns?: number
  models?: string[]
  // What each step used, by name.
  steps?: Record<
    string,
    {
      calls: number
      turns: number
      tokens: number
      cost_usd: number
      models: string[]
    }
  >
  published?: boolean
  fixed?: { id: string; title: string; path: string; reason: string }[]
  outdated_statements?: {
    page: string
    slug: string
    text: string
    path: string
  }[]
  // The wiki or audit this job produced.
  knowledge_id?: number
  // Pages or units done so far; total is 0 while the code is read and planned.
  progress?: { done: number; total: number }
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
}
