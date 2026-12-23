import { useEffect, useState } from "react"

import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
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
import type { Evaluation, EvaluationRow } from "@/lib/api/evaluation"
import { useDocumentTitle } from "@/lib/hooks"
import { formatDuration, formatNumber } from "@/lib/review-text"

const share = (value: number | null) =>
  value === null ? "—" : `${Math.round(value * 100)}%`

const median = (seconds: number | null) =>
  seconds === null ? "—" : formatDuration(seconds)

export function EvaluationPage() {
  useDocumentTitle("Evaluation")
  const [data, setData] = useState<Evaluation>()
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    api.getEvaluation().then(setData, () => setFailed(true))
  }, [])

  return (
    <div className="space-y-6 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Evaluation</h1>
        <p className="text-sm text-muted-foreground">
          How good and how stable the reviews are, from your verdicts
        </p>
      </div>

      {failed && (
        <p role="alert" className="text-sm text-destructive">
          Could not load the totals. Reload the page to retry.
        </p>
      )}
      {!data && !failed && <Skeleton className="h-64 w-full" />}

      {data && (
        <>
          <dl className="grid gap-3 sm:grid-cols-3 xl:grid-cols-6">
            {[
              ["Reviews", formatNumber(data.total.reviews)],
              ["Failures", formatNumber(data.total.failures)],
              ["Median time", median(data.total.median_seconds)],
              ["Tokens", formatNumber(data.total.tokens)],
              ["Findings", formatNumber(data.total.findings)],
              [
                `Share valid (${data.total.judged} judged)`,
                share(data.total.share_valid),
              ],
            ].map(([label, value]) => (
              <div key={label} className="rounded-lg border p-3">
                <dt className="text-xs text-muted-foreground">{label}</dt>
                <dd className="text-xl font-semibold tabular-nums">{value}</dd>
              </div>
            ))}
          </dl>
          <Totals title="Per week" first="Week (UTC)" rows={data.weeks} />
          <Totals title="Per repository" first="Repository" rows={data.repos} />
        </>
      )}
    </div>
  )
}

function Totals({
  title,
  first,
  rows,
}: {
  title: string
  first: string
  rows: EvaluationRow[]
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>{title}</CardTitle>
        <CardDescription>
          A finding repeated on a later commit of a pull request counts once.
        </CardDescription>
      </CardHeader>
      <CardContent className="overflow-x-auto">
        {rows.length === 0 ? (
          <p className="text-muted-foreground">No review has run yet.</p>
        ) : (
          <Table className="tabular-nums">
            <TableHeader>
              <TableRow>
                {[
                  first,
                  "Reviews",
                  "Failures",
                  "Median time",
                  "Tokens",
                  "Findings",
                  "Valid",
                  "Wrong",
                  "Trivial",
                  "Share valid",
                ].map((head) => (
                  <TableHead key={head}>{head}</TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={row.name}>
                  <TableCell className="font-medium">{row.name}</TableCell>
                  <TableCell>{row.reviews}</TableCell>
                  <TableCell>{row.failures}</TableCell>
                  <TableCell>{median(row.median_seconds)}</TableCell>
                  <TableCell>{formatNumber(row.tokens)}</TableCell>
                  <TableCell>{row.findings}</TableCell>
                  <TableCell>{row.valid}</TableCell>
                  <TableCell>{row.wrong}</TableCell>
                  <TableCell>{row.trivial}</TableCell>
                  <TableCell>{share(row.share_valid)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  )
}
