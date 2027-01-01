---
name: study-workspace
description: >
  Use this Skill only when the user is explicitly operating, reviewing, or
  analysing the Study Workspace learning system located at
  ~\workspace\study.

  This Skill manages learning projects inside Study Workspace, including project
  creation, daily/weekly/monthly study planning, daily learning records, unfinished
  task carry-over, project and global summaries, Learning Memory, Skill Graph,
  Context Builder, pending generation, and controlled content application.

  Do not use this Skill for generic monthly or weekly plans, work plans, software
  development plans, travel plans, life planning, note taking, ordinary learning
  advice, programming questions, PPT questions, or unrelated project management.

  A generic request such as "帮我生成这个月的计划" is not sufficient to invoke this
  Skill unless the request clearly refers to Study Workspace, a registered learning
  project, its learning records, its Skill Graph, or another Study Workspace concept.
---

# Study Workspace

Use `~\workspace\study` as the workspace root (this directory holds your live `.study/` config and `projects/` data).
Do not confuse it with `~\workspace\study-workspace`, which is the clean public template repository without personal `.study/` data.

Run commands from that directory with:

```powershell
py -m study_workspace
```

This Skill is responsible only for operating the Study Workspace learning system.

It is not a general-purpose planning, project-management, writing, programming, or note-taking Skill.

# Trigger Rules

Invoke this Skill only when both of the following conditions are satisfied.

## Condition 1: Study Workspace context is present

The request clearly refers to at least one of the following:

* Study Workspace;
* the workspace at `~\workspace\study`;
* a registered Study Workspace learning project;
* a registered read-only compatibility project;
* a Study Workspace daily, weekly, or monthly learning plan;
* a Study Workspace learning record;
* unfinished-task carry-over;
* a project or global learning summary;
* Learning Memory;
* `skill_graph.yaml`;
* Skill Graph;
* Context Builder;
* pending generation;
* `apply-generation`;
* the `study_workspace` CLI;
* files or workflows already produced by this system.

## Condition 2: The user intends to operate or analyse the system

Valid intents include:

* creating a learning project;
* generating a project month, week, or daily plan;
* starting today's study session;
* recording completed and unfinished learning;
* carrying unfinished tasks into the next plan;
* adjusting an existing Study Workspace plan;
* generating a project weekly summary;
* generating a global weekly summary;
* generating or reviewing a monthly summary;
* inspecting learning progress;
* retrieving relevant Learning Memory;
* inspecting or updating a Skill Graph;
* checking project status;
* checking or resolving a pending generation request;
* resuming an interrupted Study Workspace workflow;
* explaining why Study Workspace generated a particular plan or conclusion.

Both conditions must be satisfied.

# Strong Trigger Examples

The following requests should invoke this Skill:

* “用 Study Workspace 给 <项目> 生成今天的学习计划。”
* “继续今天 Study Workspace 里的主线学习。”
* “记录今天 Study Workspace 里的学习情况。”
* “把昨天没完成的任务结转到今天。”
* “为 <项目> 生成本周总结并更新能力图谱。”
* “看看 Study Workspace 里 <项目> 最近的学习进展。”
* “读取 <项目> 的 skill_graph.yaml，解释最近的能力变化。”
* “检查当前 pending generation。”
* “按现有周计划生成今天的学习任务。”
* “调整 Study Workspace 里这周的学习安排。”
* “根据最近四周总结生成 <项目> 下个月的学习计划。”

# Do Not Trigger

Do not invoke this Skill for requests that are not clearly tied to Study Workspace.

This includes:

* generic monthly plans;
* generic weekly plans;
* work schedules;
* software implementation plans;
* product roadmaps;
* travel plans;
* exercise plans;
* meal plans;
* life planning;
* meeting agendas;
* OKRs;
* ordinary TODO lists;
* generic learning-roadmap advice;
* general programming questions;
* general Python explanations;
* general PPT design questions;
* document writing;
* Markdown editing;
* note organisation;
* unrelated file management;
* unrelated project management.

Examples that must not automatically invoke this Skill:

* “帮我生成这个月的计划。”
* “安排一下下周。”
* “帮我做一个七月计划。”
* “给这个软件项目写一个开发计划。”
* “帮我规划一次旅行。”
* “给我列一个健身月计划。”
* “帮我写 OKR。”
* “Python 的列表推导式是什么？”
* “教我怎么做 PPT 动画。”
* “帮我整理这份会议记录。”
* “帮我规划学习 Python 的路线。”

The fact that a request contains words such as “学习”“计划”“月计划” or “周计划” is not sufficient by itself.

# Ambiguous Requests

If the request could refer either to Study Workspace or to a generic task, do not automatically invoke this Skill.

Ask one concise clarification question before accessing the workspace or running commands.

Examples:

User:

> 帮我生成这个月的计划。

Ask:

> 这是指 Study Workspace 中某个学习项目的月计划，还是普通的月度计划？

User:

> 安排一下下周。

Ask:

> 你是要安排 Study Workspace 的学习任务，还是其他日程或工作计划？

User:

> 帮我整理学习计划。

Ask:

> 这是要调整 Study Workspace 中已有的学习项目，还是重新做一份普通学习计划？

Do not inspect workspace files merely to resolve an ambiguous request.

Do not infer Study Workspace intent solely from earlier unrelated discussion unless the current request clearly continues an active Study Workspace operation.

When uncertainty remains, prefer clarification over invocation.

# Non-Invocation Behaviour

When the request does not satisfy the trigger conditions:

1. Do not read `.study` files.
2. Do not run `py -m study_workspace`.
3. Do not inspect pending generation.
4. Do not access project Skill Graphs.
5. Answer the request using the appropriate general workflow instead.

# Core Architecture Rules

1. The CLI remains the stable user-facing execution interface.
2. Context Builder is the unified context entry point for AI-related Study Workspace tasks.
3. Learning Memory is the only long-term learning-memory system.
4. `projects/<project>/skill_graph.yaml` is the single source of truth for current capability state.
5. Agents consume structured YAML or JSON context and must not independently scan workspace files.
6. All context sources must remain auditable, cacheable, and testable.
7. Evidence and Skill Graph changes are append-oriented and must not be silently overwritten.
8. File writes must use the existing safe and recoverable workflows.
9. Existing compatibility projects remain read-only.
10. Missing evidence must be represented honestly with `待确认`; unsupported claims are prohibited.

# Context Access Rules

For any AI generation or analysis task:

1. Select the relevant Context Builder strategy.
2. Read only the sources returned or explicitly selected by the Context Builder or CLI.
3. Preserve exact source-file references.
4. Do not recursively scan the entire workspace.
5. Do not load the entire `.study/learning_memory` directory.
6. Do not allow Planner, Reviewer, Memory, Scheduler, Coach, or similar agents to collect their own file context.
7. Do not add unrelated projects to the context.

Supported Context Builder strategies include:

* `daily_plan`
* `daily_record`
* `weekly_plan`
* `weekly_summary`
* `monthly_plan`
* `monthly_summary`

Use the strategy that matches the user's actual operation.

# Core Workflow

Before executing any Study Workspace operation:

1. Confirm that the request satisfies the Trigger Rules.
2. Resolve the project and task type.
3. If the project or Study Workspace intent is ambiguous, ask for clarification.
4. Change to `~\workspace\study`.
5. Read `.study/workspace.yaml` and `.study/projects.yaml` only as required.
6. Use the relevant CLI command or public project API.
7. Treat validation, collision, pending-request, read-only, and project-not-found errors as blockers.
8. Do not bypass safety checks or write directly when a controlled workflow exists.
9. Report what was generated or changed and identify the exact data sources.

# Workspace Safety

Never write under the source directory of a read-only compatibility project:

```text
..\<compatibility-project>
```

Preserve each project's configured defaults (priority and minutes per day).

Do not choose `main`, `secondary`, or `optional` for the user when a new project's priority is missing.

Ask the user to choose.

Do not silently modify long-term project priority, daily minutes, study days, target level, or duration because of a temporary request.

Temporary schedule changes must remain temporary unless the user explicitly requests a persistent configuration change.

# Pending Generation Workflow

Only one generation request may be pending at a time.

Before preparing a new generation request:

1. Check `.study/pending_generation.yaml`.
2. If a request is already pending, do not create another.
3. Report:

   * request ID;
   * task type;
   * target;
   * creation time;
   * prompt path;
   * context sources.
4. Ask the user to complete or explicitly discard the existing request when their intent is not already clear.

When `.study/pending_generation.yaml` is pending:

1. Read its `prompt_path`.
2. Read its `context_sources`.
3. Read its `target`.
4. Read its task type.
5. Read only the named context sources plus the matching `.study/templates` file.
6. Do not expand the context through arbitrary directory scanning.
7. Generate substantive Chinese Markdown or YAML.
8. Include source paths and generation time.
9. Use `待确认` when evidence is insufficient.
10. Save generated content to:

```text
.study/staging/<request_id>.<ext>
```

11. Apply it using:

```powershell
py -m study_workspace apply-generation --content-file <path>
```

12. Confirm that the audited request status becomes `applied`.
13. Report the final target path and audit result.

Do not directly overwrite the target file.

# Create a Project

Before creating a project, collect:

* project name;
* project ID when required;
* learning goal;
* priority;
* daily minutes;
* current level;
* target level;
* duration;
* weekly study days;
* start date or date-selection rule when relevant.

Do not invent missing priority or time-budget decisions.

Run the relevant `create-project` command.

The command prepares the month-plan generation request.

After applying:

```text
第一个月/month_plan.md
```

prepare and apply the following targets sequentially:

```text
第一个月/第一周/week_plan.md
第一个月/第2周/week_plan.md
第一个月/第3周/week_plan.md
第一个月/第4周/week_plan.md
```

Use:

* task type: `generate_week_plan`;
* prompt: `.study/prompts/create_project.md`.

Prepare a week target with:

```powershell
py -m study_workspace prepare-generation `
  --task-type generate_week_plan `
  --project <id> `
  --target <week-plan-path> `
  --prompt .study/prompts/create_project.md
```

Run:

```powershell
py -m study_workspace <command> --help
```

before the first use of an unfamiliar command.

Do not guess CLI flags.

After the four week plans are complete, create seven consecutive dated files beginning at `project.yaml:start_date` under:

```text
第一个月/第一周/
```

Use:

* `generate_daily_plan`;
* `.study/prompts/build_daily_context.md`;
* `plan-daily --project <id> --date YYYY-MM-DD`.

Respect `study_days_per_week`.

Unless the user specifies an explicit weekday pattern:

* use the first N consecutive dates as study days;
* treat remaining dates as rest or light-review days;
* use zero duration or an explicitly optional short duration on rest days.

Complete or discard each pending request before preparing the next target.

# Daily Study

## Start Daily Study

Use this workflow only when the request clearly refers to a Study Workspace project or an already active Study Workspace session.

1. Resolve the project.
2. Select the `daily_plan` Context Builder strategy.
3. Run:

```powershell
py -m study_workspace plan-daily --project <id> [--date YYYY-MM-DD]
```

4. Generate and apply the pending plan.
5. Present:

   * today's objective;
   * task order;
   * estimated time;
   * completion criteria;
   * carried-over tasks;
   * minimum viable version when time is limited.

Daily planning must remain within the current weekly-plan direction.

Do not redesign the entire week unless the user explicitly requests a weekly-plan adjustment.

## Finish Daily Study

When the user reports actual learning activity, run the relevant `record-daily` workflow.

Capture, where available:

* completed work;
* unfinished work;
* learned content;
* mastered content;
* problems;
* unknowns;
* notes;
* actual study time;
* completion status;
* next-step connection.

Preserve unfinished-task carry-over.

Do not claim completion or mastery that the user did not report or that evidence does not support.

# Weekly and Monthly Planning

## Weekly Plan

Use the `weekly_plan` strategy.

Use relevant sources such as:

* current month plan;
* latest weekly summary;
* recent daily records;
* Skill Graph;
* recent progress;
* recent failures;
* project priority;
* time budget.

A weekly-plan request tied to Study Workspace should use the existing controlled generation workflow.

A generic request such as “安排下周” must not reach this workflow without clarification.

## Monthly Plan

Use the `monthly_plan` strategy.

Use relevant sources such as:

* the most recent four project weekly summaries;
* project metadata;
* current Skill Graph;
* relevant Learning Memory;
* recent capability changes;
* persistent blockers;
* daily minutes;
* weekly study days.

Do not include unrelated projects or the entire Learning Memory directory.

A generic “月计划” request must not trigger this workflow unless Study Workspace intent is explicit.

# Summaries

## Project Weekly Summary

Run:

```powershell
py -m study_workspace summarize-week --project <id> [--week-path <path>]
```

only after the relevant week's records exist.

Use the `weekly_summary` Context Builder strategy.

The summary must distinguish:

* completed work;
* unfinished work;
* evidence-backed progress;
* repeated failures or blockers;
* uncertain conclusions;
* next-week bridge.

Never claim unsupported capability growth.

After a project weekly summary is successfully written, update the Skill Graph only through the official Skill Graph update workflow.

Never edit `skill_graph.yaml` directly.

If Skill Graph updating fails:

* preserve the successfully written weekly summary;
* do not leave a partially written graph;
* report the error clearly;
* allow a safe retry;
* rely on idempotency to prevent duplicate changes.

## Global Weekly Summary

Run:

```powershell
py -m study_workspace summarize-global-week --year YYYY --month M --week N
```

Write global Learning Memory to:

```text
.study/learning_memory/YYYY/MM/week_NN_ai.yaml
```

Report:

* generated file;
* included projects;
* exact source files;
* unsupported or missing evidence.

## Monthly Summary

Use the `monthly_summary` Context Builder strategy.

Use the month's weekly summaries, structured progress, failures, completion data, capability changes, project status, and relevant Learning Memory.

Do not invent a monthly conclusion from incomplete evidence.

# Skill Graph Rules

For each managed project:

```text
projects/<project>/skill_graph.yaml
```

is the single source of truth for current capability state.

The Skill Graph may contain:

* node tree and path;
* stable node IDs;
* current level;
* latest update time;
* evidence;
* improvement records;
* generation basis;
* append-only change history.

Use the official `update_skill_graph()` workflow or its CLI integration.

Never:

* edit the graph directly;
* delete historical evidence;
* overwrite the `changes` history;
* add duplicate changes from the same summary;
* infer capability levels without evidence;
* scan arbitrary project files from an Agent to reconstruct capability state.

Capability levels may increase or decrease.

Repeated application of the same summary must remain idempotent.

Empty evidence must produce a valid empty or unchanged graph rather than a fabricated update.

# Learning Memory Rules

Learning Memory is the only long-term learning-memory system.

Use `retrieve_memory()` or the Context Builder's structured result.

Do not recursively load:

```text
.study/learning_memory
```

Do not allow an Agent to perform a secondary Learning Memory scan after retrieval.

Relevant retrieval results must include:

* structured memory items;
* project association;
* source paths;
* relevance reasons;
* confidence when available.

An empty result is valid and must not be treated as an error.

# Read-Only Compatibility Projects

Some existing learning directories may be registered as compatibility projects.

Their source directories remain read-only:

```text
..\<compatibility-project>
```

Study Workspace metadata, context caches, audit records, summaries, and compatibility information may be stored under the Study Workspace-controlled `.study` area when supported by the existing implementation.

Do not migrate, rename, rewrite, or reorganise existing compatibility-project source directories through this Skill.

# Error Handling

Treat the following as blockers:

* unknown project;
* missing required project decision;
* pending request already exists;
* target collision;
* invalid YAML;
* schema validation failure;
* read-only path access;
* path escaping the workspace;
* missing target context;
* failed controlled apply;
* failed atomic write.

Do not bypass the error by directly editing the intended output.

Use the existing consistent `WorkspaceError` behaviour for project-not-found and workspace-domain failures.

Report:

* what failed;
* which operation was attempted;
* whether any file was changed;
* whether a retry is safe;
* what user decision is required, when applicable.

# Verification

For ordinary learning operations, verify:

* the intended target exists or was created;
* pending status is correct;
* the audited request reached the expected state;
* no read-only path changed;
* source references are present;
* no target was silently overwritten.

Run:

```powershell
py -m unittest discover -v
```

only when changing the implementation or when explicitly requested to verify the codebase.

Do not run the full implementation test suite for routine plan generation, recording, summaries, or status queries.

# Response Requirements

After completing an operation, report concisely:

* the project;
* the operation;
* generated or changed files;
* exact context sources;
* pending or applied status;
* any unresolved `待确认` items;
* any decision required from the user.

Do not expose internal IDs unless they are useful for resolving a pending or failed workflow.

Do not present unsupported conclusions as facts.

# Design Philosophy

Precision is more important than aggressive automatic invocation.

This Skill should be invoked when the user's intent clearly belongs to the Study Workspace learning system.

It should not capture every request involving plans, learning, months, or weeks.

When in doubt:

1. do not access the workspace;
2. ask one concise clarification question;
3. invoke the Skill only after Study Workspace intent is established.

Prefer a missed automatic invocation that can be corrected by clarification over a false positive that modifies the wrong workflow.
