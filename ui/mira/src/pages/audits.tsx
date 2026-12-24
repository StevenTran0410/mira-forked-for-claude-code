import { Link } from "react-router"

import { Time } from "@/components/dashboard/job-state"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { CoverageBar } from "@/components/wiki/coverage"
import { shortCommit } from "@/components/wiki/format"
import { StartDialog } from "@/components/wiki/start-dialog"
import { api } from "@/lib/api"
import { useAuth } from "@/lib/auth-context"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { SEVERITY_STYLES } from "@/lib/review-text"

export function AuditsPage() {
  useDocumentTitle("Audits")
  const { user } = useAuth()
  const { data: audits, error } = useAsync(() => api.listAudits(), [])
  return (
    <div className="space-y-6 p-4 sm:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Audits</h1>
          <p className="text-sm text-muted-foreground">
            Whole-repository reviews, riskiest code first
          </p>
        </div>
        {user?.is_admin && (
          <StartDialog
            kind="audits"
            label="Start audit"
            title="Audit a repository"
          />
        )}
      </div>

      {error ? (
        <p role="alert" className="text-sm text-destructive">
          Could not load the audits. Reload the page to try again.
        </p>
      ) : !audits ? (
        <Skeleton className="h-48 w-full" />
      ) : !audits.length ? (
        <Card>
          <CardContent className="space-y-1 py-10 text-center text-sm">
            <p className="font-medium">No audit yet</p>
            <p className="text-muted-foreground">
              {user?.is_admin
                ? "Choose Start audit, pick a repository and set a budget. The report appears here."
                : "An administrator can start one for a repository."}
            </p>
          </CardContent>
        </Card>
      ) : (
        <ul className="space-y-3">
          {audits.map((audit) => (
            <li key={audit.id}>
              <Card>
                <CardContent className="grid gap-3 sm:grid-cols-[1fr_1fr] sm:items-center">
                  <div className="min-w-0">
                    <Link
                      to={`/audits/${audit.id}`}
                      className="text-sm font-medium wrap-anywhere underline-offset-2 hover:underline"
                    >
                      {audit.owner}/{audit.repo}
                    </Link>
                    <div className="text-muted-foreground">
                      <span className="font-mono">
                        {shortCommit(audit.commit)}
                      </span>
                      , <Time at={audit.created_at} />
                    </div>
                    <div className="mt-1 flex flex-wrap gap-1.5">
                      {(["blocker", "warning", "suggestion"] as const).map(
                        (severity) =>
                          !!audit.findings[severity] && (
                            <Badge
                              key={severity}
                              variant="secondary"
                              className={SEVERITY_STYLES[severity]}
                            >
                              {audit.findings[severity]} {severity}
                            </Badge>
                          )
                      )}
                    </div>
                  </div>
                  <CoverageBar counts={audit.coverage.units} unit="units" />
                </CardContent>
              </Card>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
