import {
  Check,
  ChevronDown,
  GitBranch,
  Loader2,
  Pin,
  RotateCcw,
} from "lucide-react"
import { Popover } from "radix-ui"
import { useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api"
import type { RepoSetup } from "@/lib/api/knowledge"
import { useAuth } from "@/lib/auth-context"
import { normalizeRepoOwner } from "@/lib/repo-key"
import { cn } from "@/lib/utils"

/** The branch the index, new wikis and audits read; choosing one saves it. */
export function BranchPicker({
  owner,
  repo,
  setup,
  onSaved,
}: {
  owner: string
  repo: string
  // Read when the list opens if the caller does not have it.
  setup: RepoSetup | string
  onSaved: (setup: RepoSetup) => void
}) {
  const { user } = useAuth()
  const name = normalizeRepoOwner(owner)
  const [open, setOpen] = useState(false)
  const [branches, setBranches] = useState<string[] | null>(null)
  const [loading, setLoading] = useState(false)
  const [query, setQuery] = useState("")
  const pinned = typeof setup === "string" ? "" : setup.pinned
  const current = typeof setup === "string" ? setup : setup.branch

  const load = async () => {
    setLoading(true)
    try {
      setBranches(await api.getBranches(name, repo))
    } catch {
      toast.error("Could not list the branches.")
    }
    setLoading(false)
  }

  const choose = async (branch: string) => {
    setOpen(false)
    try {
      const before =
        typeof setup === "string" ? await api.getSetup(name, repo) : setup
      onSaved(
        await api.saveSetup(name, repo, { ...before, branch, pinned: "" })
      )
      toast.success(`Branch is now ${branch}. Index again to read it.`)
    } catch {
      toast.error("Could not change the branch.")
    }
  }

  const label = pinned || current || "Default branch"
  const shown = branches?.filter((b) =>
    b.toLowerCase().includes(query.trim().toLowerCase())
  )
  const active = current || branches?.[0]
  return (
    <Popover.Root
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        setQuery("")
        if (next && !branches) load()
      }}
    >
      <Popover.Trigger asChild>
        <Button
          variant="outline"
          size="sm"
          disabled={!user?.is_admin}
          aria-label={`Branch of ${repo}: ${label}`}
          className="max-w-64"
        >
          {pinned ? <Pin aria-hidden /> : <GitBranch aria-hidden />}
          <span className="truncate">{label}</span>
          <ChevronDown aria-hidden />
        </Button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="start"
          sideOffset={4}
          className="z-50 w-72 rounded-md border bg-popover p-2 text-sm text-popover-foreground shadow-md"
        >
          <div className="flex gap-1">
            <Input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search branch…"
              aria-label="Search branch"
              className="h-8"
            />
            <Button
              variant="outline"
              size="icon-sm"
              onClick={load}
              disabled={loading}
              aria-label="Read the branches from GitHub again"
            >
              {loading ? (
                <Loader2 aria-hidden className="animate-spin" />
              ) : (
                <RotateCcw aria-hidden />
              )}
            </Button>
          </div>
          <ul className="mt-2 themed-scrollbar max-h-64 overflow-y-auto">
            {shown?.map((branch) => (
              <li key={branch}>
                <button
                  type="button"
                  onClick={() => choose(branch)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded px-2 py-1.5 text-left hover:bg-accent focus-visible:bg-accent focus-visible:outline-none",
                    branch === active && !pinned && "font-medium"
                  )}
                >
                  <Check
                    aria-hidden
                    className={cn(
                      "size-3.5 shrink-0",
                      (branch !== active || pinned) && "invisible"
                    )}
                  />
                  <span className="min-w-0 flex-1 truncate" title={branch}>
                    {branch}
                  </span>
                  {branch === branches?.[0] && (
                    <span className="text-xs text-muted-foreground">
                      default
                    </span>
                  )}
                </button>
              </li>
            ))}
          </ul>
          {shown?.length === 0 && (
            <p className="py-3 text-center text-muted-foreground">
              No branch matches.
            </p>
          )}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
}
