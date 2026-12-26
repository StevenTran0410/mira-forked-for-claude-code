import { ArrowLeft, ExternalLink, RotateCcw } from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import { Link, useParams } from "react-router"
import { toast } from "sonner"

import { StateBadge, Time } from "@/components/dashboard/job-state"
import { ReportFindings } from "@/components/dashboard/report-findings"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { ConfirmButton } from "@/components/ui/confirm-button"
import { Skeleton } from "@/components/ui/skeleton"
import { RichText } from "@/components/wiki/claims"
import { api } from "@/lib/api"
import type { ReviewJobDetail } from "@/lib/api/claude"
import type { ReviewReport } from "@/lib/api/evaluation"
import { findingsLink } from "@/lib/api/findings"
import { useAuth } from "@/lib/auth-context"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import {
  ENGINE_LABELS,
  explain,
  formatCost,
  formatDuration,
  formatNumber,
  KIND_LABELS,
  SEVERITY_STYLES,
  STATE_LABELS,
} from "@/lib/review-text"

const STEP_LABELS: Record<string, string> = {
  review: "Reading",
  check: "Check of the findings",
  recheck: "Earlier findings",
  other: "Overview and summary",
}

const RETRYABLE = ["paused", "incomplete", "failed", "skipped"]

export function ReviewDetailPage() {
  const { id = "" } = useParams()
  return <ReviewDetail key={id} id={id} />
}

function ReviewDetail({ id }: { id: string }) {
  const { user } = useAuth()
  const [job, setJob] = useState<ReviewJobDetail>()
  const [error, setError] = useState("")
  useDocumentTitle(job ? `Review #${job.id}` : "Review")

  const load = useCallback(
    () =>
      api.getReviewJob(id).then(
        (data) => {
          setJob(data)
          setError("")
        },
        (err: Error) =>
          setError(
            /API error (404|422)/.test(err.message)
              ? "This review job does not exist."
              : "Could not load the review job."
          )
      ),
    [id]
  )

  useEffect(() => {
    load()
  }, [load])

  // A paused job resumes by itself.
  const live = ["running", "queued", "paused"].includes(job?.state ?? "")
  useEffect(() => {
    if (!live) return
    const timer = setInterval(load, 5000)
    return () => clearInterval(timer)
  }, [live, load])

  const back = (
    <Link
      to="/reviews"
      className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
    >
      <ArrowLeft aria-hidden className="size-3" /> All reviews
    </Link>
  )

  if (!job) {
    return (
      <div className="space-y-4 p-4 sm:p-6">
        {back}
        {error ? (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        ) : (
          <div aria-busy="true" className="space-y-4">
            <Skeleton className="h-8 w-2/3" />
            <Skeleton className="h-32 w-full" />
            <Skeleton className="h-32 w-full" />
          </div>
        )}
      </div>
    )
  }

  const repo = `${job.owner}/${job.repo}`
  const title =
    job.kind === "index"
      ? `Index of ${repo}`
      : job.pr_title || `Pull request #${job.pr_number}`
  const isReview = job.kind === "review" || job.kind === "review_rest"
  const steps = Object.entries(job.report?.steps ?? {})
  const result = job.report?.knowledge_id
  const reason = job.reason_code ? explain(job.reason_code, job.reason) : null
  const canRetry =
    user?.is_admin &&
    RETRYABLE.includes(job.state) &&
    job.kind !== "ask" &&
    (!isReview || !!job.pr_url)

  const retry = async () => {
    try {
      await api.retryReviewJob(job.id)
      toast.success("Queued again")
    } catch {
      toast.error("Could not queue the job. Reload and try again.")
    }
    await load()
  }

  const timeline = [
    { label: "Created", at: job.created_at },
    { label: "Started", at: job.started_at },
    job.state === "paused"
      ? {
          label:
            job.reason_code === "busy" ? "Paused, next try" : "Paused, resumes",
          at: job.resume_at,
        }
      : { label: STATE_LABELS[job.state] ?? job.state, at: job.finished_at },
  ].filter((step) => step.at)
  if (job.state === "running") timeline.push({ label: "Running now", at: 0 })
  if (job.state === "queued")
    timeline.push({ label: "Waiting to start", at: 0 })

  return (
    <div className="space-y-4 p-4 sm:p-6">
      {back}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-2">
          <h1
            className="line-clamp-2 text-2xl font-semibold tracking-tight wrap-anywhere"
            title={title}
            dir="auto"
          >
            {title}
          </h1>
          <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
            <StateBadge state={job.state} reasonCode={job.reason_code} />
            <span className="wrap-anywhere">
              {repo}
              {job.pr_number > 0 && ` #${job.pr_number}`}
              {job.author && ` by ${job.author}`}
            </span>
            {job.pr_url && (
              <a
                href={job.pr_url}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 underline underline-offset-2 hover:text-foreground"
              >
                Pull request <ExternalLink aria-hidden className="size-3" />
              </a>
            )}
          </div>
        </div>
        {canRetry && (
          <ConfirmButton
            size="sm"
            variant="outline"
            dialogTitle="Run this job again?"
            dialogDescription="It uses the model again and may post comments on the pull request."
            confirmLabel="Retry"
            onConfirm={retry}
          >
            <RotateCcw aria-hidden className="size-3" /> Retry
          </ConfirmButton>
        )}
      </div>

      <div className="grid items-start gap-4 lg:grid-cols-[2fr_1fr]">
        <div className="min-w-0 space-y-4">
          <Card>
            <CardHeader>
              <CardTitle>What happened</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              {reason ? (
                <>
                  <p dir="auto" className="font-medium wrap-anywhere">
                    {reason.title}
                  </p>
                  <div>
                    <h2 className="text-xs text-muted-foreground">
                      What to do next
                    </h2>
                    <p>{reason.next}</p>
                  </div>
                </>
              ) : (
                <p>
                  {job.state === "completed"
                    ? "The job finished without problems."
                    : job.state === "running"
                      ? !job.report?.progress
                        ? "The job is running."
                        : job.report.progress.total
                          ? `${job.report.progress.done} of ${job.report.progress.total} ${job.kind === "book" ? "pages" : "units"} done.`
                          : "Downloading and indexing the code, then planning."
                      : job.state === "queued"
                        ? "The job is waiting to start."
                        : "No reason recorded."}
                </p>
              )}
              {job.state !== "completed" && !!job.report?.progress?.total && (
                <div
                  aria-hidden
                  className="h-2 overflow-hidden rounded-full bg-muted"
                >
                  <div
                    className="h-full bg-emerald-600"
                    style={{
                      width: `${(job.report.progress.done / job.report.progress.total) * 100}%`,
                    }}
                  />
                </div>
              )}
              {job.state === "paused" && job.resume_at > 0 && (
                <p>
                  Resumes <Time at={job.resume_at} />.
                </p>
              )}
              {job.reason && (
                <div>
                  <h2 className="text-xs text-muted-foreground">Details</h2>
                  <p
                    dir="auto"
                    className="rounded-md bg-muted p-2 font-mono text-xs wrap-anywhere whitespace-pre-wrap"
                  >
                    {job.reason}
                  </p>
                </div>
              )}
            </CardContent>
          </Card>

          {!!result && (
            <Button asChild>
              <Link
                to={
                  job.kind === "book" ? `/wiki/${result}` : `/audits/${result}`
                }
              >
                {job.kind === "book" ? "Open the wiki" : "Open the audit"}
              </Link>
            </Button>
          )}
          {(isReview || job.kind === "ask") &&
            (job.report?.findings ? (
              <ReportFindings
                jobId={job.id}
                repo={job}
                report={job.report}
                canJudge={!!user?.is_admin}
              />
            ) : (
              <Findings job={job} />
            ))}
          {job.report && <Repaired job={job} report={job.report} />}
          {job.report && <Outdated job={job} report={job.report} />}
        </div>

        <div className="min-w-0 space-y-4">
          <Card>
            <CardHeader>
              <CardTitle>Timeline</CardTitle>
            </CardHeader>
            <CardContent>
              <ol className="space-y-3 border-l pl-4">
                {timeline.map((step) => (
                  <li key={step.label} className="relative">
                    <span
                      aria-hidden
                      className="absolute top-1.5 -left-[21px] size-2.5 rounded-full bg-muted-foreground"
                    />
                    <div className="font-medium">{step.label}</div>
                    {step.at > 0 && (
                      <Time at={step.at} className="text-muted-foreground" />
                    )}
                  </li>
                ))}
              </ol>
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Run</CardTitle>
              <CardDescription>
                Cost is an estimate at list price; with a subscription it is not
                a bill.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <dl className="space-y-1 tabular-nums">
                {[
                  ["Kind", KIND_LABELS[job.kind] ?? job.kind],
                  ["Engine", ENGINE_LABELS[job.engine] ?? (job.engine || "—")],
                  ["Attempts", job.attempts],
                  [
                    "Duration",
                    job.started_at && job.finished_at
                      ? formatDuration(job.finished_at - job.started_at)
                      : "—",
                  ],
                  ["Commit", job.head_sha.slice(0, 7) || "—"],
                  ["Model", [...new Set(job.report?.models)].join(", ") || "—"],
                  ["Turns", job.report?.turns ?? "—"],
                  ["Input tokens", formatNumber(job.input_tokens)],
                  ["of which cache read", formatNumber(job.cache_read_tokens)],
                  [
                    "of which cache write",
                    formatNumber(job.cache_write_tokens),
                  ],
                  ["Output tokens", formatNumber(job.output_tokens)],
                  ["Model calls", job.model_calls],
                  ["Cost estimate", formatCost(job.cost_usd)],
                ].map(([label, value]) => (
                  <div key={label} className="flex justify-between gap-3">
                    <dt className="text-muted-foreground">{label}</dt>
                    <dd className="text-right font-medium wrap-anywhere">
                      {value}
                    </dd>
                  </div>
                ))}
              </dl>
              {steps.length > 0 && (
                <ul className="mt-3 space-y-2 border-t pt-3 tabular-nums">
                  {steps.map(([name, used]) => (
                    <li key={name}>
                      <p className="flex justify-between gap-3 font-medium">
                        {STEP_LABELS[name] ?? name}
                        <span>{formatCost(used.cost_usd)}</span>
                      </p>
                      <p className="text-muted-foreground">
                        {used.models.join(", ") || "—"}, {used.calls} calls,{" "}
                        {used.turns} turns, {formatNumber(used.tokens)} tokens
                      </p>
                    </li>
                  ))}
                </ul>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  )
}

function Repaired({
  job,
  report,
}: {
  job: ReviewJobDetail
  report: ReviewReport
}) {
  if (!report.fixed?.length) return null
  return (
    <Card>
      <CardHeader>
        <CardTitle>Repaired since the last review</CardTitle>
      </CardHeader>
      <CardContent>
        <ul className="space-y-3 text-sm">
          {report.fixed.map((f) => (
            <li key={f.id} className="wrap-anywhere">
              <p className="font-medium">
                <RichText text={f.title} />
              </p>
              <Link
                to={`${findingsLink(job.owner, job.repo, { file: f.path })}&state=all`}
                className="font-mono text-xs underline underline-offset-2"
              >
                {f.path}
              </Link>
              <p className="text-muted-foreground">{f.reason}</p>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  )
}

function Outdated({
  job,
  report,
}: {
  job: ReviewJobDetail
  report: ReviewReport
}) {
  const statements = report.outdated_statements ?? []
  const { data: books } = useAsync(
    () => (statements.length ? api.listBooks() : Promise.resolve([])),
    [job.id, statements.length]
  )
  if (!statements.length) return null
  const book = books?.find(
    (b) =>
      b.platform === job.platform &&
      b.owner === job.owner &&
      b.repo === job.repo
  )
  return (
    <Card>
      <CardHeader>
        <CardTitle>Wiki statements this change makes outdated</CardTitle>
      </CardHeader>
      <CardContent>
        <ul className="space-y-3 text-sm">
          {statements.map((s, i) => (
            <li key={i} className="wrap-anywhere">
              <p>
                <RichText text={s.text} />
              </p>
              <p className="text-xs text-muted-foreground">
                {book ? (
                  <Link
                    to={`/wiki/${book.id}/${encodeURIComponent(s.slug)}`}
                    className="underline underline-offset-2"
                  >
                    {s.page}
                  </Link>
                ) : (
                  s.page
                )}
                , from <code className="font-mono">{s.path}</code>
              </p>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  )
}

function Findings({ job }: { job: ReviewJobDetail }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Findings</CardTitle>
        <CardDescription>
          {job.findings_drafted} drafted, {job.findings_posted} posted
          {job.reason_code === "delivery_failed" &&
            ". The list includes findings that were not confirmed as posted."}
        </CardDescription>
      </CardHeader>
      <CardContent>
        {job.findings?.length ? (
          <ul className="divide-y">
            {job.findings.map((f) => (
              <li key={f.id} className="space-y-1 py-3 first:pt-0 last:pb-0">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge
                    variant="secondary"
                    className={SEVERITY_STYLES[f.severity]}
                  >
                    {f.severity || "note"}
                  </Badge>
                  <code className="min-w-0 font-mono wrap-anywhere">
                    {f.path}
                    {f.line > 0 && `:${f.line}`}
                  </code>
                </div>
                {f.title && (
                  <p dir="auto" className="text-sm font-medium wrap-anywhere">
                    {f.title}
                  </p>
                )}
                <p
                  dir="auto"
                  className="wrap-anywhere whitespace-pre-wrap text-muted-foreground"
                >
                  {f.body}
                </p>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">
            {job.findings || (job.state === "completed" && !job.findings_posted)
              ? "No findings were posted."
              : job.findings_posted
                ? "The findings of this run are not stored here. See the pull request."
                : "No findings to show."}
          </p>
        )}
      </CardContent>
    </Card>
  )
}
