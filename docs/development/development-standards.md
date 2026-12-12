# Development Standards

Rules for every change in this repository. Technology-specific rules live in the files listed in the index at the end: read the ones the change touches before writing.

## Project

- Project `{{project_name}}`, publisher `{{publisher_unique_name}}` (prefix `{{publisher_prefix}}`), core solution `{{core_solution}}` in DEV (`none` if the project has none).
- DEV URL: `.power-platform/project.json`.

## Before starting a unit of work

Each feature, fix or chore lives on its own branch and, when it touches Dataverse components, in its solution. Unless the request already answers it, ask both questions together and wait before touching code or components:

1. **Branch**: continue on the current branch `<branch>`, or create a new one? Create new branches from `develop` (or `main`/`master` on a trunk-based repository) using the naming rule below.
2. **Solution**: which Power Platform solution? Offer matching solutions in DEV (`dv-solution`) or propose creating a new solution whose unique name matches the branch name.

### Names

| Thing | Rule | Example |
| --- | --- | --- |
| Branch and feature solution unique name | `<type>_<ShortDescriptionInPascalCase>`. Use `feature`, `fix` or `chore` as the type and keep the full name within the Dataverse limit of 65 characters. | `feature_LeadScoringWidget` |

Propose a name based on the user's request and confirm it before creating the branch or solution. Use the confirmed name for the branch and, if a new feature solution is needed, for its unique name. Dataverse fixes the solution's unique name at creation.

### Create the branch and the feature solution

Check everything before changing anything. When a check fails, stop, say which one and why, and change nothing; do not work around it.

1. The branch does not exist yet, locally or on origin (`git branch --list <branch>`, `git ls-remote --heads origin <branch>`).
2. `pac org who --environment <devUrl>` reaches the DEV environment `.power-platform/project.json` names (`connections.dataverse.devUrl`), and its name does not look like production or test (`prod`, `prd`, `live`, `test`, `qa`, `uat`, `stag`, `preprod`).
3. Publisher `{{publisher_unique_name}}` exists there with prefix `{{publisher_prefix}}`.
4. No solution in DEV already has the feature solution's unique name.

Then show the user the plan — branch, feature solution, publisher and environment — and wait for the go-ahead.

- Offer both ways of creating the branch, and let the user choose:
  - **Checkout** — the default: `git switch -c <branch>`. Uncommitted changes move to the new branch.
  - **Worktree** — `git worktree add -b <branch> ../<repo>.worktrees/<branch>`. Continue inside the worktree. Recommend it when another session is working in this folder, since switching branches there can lose work.
- Work that creates or modifies no Dataverse component (a dependency bump, a code-only refactor) needs no feature solution: run check 1 only and create the branch.
- Then create the feature solution with `dv-solution`: that unique name, version `1.0.0.0`, unmanaged, publisher `{{publisher_unique_name}}`, in DEV. Creating a solution is a human decision: do it only after the user confirms, never as a side effect of another task.

## Decisions

- Prefer the established project pattern over a generic best practice. Do not introduce a library, framework, pattern, testing framework or convention when the project already has an equivalent. For anything not covered here, look in this order: existing code, this repository's docs and skills, MCPs and official Microsoft documentation.
- A decision that affects architecture or project-wide conventions gets an ADR (`docs/adr/0000-template.md`) before it is implemented.
- Keep the diff to what the task needs. Refactors, renames, reformatting or dependency bumps riding along with a functional change hide the real diff from the reviewer. No new abstraction without a demonstrated need: three divergent call sites, not two.
- Versions: a new pin uses the latest stable release, looked up at its official source (NuGet, npm, vendor docs), never from memory. Existing pins stay; upgrading is its own change.
- Tools: check that a tool is present when the task needs it. If it is missing or fails, see `docs/agents/toolchain.md`; the `setup-tools` skill installs it.

## Code

- Keep solutions simple and maintainable. Avoid overengineering, unnecessary abstractions, complexity, or premature optimization. Introduce complexity only when there is a demonstrated need.
- A business rule that can be stated without the platform is a pure function: plain values in and out, with non-deterministic inputs (current time, GUIDs, current user) passed as parameters. Platform APIs, context objects and I/O stay in the integration layer. A single check with no branching may stay inline.
- Never swallow a failure or turn it into a success or default value: silent success leaves inconsistent data nobody is alerted to. Expected validation failures give a user-safe message (no stack traces, internal IDs or implementation details). Validate before writing anything, and never leave a record, form or process half-applied.
- Retrieve only the columns and rows needed, page explicitly, never query inside a loop, and prefer data already in context (form values, registered images, trigger payload). Long-running work goes asynchronous; bulk clients honour `Retry-After`.

## Data and secrets

- No connection strings, keys, credentials, environment-specific URLs or endpoints, or environment GUIDs anywhere in the repository (code, configuration, flows, tests, fixtures): use environment variables and connection references.
- No PII or regulated data in commits, logs or fixtures; fixtures use synthetic data. Logs record the operation, the record ID and the outcome, never the contents of sensitive fields.
- Ordinary CRM contact and account data needs no flag. Stop and flag to the developer when a task involves special-category data (health, biometric, genetic, religious or political beliefs, sexual orientation, criminal records), payment card data or government identifiers.

## Testing

- Work test-first. Before any production code, a subagent writes the tests from the spec and acceptance criteria, the public surface the change exposes and the applicable standards file, so they encode the requirement rather than the implementation's assumptions. Without subagents, write them yourself, still first. Run them and confirm each fails for the reason the spec gives, then write the code that makes them pass. A bug fix starts with a test that reproduces the bug.
- Tests execute the production code; they never reimplement or paraphrase the logic under test.
- Scope: unit tests for plugins, Custom APIs, web resources and PCF controls. Low-code components (flows, forms, views, schema, security, solution configuration) are out of scope.

## Working against Dataverse

- Never assume metadata, schema, solution components or environment state: retrieve them with `dv-metadata`, `dv-query` and `dv-solution`.
- Confirm the environment before any operation (`pac org who --environment <devUrl>`). Treat any environment you have not verified as production.
- Writes happen in DEV only, into the solution `solutions.md` names, through the official skills, `pac`, the Dataverse MCP server or the skills' Python SDK. With none of these available, prepare the operation and hand it to the developer.
- Irreversible operations (deleting a table, column, relationship, record or solution; changing the data type of a populated column) are prepared by you and executed by a human, whatever the tool. `.claude/settings.json` gates MCP deletes and delete commands, but nothing gates a Python script, so never run a script that deletes.
- When a command is denied or the developer declines it, do not reach it another way (different spelling, script, subshell) and never edit `.claude/settings.json`: prepare the command and hand it over.

## Definition of Done

A task is done only when:

- it matches the spec and every applicable standards file;
- the required tests exist and pass, affected projects build with no errors and no new warnings, and linting and static analysis are clean;
- you have re-read your diff against the spec and the standards;
- no secrets or regulated data are in code, logs or commits, and temporary debug output is removed.

Commit only then. In the final report, state what you could not run and why, and report any failing test with its output.

## Standards index

| Technology | File |
| --- | --- |
| JavaScript web resources | `docs/development/javascript.md` |
| C# Dataverse plugins | `docs/development/csharp-plugins.md` |
| PCF controls | `docs/development/pcf.md` |
| Custom APIs | `docs/development/custom-apis.md` |
| Dataverse schema | `docs/development/dataverse-schema.md` |
