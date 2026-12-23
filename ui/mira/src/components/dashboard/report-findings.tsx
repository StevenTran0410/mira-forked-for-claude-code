import { useEffect, useState } from "react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api"
import type {
  Comparison,
  ReportFinding,
  ReviewReport,
  Verdict,
} from "@/lib/api/evaluation"
import { SEVERITY_STYLES } from "@/lib/review-text"

const VERDICTS: [Verdict, string][] = [
  ["valid", "Valid"],
  ["wrong", "Wrong"],
  ["trivial", "Trivial"],
]

const VERIFICATION = {
  confirmed: "Confirmed by the second check",
  uncertain: "Not proven by the second check",
  not_checked: "No second check",
}

export function ReportFindings({
  jobId,
  report,
  canJudge,
}: {
  jobId: number
  report: ReviewReport
  canJudge: boolean
}) {
  const findings = report.findings ?? []
  const rejected = report.rejected ?? []
  const skipped = report.skipped_files ?? []
  const failed = report.failed_files ?? []
  return (
    <Card>
      <CardHeader>
        <CardTitle>Findings</CardTitle>
        <CardDescription>
          {findings.length} found
          {report.published === false &&
            ". Local only: nothing was written to GitHub."}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {findings.length ? (
          <ul className="divide-y">
            {findings.map((f) => (
              <Finding
                key={f.id}
                jobId={jobId}
                finding={f}
                canJudge={canJudge}
              />
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">No findings in this run.</p>
        )}
        {skipped.length + failed.length > 0 && (
          <Listing
            title={`Files not reviewed (${skipped.length + failed.length})`}
          >
            {skipped.map((f) => (
              <li key={f.path}>
                <code className="font-mono">{f.path}</code>
                {f.reason && `: ${f.reason}`}
              </li>
            ))}
            {failed.map((path) => (
              <li key={path}>
                <code className="font-mono">{path}</code>: the review of it
                failed
              </li>
            ))}
          </Listing>
        )}
        {rejected.length > 0 && (
          <Listing title={`Rejected by the second check (${rejected.length})`}>
            {rejected.map((f, i) => (
              <li key={i}>
                <code className="font-mono">
                  {f.path}:{f.line}
                </code>{" "}
                {f.title}
                <span className="block text-muted-foreground">{f.reason}</span>
              </li>
            ))}
          </Listing>
        )}
      </CardContent>
    </Card>
  )
}

function Listing({
  title,
  children,
}: {
  title: string
  children: React.ReactNode
}) {
  return (
    <details className="rounded-md border p-3 text-sm">
      <summary className="cursor-pointer font-medium">{title}</summary>
      <ul className="mt-2 space-y-1 wrap-anywhere">{children}</ul>
    </details>
  )
}

function Finding({
  jobId,
  finding: f,
  canJudge,
}: {
  jobId: number
  finding: ReportFinding
  canJudge: boolean
}) {
  const [verdict, setVerdict] = useState(f.verdict)
  const [note, setNote] = useState(f.note)
  const [savedNote, setSavedNote] = useState(f.note)
  const [saving, setSaving] = useState(false)

  const save = async (next: Verdict | null) => {
    setSaving(true)
    try {
      const saved = await api.setVerdict(jobId, f.id, next, note)
      setVerdict(saved.verdict)
      setNote(next ? saved.note : "")
      setSavedNote(next ? saved.note : "")
    } catch {
      toast.error("Could not save the verdict.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <li className="space-y-2 py-4 first:pt-0 last:pb-0">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant="secondary" className={SEVERITY_STYLES[f.severity]}>
          {f.severity}
        </Badge>
        <code className="min-w-0 font-mono wrap-anywhere">
          {f.path}
          {f.line > 0 && `:${f.line}`}
        </code>
        <span
          className="text-xs text-muted-foreground"
          title={f.verification_reason}
        >
          {VERIFICATION[f.verification] ?? f.verification}
        </span>
      </div>
      <p dir="auto" className="text-sm font-medium wrap-anywhere">
        {f.title}
      </p>
      <p
        dir="auto"
        className="wrap-anywhere whitespace-pre-wrap text-muted-foreground"
      >
        {f.body}
      </p>
      {f.suggestion && (
        <pre className="overflow-x-auto rounded-md bg-muted p-2 font-mono text-xs">
          {f.suggestion}
        </pre>
      )}
      {canJudge ? (
        <div className="flex flex-wrap items-center gap-2">
          <div
            role="group"
            aria-label={`Verdict on ${f.title}`}
            className="flex gap-1"
          >
            {VERDICTS.map(([value, label]) => (
              <Button
                key={value}
                size="sm"
                variant={verdict === value ? "default" : "outline"}
                aria-pressed={verdict === value}
                disabled={saving}
                onClick={() => save(verdict === value ? null : value)}
              >
                {label}
              </Button>
            ))}
          </div>
          <Input
            aria-label={`Note on ${f.title}`}
            className="h-8 min-w-48 flex-1"
            placeholder={verdict ? "Note (optional)" : "Pick a verdict first"}
            maxLength={2000}
            disabled={!verdict}
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          {note !== savedNote && (
            <Button size="sm" disabled={saving} onClick={() => save(verdict)}>
              Save note
            </Button>
          )}
        </div>
      ) : (
        verdict && (
          <p className="text-xs">
            Verdict: {verdict}
            {note && `. ${note}`}
          </p>
        )
      )}
    </li>
  )
}

/** Renders nothing until a reviewer bot is configured. */
export function ComparisonCard({ jobId }: { jobId: number }) {
  const [data, setData] = useState<Comparison>()
  useEffect(() => {
    api.getComparison(jobId).then(setData, () => {})
  }, [jobId])

  if (!data?.bot) return null
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          {data.bot}: {data.inline.length} findings
        </CardTitle>
        <CardDescription>
          Its line comments on the whole pull request, over all commits. Read
          only.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {data.error && (
          <p role="alert" className="text-sm text-destructive">
            {data.error}
          </p>
        )}
        <ul className="divide-y">
          {data.inline.map((c, i) => (
            <li key={i} className="space-y-1 py-3 first:pt-0 last:pb-0">
              <code className="font-mono wrap-anywhere">
                {c.path}
                {c.line ? `:${c.line}` : ""}
              </code>
              <p
                dir="auto"
                className="wrap-anywhere whitespace-pre-wrap text-muted-foreground"
              >
                {c.body}
              </p>
            </li>
          ))}
        </ul>
        {data.general.length > 0 && (
          <Listing title={`General comments (${data.general.length})`}>
            {data.general.map((c, i) => (
              <li key={i} className="whitespace-pre-wrap">
                {c.body}
              </li>
            ))}
          </Listing>
        )}
      </CardContent>
    </Card>
  )
}
