// Labels and plain-language texts for review jobs.

interface Explanation {
  title: string
  next: string
}

const RETRY =
  "Retry the review, or comment the review command on the pull request."
const NOTHING = "Nothing to do."

export const STATE_LABELS: Record<string, string> = {
  queued: "Queued",
  running: "Running",
  paused: "Paused",
  completed: "Completed",
  incomplete: "Incomplete",
  failed: "Failed",
  skipped: "Skipped",
}

export const KIND_LABELS: Record<string, string> = {
  review: "Review",
  review_rest: "Remaining files",
  ask: "Question",
  index: "Indexing",
  book: "Wiki",
  audit: "Repository audit",
}

export const ENGINE_LABELS: Record<string, string> = {
  builtin: "Built-in",
  claude_code: "Claude Code",
}

export const REASONS: Record<string, Explanation> = {
  usage_limit: {
    title: "The Claude usage limit is reached.",
    next: "The job resumes by itself after the limit resets. An admin can resume it now from the Claude Code settings.",
  },
  files_skipped: {
    title: "Some files were not reviewed in this pass.",
    next: "Files over the pass limit follow in the next pass. A file that is too large by itself needs a person.",
  },
  budget_or_failures: {
    title: "The job stopped before everything was covered.",
    next: "Start it again with a budget: finished parts are kept and cost nothing.",
  },
  files_left: {
    title: "The previous pass left files over.",
    next: "It starts by itself.",
  },
  busy: {
    title: "Waiting for another review of this pull request to finish.",
    next: "It starts by itself.",
  },
  superseded: {
    title: "A newer job replaced this one.",
    next: NOTHING,
  },
  subscription_account_missing: {
    title: "No GitHub account is set for the Claude subscription.",
    next: "Set the GitHub account in the Claude Code settings, or use API key mode.",
  },
  subscription_author: {
    title:
      "In subscription mode only pull requests and commands of the configured GitHub account are served.",
    next: "Use API key mode to cover other authors.",
  },
  repo_removed: {
    title: "The repository was removed before the job could run.",
    next: "Add the repository again if it should still be reviewed.",
  },
  interrupted: {
    title: "The server restarted during this job too many times.",
    next: "Check the server logs, then retry.",
  },
  no_provider: {
    title: "The code host of this repository is not configured.",
    next: "Configure its credentials on the server, then retry.",
  },
  auto_index_off: {
    title: "Automatic indexing is off for this deployment.",
    next: "Start indexing from the repository page when you want it.",
  },
  no_index_runner: {
    title: "The server cannot run indexing jobs.",
    next: "Restart the server, then retry.",
  },
  no_remaining: { title: "No files were left to review.", next: NOTHING },
  pr_closed: {
    title: "The pull request was closed before the review could run.",
    next: NOTHING,
  },
  paused_label: {
    title: "Reviews are paused on this pull request.",
    next: "Remove the pause label, then ask for a review again.",
  },
  already_reviewed: {
    title: "An earlier run already covered this commit.",
    next: NOTHING,
  },
  permission_check_failed: {
    title: "The permission of the person who asked could not be checked.",
    next: "Check the code host credentials, then comment the command again.",
  },
  all_chunks_failed: {
    title: "No part of the change could be reviewed.",
    next: RETRY,
  },
  delivery_failed: {
    title: "Not every finding was confirmed as posted.",
    next: "Check the pull request, then retry if findings are missing.",
  },
  walkthrough_not_posted: {
    title: "The summary comment could not be posted.",
    next: "Check the code host permissions, then retry.",
  },
  chunks_failed: {
    title: "Part of the change could not be reviewed.",
    next: RETRY,
  },
  security_failed: {
    title: "The security pass failed.",
    next: RETRY,
  },
  skipped: { title: "The review was skipped.", next: NOTHING },
  merge_conflict: {
    title: "The pull request has merge conflicts.",
    next: "Resolve the conflicts and push.",
  },
  empty_diff: { title: "The change is empty.", next: NOTHING },
  no_new_commits: {
    title: "There are no commits since the last review.",
    next: NOTHING,
  },
  no_reviewable_files: {
    title: "The change has no files that can be reviewed.",
    next: NOTHING,
  },
  all_filtered: {
    title: "The file filters excluded every changed file.",
    next: "Check the filter settings if this is unexpected.",
  },
  size_limits: {
    title: "The change is larger than the review limits.",
    next: "Split the pull request or raise the limits.",
  },
  blocked: {
    title: "The author is on the blocklist.",
    next: "Change the blocklist if this author should be reviewed.",
  },
  not_allowed: {
    title: "The author is not on the allowlist.",
    next: "Add the author to the allowlist if this should be reviewed.",
  },
  base_branch: {
    title: "The destination branch is outside the auto-review policy.",
    next: "Change the policy, or ask for a review by comment.",
  },
  sync: {
    title: "Automatic reviews of new commits are turned off.",
    next: "Ask for a review by comment, or turn on review on every push.",
  },
  ignore: {
    title: "The description asks to ignore this pull request.",
    next: "Remove the ignore command from the description.",
  },
  paused: {
    title: "Reviews are paused on this pull request.",
    next: "Resume reviews, then ask for one.",
  },
  denied: {
    title: "The command policy did not allow this request.",
    next: "Ask someone who is allowed to run the command.",
  },
  provider_error: {
    title: "The code host did not answer as expected.",
    next: RETRY,
  },
  config_error: {
    title: "The configuration is not valid.",
    next: "Fix the configuration named in the details, then retry.",
  },
  internal_error: {
    title: "Something went wrong on the server.",
    next: "Check the server logs, then retry.",
  },
  claude_usage_limit: {
    title: "The Claude usage limit is reached.",
    next: "Wait for the limit to reset, then retry.",
  },
  claude_command_not_found: {
    title: "Claude Code is not installed.",
    next: "Install it in the runner, or set claude.command in the deployment config.",
  },
  claude_not_logged_in: {
    title: "Claude Code is not signed in.",
    next: "Sign in on the runner. The review starts by itself within 15 minutes.",
  },
  claude_rate_limited: {
    title: "Claude was busy or rate limited.",
    next: "Retry in a few minutes.",
  },
  claude_model_unavailable: {
    title: "The configured model is not available.",
    next: "Pick sonnet, opus or haiku in the settings, then retry.",
  },
  claude_credit_exhausted: {
    title: "The Claude credit or spend limit is used up.",
    next: "Add credit or raise the limit, then retry.",
  },
  claude_timeout: {
    title: "Claude Code timed out.",
    next: "Raise the timeout in the Claude Code settings, or make the change smaller.",
  },
  claude_max_turns: {
    title: "Claude Code reached its turn limit.",
    next: "Raise the turn limit in the Claude Code settings, then retry.",
  },
  claude_schema_failed: {
    title: "Claude did not return a usable result.",
    next: RETRY,
  },
  claude_malformed_output: {
    title: "Claude did not return a usable result.",
    next: RETRY,
  },
  claude_prompt_too_large: {
    title: "The change is too large for Claude.",
    next: "Split it into smaller pull requests.",
  },
  claude_exit_failed: {
    title: "Claude Code stopped with an error.",
    next: "Check the server logs, then retry.",
  },
  claude_runner_unreachable: {
    title: "The Claude runner is unreachable.",
    next: "Check that the runner is running and its secret matches, then retry.",
  },
  claude_bad_checkout: {
    title: "The repository checkout could not be opened.",
    next: "Check that the server and the runner share the checkout directory.",
  },
  claude_checkout_failed: {
    title: "The repository checkout could not be prepared.",
    next: "See the details, then retry.",
  },
  claude_auth_mode_mismatch: {
    title: "The Claude runner and the server use different auth modes.",
    next: "Set MIRA_CLAUDE_AUTH to the same value on both, then retry.",
  },
  no_api_key: {
    title: "No API key is configured for the model.",
    next: "Set the key on the server, then retry.",
  },
  api_error: {
    title: "The model API returned an error.",
    next: RETRY,
  },
  no_tool_call: {
    title: "The model did not return a usable result.",
    next: RETRY,
  },
  empty_response: {
    title: "The model returned an empty answer.",
    next: RETRY,
  },
  completion_blocked: {
    title: "The model refused or filtered the answer.",
    next: RETRY,
  },
  structured_output: {
    title: "The model did not return a usable result.",
    next: RETRY,
  },
  no_tools: {
    title: "The model call was set up wrongly.",
    next: "Check the server logs.",
  },
  completion_failed: {
    title: "The model call failed.",
    next: RETRY,
  },
  agentic_failed: {
    title: "The model call failed.",
    next: RETRY,
  },
  tool_call_failed: {
    title: "The model call failed.",
    next: RETRY,
  },
  both_models_failed: {
    title: "Both the main and the fallback model failed.",
    next: RETRY,
  },
  bedrock_no_boto3: {
    title: "The Bedrock library is not installed on the server.",
    next: "Install the bedrock extra, then retry.",
  },
  bedrock_access_denied: {
    title: "AWS Bedrock denied access to the model.",
    next: "Check the IAM permission and model access, then retry.",
  },
  bedrock_model_not_found: {
    title: "AWS Bedrock does not know this model.",
    next: "Pick an available model in the settings, then retry.",
  },
  bedrock_validation_error: {
    title: "AWS Bedrock rejected the request.",
    next: "Check the server logs, then retry.",
  },
  bedrock_api_error: {
    title: "The model API returned an error.",
    next: RETRY,
  },
  bedrock_call_failed: {
    title: "The model call failed.",
    next: RETRY,
  },
  bedrock_no_tool_call: {
    title: "The model did not return a usable result.",
    next: RETRY,
  },
  codex_auth_file_missing: {
    title: "Codex is not logged in.",
    next: "Log in with the Codex CLI on the server, then retry.",
  },
  codex_command_not_found: {
    title: "The Codex CLI is not installed.",
    next: "Install it, or set llm.codex_command, then retry.",
  },
  codex_timeout: {
    title: "The Codex CLI timed out.",
    next: RETRY,
  },
  codex_exit_failed: {
    title: "The Codex CLI stopped with an error.",
    next: "Check the server logs, then retry.",
  },
  codex_empty_response: {
    title: "The model returned an empty answer.",
    next: RETRY,
  },
  codex_non_object_json: {
    title: "The model did not return a usable result.",
    next: RETRY,
  },
  codex_malformed_json: {
    title: "The model did not return a usable result.",
    next: RETRY,
  },
  codex_no_json_object: {
    title: "The model did not return a usable result.",
    next: RETRY,
  },
  claude_engine_unsupported: {
    title: "The Claude Code engine only reviews GitHub pull requests.",
    next: "Set the review engine of this repository to built-in.",
  },
}

/** Human text for a reason code; unknown codes fall back to the stored reason. */
export function explain(code: string, reason: string): Explanation {
  return (
    REASONS[code] ?? {
      title:
        reason || (code ? code.replaceAll("_", " ") : "No reason recorded."),
      next: "See the details and the server logs.",
    }
  )
}

export function formatNumber(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}

export function formatCost(usd: number): string {
  if (!usd) return "—"
  return usd < 0.01 ? "<$0.01" : `$${usd.toFixed(2)}`
}

export const SEVERITIES: [string, string][] = [
  ["blocker", "Blockers"],
  ["warning", "Warnings"],
  ["suggestion", "Suggestions"],
]

export const VERIFICATION_LABELS: Record<string, string> = {
  confirmed: "Confirmed by the second check",
  uncertain: "Not proven by the second check",
  not_checked: "No second check",
}

export function formatAge(epoch: number): string {
  const hours = Math.max(Math.floor((Date.now() / 1000 - epoch) / 3600), 0)
  if (hours < 1) return "under 1h"
  return hours < 24 ? `${hours}h` : `${Math.floor(hours / 24)}d`
}

export function formatDuration(seconds: number): string {
  if (seconds < 1) return "<1s"
  const s = Math.round(seconds)
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
}

export const SEVERITY_STYLES: Record<string, string> = {
  blocker: "bg-destructive/10 text-destructive dark:bg-destructive/20",
  warning: "bg-amber-500/15 text-amber-800 dark:text-amber-300",
}
