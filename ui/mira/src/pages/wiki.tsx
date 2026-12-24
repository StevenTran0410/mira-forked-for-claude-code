import { Link } from "react-router"

import { Time } from "@/components/dashboard/job-state"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { shortCommit } from "@/components/wiki/format"
import { StartDialog } from "@/components/wiki/start-dialog"
import { api } from "@/lib/api"
import { useAuth } from "@/lib/auth-context"
import { useAsync, useDocumentTitle } from "@/lib/hooks"

export function WikiPage() {
  useDocumentTitle("Wiki")
  const { user } = useAuth()
  const { data: books, error } = useAsync(() => api.listBooks(), [])
  return (
    <div className="space-y-6 p-4 sm:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Wiki</h1>
          <p className="text-sm text-muted-foreground">
            Documentation of each repository, with its sources
          </p>
        </div>
        {user?.is_admin && (
          <StartDialog kind="books" label="Generate" title="Generate a wiki" />
        )}
      </div>

      {error ? (
        <p role="alert" className="text-sm text-destructive">
          Could not load the wikis. Reload the page to try again.
        </p>
      ) : !books ? (
        <Skeleton className="h-48 w-full" />
      ) : !books.length ? (
        <Card>
          <CardContent className="space-y-1 py-10 text-center text-sm">
            <p className="font-medium">No wiki yet</p>
            <p className="text-muted-foreground">
              {user?.is_admin
                ? "Choose Generate, pick a repository and set a budget. The finished wiki appears here."
                : "An administrator can generate one for a repository."}
            </p>
          </CardContent>
        </Card>
      ) : (
        <Card className="py-0">
          <Table aria-label="Wikis">
            <TableHeader>
              <TableRow>
                <TableHead className="pl-4">Repository</TableHead>
                <TableHead>Commit</TableHead>
                <TableHead>Created</TableHead>
                <TableHead>Origin</TableHead>
                <TableHead>Statements checked</TableHead>
                <TableHead className="pr-4">Stale pages</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {books.map((book) => {
                const share = book.statements
                  ? Math.round((book.checked / book.statements) * 100)
                  : 0
                return (
                  <TableRow key={book.id}>
                    <TableCell className="pl-4">
                      <Link
                        to={`/wiki/${book.id}`}
                        className="font-medium underline-offset-2 hover:underline"
                      >
                        {book.owner}/{book.repo}
                      </Link>
                      <div className="text-muted-foreground">
                        {book.pages} {book.pages === 1 ? "page" : "pages"}
                      </div>
                    </TableCell>
                    <TableCell className="font-mono">
                      {shortCommit(book.commit)}
                    </TableCell>
                    <TableCell>
                      <Time at={book.created_at} />
                    </TableCell>
                    <TableCell>
                      <Badge variant="secondary">
                        {book.origin === "imported" ? "Imported" : "Generated"}
                      </Badge>
                    </TableCell>
                    <TableCell className="tabular-nums">
                      <div
                        aria-hidden
                        className="mb-1 h-1.5 w-32 overflow-hidden rounded-full bg-muted"
                      >
                        <div
                          className="h-full bg-emerald-600"
                          style={{ width: `${share}%` }}
                        />
                      </div>
                      {share}% ({book.checked} of {book.statements})
                    </TableCell>
                    <TableCell className="pr-4 tabular-nums">
                      {book.stale_pages}
                    </TableCell>
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
        </Card>
      )}
    </div>
  )
}
