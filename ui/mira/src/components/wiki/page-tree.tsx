import { CircleAlert, History, Search } from "lucide-react"
import { useState } from "react"
import { Link } from "react-router"

import { Input } from "@/components/ui/input"
import { cn } from "@/lib/utils"

import type { PageEntry } from "./format"

export function PageTree({
  entries,
  bookId,
  current,
  findings,
  onNavigate,
}: {
  entries: PageEntry[]
  bookId: number
  current: string
  // Open findings per page slug.
  findings: Record<string, unknown[]>
  onNavigate?: () => void
}) {
  const [query, setQuery] = useState("")
  const needle = query.trim().toLowerCase()
  const shown = entries.filter((e) =>
    e.page.title.toLowerCase().includes(needle)
  )
  return (
    <div className="space-y-3">
      <div className="relative">
        <Search
          aria-hidden
          className="absolute top-1/2 left-2 size-3.5 -translate-y-1/2 text-muted-foreground"
        />
        <Input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search titles"
          aria-label="Search pages by title"
          className="pl-7"
        />
      </div>
      <ul className="space-y-0.5 text-sm">
        {shown.map(({ number, depth, page }) => (
          <li key={page.slug}>
            <Link
              to={`/wiki/${bookId}/${encodeURIComponent(page.slug)}`}
              onClick={onNavigate}
              aria-current={page.slug === current ? "page" : undefined}
              style={{ paddingLeft: `${depth * 0.875 + 0.5}rem` }}
              className={cn(
                "flex gap-2 rounded-md py-1.5 pr-2 hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
                page.slug === current
                  ? "bg-muted font-semibold"
                  : "text-muted-foreground hover:text-foreground"
              )}
            >
              <span className="shrink-0 tabular-nums">{number}</span>
              <span className="min-w-0 flex-1 wrap-anywhere">{page.title}</span>
              {page.state === "stale" && (
                <span title="Stale page" className="mt-0.5 shrink-0">
                  <History
                    aria-hidden
                    className="size-3.5 text-amber-600 dark:text-amber-400"
                  />
                  <span className="sr-only">Stale page</span>
                </span>
              )}
              {!!findings[page.slug]?.length && (
                <span title="Open findings" className="mt-0.5 shrink-0">
                  <CircleAlert
                    aria-hidden
                    className="size-3.5 text-destructive"
                  />
                  <span className="sr-only">Has open findings</span>
                </span>
              )}
            </Link>
          </li>
        ))}
      </ul>
      {!shown.length && (
        <p className="text-sm text-muted-foreground">No page title matches.</p>
      )}
    </div>
  )
}
