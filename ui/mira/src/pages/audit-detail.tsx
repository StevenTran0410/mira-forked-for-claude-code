import { ArrowLeft } from "lucide-react"
import { Link, useParams } from "react-router"

import { FindingCard } from "@/components/dashboard/finding-card"
import { Badge } from "@/components/ui/badge"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { TooltipProvider } from "@/components/ui/tooltip"
import { RichText, SourceChips } from "@/components/wiki/claims"
import { CoverageBar } from "@/components/wiki/coverage"
import { shortCommit } from "@/components/wiki/format"
import { api } from "@/lib/api"
import type { AuditDetail as Audit, AuditFinding } from "@/lib/api/knowledge"
import { useAuth } from "@/lib/auth-context"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { formatCost, formatNumber, SEVERITIES } from "@/lib/review-text"

export function AuditDetailPage() {
  const { id = "" } = useParams()
  return <AuditDetail key={id} id={id} />
}

function AuditDetail({ id }: { id: string }) {
  const { data, error } = useAsync(() => api.getAudit(id), [id])
  useDocumentTitle(data ? `Audit of ${data.report.repo}` : "Audit")

  const back = (
    <Link
      to="/audits"
      className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
    >
      <ArrowLeft aria-hidden className="size-3" /> All audits
    </Link>
  )
  if (!data) {
    return (
      <div className="space-y-4 p-4 sm:p-6">
        {back}
        {error ? (
          <p role="alert" className="text-sm text-destructive">
            {/API error (404|422)/.test(error)
              ? "This audit does not exist."
              : "Could not load the audit. Reload the page to try again."}
          </p>
        ) : (
          <Skeleton className="h-64 w-full" />
        )}
      </div>
    )
  }

  const { report, coverage } = data
  const kept = report.findings.filter((f) => f.verdict !== "rejected")
  const rejected = report.findings.filter((f) => f.verdict === "rejected")
  const units = report.units
    .filter((u) => u.state !== "skipped")
    .sort((a, b) => b.risk - a.risk)
  const skipped = report.units.filter((u) => u.state === "skipped")

  return (
    <TooltipProvider>
      <div className="mx-auto max-w-5xl space-y-6 p-4 sm:p-6">
        {back}
        <div>
          <h1 className="text-2xl font-semibold tracking-tight wrap-anywhere">
            Audit of {report.owner}/{report.repo}
          </h1>
          <p className="text-sm text-muted-foreground">
            Commit{" "}
            <span className="font-mono">{shortCommit(report.commit)}</span>.
            Cost estimate at list price: {formatCost(report.cost_usd)}.
          </p>
        </div>

        <Card>
          <CardHeader>
            <CardTitle>Coverage</CardTitle>
            <CardDescription>
              Only covered code was audited. {coverage.skipped_files} files were
              left out on purpose.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <CoverageBar counts={coverage.units} unit="units" />
            <CoverageBar counts={coverage.lines} unit="lines" />
          </CardContent>
        </Card>

        <section className="space-y-4" aria-label="Findings">
          <h2 className="text-lg font-semibold">Findings</h2>
          {!kept.length && (
            <p className="text-sm text-muted-foreground">
              {coverage.units.pending || coverage.units.failed
                ? "No findings in the covered units. Other units were not audited."
                : "No findings."}
            </p>
          )}
          {SEVERITIES.map(([severity, title]) => {
            const group = kept.filter((f) => f.severity === severity)
            return (
              group.length > 0 && (
                <div key={severity} className="space-y-2">
                  <h3 className="text-sm font-medium">
                    {title} ({group.length})
                  </h3>
                  <Findings findings={group} data={data} />
                </div>
              )
            )
          })}
          {rejected.length > 0 && (
            <details className="space-y-2">
              <summary className="cursor-pointer text-sm text-muted-foreground hover:text-foreground">
                Rejected findings, not defects ({rejected.length})
              </summary>
              <Findings findings={rejected} data={data} />
            </details>
          )}
        </section>

        {report.structural_notes.length > 0 && (
          <section className="space-y-2 text-sm">
            <h2 className="text-lg font-semibold">Structural notes</h2>
            <p className="text-muted-foreground">
              Facts about the shape of the code, not defects.
            </p>
            <ul className="list-disc pl-5">
              {report.structural_notes.map((note, i) => (
                <li key={i} className="wrap-anywhere">
                  <RichText text={note} />
                </li>
              ))}
            </ul>
          </section>
        )}

        <section className="space-y-3">
          <h2 className="text-lg font-semibold">Units by risk</h2>
          <ol className="divide-y rounded-lg border">
            {units.map((unit) => (
              <li key={unit.module} className="space-y-1 p-3 text-sm">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono font-medium wrap-anywhere">
                    {unit.module}
                  </span>
                  <Badge
                    variant={
                      unit.state === "failed" ? "destructive" : "secondary"
                    }
                  >
                    {unit.state}
                  </Badge>
                  <span className="ml-auto text-muted-foreground tabular-nums">
                    {formatNumber(unit.lines)} lines, risk{" "}
                    {unit.risk.toFixed(1)}
                  </span>
                </div>
                <ul className="flex flex-wrap gap-x-4 text-xs text-muted-foreground">
                  {unit.reasons.map((reason) => (
                    <li key={reason} className="wrap-anywhere">
                      {reason}
                    </li>
                  ))}
                </ul>
                {unit.note && <p className="text-xs">{unit.note}</p>}
                <Paths paths={unit.paths} />
              </li>
            ))}
          </ol>
        </section>

        {skipped.length > 0 && (
          <section className="space-y-2 text-sm">
            <h2 className="text-lg font-semibold">Not audited on purpose</h2>
            {skipped.map((unit) => (
              <div key={unit.module}>
                <p>{unit.note || unit.module}</p>
                <Paths paths={unit.paths} />
              </div>
            ))}
          </section>
        )}
      </div>
    </TooltipProvider>
  )
}

function Paths({ paths }: { paths: string[] }) {
  return (
    <details className="text-xs text-muted-foreground">
      <summary className="cursor-pointer hover:text-foreground">
        {paths.length} {paths.length === 1 ? "file" : "files"}
      </summary>
      <ul className="mt-1 font-mono">
        {paths.map((path) => (
          <li key={path} className="wrap-anywhere">
            {path}
          </li>
        ))}
      </ul>
    </details>
  )
}

function Findings({
  findings,
  data,
}: {
  findings: AuditFinding[]
  data: Audit
}) {
  const { user } = useAuth()
  const { report, states } = data
  return (
    <ul className="space-y-3">
      {findings.map((f) => (
        <FindingCard
          key={f.fingerprint}
          severity={f.severity}
          title={f.title}
          body={f.body}
          quote={f.quote}
          status={states[f.fingerprint] ?? { state: "", verdict: "", note: "" }}
          target={
            states[f.fingerprint]
              ? {
                  platform: report.platform,
                  owner: report.owner,
                  repo: report.repo,
                  id: states[f.fingerprint].id,
                }
              : null
          }
          canAct={!!user?.is_admin}
          meta={
            <>
              <code className="font-mono wrap-anywhere">
                {f.path}:{f.line}
              </code>
              <span>{f.verdict}</span>
            </>
          }
        >
          {f.reason && (
            <p className="wrap-anywhere text-muted-foreground">
              Verdict: <RichText text={f.reason} />
            </p>
          )}
          <SourceChips
            repo={report}
            evidence={[
              { path: f.path, start: f.line, end: f.line, quote: f.quote },
            ]}
          />
        </FindingCard>
      ))}
    </ul>
  )
}
