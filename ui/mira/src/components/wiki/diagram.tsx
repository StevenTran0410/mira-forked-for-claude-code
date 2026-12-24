import { ArrowRight, Maximize2, ZoomIn, ZoomOut } from "lucide-react"
import { useEffect, useState } from "react"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Skeleton } from "@/components/ui/skeleton"
import type { Diagram } from "@/lib/api/knowledge"

import { RichText, SourceChips, StatusMark } from "./claims"
import { useIsDark, type Repo } from "./format"
import { renderMermaid, type DiagramImage } from "./mermaid"

/** undefined while drawing, null when it cannot be drawn. */
function useDiagramImage(code: string) {
  const dark = useIsDark()
  const key = `${dark}\n${code}`
  const [result, setResult] = useState<{
    key: string
    image: DiagramImage | null
  }>()
  useEffect(() => {
    if (!code) return
    let cancelled = false
    renderMermaid(code, dark)
      .catch(() => null)
      .then((image) => {
        if (!cancelled) setResult({ key, image })
      })
    return () => {
      cancelled = true
    }
  }, [code, dark, key])
  if (!code) return null
  return result?.key === key ? result.image : undefined
}

export function DiagramFigure({
  diagram,
  repo,
}: {
  diagram: Diagram
  repo: Repo
}) {
  const image = useDiagramImage(diagram.mermaid)
  const names = new Map(diagram.nodes.map((n) => [n.id, n.label]))
  const alt = `${diagram.title}. Its arrows are listed below the diagram.`
  return (
    <figure className="space-y-2">
      {image === undefined ? (
        <Skeleton className="h-64 w-full" />
      ) : image ? (
        <div className="relative rounded-lg border bg-card p-3">
          <img
            src={image.url}
            width={image.width}
            height={image.height}
            alt={alt}
            className="mx-auto h-auto max-h-[32rem] max-w-full object-contain"
          />
          <Enlarge image={image} title={diagram.title} alt={alt} />
        </div>
      ) : (
        diagram.edges.length > 0 && (
          <p role="status" className="text-sm text-muted-foreground">
            The diagram could not be drawn. Its arrows are listed below.
          </p>
        )
      )}
      <figcaption className="space-y-1 text-xs text-muted-foreground">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span className="inline-flex items-center gap-1.5">
            <span aria-hidden className="w-6 border-t-2 border-current" />
            Solid: checked against the source
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              aria-hidden
              className="w-6 border-t-2 border-dashed border-current"
            />
            Dashed: a reading, not proven
          </span>
        </div>
        {diagram.kind === "sequence" && (
          <p>Main path, traced by reading; it may not be complete.</p>
        )}
        {diagram.note && (
          <p>
            <RichText text={diagram.note} />
          </p>
        )}
      </figcaption>
      {diagram.edges.length > 0 && (
        <details open={image === null || undefined} className="text-sm">
          <summary className="cursor-pointer text-xs text-muted-foreground hover:text-foreground">
            Arrows and their sources ({diagram.edges.length})
          </summary>
          <ol className="mt-2 divide-y">
            {diagram.edges.map((edge, i) => (
              <li key={i} className="space-y-1 py-2">
                <div className="wrap-anywhere">
                  {names.get(edge.source)}
                  <ArrowRight aria-label="to" className="mx-1 inline size-3" />
                  {names.get(edge.target)}
                  {edge.label && (
                    <span className="text-muted-foreground">
                      : <RichText text={edge.label} />
                    </span>
                  )}
                  <StatusMark status={edge.status} reason={edge.reason} />
                </div>
                {edge.block && (
                  <div className="text-xs text-muted-foreground">
                    {edge.block}
                  </div>
                )}
                <SourceChips evidence={edge.evidence} repo={repo} />
              </li>
            ))}
          </ol>
        </details>
      )}
      {diagram.omitted.length > 0 && (
        <details className="text-xs text-muted-foreground">
          <summary className="cursor-pointer hover:text-foreground">
            Not shown in this diagram ({diagram.omitted.length})
          </summary>
          <ul className="mt-1 list-disc pl-5">
            {diagram.omitted.map((item, i) => (
              <li key={i} className="wrap-anywhere">
                {item}
              </li>
            ))}
          </ul>
        </details>
      )}
    </figure>
  )
}

function Enlarge({
  image,
  title,
  alt,
}: {
  image: DiagramImage
  title: string
  alt: string
}) {
  const [zoom, setZoom] = useState(1)
  return (
    <Dialog onOpenChange={() => setZoom(1)}>
      <DialogTrigger asChild>
        <Button
          variant="outline"
          size="icon-sm"
          aria-label={`Enlarge ${title}`}
          className="absolute top-2 right-2"
        >
          <Maximize2 aria-hidden />
        </Button>
      </DialogTrigger>
      <DialogContent className="flex h-[90svh] flex-col sm:max-w-[95vw]">
        <DialogTitle className="pr-8">{title}</DialogTitle>
        <DialogDescription className="sr-only">
          Zoom with the buttons and scroll to move around.
        </DialogDescription>
        <div className="flex items-center gap-1">
          <Button
            variant="outline"
            size="icon-sm"
            aria-label="Zoom out"
            disabled={zoom <= 0.25}
            onClick={() => setZoom(zoom / 1.25)}
          >
            <ZoomOut aria-hidden />
          </Button>
          <Button variant="outline" size="sm" onClick={() => setZoom(1)}>
            {Math.round(zoom * 100)}%
          </Button>
          <Button
            variant="outline"
            size="icon-sm"
            aria-label="Zoom in"
            disabled={zoom >= 4}
            onClick={() => setZoom(zoom * 1.25)}
          >
            <ZoomIn aria-hidden />
          </Button>
        </div>
        <div
          tabIndex={0}
          className="themed-scrollbar min-h-0 flex-1 overflow-auto rounded-md border bg-card"
        >
          <img
            src={image.url}
            alt={alt}
            style={{ width: image.width * zoom }}
            className="mx-auto max-w-none"
          />
        </div>
      </DialogContent>
    </Dialog>
  )
}
