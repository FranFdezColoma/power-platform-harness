# Solutioning Principles

Common principles for every solutioning requirement. How to build it is governed by
`docs/agents/development-standards.md`.

## How to use this file
- Read it before writing when the exploration weighs how to solve something or needs the current system state.

## Current state
Do not rely on documentation for what exists in Dataverse: before proposing anything, inspect
it first.

What to look for:
- Tables and columns that already exist and can be reused or extended.
- Solutions, security roles, and the flows and plugin steps registered on the affected tables.
- Environment variables and connection references the change could reuse.
- Accepted ADRs in `docs/adr/`.

Record it under Context: what exists, what the change touches, and what could not be checked
(and why).
A design that contradicts an accepted ADR does not override it: ask the user whether to
supersede that ADR before deciding.

## Keep it simple
The simplest design that meets the specs wins. Every component must be needed by a spec
requirement; nothing is added for future needs, flexibility or elegance.

### The ladder
Solve each need on the first rung that covers it. Go up a rung only when the one below
cannot meet the requirement, and say why in one line. The examples on each rung are not a
closed list: consider any platform capability that fits, including new ones, and check in
Microsoft Learn what exists and whether it is generally available.

1. **Standard**: what Dataverse and the Dynamics 365 apps already do, as they do it.
   Standard tables, columns, views, forms, apps, processes, etc. Adapting the process to the
   standard is preferred over adapting the standard to the process.
2. **Customization**: configuration and low-code building. New columns and tables, forms,
   views, business rules, calculated, rollup and formula columns, business process flows,
   alternate keys, duplicate detection, security roles, model-driven and canvas apps, custom
   pages, Power Pages sites, Copilot Studio agents, etc.
3. **Automation**: only when a requirement needs something to happen without the user doing
   it. Cloud flows, desktop flows, etc.
4. **Code**: only when a platform constraint demands it (rejecting an operation or keeping
   data consistent in the transaction needs synchronous server logic) or the rung below would
   clearly be worse (high volume, complex logic, strict error handling). Plugins, Custom APIs,
   form scripts, PCF controls, code apps, virtual table providers, Azure services, etc.

### Rules
- Fewest components. Extend an existing table or component before creating one; a column
  before a table; one component per need.
- No speculative generality: no configuration tables, parameters, frameworks, generic
  engines or extension points the specs do not ask for.
- No automation for what users can do with standard features (a view, a form, a quick
  create), unless a requirement asks for it explicitly.
- When the standard almost fits, do not build around it: ask the user whether to adjust the
  requirement to the standard.
- Only generally available capabilities. A capability in preview is never part of a design;
  if only a preview capability would cover a need, ask the user.
- Before closing Decisions, apply the removal test to every component: if removing it
  breaks no spec requirement, remove it.

## Decisions
- Each decision describes what will be built: the spec requirement it serves and the
  components it introduces or modifies. Alternatives considered get one line each: the option
  and why it lost.
- Before closing Decisions, check the change's impact on security, regulated data, licensing,
  volume and platform limits, integrations and existing data. Record each impact as a decision,
  a risk or an open question; never resolve it silently.
- A decision that affects architecture or project-wide conventions also gets an ADR (format,
  naming and location in `docs/adr/0000-template.md`). Every new table is such a decision:
  its ADR names the standard table that was considered and why it does not fit.

Close Decisions with a components table: the contract handed to tasks.md.

| Component | Type | Logical name | Behaviour | Decision |
| --- | --- | --- | --- | --- |
| Account credit check | Plugin, synchronous | — | Rejects Update on account when credit limit is exceeded; message Update, stage PreValidation | D-02 |

Logical names use the prefix in `.power-platform/project.json`. Do not assign components to
solutions: the development standards decide that from the branch.

## References
- Microsoft Learn is the reference for what the platform offers and how it behaves. Use the
  Microsoft Learn MCP server if available; otherwise search restricted to learn.microsoft.com.
- For decisions that affect architecture, also check the recommended patterns in the
  Dynamics 365 implementation guide (Success by Design), on Microsoft Learn.
- Platform limits, licensing requirements and preview or general-availability status are
  checked there and cited inline, next to the claim, with their source. What cannot be
  checked is marked unverified. Never quote prices.

## Topic index
| Topic | File |
| --- | --- |
