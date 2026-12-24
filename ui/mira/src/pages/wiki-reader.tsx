import {
  ArrowLeft,
  ArrowRight,
  Download,
  List,
  TriangleAlert,
} from "lucide-react"
import { useState } from "react"
import { Link, useParams } from "react-router"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { TooltipProvider } from "@/components/ui/tooltip"
import {
  RichText,
  SourceChips,
  SourceNumbers,
  StatusMark,
} from "@/components/wiki/claims"
import { DiagramFigure } from "@/components/wiki/diagram"
import {
  numberPages,
  shortCommit,
  uniqueSources,
  type PageEntry,
} from "@/components/wiki/format"
import { PageTree } from "@/components/wiki/page-tree"
import { StartDialog } from "@/components/wiki/start-dialog"
import { api } from "@/lib/api"
import { findingsLink } from "@/lib/api/findings"
import type { BookDetail, BookSection, Statement } from "@/lib/api/knowledge"
import { useAuth } from "@/lib/auth-context"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { SEVERITY_STYLES } from "@/lib/review-text"

export function WikiReaderPage() {
  const { id = "" } = useParams()
  return <Reader key={id} id={id} />
}

function Reader({ id }: { id: string }) {
  const { slug } = useParams()
  const { data, error } = useAsync(() => api.getBook(id), [id])
  const [drawer, setDrawer] = useState(false)
  const entries = data ? numberPages(data.book.pages) : []
  const index = Math.max(
    entries.findIndex((e) => e.page.slug === slug),
    0
  )
  const entry = entries[index]
  useDocumentTitle(
    entry && data ? `${entry.page.title} · ${data.book.repo}` : "Wiki"
  )

  if (!data) {
    return (
      <div className="space-y-4 p-4 sm:p-6">
        {error ? (
          <p role="alert" className="text-sm text-destructive">
            {/API error (404|422)/.test(error)
              ? "This wiki does not exist."
              : "Could not load the wiki. Reload the page to try again."}{" "}
            <Link to="/wiki" className="underline">
              All wikis
            </Link>
          </p>
        ) : (
          <div aria-busy="true" className="space-y-4">
            <Skeleton className="h-8 w-1/2" />
            <Skeleton className="h-64 w-full" />
          </div>
        )}
      </div>
    )
  }
  if (!entry) {
    return <p className="p-6 text-sm">This wiki has no pages.</p>
  }

  const outline = outlineOf(entry)
  return (
    <TooltipProvider>
      {/* The 3rem is the app header; each column scrolls on its own. */}
      <div className="@container flex h-[calc(100svh-3rem)]">
        <nav
          aria-label="Pages"
          className="hidden themed-scrollbar w-60 shrink-0 overflow-y-auto border-r p-3 @3xl:block"
        >
          <PageTree
            entries={entries}
            bookId={data.id}
            current={entry.page.slug}
            findings={data.findings}
          />
        </nav>

        <div
          key={entry.page.slug}
          className="themed-scrollbar min-w-0 flex-1 overflow-y-auto"
        >
          <article className="mx-auto max-w-[72ch] space-y-8 px-4 py-6 text-[15px] leading-7 sm:px-8">
            <div className="flex items-center justify-between gap-2 text-sm">
              <Sheet open={drawer} onOpenChange={setDrawer}>
                <SheetTrigger asChild>
                  <Button variant="outline" size="sm" className="@3xl:hidden">
                    <List aria-hidden /> Pages
                  </Button>
                </SheetTrigger>
                <SheetContent side="left" className="overflow-y-auto p-4">
                  <SheetTitle>Pages</SheetTitle>
                  <SheetDescription className="sr-only">
                    Pages of this wiki
                  </SheetDescription>
                  <PageTree
                    entries={entries}
                    bookId={data.id}
                    current={entry.page.slug}
                    findings={data.findings}
                    onNavigate={() => setDrawer(false)}
                  />
                </SheetContent>
              </Sheet>
              <span className="max-@3xl:hidden min-w-0 truncate text-muted-foreground">
                {data.book.owner}/{data.book.repo}
              </span>
              <Button variant="outline" size="sm" asChild>
                <a href={api.bookExportUrl(data.id)} download>
                  <Download aria-hidden /> Export Markdown
                </a>
              </Button>
            </div>
            <PageBody data={data} entry={entry} />
            <PageFindings data={data} slug={entry.page.slug} />
            <Pager
              bookId={data.id}
              previous={entries[index - 1]}
              next={entries[index + 1]}
            />
          </article>
        </div>

        <nav
          aria-label="On this page"
          className="hidden themed-scrollbar w-52 shrink-0 overflow-y-auto p-4 text-sm @6xl:block"
        >
          <h2 className="mb-2 font-medium">On this page</h2>
          <ul className="space-y-1 border-l">
            {outline.map((item) => (
              <li key={item.id}>
                <a
                  href={`#${item.id}`}
                  className="block py-0.5 pl-3 wrap-anywhere text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                >
                  {item.title.replaceAll("`", "")}
                </a>
              </li>
            ))}
          </ul>
        </nav>
      </div>
    </TooltipProvider>
  )
}

// A statement is one sentence; the data has no paragraphs of its own.
const SENTENCES_PER_PARAGRAPH = 4

function Prose({
  statements,
  book,
}: {
  statements: Statement[]
  book: BookDetail["book"]
}) {
  const sources = uniqueSources(statements.flatMap((s) => s.evidence))
  const paragraphs: Statement[][] = []
  statements.forEach((statement, i) => {
    if (i % SENTENCES_PER_PARAGRAPH === 0) paragraphs.push([])
    paragraphs[paragraphs.length - 1].push(statement)
  })
  return (
    <>
      {paragraphs.map((sentences, i) => (
        <p key={i} className="wrap-anywhere">
          {sentences.map((s, j) => (
            <span
              key={j}
              className={
                s.status === "stale"
                  ? "underline decoration-amber-500 decoration-dotted underline-offset-4"
                  : undefined
              }
            >
              <RichText text={s.text} />
              <SourceNumbers
                evidence={s.evidence}
                sources={sources}
                repo={book}
              />
              {/* Checked sentences are the normal case; only the others are marked. */}
              {s.status !== "proven" && s.status !== "supported" && (
                <StatusMark status={s.status} reason={s.reason} />
              )}{" "}
            </span>
          ))}
        </p>
      ))}
      {sources.length > 0 && (
        <details className="text-xs text-muted-foreground">
          <summary className="cursor-pointer hover:text-foreground">
            {sources.length === 1 ? "1 source" : `${sources.length} sources`}
          </summary>
          <SourceChips evidence={sources} repo={book} className="mt-2" />
        </details>
      )}
    </>
  )
}

const shownSections = (sections: BookSection[]) =>
  sections.filter((s) => s.statements.length || s.tables.length)

function outlineOf({ page }: PageEntry) {
  const sections = shownSections(page.sections).map((s, i) => ({
    id: `section-${i}`,
    title: s.heading,
  }))
  const diagrams = page.diagrams.map((d, i) => ({
    id: `diagram-${i}`,
    title: d.title,
  }))
  // Diagrams sit after the opening section, so the outline does too.
  return [...sections.slice(0, 1), ...diagrams, ...sections.slice(1)]
}

function PageBody({ data, entry }: { data: BookDetail; entry: PageEntry }) {
  const { book } = data
  const { page, number } = entry
  const sections = shownSections(page.sections)
  const statements = sections.flatMap((s) => s.statements)
  const checked = statements.filter(
    (s) => s.status === "proven" || s.status === "supported"
  ).length
  const removed = data.removed[page.slug] ?? 0
  const imported = book.origin === "imported"
  const moved = !!data.head && data.head !== book.commit
  const { user } = useAuth()

  const section = (s: BookSection, i: number) => (
    <section
      key={i}
      id={`section-${i}`}
      className="scroll-mt-4 space-y-4 border-t pt-6"
    >
      <h2 className="text-xl leading-7 font-semibold tracking-tight">
        <RichText text={s.heading} />
      </h2>
      {/* An imported report is a list of entries, not prose. */}
      {imported ? (
        <ul className="list-disc space-y-2 pl-5">
          {s.statements.map((statement, j) => (
            <li key={j} className="wrap-anywhere">
              <RichText text={statement.text} />
              <SourceChips
                evidence={statement.evidence}
                repo={book}
                className="mt-1"
              />
            </li>
          ))}
        </ul>
      ) : (
        <Prose statements={s.statements} book={book} />
      )}
      {s.tables.map((table, j) => (
        <div key={j} className="space-y-1.5">
          <div className="overflow-x-auto rounded-lg border">
            <Table className="text-sm">
              <TableHeader>
                <TableRow>
                  {table.columns.map((column, c) => (
                    <TableHead key={c}>
                      <RichText text={column} />
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {table.rows.map((row, r) => (
                  <TableRow key={r}>
                    {table.columns.map((_, c) => (
                      <TableCell
                        key={c}
                        className="align-top whitespace-normal"
                      >
                        <RichText text={row[c] ?? ""} />
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
          <SourceChips evidence={table.evidence} repo={book} />
        </div>
      ))}
    </section>
  )

  return (
    <>
      {imported && (
        <div
          role="note"
          className="flex gap-2 rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm"
        >
          <TriangleAlert aria-hidden className="mt-1.5 size-4 shrink-0" />
          <p>
            Imported from an earlier report. Its statements were not checked
            against the source.
          </p>
        </div>
      )}
      <header className="space-y-3">
        <h1 className="text-3xl leading-9 font-semibold tracking-tight text-balance">
          <span className="mr-3 text-muted-foreground tabular-nums">
            {number}
          </span>
          {page.title}
        </h1>
        {page.purpose && (
          <p className="text-muted-foreground">
            <RichText text={page.purpose} />
          </p>
        )}
        <dl className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted-foreground tabular-nums">
          {[
            // Spelled out below when the pages were compared with another one.
            ...(moved ? [] : [["Commit", shortCommit(book.commit)]]),
            ["Statements checked", `${checked} of ${statements.length}`],
            ["Files read", page.files_read.length],
          ].map(([label, value]) => (
            <div key={label} className="flex gap-1.5">
              <dt>{label}</dt>
              <dd className="font-medium text-foreground">{value}</dd>
            </div>
          ))}
        </dl>
        {moved && (
          <p className="text-xs text-muted-foreground">
            Written at commit{" "}
            <span className="font-mono">{shortCommit(book.commit)}</span>,
            compared with{" "}
            <span className="font-mono">{shortCommit(data.head)}</span>.
          </p>
        )}
        {page.files_read.length > 0 && (
          <details className="text-xs text-muted-foreground">
            <summary className="cursor-pointer hover:text-foreground">
              Relevant source files
            </summary>
            <ul className="mt-1 font-mono">
              {page.files_read.map((file) => (
                <li key={file} className="wrap-anywhere">
                  {file}
                </li>
              ))}
            </ul>
          </details>
        )}
        {(page.state !== "ok" || page.note) && (
          <p className="rounded-lg bg-muted p-3 text-sm">
            {page.state !== "ok" && (
              <strong className="mr-1">This page is {page.state}.</strong>
            )}
            {page.note}
          </p>
        )}
        {page.state === "stale" && (
          <div className="space-y-2 rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm">
            <p>
              Its source changed after it was written. Refresh it by generating
              the wiki again; unchanged pages cost nothing.
            </p>
            {user?.is_admin && (
              <StartDialog
                kind="books"
                label="Generate again"
                title="Generate a wiki"
                preset={book}
              />
            )}
          </div>
        )}
        {page.not_found.length > 0 && (
          <div className="text-sm">
            <h2 className="font-medium">Not determined</h2>
            <ul className="list-disc pl-5 text-muted-foreground">
              {page.not_found.map((item, i) => (
                <li key={i} className="wrap-anywhere">
                  <RichText text={item} />
                </li>
              ))}
            </ul>
          </div>
        )}
      </header>

      {sections.slice(0, 1).map(section)}
      {page.diagrams.map((diagram, i) => (
        <section
          key={i}
          id={`diagram-${i}`}
          className="scroll-mt-4 space-y-3 border-t pt-6"
        >
          <h2 className="text-xl leading-7 font-semibold tracking-tight">
            <RichText text={diagram.title} />
          </h2>
          <DiagramFigure diagram={diagram} repo={book} />
        </section>
      ))}
      {sections.slice(1).map((s, i) => section(s, i + 1))}

      {entry.number === "1" && book.uncovered_modules.length > 0 && (
        <section className="border-t pt-6 text-sm">
          <h2 className="font-medium">Modules no page covers</h2>
          <ul className="list-disc pl-5 font-mono text-muted-foreground">
            {book.uncovered_modules.map((m) => (
              <li key={m} className="wrap-anywhere">
                {m}
              </li>
            ))}
          </ul>
        </section>
      )}
      {removed > 0 && (
        <p className="border-t pt-3 text-xs text-muted-foreground">
          {removed === 1
            ? "1 statement was removed from this page because it failed"
            : `${removed} statements were removed from this page because they failed`}{" "}
          the check against the source.
        </p>
      )}
    </>
  )
}

function PageFindings({ data, slug }: { data: BookDetail; slug: string }) {
  const findings = data.findings[slug]
  if (!findings?.length) return null
  const { owner, repo } = data.book
  return (
    <section className="space-y-2 border-t pt-4 text-sm">
      <h2 className="font-medium">
        Open findings in this page&apos;s files ({findings.length})
      </h2>
      <ul className="space-y-1">
        {findings.map((f) => (
          <li key={f.id} className="flex flex-wrap items-center gap-2">
            <Badge variant="secondary" className={SEVERITY_STYLES[f.severity]}>
              {f.severity}
            </Badge>
            <Link
              to={findingsLink(owner, repo, { file: f.path })}
              className="min-w-0 wrap-anywhere underline underline-offset-2"
            >
              <RichText text={f.title} />{" "}
              <code className="font-mono text-xs text-muted-foreground">
                {f.path}
                {f.line > 0 && `:${f.line}`}
              </code>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  )
}

function Pager({
  bookId,
  previous,
  next,
}: {
  bookId: number
  previous?: PageEntry
  next?: PageEntry
}) {
  const link = (entry: PageEntry, forward: boolean) => (
    <Link
      to={`/wiki/${bookId}/${encodeURIComponent(entry.page.slug)}`}
      className={`flex max-w-[48%] items-center gap-2 rounded-lg border p-3 hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none ${forward ? "ml-auto text-right" : ""}`}
    >
      {!forward && <ArrowLeft aria-hidden className="size-4 shrink-0" />}
      <span className="min-w-0 wrap-anywhere">
        <span className="block text-xs text-muted-foreground">
          {forward ? "Next" : "Previous"}
        </span>
        {entry.number} {entry.page.title}
      </span>
      {forward && <ArrowRight aria-hidden className="size-4 shrink-0" />}
    </Link>
  )
  return (
    <nav
      aria-label="Previous and next page"
      className="flex justify-between gap-3 border-t pt-4 text-sm"
    >
      {previous && link(previous, false)}
      {next && link(next, true)}
    </nav>
  )
}
