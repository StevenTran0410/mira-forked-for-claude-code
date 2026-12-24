import { ExternalLink, Search, X } from "lucide-react"
import { useState } from "react"
import { Link, useSearchParams } from "react-router"

import {
  FindingCard,
  Verification,
  type FindingStatus,
} from "@/components/dashboard/finding-card"
import { Time } from "@/components/dashboard/job-state"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { api } from "@/lib/api"
import type { RepoFinding } from "@/lib/api/findings"
import { useAuth } from "@/lib/auth-context"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { formatAge, SEVERITIES } from "@/lib/review-text"

const ALL = "all"

const STATES: [string, string][] = [
  ["open", "Open"],
  ["fixed", "Fixed"],
  ["accepted", "Accepted"],
  ["dismissed", "Dismissed"],
  ["withdrawn", "Withdrawn"],
  [ALL, "All states"],
]
const SOURCES: [string, string][] = [
  [ALL, "All sources"],
  ["pr", "Pull request"],
  ["audit", "Audit"],
]

const repoKey = (f: RepoFinding) => `${f.owner}/${f.repo}`
const rowKey = (f: RepoFinding) => `${f.platform}/${repoKey(f)}/${f.id}`

export function FindingsPage() {
  useDocumentTitle("Findings")
  const { user } = useAuth()
  const [params, setParams] = useSearchParams()
  const { data, error } = useAsync(() => api.listFindings(), [])
  const [changed, setChanged] = useState<Record<string, FindingStatus>>({})

  const state = params.get("state") ?? "open"
  const repo = params.get("repo") ?? ""
  const severity = params.get("severity") ?? ""
  const source = params.get("source") ?? ""
  const file = params.get("file") ?? ""
  const query = params.get("q") ?? ""
  const needle = query.trim().toLowerCase()
  const filtered = !!(repo || severity || source || file || needle)

  const setFilter = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    // "open" is the default state, so only the other choices stay in the URL.
    if (value && value !== (key === "state" ? "open" : ALL))
      next.set(key, value)
    else next.delete(key)
    setParams(next, { replace: key === "q" })
  }

  const findings = (data ?? []).map((f) => {
    const now = changed[rowKey(f)]
    return now?.state ? { ...f, ...now, state: now.state } : f
  })
  const shown = findings.filter(
    (f) =>
      (state === ALL || f.state === state) &&
      (!repo || repoKey(f) === repo) &&
      (!severity || f.severity === severity) &&
      (!source || f.source === source) &&
      (!file || f.path === file) &&
      (!needle ||
        `${f.title}\n${f.path}\n${f.body}`.toLowerCase().includes(needle))
  )
  const repos = [
    ...new Set([...findings.map(repoKey), ...(repo ? [repo] : [])]),
  ].sort()

  const select = (
    key: string,
    label: string,
    value: string,
    options: [string, string][],
    width: string
  ) => (
    <Select value={value || ALL} onValueChange={(v) => setFilter(key, v)}>
      <SelectTrigger aria-label={label} className={`max-w-full ${width}`}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {options.map(([v, text]) => (
          <SelectItem key={v} value={v}>
            {text}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )

  return (
    <div className="space-y-6 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Findings</h1>
        <p className="text-sm text-muted-foreground">
          What pull request reviews and audits found, one list per repository
        </p>
      </div>

      <div className="flex flex-wrap gap-2">
        {select("state", "Filter by state", state, STATES, "w-36")}
        {select(
          "repo",
          "Filter by repository",
          repo,
          [
            [ALL, "All repositories"],
            ...repos.map((r) => [r, r] as [string, string]),
          ],
          "w-56"
        )}
        {select(
          "severity",
          "Filter by severity",
          severity,
          [[ALL, "All severities"], ...SEVERITIES],
          "w-36"
        )}
        {select("source", "Filter by source", source, SOURCES, "w-36")}
        <div className="relative min-w-48 flex-1">
          <Search
            aria-hidden
            className="absolute top-1/2 left-2 size-3.5 -translate-y-1/2 text-muted-foreground"
          />
          <Input
            type="search"
            value={query}
            onChange={(e) => setFilter("q", e.target.value)}
            placeholder="Search title, path or text"
            aria-label="Search findings"
            className="pl-7"
          />
        </div>
        {file && (
          <Button
            variant="secondary"
            onClick={() => setFilter("file", "")}
            className="h-auto max-w-full whitespace-normal"
            aria-label={`Remove the file filter ${file}`}
          >
            <code className="font-mono wrap-anywhere">{file}</code>
            <X aria-hidden />
          </Button>
        )}
      </div>

      {error ? (
        <p role="alert" className="text-sm text-destructive">
          Could not load the findings. Reload the page to try again.
        </p>
      ) : !data ? (
        <Skeleton className="h-48 w-full" />
      ) : !shown.length ? (
        <Card>
          <CardContent className="space-y-2 py-10 text-center text-sm">
            {!data.length ? (
              <>
                <p className="font-medium">No findings yet</p>
                <p className="text-muted-foreground">
                  They appear after a{" "}
                  <Link to="/reviews" className="underline">
                    pull request review
                  </Link>{" "}
                  or an{" "}
                  <Link to="/audits" className="underline">
                    audit
                  </Link>
                  .
                </p>
              </>
            ) : (
              <>
                <p className="font-medium">
                  {filtered ? "No findings match" : "Nothing in this state"}
                </p>
                <Button
                  variant="outline"
                  onClick={() =>
                    setParams(filtered ? {} : { state: ALL }, { replace: true })
                  }
                >
                  {filtered ? "Clear filters" : "Show all states"}
                </Button>
              </>
            )}
          </CardContent>
        </Card>
      ) : (
        SEVERITIES.map(([value, label]) => {
          const group = shown.filter((f) => f.severity === value)
          const files = new Map<string, RepoFinding[]>()
          for (const f of group) {
            const key = `${repoKey(f)}\n${f.path}`
            files.set(key, [...(files.get(key) ?? []), f])
          }
          return (
            group.length > 0 && (
              <section key={value} className="space-y-3">
                <h2 className="text-lg font-semibold">
                  {label} ({group.length})
                </h2>
                {[...files]
                  .sort(([a], [b]) => a.localeCompare(b))
                  .map(([key, rows]) => (
                    <div key={key} className="space-y-2">
                      <h3 className="font-mono text-xs wrap-anywhere text-muted-foreground">
                        {repo
                          ? rows[0].path
                          : `${repoKey(rows[0])} · ${rows[0].path}`}
                      </h3>
                      <ul className="space-y-2">
                        {rows.map((f) => (
                          <Row
                            key={rowKey(f)}
                            finding={f}
                            canAct={!!user?.is_admin}
                            onStatus={(status) =>
                              setChanged((c) => ({
                                ...c,
                                [rowKey(f)]: status,
                              }))
                            }
                          />
                        ))}
                      </ul>
                    </div>
                  ))}
              </section>
            )
          )
        })
      )}
    </div>
  )
}

function Row({
  finding: f,
  canAct,
  onStatus,
}: {
  finding: RepoFinding
  canAct: boolean
  onStatus: (status: FindingStatus) => void
}) {
  return (
    <FindingCard
      collapsible
      severity={f.severity}
      title={f.title}
      body={f.body}
      quote={f.quote}
      status={f}
      target={{
        platform: f.platform,
        owner: f.owner,
        repo: f.repo,
        id: f.id,
      }}
      canAct={canAct}
      onStatus={onStatus}
      meta={
        <>
          <code className="font-mono wrap-anywhere">
            {f.path}
            {f.line > 0 && `:${f.line}`}
          </code>
          {f.source === "audit" && <span>audit</span>}
          {f.prs.map((number) => (
            <PullRequest key={number} finding={f} number={number}>
              Pull request #{number}
            </PullRequest>
          ))}
          {f.state === "open" && f.repaired_in > 0 && (
            <span>
              <PullRequest finding={f} number={f.repaired_in}>
                Repaired in #{f.repaired_in}
              </PullRequest>
              , waits for the merge
            </span>
          )}
          <span>
            {formatAge(f.created_at)} old, since <Time at={f.created_at} />
          </span>
          <Verification value={f.verification} />
        </>
      }
    />
  )
}

function PullRequest({
  finding: f,
  number,
  children,
}: {
  finding: RepoFinding
  number: number
  children: React.ReactNode
}) {
  if (f.platform !== "github") return <span>{children}</span>
  return (
    <a
      href={`https://github.com/${f.owner}/${f.repo}/pull/${number}`}
      target="_blank"
      rel="noreferrer"
      className="inline-flex items-center gap-1 underline underline-offset-2 hover:text-foreground"
    >
      {children}
      <ExternalLink aria-hidden className="size-3" />
    </a>
  )
}
