import { Loader2, RefreshCw } from "lucide-react"
import { useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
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
import { SourceChips } from "@/components/wiki/claims"
import { DiagramFigure } from "@/components/wiki/diagram"
import { shortCommit } from "@/components/wiki/format"
import { api } from "@/lib/api"
import type { CodeMap } from "@/lib/api/knowledge"
import { useAuth } from "@/lib/auth-context"
import { useAsync } from "@/lib/hooks"
import { normalizeRepoOwner } from "@/lib/repo-key"
import { formatNumber } from "@/lib/review-text"

/** The static index that reviews, the wiki and audits read. */
export function CodeMapTab({ owner, repo }: { owner: string; repo: string }) {
  const { user } = useAuth()
  const name = normalizeRepoOwner(owner)
  const [version, setVersion] = useState(0)
  const [busy, setBusy] = useState(false)
  const { data, loading, error } = useAsync(
    () => api.getCodeMap(name, repo),
    [name, repo, version]
  )

  const index = async () => {
    setBusy(true)
    try {
      const { changed } = await api.indexCode(name, repo)
      toast.success(changed ? "Code map updated" : "Already up to date")
      setVersion((v) => v + 1)
    } catch {
      toast.error("Could not index the repository. See the server log.")
    }
    setBusy(false)
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1.5">
            <CardTitle>Code map</CardTitle>
            <CardDescription>
              Functions, calls and imports, read without a model and kept up to
              date every ten minutes. Reviews, the wiki and audits use it.
            </CardDescription>
          </div>
          {user?.is_admin && (
            <Button size="sm" onClick={index} disabled={busy}>
              {busy ? (
                <Loader2 aria-hidden className="size-3 animate-spin" />
              ) : (
                <RefreshCw aria-hidden className="size-3" />
              )}
              {busy ? "Indexing…" : "Index code only"}
            </Button>
          )}
        </CardHeader>
        <CardContent className="text-sm">
          {error ? (
            <p role="alert" className="text-destructive">
              Could not load the code map.
            </p>
          ) : data ? (
            <Numbers map={data} />
          ) : loading ? (
            <Skeleton className="h-24 w-full" />
          ) : (
            <p className="text-muted-foreground">
              Not indexed yet. A review, wiki or audit builds it too.
            </p>
          )}
        </CardContent>
      </Card>
      {data && <Structure map={data} owner={name} repo={repo} />}
    </div>
  )
}

function Numbers({ map }: { map: CodeMap }) {
  return (
    <div className="space-y-3">
      <dl className="grid grid-cols-2 gap-3 tabular-nums sm:grid-cols-4">
        {[
          ["Branch", map.ref || "—"],
          ["Commit", shortCommit(map.commit)],
          ["Files", formatNumber(map.files)],
          ["Test files", formatNumber(map.tests)],
          ["Lines", formatNumber(map.lines)],
          ["Functions", formatNumber(map.functions)],
          ["Classes", formatNumber(map.classes)],
          ["Imports inside the repository", formatNumber(map.imports)],
          ["Modules", formatNumber(map.modules.length)],
        ].map(([label, value]) => (
          <div key={label}>
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="text-lg font-medium wrap-anywhere">{value}</dd>
          </div>
        ))}
      </dl>
      <p className="text-muted-foreground">
        {map.languages
          .map((l) => `${l.name}: ${formatNumber(l.lines)} lines`)
          .join(", ") || "No supported language found."}
      </p>
      {map.unread.length > 0 && (
        <details>
          <summary className="cursor-pointer">
            {map.unread.length} files with syntax the parser could not fully
            read
          </summary>
          <ul className="mt-1 list-disc pl-5 wrap-anywhere">
            {map.unread.map((path) => (
              <li key={path}>{path}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

function Structure({
  map,
  owner,
  repo,
}: {
  map: CodeMap
  owner: string
  repo: string
}) {
  const where = { platform: "github", owner, repo, commit: map.commit }
  return (
    <>
      {map.diagram.edges.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>How the modules use each other</CardTitle>
          </CardHeader>
          <CardContent>
            <DiagramFigure diagram={map.diagram} repo={where} />
          </CardContent>
        </Card>
      )}
      {map.entry_points.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>Entry points</CardTitle>
          </CardHeader>
          <CardContent>
            <ul className="space-y-2 text-sm">
              {map.entry_points.map((e) => (
                <li key={`${e.path}:${e.line}:${e.name}`}>
                  <code className="wrap-anywhere">{e.name}</code>
                  <SourceChips
                    evidence={[
                      { path: e.path, start: e.line, end: e.line, quote: "" },
                    ]}
                    repo={where}
                  />
                </li>
              ))}
            </ul>
          </CardContent>
        </Card>
      )}
      <Card>
        <CardHeader>
          <CardTitle>Modules</CardTitle>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Module</TableHead>
                <TableHead className="text-right">Files</TableHead>
                <TableHead className="text-right">Lines</TableHead>
                <TableHead>Uses</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {map.modules.map((m) => (
                <TableRow key={m.name}>
                  <TableCell className="font-mono text-xs">{m.name}</TableCell>
                  <TableCell className="text-right tabular-nums">
                    {m.files}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {formatNumber(m.lines)}
                  </TableCell>
                  <TableCell className="text-xs whitespace-normal text-muted-foreground">
                    {m.uses.join(", ") || "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </>
  )
}
