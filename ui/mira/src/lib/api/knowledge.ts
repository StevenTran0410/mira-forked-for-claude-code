import type { FindingState, LedgerFinding } from "./findings"
import { API_BASE, fetchJson, postJson, putJson } from "./http"

export type ClaimStatus =
  "proven" | "supported" | "quoted" | "unchecked" | "rejected" | "stale"

export interface Evidence {
  path: string
  start: number
  end: number
  quote: string
}

export interface Statement {
  text: string
  evidence: Evidence[]
  status: ClaimStatus
  reason: string
}

export interface BookTable {
  columns: string[]
  rows: string[][]
  evidence: Evidence[]
}

export interface BookSection {
  heading: string
  statements: Statement[]
  tables: BookTable[]
}

export interface DiagramEdge {
  source: string
  target: string
  label: string
  evidence: Evidence[]
  status: ClaimStatus
  reason: string
  block: string
}

export interface Diagram {
  kind: "module_map" | "sequence" | "flow" | "architecture"
  title: string
  nodes: { id: string; label: string }[]
  edges: DiagramEdge[]
  omitted: string[]
  note: string
  mermaid: string
}

export interface BookPage {
  slug: string
  title: string
  parent: string
  order: number
  purpose: string
  sections: BookSection[]
  diagrams: Diagram[]
  not_found: string[]
  files_read: string[]
  state: "ok" | "thin" | "failed" | "stale"
  note: string
}

export interface Book {
  owner: string
  repo: string
  platform: string
  ref: string
  commit: string
  origin: "generated" | "imported"
  pages: BookPage[]
  uncovered_modules: string[]
  cost_usd: number
}

interface Stored {
  id: number
  platform: string
  owner: string
  repo: string
  commit: string
  created_at: number
}

export interface BookSummary {
  origin: Book["origin"]
  pages: number
  stale_pages: number
  statements: number
  checked: number
  quoted: number
  rejected: number
}

export interface BookDetail {
  id: number
  created_at: number
  summary: BookSummary
  // Rejected statements left out, per page slug.
  removed: Record<string, number>
  // The commit the pages were compared with.
  head: string
  // Open findings in the files of each page, per slug.
  findings: Record<string, LedgerFinding[]>
  book: Book
}

type Counts = Record<"covered" | "pending" | "failed", number>

export interface Coverage {
  units: Counts
  lines: Counts
  skipped_files: number
}

export type Severity = "blocker" | "warning" | "suggestion"

export interface AuditFinding {
  fingerprint: string
  path: string
  symbol: string
  line: number
  severity: Severity
  title: string
  body: string
  quote: string
  verdict: "confirmed" | "uncertain" | "rejected"
  reason: string
}

export interface AuditUnit {
  module: string
  paths: string[]
  risk: number
  lines: number
  reasons: string[]
  state: "pending" | "covered" | "failed" | "skipped"
  note: string
}

export interface AuditReport {
  owner: string
  repo: string
  platform: string
  commit: string
  units: AuditUnit[]
  findings: AuditFinding[]
  structural_notes: string[]
  cost_usd: number
}

export interface AuditDetail {
  id: number
  created_at: number
  coverage: Coverage
  report: AuditReport
  // What became of each finding since, by fingerprint; id is the ledger's.
  states: Record<
    string,
    { id: string; state: FindingState; verdict: string; note: string }
  >
}

export interface StartKnowledge {
  platform: string
  owner: string
  repo: string
  ref: string
  budget_usd: number
}

/** What the index, new wikis and audits of a repository read. */
export interface RepoSetup {
  // "" is the default branch.
  branch: string
  // A tag or commit to stay on instead of following the branch.
  pinned: string
  ignore: string[]
  include_tests: boolean
}

export interface SetupEstimate {
  ref: string
  commit: string
  files: number
  ignored: number
  tests: number
  described: number
  calls: number
  patterns: { pattern: string; files: number }[]
  folders: { path: string; files: number }[]
}

/** The static index of one repository, built without a model. */
export interface CodeMap {
  commit: string
  ref: string
  files: number
  lines: number
  tests: number
  functions: number
  classes: number
  imports: number
  languages: { name: string; files: number; lines: number }[]
  unread: string[]
  modules: { name: string; files: number; lines: number; uses: string[] }[]
  entry_points: { path: string; line: number; name: string }[]
  diagram: Diagram
}

export const knowledgeApi = {
  getCodeMap: (owner: string, repo: string) =>
    fetchJson<CodeMap | null>(
      `/api/knowledge/code?${new URLSearchParams({ owner, repo })}`
    ),
  getBranches: (owner: string, repo: string) =>
    fetchJson<string[]>(
      `/api/knowledge/branches?${new URLSearchParams({ owner, repo })}`
    ),
  getSetup: (owner: string, repo: string) =>
    fetchJson<RepoSetup>(
      `/api/knowledge/setup?${new URLSearchParams({ owner, repo })}`
    ),
  saveSetup: (owner: string, repo: string, setup: RepoSetup) =>
    putJson<RepoSetup>("/api/knowledge/setup", { owner, repo, setup }),
  estimateSetup: (owner: string, repo: string, setup: RepoSetup) =>
    postJson<SetupEstimate>("/api/knowledge/setup/estimate", {
      owner,
      repo,
      setup,
    }),
  indexCode: (owner: string, repo: string) =>
    postJson<{ changed: boolean }>("/api/knowledge/code", { owner, repo }),
  listBooks: () =>
    fetchJson<(Stored & BookSummary & { head: string })[]>(
      "/api/knowledge/books"
    ),
  getBook: (id: string) =>
    fetchJson<BookDetail>(`/api/knowledge/books/${encodeURIComponent(id)}`),
  bookExportUrl: (id: number) => `${API_BASE}/api/knowledge/books/${id}/export`,
  listAudits: () =>
    fetchJson<
      (Stored & {
        coverage: Coverage
        findings: Partial<Record<Severity, number>>
      })[]
    >("/api/knowledge/audits"),
  getAudit: (id: string) =>
    fetchJson<AuditDetail>(`/api/knowledge/audits/${encodeURIComponent(id)}`),
  startKnowledge: (kind: "books" | "audits", body: StartKnowledge) =>
    postJson<{ job_id: number }>(`/api/knowledge/${kind}`, body),
}
