<!-- Modified by the Perspecular project; see NOTICE. -->
# Perspecular

**A second reader for your own repositories. It reviews pull requests, writes a wiki of the code with diagrams, audits whole repositories, and shows the source line behind what it says.**

A fork of [Mira](https://github.com/miracodeai/mira); see [Origin](#origin).

You host it. It runs on the official Claude Code CLI, and keeps everything it learns in your own SQLite or Postgres database.

| | |
| --- | --- |
| **Pull request review** | Claude reads a copy of the repository, not only the diff. A second pass tries to refute each finding. Large pull requests are reviewed in several passes until every file that fits the limits is covered. |
| **Wiki** | Overview, architecture, subsystem and flow pages with sequence, flow and architecture diagrams. Code looks up every quoted line in the source; a quote that is not there deletes the sentence. |
| **Repository audit** | Reviews the whole code base module by module, riskiest first, within a budget. The report states which parts were not covered. |
| **Findings** | One list of defects per repository, filled by reviews and audits. A finding closes when a person decides or a recheck sees the repair, not because a later run did not mention it. |
| **For coding agents** | An MCP server and commands with exit codes: open findings before a merge, everything known about a file, the wiki, code search and callers. |

**Status: young.** Pull request review runs on the author's own repositories. The wiki and the audit are new. Their prompts were tried on a few real changes and one real repository, which is too little to promise a level of quality.

## How it works

1. **Facts.** Parsers (Python, TypeScript, JavaScript) build an index of symbols, imports, calls and full text for one commit. No model is involved, and unchanged files are never parsed twice. You choose the branch and the files to leave out. On request a small model adds one line on what each source file is for.
2. **Reading.** Claude starts from those facts and reads the code itself with read-only tools.
3. **Checking.** Code verifies what comes back: does the file exist, is the quoted line there, does the named function exist, does this call really go there? Only then does a second model judge whether the quote supports the sentence.

Each statement is shown with its level: *proven* by code, *supported* by a checked quote, *quoted* but not proven, or *unchecked*. These checks catch invented sources. They do not guarantee that a page is complete or that every sentence is right.

### How the parts use each other

- A **review** is told where the changed code is used, which wiki statements hold for it, what is already open there and what people turned down before. It reports the wiki statements the change makes outdated.
- A **push** rechecks earlier findings. A repair that is only in an open pull request closes nothing for the others until it is merged.
- An **audit** starts with the modules where real defects were found before, and rechecks findings whose code has changed.
- The **wiki** follows its branch without a model: a page is marked stale when the source under it changes or new files appear, and it lists the open findings of its files.

## Quick start

Follow [docs/SETUP.md](docs/SETUP.md) for the Docker setup.

Without a server, on a local checkout:

```bash
mira review --base main        # review committed changes
mira facts index .             # build the code index, no model
mira facts search "retry job"  # search it
mira audit plan --help         # what an audit would cover, no model
```

## For coding agents

```bash
mira pr status 42 --repo owner/name                  # 0 clear, 1 open findings, 2 not fully reviewed
mira pr close 42 <finding> --repo owner/name --as fixed
mira mcp                                             # MCP server over stdio
```

See [docs/SETUP.md](docs/SETUP.md#coding-agents).

## Claude login and terms

- With the CLI's own subscription login (`claude.auth_mode: subscription`, the default), Claude is used only for pull requests and commands of the account you configure as `claude.account`, and for wiki and audit jobs you start yourself.
- For anything else, use an API key (`claude.auth_mode: api_key`).

You are responsible for following Anthropic's terms: https://code.claude.com/docs/en/legal-and-compliance

## Security model

- Repository and pull request content is untrusted input to a model. Findings and pages can be wrong or manipulated; read them before acting.
- The CLI logs itself in inside its own config directory. This project never reads, stores or forwards its OAuth tokens or `.credentials.json`.
- The CLI runs with read-only tools, without MCP servers or repository settings, and with an allowlisted environment.
- Source is fetched as an archive, never through `git`, so repository hooks and filters do not run.
- Outgoing text passes a secret redactor. No redactor catches everything.
- Settings that control what gets executed are deployment-only; a reviewed repository's `.mira.yaml` cannot change them.
- The runner container has open internet access. Use it on repositories you trust.

No telemetry is sent. The server contacts your Git host, your model provider, OSV.dev for vulnerability data and any webhook URL you configure. Report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## Origin

Perspecular is a fork of [Mira](https://github.com/miracodeai/mira), Apache-2.0, made at commit `96f89e319131a8cecf015c9fd55340ea79b3208e` (version 0.11.1). The built-in review engine, the dashboard and the support for GitLab, Forgejo and Bitbucket come from there; see [FEATURES.md](FEATURES.md). The Claude Code engine, the wiki and the audit support GitHub only.

This is an independent project. It is not affiliated with, or endorsed by, the Mira authors or Anthropic. "Claude" and "Claude Code" are trademarks of Anthropic.

These names stay as they were, so existing setups keep working: the Python package and command `mira` (distribution `mira-reviewer`), `MIRA_*` environment variables, `.mira.yaml`, the `mira-paused` label and the hidden HTML markers in comments. The default mention is `@perspecular`; a GitHub App's own name is used when it can be detected.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
