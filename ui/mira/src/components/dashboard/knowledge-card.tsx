import { Link } from "react-router"

import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { CoverageBar } from "@/components/wiki/coverage"
import { StartDialog } from "@/components/wiki/start-dialog"
import { api } from "@/lib/api"
import { findingsLink } from "@/lib/api/findings"
import type { Severity } from "@/lib/api/knowledge"
import { useAuth } from "@/lib/auth-context"
import { useAsync } from "@/lib/hooks"
import { normalizeRepoOwner } from "@/lib/repo-key"
import { SEVERITIES, SEVERITY_STYLES } from "@/lib/review-text"

/** What is known about one repository: its wiki, last audit and open findings. */
export function KnowledgeCard({
  owner,
  repo,
}: {
  owner: string
  repo: string
}) {
  const { user } = useAuth()
  const name = normalizeRepoOwner(owner)
  const mine = (row: { owner: string; repo: string }) =>
    normalizeRepoOwner(row.owner) === name && row.repo === repo
  const books = useAsync(() => api.listBooks(), [])
  const audits = useAsync(() => api.listAudits(), [])
  const findings = useAsync(() => api.listFindings("open"), [])
  const book = books.data?.find(mine)
  const audit = audits.data?.find(mine)
  const open = findings.data?.filter(mine) ?? []
  const preset = { owner, repo }

  const pending = (request: { error: string | null }) =>
    request.error ? (
      <p role="alert" className="text-destructive">
        Could not load.
      </p>
    ) : (
      <Skeleton className="h-10 w-full" />
    )

  return (
    <Card>
      <CardHeader>
        <CardTitle>Knowledge</CardTitle>
      </CardHeader>
      <CardContent className="grid gap-4 text-sm md:grid-cols-3">
        <section className="space-y-2">
          <h3 className="font-medium">Wiki</h3>
          {!books.data ? (
            pending(books)
          ) : book ? (
            <>
              <Link to={`/wiki/${book.id}`} className="underline">
                Read the wiki
              </Link>
              <p className="text-muted-foreground tabular-nums">
                {book.pages} {book.pages === 1 ? "page" : "pages"},{" "}
                {book.statements
                  ? Math.round((book.checked / book.statements) * 100)
                  : 0}
                % of statements checked, {book.stale_pages} stale
              </p>
            </>
          ) : (
            <>
              <p className="text-muted-foreground">No wiki yet.</p>
              {user?.is_admin && (
                <StartDialog
                  kind="books"
                  label="Generate"
                  title="Generate a wiki"
                  preset={preset}
                />
              )}
            </>
          )}
        </section>
        <section className="space-y-2">
          <h3 className="font-medium">Last audit</h3>
          {!audits.data ? (
            pending(audits)
          ) : audit ? (
            <>
              <Link to={`/audits/${audit.id}`} className="underline">
                Open the audit
              </Link>
              <CoverageBar counts={audit.coverage.units} unit="units" />
            </>
          ) : (
            <>
              <p className="text-muted-foreground">Not audited yet.</p>
              {user?.is_admin && (
                <StartDialog
                  kind="audits"
                  label="Start"
                  title="Audit a repository"
                  preset={preset}
                />
              )}
            </>
          )}
        </section>
        <section className="space-y-2">
          <h3 className="font-medium">Open findings</h3>
          {!findings.data ? (
            pending(findings)
          ) : (
            <>
              <Link to={findingsLink(name, repo)} className="underline">
                {open.length
                  ? `${open.length} open`
                  : "None open, see the ledger"}
              </Link>
              <div className="flex flex-wrap gap-1.5">
                {SEVERITIES.map(([severity, label]) => {
                  const count = open.filter(
                    (f) => f.severity === severity
                  ).length
                  return (
                    count > 0 && (
                      <Badge
                        key={severity}
                        asChild
                        variant="secondary"
                        className={SEVERITY_STYLES[severity]}
                      >
                        <Link
                          to={findingsLink(name, repo, {
                            severity: severity as Severity,
                          })}
                        >
                          {label}: {count}
                        </Link>
                      </Badge>
                    )
                  )
                })}
              </div>
            </>
          )}
        </section>
      </CardContent>
    </Card>
  )
}
