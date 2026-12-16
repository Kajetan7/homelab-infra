---
name: improve-agent-environment
description: "Use when reviewing lessons learned, improving Copilot instructions, agents, or skills, running an AI-environment retrospective, analysing repeated reviewer findings on agent PRs, resolving stale or conflicting context, or checking why a skill or agent was not used."
---
# Improve The Agent Environment

The environment improves through a controlled loop:
`problem -> verified solution -> evidence -> lesson candidate -> promotion -> behaviour test`.

## Where things live

| Scope | Destination |
|---|---|
| Rule relevant to nearly every task in one repo | `.github/copilot-instructions.md` |
| Rule tied to a directory in one repo | `.github/instructions/*.instructions.md` with a narrow `applyTo` |
| Repeatable workflow in one repo | `.github/skills/<name>/SKILL.md` (repository-owned) |
| Stable operational fact in one repo | `.copilot/context/` |
| Lesson candidates in one repo | `.copilot/learning/lessons.md` |
| Rule for an agent role, a shared skill, models, labels, or the orchestrator | `Kajetan7/agent-hub` (open an issue or PR there; never edit synced files in place) |

Files listed in `.github/agent-hub/manifest.json` are managed by agent-hub and are overwritten by
the next sync. Change them only in the hub.

## Procedure

1. Collect evidence: the solved problem, `.copilot/learning/lessons.md`, and recent agent PRs. Look
   for reviewer findings that repeat across PRs (reviewer comments contain the marker
   `agent-hub:review`): a blocking finding seen twice is a candidate.
2. Require a confirmed root cause and evidence from a test, diagnostic, log, current code, or
   authoritative documentation. Reject guesses, one-off workarounds, secrets, and personal data.
3. Deduplicate against existing instructions, skills, and agent profiles. Mark stale or
   contradictory rules and target-state claims presented as current state.
4. Promote each mature lesson to the smallest correct surface from the table above. Keep
   descriptions keyword-rich and scopes narrow; avoid `applyTo: "**"` for local rules.
5. Record the lesson status (`candidate`, `validated`, `promoted`, `rejected`, `superseded`) with
   links in `lessons.md`.
6. Test the change with a fresh agent run: one prompt that reproduces the original failure and one
   unrelated control prompt. Revert or demote a rule that does not help or causes regressions.

## Cadence

After a major incident, at each milestone, and every 2-4 weeks. Also review AI credits per issue
(shown in orchestrator job summaries) and adjust `config/models.yml` in agent-hub when a cheaper
model produces the same review outcomes.

## Lesson template

```
## LES-NNN: Short title
- Date: YYYY-MM-DD
- Status: candidate
- Problem:
- Root cause:
- Verified solution:
- Evidence:
- Scope:
- Destination:
- Promotion test:
- Related issue/PR:
```
