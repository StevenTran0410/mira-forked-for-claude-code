import { ExternalLink } from "lucide-react"
import { useCallback, useEffect, useRef, useState } from "react"
import { Link, useNavigate, useSearchParams } from "react-router"

import { StateBadge, Time } from "@/components/dashboard/job-state"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { api } from "@/lib/api"
import type {
  ReviewJob,
  ReviewJobSummary,
  ReviewWindow,
} from "@/lib/api/claude"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import {
  ENGINE_LABELS,
  explain,
  formatCost,
  formatDuration,
  formatNumber,
  KIND_LABELS,
  STATE_LABELS,
} from "@/lib/review-text"

const PAGE_SIZE = 25
const REFRESH_MS = 5000
const ALL = "all"

export function ReviewsPage() {
  useDocumentTitle("Reviews")
  const [params, setParams] = useSearchParams()
  const state = params.get("state") ?? ""
  const repo = params.get("repo") ?? ""
  const page = Math.max(Math.floor(Number(params.get("page"))) || 1, 1)

  const [list, setList] = useState<{ jobs: ReviewJob[]; total: number }>()
  const [summary, setSummary] = useState<ReviewJobSummary>()
  const [error, setError] = useState("")
  const { data: repos } = useAsync(() => api.listRepos().catch(() => []), [])
  const { data: status } = useAsync(
    () => api.getClaudeStatus().catch(() => null),
    []
  )

  const latest = useRef(0)
  const load = useCallback(() => {
    const request = ++latest.current
    return Promise.all([
      api.listReviewJobs({
        state,
        repo,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      }),
      api.getReviewJobSummary(),
    ]).then(
      ([jobs, totals]) => {
        if (request !== latest.current) return
        setList(jobs)
        setSummary(totals)
        setError("")
      },
      () => {
        if (request === latest.current) setError("Could not load the reviews.")
      }
    )
  }, [state, repo, page])

  useEffect(() => {
    load()
  }, [load])

  const active =
    !!summary?.active ||
    !!list?.jobs.some((j) => j.state === "running" || j.state === "queued")
  useEffect(() => {
    if (!active) return
    const timer = setInterval(load, REFRESH_MS)
    return () => clearInterval(timer)
  }, [active, load])

  const setFilter = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value && value !== ALL) next.set(key, value)
    else next.delete(key)
    if (key !== "page") next.delete("page")
    setList(undefined)
    setParams(next)
  }

  const repoKeys = [
    ...new Set([
      ...(repos ?? []).map((r) => `${r.owner}/${r.repo}`),
      ...(repo ? [repo] : []),
    ]),
  ].sort()
  const pages = list ? Math.max(Math.ceil(list.total / PAGE_SIZE), 1) : 1

  return (
    <div className="space-y-6 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Reviews</h1>
        <p className="text-sm text-muted-foreground">
          Every review and indexing job, with its outcome
          {active && " · refreshing while jobs run"}
        </p>
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Totals title="Last 24 hours" window={summary?.windows["24h"]} />
        <Totals title="Last 7 days" window={summary?.windows["7d"]} />
        <Totals title="Last 30 days" window={summary?.windows["30d"]} />
      </div>
      <p className="text-xs text-muted-foreground">
        Cost is an estimate at list price.
        {status?.auth_mode === "subscription" &&
          " With a subscription it is not a bill."}
      </p>

      <div className="flex flex-wrap gap-2">
        <Select
          value={state || ALL}
          onValueChange={(v) => setFilter("state", v)}
        >
          <SelectTrigger aria-label="Filter by state" className="w-40">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All states</SelectItem>
            {Object.entries(STATE_LABELS).map(([value, label]) => (
              <SelectItem key={value} value={value}>
                {label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={repo || ALL} onValueChange={(v) => setFilter("repo", v)}>
          <SelectTrigger
            aria-label="Filter by repository"
            className="w-56 max-w-full"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All repositories</SelectItem>
            {repoKeys.map((key) => (
              <SelectItem key={key} value={key}>
                {key}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {error && (
        <div role="alert" className="flex items-center gap-3 text-sm">
          <span className="text-destructive">{error}</span>
          <Button size="sm" variant="outline" onClick={() => load()}>
            Try again
          </Button>
        </div>
      )}

      {!list ? (
        !error && (
          <Card aria-busy="true">
            <CardContent className="space-y-3">
              {Array.from({ length: 6 }, (_, i) => (
                <Skeleton key={i} className="h-10 w-full" />
              ))}
            </CardContent>
          </Card>
        )
      ) : list.jobs.length === 0 ? (
        <Card>
          <CardContent className="py-8 text-center text-sm text-muted-foreground">
            {state || repo || page > 1
              ? "No jobs match these filters."
              : "No reviews yet. Jobs appear here when a pull request is reviewed."}
          </CardContent>
        </Card>
      ) : (
        <Card className="py-0">
          <JobTable jobs={list.jobs} />
        </Card>
      )}

      {list && list.total > 0 && (
        <div className="flex items-center justify-between gap-3 text-xs text-muted-foreground">
          <span>
            {list.total} {list.total === 1 ? "job" : "jobs"} · page {page} of{" "}
            {pages}
          </span>
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={page <= 1}
              onClick={() =>
                setFilter("page", String(Math.min(page - 1, pages)))
              }
            >
              Previous
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={page >= pages}
              onClick={() => setFilter("page", String(page + 1))}
            >
              Next
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}

function Totals({ title, window }: { title: string; window?: ReviewWindow }) {
  const states = Object.entries(window?.states ?? {})
  return (
    <Card>
      <CardHeader>
        <CardDescription>{title}</CardDescription>
        <CardTitle className="text-3xl tabular-nums">
          {window ? (
            <>
              {window.jobs}
              <span className="ml-2 text-sm font-normal text-muted-foreground">
                {window.jobs === 1 ? "job" : "jobs"}
              </span>
            </>
          ) : (
            <Skeleton className="h-9 w-16" />
          )}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <p className="min-h-8 text-muted-foreground">
          {states.length
            ? states
                .map(([s, n]) => `${n} ${(STATE_LABELS[s] ?? s).toLowerCase()}`)
                .join(" · ")
            : window
              ? "Nothing ran in this period."
              : ""}
        </p>
        <dl className="grid grid-cols-2 gap-x-4 gap-y-1 tabular-nums">
          {[
            ["Tokens in", window && formatNumber(window.input_tokens)],
            ["Tokens out", window && formatNumber(window.output_tokens)],
            ["Cache read", window && formatNumber(window.cache_read_tokens)],
            ["Cache write", window && formatNumber(window.cache_write_tokens)],
            ["Model calls", window && formatNumber(window.model_calls)],
            ["Cost estimate", window && formatCost(window.cost_usd)],
          ].map(([label, value]) => (
            <div key={label} className="flex justify-between gap-2">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="font-medium">{value ?? "–"}</dd>
            </div>
          ))}
        </dl>
      </CardContent>
    </Card>
  )
}

function JobTable({ jobs }: { jobs: ReviewJob[] }) {
  const navigate = useNavigate()
  return (
    <Table className="table-fixed max-xl:block" aria-label="Review jobs">
      <TableHeader className="max-xl:sr-only">
        <TableRow>
          <TableHead className="w-36 pl-4">State</TableHead>
          <TableHead>Pull request</TableHead>
          <TableHead className="w-28">Kind</TableHead>
          <TableHead className="w-[22%]">Reason</TableHead>
          <TableHead className="w-24">Findings</TableHead>
          <TableHead className="w-24">Usage</TableHead>
          <TableHead className="w-32 pr-4">Started</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody className="max-xl:block">
        {jobs.map((job) => {
          const repo = `${job.owner}/${job.repo}`
          const title =
            job.kind === "index"
              ? `Index of ${repo}`
              : job.pr_title || `Pull request #${job.pr_number}`
          const reason = job.reason_code
            ? explain(job.reason_code, job.reason).title
            : ""
          const duration =
            job.started_at && job.finished_at
              ? formatDuration(job.finished_at - job.started_at)
              : ""
          return (
            <TableRow
              key={job.id}
              className="cursor-pointer max-xl:grid max-xl:grid-cols-2 max-xl:gap-x-3 max-xl:gap-y-1.5 max-xl:p-4 max-xl:[&>td]:min-w-0 max-xl:[&>td]:p-0"
              onClick={() => navigate(`/reviews/${job.id}`)}
            >
              <TableCell className="pl-4 max-xl:col-span-2">
                <StateBadge state={job.state} reasonCode={job.reason_code} />
              </TableCell>
              <TableCell className="max-xl:col-span-2">
                <div className="flex min-w-0 items-center gap-1.5">
                  <Link
                    to={`/reviews/${job.id}`}
                    title={title}
                    dir="auto"
                    className="truncate font-medium hover:underline"
                    onClick={(e) => e.stopPropagation()}
                  >
                    {title}
                  </Link>
                  {job.pr_url && (
                    <a
                      href={job.pr_url}
                      target="_blank"
                      rel="noreferrer"
                      aria-label={`Open pull request #${job.pr_number} on the code host`}
                      title="Open pull request"
                      className="shrink-0 text-muted-foreground hover:text-foreground"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <ExternalLink className="size-3.5" />
                    </a>
                  )}
                </div>
                <div className="truncate text-muted-foreground" title={repo}>
                  {repo}
                  {job.pr_number > 0 && ` #${job.pr_number}`}
                  {job.author && ` · ${job.author}`}
                </div>
              </TableCell>
              <TableCell className="max-xl:col-span-2 max-xl:flex max-xl:gap-2">
                <div className="truncate">
                  {KIND_LABELS[job.kind] ?? job.kind}
                </div>
                <div className="truncate text-muted-foreground">
                  {ENGINE_LABELS[job.engine] ?? job.engine}
                </div>
              </TableCell>
              <TableCell
                className={`whitespace-normal max-xl:col-span-2 ${reason ? "" : "max-xl:hidden"}`}
              >
                <span className="line-clamp-2" title={reason}>
                  {reason || "—"}
                </span>
              </TableCell>
              <TableCell className="tabular-nums">
                <div>
                  <span className="text-muted-foreground xl:hidden">
                    Findings:{" "}
                  </span>
                  {job.findings_posted} posted
                </div>
                <div className="text-muted-foreground">
                  {job.findings_drafted} drafted
                </div>
              </TableCell>
              <TableCell className="tabular-nums">
                <div>
                  {formatNumber(job.input_tokens + job.output_tokens)} tok
                </div>
                <div
                  className="text-muted-foreground"
                  title="Estimate at list price"
                >
                  {formatCost(job.cost_usd)}
                </div>
              </TableCell>
              <TableCell className="pr-4 tabular-nums max-xl:col-span-2 max-xl:flex max-xl:gap-2">
                <Time at={job.started_at || job.created_at} />
                <div className="text-muted-foreground">{duration}</div>
              </TableCell>
            </TableRow>
          )
        })}
      </TableBody>
    </Table>
  )
}
