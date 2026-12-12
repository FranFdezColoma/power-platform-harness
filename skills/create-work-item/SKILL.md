---
name: create-work-item
description: Create standardized Epics and User Stories with a shared, tool-agnostic structure (Gherkin acceptance criteria, INVEST). Use whenever the user asks to write, draft, create or refine an epic, user story, backlog item, PBI or ticket for Jira, Azure DevOps or any other board. Creates the item via Jira MCP or az CLI if available; otherwise returns copy-ready text.
---

# Create Work Item

Goal: every work item, whoever writes it, has the same structure and quality bar.
Supported types: **Epic** (`templates/epic.md`) and **User Story** (`templates/user-story.md`).

## Rules

- **Language:** write the work item (title, headings, content) in the language the user is speaking. Templates are in English only as the reference structure. Gherkin keywords (Given/When/Then/And) stay in English.
- **Never invent business facts.** If a REQUIRED section is missing, ask. Unconfirmed assumptions go to "Assumptions and open questions" / "Notes and open questions".
- **Never create anything in a tool without explicit user confirmation** of the final draft.
- Remove all `<!-- -->` guidance comments and empty OPTIONAL sections from the final output.
- Keep it short. A work item is not a design document.

## Workflow

### 1. Identify the type
Epic or User Story. If unclear, ask. If the user describes something too large for one sprint as a story, propose an epic or a split.

### 2. Gather information
Read the matching template. From what the user already said, fill what you can, then ask **in a single message** only for the REQUIRED sections still missing. Avoid one-question-per-turn ping-pong.

### 3. Validate before showing the draft

**Epic**
- Title states a business outcome, not a technical task.
- Value hypothesis has a measurable outcome and a success signal.
- Both in-scope and out-of-scope lists are filled.
- Success criteria are business-verifiable.

**User Story (INVEST)**
- Independent and valuable on its own; role is specific; "so that" is real business value.
- Small: fits in one sprint. More than ~6-8 scenarios → propose a split.
- Testable: ≥ 1 happy path + ≥ 1 alternative/error scenario, each with concrete states and observable results.
- Describes *what*, not *how* (no imposed technical solution).
- Out of scope is filled (or explicitly "N/A").

If something fails, fix it or ask; tell the user briefly what you changed and why.

### 4. Show the draft and confirm
Show the full draft in Markdown. Ask whether to adjust or create it. For a story, also ask for the parent epic/feature key if the user hasn't given it (optional).

### 5. Detect the destination (in this order)

1. **Jira MCP** — tools whose names contain `jira` or `atlassian` (e.g. create issue) are available.
2. **Azure DevOps CLI** — `az extension show --name azure-devops` succeeds and the user is logged in (`az account show`). Defaults: `az devops configure --list`.
3. **Nothing connected** — copy-ready output (step 6c).

If both 1 and 2 are available, ask which one to use.

### 6. Create

#### 6a. Jira (MCP)
- Ask for the project key if not known. Check available issue types for the project if the MCP allows it.
- `summary` = title. `issuetype` = `Epic` / `Story`. `description` = the rest of the draft (Markdown; convert to the format the MCP expects, e.g. ADF, if required).
- If there is a parent epic: set it as `parent` (or the Epic Link field on older instances).
- Return the created key and URL.

#### 6b. Azure DevOps (az CLI)
- Get organization/project from defaults or ask.
- Resolve the work item type for the project's process:
  `az devops invoke --area wit --resource workitemtypes --route-parameters project="<project>" --query "value[].name"`
  - Story: `User Story` (Agile) → `Product Backlog Item` (Scrum) → `Requirement` (CMMI) → `Issue` (Basic).
  - Epic: `Epic`.
- ADO fields are **HTML**: convert the Markdown to simple HTML (`<h3>`, `<p>`, `<ul>`, `<b>`, `<pre>` for Gherkin).
- Field mapping:
  - Title → `--title`
  - Acceptance criteria → `Microsoft.VSTS.Common.AcceptanceCriteria` if the type has it (Agile/Scrum/CMMI); otherwise keep it in the description.
  - Everything else → `--description`
- Write HTML to temp files to avoid shell-escaping issues:
  ```bash
  az boards work-item create --type "<type>" --title "<title>" \
    --description "$(cat /tmp/wi_desc.html)" \
    --fields "Microsoft.VSTS.Common.AcceptanceCriteria=$(cat /tmp/wi_ac.html)" \
    --output json
  ```
- Parent link: `az boards work-item relation add --id <new_id> --relation-type parent --target-id <parent_id>`.
  If a User Story's parent is an Epic, warn that the standard ADO hierarchy is Epic → Feature → Story.
- Return the created ID and URL.

#### 6c. No tool connected
Return the final work item in a single fenced Markdown block, ready to paste, followed by a short note:
- Title → title/summary field.
- If the tool has a dedicated *Acceptance Criteria* field, paste that section there.
- Link the story to its parent epic manually if applicable.

## Errors
If creation fails, show the error in plain words, keep the draft, and offer to retry or to return the copy-ready text.
