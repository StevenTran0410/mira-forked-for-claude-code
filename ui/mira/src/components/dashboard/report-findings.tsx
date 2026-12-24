import { useState } from "react"
import { toast } from "sonner"

import { FindingCard, Verification } from "@/components/dashboard/finding-card"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { api } from "@/lib/api"
import type { ReportFinding, ReviewReport } from "@/lib/api/evaluation"

type Repo = { platform: string; owner: string; repo: string }

export function ReportFindings({
  jobId,
  repo,
  report,
  canJudge,
}: {
  jobId: number
  repo: Repo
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
          <ul className="space-y-3">
            {findings.map((f) => (
              <Finding
                key={f.id}
                jobId={jobId}
                repo={repo}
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
  repo,
  finding: f,
  canJudge,
}: {
  jobId: number
  repo: Repo
  finding: ReportFinding
  canJudge: boolean
}) {
  const [verdict, setVerdict] = useState(f.verdict)
  const [saving, setSaving] = useState(false)

  // "Valid" judges without closing, which the ledger actions cannot say.
  const toggleValid = async () => {
    setSaving(true)
    try {
      const next = verdict === "valid" ? null : "valid"
      setVerdict((await api.setVerdict(jobId, f.id, next, f.note)).verdict)
    } catch {
      toast.error("Could not save the verdict.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <FindingCard
      severity={f.severity}
      title={f.title}
      body={f.body}
      suggestion={f.suggestion}
      status={{ state: f.state, verdict: verdict ?? "", note: f.note }}
      target={
        f.ledger_id
          ? {
              platform: repo.platform,
              owner: repo.owner,
              repo: repo.repo,
              id: f.ledger_id,
            }
          : null
      }
      canAct={canJudge}
      extraActions={
        <Button
          size="sm"
          variant={verdict === "valid" ? "default" : "outline"}
          aria-pressed={verdict === "valid"}
          disabled={saving}
          onClick={toggleValid}
        >
          Valid
        </Button>
      }
      meta={
        <>
          <code className="font-mono wrap-anywhere">
            {f.path}
            {f.line > 0 && `:${f.line}`}
          </code>
          <Verification value={f.verification} reason={f.verification_reason} />
          {f.pass === "second_look" && (
            <Badge variant="outline">second look</Badge>
          )}
        </>
      }
    />
  )
}
