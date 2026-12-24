import type { Coverage } from "@/lib/api/knowledge"
import { formatNumber } from "@/lib/review-text"

export function CoverageBar({
  counts,
  unit,
}: {
  counts: Coverage["units"]
  unit: string
}) {
  const total = counts.covered + counts.pending + counts.failed
  const text = `${formatNumber(counts.covered)} of ${formatNumber(total)} ${unit} covered, ${formatNumber(counts.pending)} pending, ${formatNumber(counts.failed)} failed`
  const width = (n: number) => ({ width: `${total ? (n / total) * 100 : 0}%` })
  return (
    <div className="space-y-1">
      {/* Pending is the empty rest of the track; the sentence says it too. */}
      <div
        aria-hidden
        className="flex h-2 overflow-hidden rounded-full bg-muted"
      >
        <div className="bg-emerald-600" style={width(counts.covered)} />
        <div className="bg-destructive" style={width(counts.failed)} />
      </div>
      <p className="text-xs text-muted-foreground tabular-nums">{text}</p>
    </div>
  )
}
