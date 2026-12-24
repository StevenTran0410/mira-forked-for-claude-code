import { Loader2 } from "lucide-react"
import { useId, useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { shortCommit } from "@/components/wiki/format"
import { api } from "@/lib/api"
import type { RepoSetup, SetupEstimate } from "@/lib/api/knowledge"
import { useAuth } from "@/lib/auth-context"
import { useAsync } from "@/lib/hooks"
import { normalizeRepoOwner } from "@/lib/repo-key"
import { formatNumber } from "@/lib/review-text"

/** What to read of a repository, and what that would cost, before indexing it. */
export function RepoSetupTab({
  owner,
  repo,
  setup,
  indexing,
  onSaved,
  onIndex,
}: {
  owner: string
  repo: string
  setup: RepoSetup
  indexing: boolean
  onSaved: (setup: RepoSetup) => void
  onIndex: () => void
}) {
  const id = useId()
  const { user } = useAuth()
  const name = normalizeRepoOwner(owner)
  const { data: branches } = useAsync(
    () => api.getBranches(name, repo),
    [name, repo]
  )
  const [branch, setBranch] = useState(setup.branch)
  const [mode, setMode] = useState(setup.pinned ? "pinned" : "latest")
  const [pinned, setPinned] = useState(setup.pinned)
  const [ignore, setIgnore] = useState(setup.ignore.join("\n"))
  const [tests, setTests] = useState(setup.include_tests)
  const [estimate, setEstimate] = useState<SetupEstimate | null>(null)
  const [busy, setBusy] = useState<"" | "save" | "estimate" | "index">("")

  const draft = (text = ignore): RepoSetup => ({
    branch,
    pinned: mode === "pinned" ? pinned.trim() : "",
    ignore: text.split("\n").filter((line) => line.trim()),
    include_tests: tests,
  })

  const count = async (text = ignore) => {
    setBusy("estimate")
    try {
      setEstimate(await api.estimateSetup(name, repo, draft(text)))
    } catch {
      toast.error("Could not count. Check the branch, commit and patterns.")
    }
    setBusy("")
  }

  const save = async (index: boolean) => {
    setBusy(index ? "index" : "save")
    try {
      onSaved(await api.saveSetup(name, repo, draft()))
      if (index) onIndex()
      else toast.success("Saved. Index again to apply it.")
    } catch {
      toast.error("Could not save. Check the commit and the patterns.")
    }
    setBusy("")
  }

  const leaveOut = (folder: string) => {
    const text = [ignore.trimEnd(), `/${folder}/`].filter(Boolean).join("\n")
    setIgnore(text)
    count(text)
  }

  const locked = !user?.is_admin || !!busy
  const spin = (what: typeof busy) =>
    busy === what && <Loader2 aria-hidden className="animate-spin" />
  return (
    <Card>
      <CardHeader>
        <CardTitle>Repository setup</CardTitle>
        <CardDescription>
          What the index, new wikis and audits read. Pull request reviews always
          read the pull request itself.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4 text-sm">
        <div className="grid gap-4 md:grid-cols-3">
          <div className="space-y-1">
            <label htmlFor={`${id}-branch`} className="font-medium">
              Branch
            </label>
            <Select
              value={branch || branches?.[0] || ""}
              onValueChange={setBranch}
              disabled={locked || !branches || mode === "pinned"}
            >
              <SelectTrigger id={`${id}-branch`} className="w-full">
                <SelectValue placeholder="Loading branches…" />
              </SelectTrigger>
              <SelectContent>
                {branches?.map((b) => (
                  <SelectItem key={b} value={b}>
                    {b}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-mode`} className="font-medium">
              Version
            </label>
            <Select value={mode} onValueChange={setMode} disabled={locked}>
              <SelectTrigger id={`${id}-mode`} className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="latest">Follow the newest commit</SelectItem>
                <SelectItem value="pinned">Stay on a tag or commit</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-pinned`} className="font-medium">
              Tag or commit
            </label>
            <Input
              id={`${id}-pinned`}
              value={pinned}
              onChange={(e) => setPinned(e.target.value)}
              disabled={locked || mode !== "pinned"}
              placeholder="v1.2 or a1b2c3d"
              maxLength={200}
              className="font-mono"
            />
          </div>
        </div>

        <div className="space-y-1">
          <label htmlFor={`${id}-ignore`} className="font-medium">
            Files to leave out, one pattern per line
          </label>
          <Textarea
            id={`${id}-ignore`}
            rows={5}
            value={ignore}
            onChange={(e) => setIgnore(e.target.value)}
            disabled={locked}
            placeholder={"**/*.gen.ts\nlegacy/\n/docs/archive/"}
            className="font-mono text-xs"
          />
          <p className="text-muted-foreground">
            As in .gitignore. Dependencies, build output, lock files and images
            are always left out.
          </p>
        </div>

        <label className="flex items-start gap-2">
          <Checkbox
            checked={tests}
            onCheckedChange={(value) => setTests(value === true)}
            disabled={locked}
          />
          <span>
            Let the model describe test files too
            <span className="block text-muted-foreground">
              Without it tests stay in the code map, so it is known what they
              cover, but cost no model calls.
            </span>
          </span>
        </label>

        {user?.is_admin && (
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => count()}
              disabled={locked}
            >
              {spin("estimate")} Estimate
            </Button>
            <Button
              size="sm"
              variant="outline"
              onClick={() => save(false)}
              disabled={locked}
            >
              {spin("save")} Save
            </Button>
            <Button
              size="sm"
              onClick={() => save(true)}
              disabled={locked || indexing}
            >
              {spin("index")} Save and index everything
            </Button>
          </div>
        )}

        {estimate && (
          <Estimate value={estimate} locked={locked} onLeaveOut={leaveOut} />
        )}
      </CardContent>
    </Card>
  )
}

function Estimate({
  value,
  locked,
  onLeaveOut,
}: {
  value: SetupEstimate
  locked: boolean
  onLeaveOut: (folder: string) => void
}) {
  return (
    <div role="status" className="space-y-3 rounded-lg border p-3">
      <p>
        <span className="font-medium">{formatNumber(value.files)} files</span>{" "}
        at {value.ref} ({shortCommit(value.commit)}),{" "}
        {formatNumber(value.tests)} of them tests. Your patterns leave out{" "}
        {formatNumber(value.ignored)} more. The model describes{" "}
        {formatNumber(value.described)} files in about{" "}
        <span className="font-medium">{formatNumber(value.calls)} calls</span>.
      </p>
      {value.patterns.length > 0 && (
        <ul className="space-y-0.5 text-muted-foreground">
          {value.patterns.map((p) => (
            <li key={p.pattern}>
              <code className="wrap-anywhere">{p.pattern}</code>:{" "}
              {p.files ? `${formatNumber(p.files)} files` : "matches nothing"}
            </li>
          ))}
        </ul>
      )}
      <div>
        <p className="font-medium">Largest folders</p>
        <ul className="divide-y">
          {value.folders.map((f) => (
            <li key={f.path} className="flex items-center gap-3 py-1">
              <code className="min-w-0 flex-1 wrap-anywhere">{f.path}</code>
              <span className="text-muted-foreground tabular-nums">
                {formatNumber(f.files)}
              </span>
              <Button
                size="sm"
                variant="ghost"
                disabled={locked}
                onClick={() => onLeaveOut(f.path)}
                aria-label={`Leave out ${f.path}`}
              >
                Leave out
              </Button>
            </li>
          ))}
        </ul>
      </div>
    </div>
  )
}
