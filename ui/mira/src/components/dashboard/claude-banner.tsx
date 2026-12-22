import { TriangleAlert } from "lucide-react"
import { Link } from "react-router"

import { Time } from "@/components/dashboard/job-state"
import { api } from "@/lib/api"
import { useAuth } from "@/lib/auth-context"
import { useAsync } from "@/lib/hooks"
import { explain } from "@/lib/review-text"

/** Problems that stop or stopped reviews; renders nothing while all is well. */
export function ReviewHealthBanner() {
  const { user } = useAuth()
  const { data: status } = useAsync(
    () => api.getClaudeStatus().catch(() => null),
    []
  )
  const { data: recent } = useAsync(
    () => api.listReviewJobs({ limit: 20 }).catch(() => null),
    []
  )

  const last = recent?.jobs.find(
    (j) =>
      j.kind !== "index" &&
      ["completed", "incomplete", "failed"].includes(j.state)
  )
  const settings = user?.is_admin
    ? { to: "/settings/claude", label: "Claude Code settings" }
    : undefined

  return (
    <>
      {status?.pause && (
        <Alert link={settings}>
          Claude is paused on the usage limit. Work resumes{" "}
          <Time at={status.pause.until} />.
        </Alert>
      )}
      {status?.in_use && !status.logged_in && (
        <Alert link={settings}>
          {status.installed
            ? "Claude Code is not logged in, so reviews cannot run."
            : `Claude Code is not available: ${status.error || "not installed"}.`}
        </Alert>
      )}
      {last?.state === "failed" && (
        <Alert link={{ to: `/reviews/${last.id}`, label: "Details" }}>
          The last review failed ({last.owner}/{last.repo} #{last.pr_number}).{" "}
          {explain(last.reason_code, last.reason).title}
        </Alert>
      )}
    </>
  )
}

function Alert({
  children,
  link,
}: {
  children: React.ReactNode
  link?: { to: string; label: string }
}) {
  return (
    <div
      role="alert"
      className="flex items-start gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-sm"
    >
      <TriangleAlert
        aria-hidden
        className="mt-0.5 size-4 shrink-0 text-amber-700 dark:text-amber-300"
      />
      <p className="min-w-0 flex-1 wrap-anywhere">{children}</p>
      {link && (
        <Link
          to={link.to}
          className="shrink-0 text-xs font-medium underline underline-offset-2"
        >
          {link.label}
        </Link>
      )}
    </div>
  )
}
