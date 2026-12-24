import { fetchJson, postJson } from "./http"
import type { Severity } from "./knowledge"

export type FindingState =
  "open" | "fixed" | "accepted" | "dismissed" | "withdrawn"
export type Outcome = "fixed" | "accepted" | "wrong" | "trivial" | "reopen"

export interface LedgerFinding {
  id: string
  path: string
  symbol: string
  line: number
  quote: string
  severity: Severity
  title: string
  body: string
  source: "pr" | "audit"
  verification: string
  state: FindingState
  verdict: string
  note: string
  prs: number[]
  // A pull request that repairs it but is not merged yet; 0 = none.
  repaired_in: number
  created_at: number
  updated_at: number
}

export type RepoFinding = LedgerFinding & {
  platform: string
  owner: string
  repo: string
}

export interface FindingTarget {
  platform: string
  owner: string
  repo: string
  id: string
}

// Lets the navigation count follow a finding closed on any page.
export const FINDINGS_CHANGED = "findings-changed"

export function findingsLink(
  owner: string,
  repo: string,
  filter: { file?: string; severity?: Severity } = {}
) {
  return `/findings?${new URLSearchParams({ repo: `${owner}/${repo}`, ...filter })}`
}

export const findingsApi = {
  listFindings: (state?: FindingState) =>
    fetchJson<RepoFinding[]>(`/api/findings${state ? `?state=${state}` : ""}`),
  closeFinding: (target: FindingTarget, outcome: Outcome, note: string) =>
    postJson<{ id: string; outcome: Outcome }>("/api/findings/close", {
      ...target,
      outcome,
      note,
    }),
}
