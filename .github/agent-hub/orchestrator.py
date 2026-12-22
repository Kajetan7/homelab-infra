#!/usr/bin/env python3
"""agent-hub orchestrator: routes GitHub events to the planner, executors, and reviewer.

Managed by Kajetan7/agent-hub. Do not edit in a consumer repository; change the hub instead.

Subcommands (all read GITHUB_REPOSITORY and the JSON config next to this file):
  route                     decide what to do for the current event (writes GITHUB_OUTPUT)
  plan-prompt   N OUT       build the planner prompt for issue N
  plan-publish  N RESPONSE  publish a planner response (and auto-approve when the gate is off)
  approve       N           create subtasks from the latest plan and dispatch ready ones
  dispatch      N           assign issue N to Copilot cloud agent with its executor agent/model
  review-prompt N OUT       build the reviewer prompt for PR N (writes round/skip to GITHUB_OUTPUT)
  review-publish N RESPONSE publish a reviewer response: @copilot feedback or final summary
  closed        N           issue closed: update status, dispatch unblocked subtasks, close parent
  track         N STATUS    set status label and project fields for issue N
  sync-labels               create or update labels from labels.json
  role-config   ROLE        write model settings of an agent role to GITHUB_OUTPUT
  extract-response JSONL OUT  write the agent's final raw Markdown answer from CLI JSONL output

Tokens: GH_TOKEN (workflow token) for normal calls, AGENT_PAT for actions that Copilot must see
as the owner (assignment, @copilot comments), PROJECT_PAT for the user-owned GitHub Project.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
COPILOT_LOGINS = {"copilot", "copilot-swe-agent", "copilot-swe-agent[bot]"}
COPILOT_ASSIGNEE = "copilot-swe-agent[bot]"
COPILOT_BRANCH_PREFIX = "copilot/"
# Copilot cloud agent sessions run as this dynamic Actions workflow; its completion is the
# reliable "executor finished" signal (PRs assigned with a user token are authored by that user,
# so Copilot cannot request a review from them).
COPILOT_SESSION_WORKFLOW = "dynamic/copilot-swe-agent/copilot"
MARKER = "agent-hub:"
PLAN_RE = re.compile(r"<!-- agent-hub:plan v=(\d+)")
REVIEW_RE = re.compile(r"<!-- agent-hub:review round=(\d+)[^>]*?credits=([\d.]+)")
REVIEW_SHA_RE = re.compile(r"<!-- agent-hub:review [^>]*?sha=([0-9a-f]+)")
SUBTASK_RE = re.compile(r"<!-- agent-hub:subtask parent=(\d+) task=(\S+) depends=(\S*) -->")
STATUSES = {
    "backlog": "Backlog",
    "planning": "Planning",
    "plan-review": "Plan review",
    "ready": "Ready",
    "in-progress": "In progress",
    "to-check": "To check",
    "in-review": "In review",
    "blocked": "Blocked",
    "done": "Done",
}
# Statuses that exist only on the project board, not as labels.
BOARD_ONLY = {"backlog", "done"}


# --------------------------------------------------------------------------- config & io

def load_config() -> dict:
    return json.loads((HERE / "config.json").read_text(encoding="utf-8"))


def repo() -> str:
    return os.environ["GITHUB_REPOSITORY"]


def set_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{k}={v}" for k, v in values.items()]
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


class GitHubError(RuntimeError):
    pass


def gh(method: str, path: str, body: dict | None = None, token: str | None = None,
       paginate: bool = False, headers: dict[str, str] | None = None):
    """Call the GitHub REST API through the gh CLI and return parsed JSON."""
    cmd = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
    for key, value in (headers or {}).items():
        cmd += ["-H", f"{key}: {value}"]
    if paginate:
        cmd += ["--paginate", "--slurp"]
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
    stdin = None
    if body is not None:
        cmd += ["--input", "-"]
        stdin = json.dumps(body)
    proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise GitHubError(f"{method} {path} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    if not proc.stdout.strip():
        return None
    data = json.loads(proc.stdout)
    if paginate:
        return [item for page in data for item in page]
    return data


def graphql(query: str, token: str, **variables):
    payload = {"query": query, "variables": variables}
    cmd = ["gh", "api", "graphql", "--input", "-"]
    env = dict(os.environ, GH_TOKEN=token)
    proc = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise GitHubError(f"graphql failed: {proc.stderr.strip() or proc.stdout.strip()}")
    data = json.loads(proc.stdout)
    if data.get("errors"):
        raise GitHubError(f"graphql errors: {data['errors']}")
    return data["data"]


def pat() -> str:
    token = os.environ.get("AGENT_PAT", "")
    if not token:
        raise GitHubError("AGENT_PAT secret is missing; see agent-hub docs/setup.md")
    return token


# --------------------------------------------------------------------------- github helpers

def get_issue(number: int) -> dict:
    return gh("GET", f"/repos/{repo()}/issues/{number}")


def list_comments(number: int) -> list[dict]:
    return gh("GET", f"/repos/{repo()}/issues/{number}/comments?per_page=100", paginate=True)


def comment(number: int, body: str, token: str | None = None) -> dict:
    return gh("POST", f"/repos/{repo()}/issues/{number}/comments", {"body": body}, token=token)


def labels_of(issue: dict) -> list[str]:
    return [lbl["name"] if isinstance(lbl, dict) else lbl for lbl in issue.get("labels", [])]


def add_labels(number: int, names: list[str]) -> None:
    if names:
        gh("POST", f"/repos/{repo()}/issues/{number}/labels", {"labels": names})


def remove_label(number: int, name: str) -> None:
    try:
        gh("DELETE", f"/repos/{repo()}/issues/{number}/labels/{urllib.parse.quote(name, safe='')}")
    except GitHubError as exc:
        if "Label does not exist" not in str(exc) and "404" not in str(exc):
            raise


def is_trusted(login: str, cfg: dict) -> bool:
    return login.lower() in {a.lower() for a in cfg["trusted_actors"]}


def has_marker(text: str | None) -> bool:
    return MARKER in (text or "")


def is_copilot_pr(pr: dict) -> bool:
    """Copilot PRs are authored by the assigning user when assigned with a PAT."""
    if pr["user"]["login"].lower() in COPILOT_LOGINS:
        return True
    if (pr.get("head") or {}).get("ref", "").startswith(COPILOT_BRANCH_PREFIX):
        return True
    return any(a["login"].lower() in COPILOT_LOGINS for a in pr.get("assignees") or [])


# --------------------------------------------------------------------------- status & project

class Project:
    """Thin wrapper over a user-owned Projects v2 board. Disabled when not configured."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.token = os.environ.get("PROJECT_PAT") or ""
        self.number = int(cfg.get("project", {}).get("number") or 0)
        self._meta = None

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.number)

    def meta(self) -> dict:
        if self._meta is None:
            data = graphql(
                """query($login:String!,$number:Int!){user(login:$login){projectV2(number:$number){
                id fields(first:50){nodes{... on ProjectV2SingleSelectField{id name options{id name}}}}}}}""",
                self.token, login=self.cfg["owner"], number=self.number)
            project = data["user"]["projectV2"]
            fields = {f["name"]: f for f in project["fields"]["nodes"] if f}
            self._meta = {"id": project["id"], "fields": fields}
        return self._meta

    def set_fields(self, content_node_id: str, values: dict[str, str]) -> None:
        meta = self.meta()
        item = graphql(
            """mutation($p:ID!,$c:ID!){addProjectV2ItemById(input:{projectId:$p,contentId:$c}){item{id}}}""",
            self.token, p=meta["id"], c=content_node_id)["addProjectV2ItemById"]["item"]["id"]
        for field_name, option_name in values.items():
            fld = meta["fields"].get(field_name)
            if not fld:
                print(f"::warning::Project field '{field_name}' not found")
                continue
            option = next((o for o in fld["options"] if o["name"] == option_name), None)
            if not option:
                print(f"::warning::Option '{option_name}' not found in project field '{field_name}'")
                continue
            graphql(
                """mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{
                projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}}){projectV2Item{id}}}""",
                self.token, p=meta["id"], i=item, f=fld["id"], o=option["id"])


def set_status(number: int, status: str, cfg: dict, issue: dict | None = None) -> None:
    issue = issue or get_issue(number)
    current = labels_of(issue)
    target = None if status in BOARD_ONLY else f"status:{status}"
    for name in current:
        if name.startswith("status:") and name != target:
            remove_label(number, name)
    if target and target not in current:
        add_labels(number, [target])
    project = Project(cfg)
    if project.enabled and "pull_request" not in issue:
        try:
            project.set_fields(issue["node_id"], {
                cfg["project"]["status_field"]: STATUSES[status],
                cfg["project"]["area_field"]: cfg["area"],
            })
        except GitHubError as exc:
            print(f"::warning::Project update failed: {exc}")


# --------------------------------------------------------------------------- routing

@dataclass
class Route:
    action: str = "none"
    number: int = 0
    reason: str = ""
    extra: dict = field(default_factory=dict)


def route_event(event_name: str, event: dict, cfg: dict) -> Route:
    sender = (event.get("sender") or {}).get("login", "")
    trusted = is_trusted(sender, cfg)

    if event_name == "issues":
        issue = event["issue"]
        number = issue["number"]
        labels = labels_of(issue)
        if "agent:stop" in labels:
            return Route(reason="agent:stop label present", number=number)
        act = event["action"]
        if act == "closed":
            return Route("closed", number, "issue closed")
        if not trusted:
            return Route(reason=f"untrusted sender {sender}", number=number)
        if act == "opened":
            return Route("track", number, "new issue", {"status": "backlog"})
        if act == "labeled":
            label = event["label"]["name"]
            if label == "agent:plan":
                return Route("plan", number, "agent:plan label")
            if label == "plan:approved":
                return Route("approve", number, "plan:approved label")
            if label.startswith("exec:"):
                if SUBTASK_RE.search(issue.get("body") or ""):
                    return Route(reason="subtask is dispatched by the orchestrator", number=number)
                assignees = {a["login"].lower() for a in issue.get("assignees", [])}
                if assignees & COPILOT_LOGINS:
                    return Route(reason="already assigned to Copilot", number=number)
                return Route("dispatch", number, f"{label} label")
        return Route(reason=f"issues.{act} ignored", number=number)

    if event_name == "issue_comment":
        issue = event["issue"]
        number = issue["number"]
        body = (event["comment"].get("body") or "").strip()
        if event["action"] != "created" or has_marker(body):
            return Route(reason="not a new owner command", number=number)
        if not trusted:
            return Route(reason=f"untrusted sender {sender}", number=number)
        if "agent:stop" in labels_of(issue):
            return Route(reason="agent:stop label present", number=number)
        first = body.splitlines()[0].strip().lower() if body else ""
        is_pr = "pull_request" in issue
        if is_pr and first.startswith("/review"):
            return Route("review", number, "/review command", {"force": "true"})
        if not is_pr and (first.startswith("/plan") or first.startswith("/replan")):
            return Route("plan", number, "/replan command")
        if not is_pr and first.startswith("/approve"):
            return Route("approve", number, "/approve command")
        return Route(reason="no command", number=number)

    if event_name == "pull_request":
        pr = event["pull_request"]
        number = pr["number"]
        act = event["action"]
        if not is_copilot_pr(pr):
            return Route(reason="not a Copilot pull request", number=number)
        if "agent:stop" in labels_of(pr):
            return Route(reason="agent:stop label present", number=number)
        if act == "review_requested":
            reviewer = (event.get("requested_reviewer") or {}).get("login", "")
            if sender.lower() not in COPILOT_LOGINS or not is_trusted(reviewer, cfg):
                return Route(reason="review request not from Copilot to the owner", number=number)
            return Route("review", number, "Copilot requested review", {"force": "false"})
        if act == "ready_for_review" and trusted:
            return Route("review", number, "PR marked ready for review", {"force": "false"})
        return Route(reason=f"pull_request.{act} ignored", number=number)

    if event_name == "workflow_run":
        run = event["workflow_run"]
        if run.get("path") != COPILOT_SESSION_WORKFLOW or event.get("action") != "completed":
            return Route(reason=f"workflow_run {run.get('path')} {event.get('action')} ignored")
        prs = run.get("pull_requests") or []
        number = prs[0]["number"] if prs else 0
        extra = {"force": "false", "head_branch": run.get("head_branch", "")}
        if run.get("conclusion") == "success":
            return Route("review", number, "Copilot session finished", extra)
        if run.get("conclusion") in ("failure", "timed_out", "startup_failure"):
            return Route("session-failed", number, f"Copilot session {run.get('conclusion')}",
                         {**extra, "run_url": run.get("html_url", "")})
        return Route(reason=f"Copilot session {run.get('conclusion')} ignored", number=number)

    return Route(reason=f"event {event_name} ignored")


def find_pr_for_branch(branch: str) -> dict | None:
    if not branch:
        return None
    owner = repo().split("/")[0]
    prs = gh("GET", f"/repos/{repo()}/pulls?state=open&head={owner}:{urllib.parse.quote(branch, safe='')}")
    return prs[0] if prs else None


def cmd_route(_args: list[str]) -> int:
    cfg = load_config()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    r = route_event(os.environ["GITHUB_EVENT_NAME"], event, cfg)
    if r.action in ("review", "session-failed") and os.environ["GITHUB_EVENT_NAME"] == "workflow_run":
        pr = gh("GET", f"/repos/{repo()}/pulls/{r.number}") if r.number else \
            find_pr_for_branch(r.extra.get("head_branch", ""))
        if not pr or pr["state"] != "open" or not is_copilot_pr(pr) or "agent:stop" in labels_of(pr):
            r = Route(reason=f"no open Copilot PR for {r.extra.get('head_branch')}")
        else:
            r.number = pr["number"]
    if r.action == "session-failed":
        comment(r.number, f"<!-- agent-hub:session-failed -->\nCopilot session ended without success "
                          f"({r.reason}): {r.extra.get('run_url', '')}\nComment `@copilot <hint>` to retry.")
        for target in [r.number, *linked_issues(r.number)]:
            set_status(target, "blocked", cfg)
        r.action = "none"
    set_output(action=r.action, number=str(r.number), force=r.extra.get("force", "false"),
               status=r.extra.get("status", ""))
    summary(f"**agent-hub route:** `{r.action}` for #{r.number} - {r.reason}")
    if r.action == "plan":
        if "agent:plan" in labels_of(get_issue(r.number)):
            remove_label(r.number, "agent:plan")
        set_status(r.number, "planning", cfg)
    return 0


# --------------------------------------------------------------------------- planning

def latest_plan(comments: list[dict]) -> tuple[int, dict | None, dict | None]:
    """Return (version, comment, plan_json) of the newest plan comment."""
    best = (0, None, None)
    for c in comments:
        m = PLAN_RE.search(c.get("body") or "")
        if m and int(m.group(1)) >= best[0]:
            best = (int(m.group(1)), c, extract_block(c["body"], "json"))
    return best


def extract_block(text: str, tag: str) -> dict | None:
    blocks = re.findall(r"```" + re.escape(tag) + r"\s*\n(.*?)\n```", text or "", flags=re.DOTALL)
    for raw in reversed(blocks):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            continue
    return None


def strip_block(text: str, tag: str) -> str:
    return re.sub(r"```" + re.escape(tag) + r"\s*\n.*?\n```", "", text, flags=re.DOTALL).strip()


def executor_lines(cfg: dict) -> str:
    return "\n".join(f"- `{key}` -> custom agent `{cfg['executors'][key]}`"
                     for key in cfg["repo_executors"])


def cmd_plan_prompt(args: list[str]) -> int:
    number, out = int(args[0]), Path(args[1])
    cfg = load_config()
    issue = get_issue(number)
    comments = list_comments(number)
    version, plan_comment, _ = latest_plan(comments)
    owner_comments = [c for c in comments
                      if is_trusted(c["user"]["login"], cfg) and not has_marker(c.get("body"))]
    parts = [
        f"# Planning request for {repo()}#{number}",
        f"Area: {cfg['area']}. Default branch for PRs: `{cfg['base_branch']}`.",
        "Executors available in this repository (use the key in `executor`):",
        executor_lines(cfg),
        f"Default executor: `{cfg['default_executor']}`.",
        "",
        f"## Issue: {issue['title']}",
        issue.get("body") or "(no description)",
    ]
    if owner_comments:
        parts += ["", "## Owner comments and feedback (oldest first)"]
        for c in owner_comments:
            parts += [f"### {c['created_at']}", c["body"]]
    if plan_comment:
        parts += ["", f"## Previous plan (v{version}) - revise it using the feedback above",
                  plan_comment["body"]]
    parts += ["", "Follow your output contract exactly. End with the `agent-plan` JSON block."]
    out.write_text("\n".join(parts), encoding="utf-8")
    set_output(version=str(version + 1))
    return 0


def usage_credits(path: str | None) -> float:
    if not path or not Path(path).exists():
        return 0.0
    try:
        return round(json.loads(Path(path).read_text())["totalNanoAiu"] / 1e9, 2)
    except (KeyError, ValueError):
        return 0.0


def validate_plan(plan: dict | None, cfg: dict) -> str | None:
    if not plan or not isinstance(plan.get("tasks"), list) or not plan["tasks"]:
        return "missing or empty `agent-plan` JSON block"
    ids = set()
    for task in plan["tasks"]:
        for key in ("id", "title", "executor", "body"):
            if not task.get(key):
                return f"task is missing `{key}`"
        if task["executor"] not in cfg["repo_executors"]:
            return f"task {task['id']} uses unknown executor `{task['executor']}`"
        ids.add(task["id"])
    for task in plan["tasks"]:
        unknown = set(task.get("depends_on") or []) - ids
        if unknown:
            return f"task {task['id']} depends on unknown tasks {sorted(unknown)}"
    return None


def cmd_plan_publish(args: list[str]) -> int:
    number, response_path = int(args[0]), Path(args[1])
    usage = args[2] if len(args) > 2 else None
    cfg = load_config()
    response = response_path.read_text(encoding="utf-8") if response_path.exists() else ""
    plan = extract_block(response, "agent-plan")
    error = validate_plan(plan, cfg)
    version = latest_plan(list_comments(number))[0] + 1
    credits = usage_credits(usage)
    role = cfg["models"]["planner"]
    if error:
        excerpt = response[-6000:] if response else "(empty response)"
        comment(number, f"<!-- agent-hub:plan-error -->\n### Planner failed: {error}\n\n"
                        f"Comment `/replan <hint>` to retry.\n\n<details><summary>Raw output"
                        f"</summary>\n\n{excerpt}\n\n</details>")
        set_status(number, "blocked", cfg)
        return 1
    body_md = strip_block(response, "agent-plan")
    gate = cfg["plan_gate"]
    next_step = ("Starting executors automatically (plan gate is off)." if gate == "never" else
                 "**Next:** add label `plan:approved` or comment `/approve` to start executors, "
                 "or comment `/replan <feedback>` to revise.")
    comment(number, "\n".join([
        f"<!-- agent-hub:plan v={version} credits={credits} -->",
        f"## Plan v{version}",
        f"<sub>planner - `{role['model']}` {role.get('fusion_tier', '')} - {credits} AI credits"
        f" - {len(plan['tasks'])} task(s)</sub>",
        "",
        body_md,
        "",
        "---",
        next_step,
        "",
        "<details><summary>Machine-readable plan</summary>",
        "",
        "```json",
        json.dumps(plan, indent=2),
        "```",
        "</details>",
    ]))
    summary(f"Published plan v{version} for #{number} ({credits} AI credits)")
    if gate == "never":
        return cmd_approve([str(number)])
    set_status(number, "plan-review", cfg)
    return 0


# --------------------------------------------------------------------------- execution

def executor_of(issue: dict, cfg: dict) -> str:
    for name in labels_of(issue):
        if name.startswith("exec:") and name[5:] in cfg["executors"]:
            return name[5:]
    return cfg["default_executor"]


def assignment_payload(issue: dict, executor: str, cfg: dict) -> dict:
    agent = cfg["executors"][executor]
    model = cfg["models"].get(agent, {}).get("model", "auto")
    instructions = (
        "You are running inside the agent-hub workflow. Follow the task in the issue body (and the "
        "latest 'Plan vN' comment if present). Fill the PR description template from your agent "
        f"profile and include 'Fixes #{issue['number']}'. When done, request review from "
        f"@{cfg['owner']}; an automated reviewer will follow up with @copilot comments."
    )
    return {
        "assignees": [COPILOT_ASSIGNEE],
        "agent_assignment": {
            "target_repo": repo(),
            "base_branch": cfg["base_branch"],
            "custom_agent": agent,
            "model": "" if model == "auto" else model,
            "custom_instructions": instructions,
        },
    }


def dispatch(number: int, cfg: dict, issue: dict | None = None) -> bool:
    issue = issue or get_issue(number)
    executor = executor_of(issue, cfg)
    payload = assignment_payload(issue, executor, cfg)
    try:
        gh("POST", f"/repos/{repo()}/issues/{number}/assignees", payload, token=pat())
    except GitHubError as exc:
        comment(number, f"<!-- agent-hub:dispatch-error -->\n### Dispatch failed\n\n```\n{exc}\n```\n"
                        "Check the `AGENT_PAT` secret and Copilot cloud agent settings, then re-add "
                        f"the `exec:{executor}` label.")
        set_status(number, "blocked", cfg, issue)
        return False
    if f"exec:{executor}" not in labels_of(issue):
        add_labels(number, [f"exec:{executor}"])
    model = payload["agent_assignment"]["model"] or "auto"
    comment(number, f"<!-- agent-hub:dispatched -->\nDispatched to **{cfg['executors'][executor]}** "
                    f"(model `{model}`, base `{cfg['base_branch']}`).")
    set_status(number, "in-progress", cfg, issue)
    summary(f"Dispatched #{number} to {cfg['executors'][executor]} ({model})")
    return True


def cmd_dispatch(args: list[str]) -> int:
    return 0 if dispatch(int(args[0]), load_config()) else 1


def subtasks_of(parent: int) -> list[dict]:
    result = []
    for sub in gh("GET", f"/repos/{repo()}/issues/{parent}/sub_issues?per_page=100", paginate=True):
        m = SUBTASK_RE.search(sub.get("body") or "")
        if m and int(m.group(1)) == parent:
            result.append({"issue": sub, "task": m.group(2),
                           "depends": [d for d in m.group(3).split(",") if d]})
    return result


def ready_subtasks(subs: list[dict]) -> list[dict]:
    done = {s["task"] for s in subs
            if s["issue"]["state"] == "closed" and s["issue"].get("state_reason") == "completed"}
    return [s for s in subs
            if s["issue"]["state"] == "open"
            and "status:ready" in labels_of(s["issue"])
            and not s["issue"].get("assignees")
            and set(s["depends"]) <= done]


def cmd_approve(args: list[str]) -> int:
    number = int(args[0])
    cfg = load_config()
    issue = get_issue(number)
    version, _, plan = latest_plan(list_comments(number))
    if error := validate_plan(plan, cfg):
        comment(number, f"<!-- agent-hub:approve-error -->\nCannot approve: {error}. "
                        "Add `agent:plan` or comment `/plan` first.")
        return 1
    if "plan:approved" in labels_of(issue):
        remove_label(number, "plan:approved")
    tasks = plan["tasks"]
    if len(tasks) == 1:
        task = tasks[0]
        add_labels(number, [f"exec:{task['executor']}"])
        issue = get_issue(number)
        return 0 if dispatch(number, cfg, issue) else 1

    existing = {s["task"] for s in subtasks_of(number)}
    created = []
    for task in tasks:
        if task["id"] in existing:
            continue
        deps = ",".join(task.get("depends_on") or [])
        body = "\n".join([
            task["body"],
            "",
            "---",
            f"Part of #{number} (plan v{version}, task {task['id']}). "
            + (f"Depends on: {deps}." if deps else "No dependencies."),
            f"<!-- agent-hub:subtask parent={number} task={task['id']} depends={deps} -->",
        ])
        sub = gh("POST", f"/repos/{repo()}/issues", {
            "title": f"[{task['id']}] {task['title']}",
            "body": body,
            "labels": [f"exec:{task['executor']}", "agent:subtask", "status:ready"],
        })
        gh("POST", f"/repos/{repo()}/issues/{number}/sub_issues", {"sub_issue_id": sub["id"]})
        set_status(sub["number"], "ready", cfg, sub)
        created.append(f"- #{sub['number']} {task['id']} -> `{task['executor']}`"
                       + (f" (after {deps})" if deps else ""))
    comment(number, "<!-- agent-hub:subtasks -->\n### Plan approved\n" + "\n".join(created or ["(subtasks already existed)"]))
    set_status(number, "in-progress", cfg)
    for sub in ready_subtasks(subtasks_of(number)):
        dispatch(sub["issue"]["number"], cfg, sub["issue"])
    return 0


def cmd_closed(args: list[str]) -> int:
    number = int(args[0])
    cfg = load_config()
    issue = get_issue(number)
    set_status(number, "done", cfg, issue)
    m = SUBTASK_RE.search(issue.get("body") or "")
    if not m:
        return 0
    parent = int(m.group(1))
    subs = subtasks_of(parent)
    if issue.get("state_reason") != "completed":
        comment(parent, f"<!-- agent-hub:subtask-closed -->\nSubtask #{number} was closed as "
                        f"`{issue.get('state_reason')}`; dependent subtasks stay queued.")
        return 0
    for sub in ready_subtasks(subs):
        dispatch(sub["issue"]["number"], cfg, sub["issue"])
    if subs and all(s["issue"]["state"] == "closed" for s in subs):
        comment(parent, "<!-- agent-hub:parent-done -->\nAll subtasks are closed. Closing this issue.")
        gh("PATCH", f"/repos/{repo()}/issues/{parent}", {"state": "closed", "state_reason": "completed"})
    return 0


def cmd_track(args: list[str]) -> int:
    set_status(int(args[0]), args[1] or "backlog", load_config())
    return 0


# --------------------------------------------------------------------------- review

def linked_issues(pr_number: int) -> list[int]:
    owner, name = repo().split("/")
    try:
        data = graphql(
            """query($o:String!,$n:String!,$pr:Int!){repository(owner:$o,name:$n){pullRequest(number:$pr){
            closingIssuesReferences(first:10){nodes{number}}}}}""",
            os.environ.get("GH_TOKEN", ""), o=owner, n=name, pr=pr_number)
        return [n["number"] for n in data["repository"]["pullRequest"]["closingIssuesReferences"]["nodes"]]
    except GitHubError:
        pr = gh("GET", f"/repos/{repo()}/pulls/{pr_number}")
        return [int(n) for n in re.findall(r"(?i)(?:fixes|closes|resolves)\s+#(\d+)", pr.get("body") or "")]


def review_history(pr_number: int) -> list[dict]:
    history = []
    for c in list_comments(pr_number):
        m = REVIEW_RE.search(c.get("body") or "")
        if m:
            sha = REVIEW_SHA_RE.search(c["body"])
            history.append({"round": int(m.group(1)), "credits": float(m.group(2)), "body": c["body"],
                            "sha": sha.group(1) if sha else None})
    return sorted(history, key=lambda h: h["round"])


def cmd_review_prompt(args: list[str]) -> int:
    number, out = int(args[0]), Path(args[1])
    force = os.environ.get("FORCE_REVIEW", "false") == "true"
    cfg = load_config()
    pr = gh("GET", f"/repos/{repo()}/pulls/{number}")
    history = review_history(number)
    head_sha = pr["head"]["sha"]
    if history and not force and history[-1].get("sha") == head_sha:
        set_output(skip="true", round=str(len(history)), sha=head_sha)
        summary(f"Review skipped for PR #{number}: no new commits since the last review")
        return 0
    round_no = len(history) + 1
    max_fix = int(cfg["max_fix_rounds"])
    if round_no > max_fix + 1 and not force:
        set_output(skip="true", round=str(round_no), sha=head_sha)
        for target in [number, *linked_issues(number)]:
            set_status(target, "in-review", cfg)
        summary(f"Review skipped for PR #{number}: {max_fix} fix rounds already used")
        return 0
    for target in [number, *linked_issues(number)]:
        set_status(target, "to-check", cfg)
    final = round_no > max_fix
    parts = [
        f"# Review request for {repo()} PR #{number} (round {round_no}, max fix rounds {max_fix})",
        "This is the FINAL round: report remaining issues for the human owner." if final else
        "Blocking findings will be sent back to the executor agent.",
        f"Base `{pr['base']['ref']}`, head `{pr['head']['ref']}`. The diff is in `../pr.diff`; "
        "the PR branch is checked out in the current directory.",
        "",
        f"## PR: {pr['title']}",
        pr.get("body") or "(empty description - this itself is a blocking finding)",
    ]
    for issue_no in linked_issues(number):
        issue = get_issue(issue_no)
        parts += ["", f"## Linked issue #{issue_no}: {issue['title']}", issue.get("body") or ""]
        _, plan_comment, _ = latest_plan(list_comments(issue_no))
        m = SUBTASK_RE.search(issue.get("body") or "")
        if not plan_comment and m:
            _, plan_comment, _ = latest_plan(list_comments(int(m.group(1))))
        if plan_comment:
            parts += ["", "### Approved plan", strip_block(plan_comment["body"], "json")]
    for h in history:
        parts += ["", f"## Your previous review (round {h['round']})", h["body"]]
    parts += ["", "Follow your output contract exactly. End with the `agent-review` JSON block."]
    out.write_text("\n".join(parts), encoding="utf-8")
    set_output(skip="false", round=str(round_no), base=pr["base"]["ref"], sha=head_sha)
    return 0


def mark_ready(number: int) -> None:
    pr = gh("GET", f"/repos/{repo()}/pulls/{number}")
    if not pr.get("draft"):
        return
    query = """mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{isDraft}}}"""
    for token in (os.environ.get("GH_TOKEN", ""), os.environ.get("AGENT_PAT", "")):
        if not token:
            continue
        try:
            graphql(query, token, id=pr["node_id"])
            return
        except GitHubError as exc:
            print(f"::warning::Could not mark PR #{number} ready with this token: {exc}")


AGENT_TASKS_API_VERSION = "2026-03-10"


def fix_task_payload(pr: dict, issue: dict | None, round_no: int, findings: str, cfg: dict) -> dict:
    """Agent task that commits fixes to the existing PR branch with the configured fixer model."""
    executor = executor_of(issue, cfg) if issue else cfg["default_executor"]
    agent = cfg["executors"][executor]
    model = (cfg["models"].get("fixer") or cfg["models"].get(agent) or {}).get("model", "auto")
    issue_ref = f" for issue #{issue['number']}" if issue else ""
    prompt = "\n".join([
        f"Address the blocking findings from automated review round {round_no}/{cfg['max_fix_rounds']} "
        f"on pull request #{pr['number']}{issue_ref}. Commit the fixes to this existing branch; do not "
        "open a new pull request.",
        "Fix every blocking finding, reply to advisory findings only if you skip them, keep the PR "
        "description in the template from your agent profile up to date, and re-run verification.",
        "",
        "## Review findings",
        findings,
    ])
    payload = {
        "prompt": prompt,
        "custom_agent": agent,
        "base_ref": pr["base"]["ref"],
        "head_ref": pr["head"]["ref"],
        "create_pull_request": False,
    }
    if model != "auto":
        payload["model"] = model
    return payload


def start_fix_task(pr: dict, issue: dict | None, round_no: int, findings: str, cfg: dict) -> dict:
    payload = fix_task_payload(pr, issue, round_no, findings, cfg)
    task = gh("POST", f"/agents/repos/{repo()}/tasks", payload, token=pat(),
              headers={"X-GitHub-Api-Version": AGENT_TASKS_API_VERSION})
    return {"agent": payload["custom_agent"], "model": payload.get("model", "auto"),
            "url": (task or {}).get("html_url", "")}


def cmd_review_publish(args: list[str]) -> int:
    number, response_path, round_no = int(args[0]), Path(args[1]), int(args[2])
    usage = args[3] if len(args) > 3 else None
    head_sha = args[4] if len(args) > 4 else ""
    cfg = load_config()
    response = response_path.read_text(encoding="utf-8") if response_path.exists() else ""
    verdict = extract_block(response, "agent-review") or {}
    credits = usage_credits(usage)
    body_md = strip_block(response, "agent-review") or "(reviewer returned no output)"
    max_fix = int(cfg["max_fix_rounds"])
    decision = verdict.get("verdict")
    issues = linked_issues(number)
    marker = f"<!-- agent-hub:review round={round_no} verdict={decision} credits={credits} sha={head_sha} -->"

    if decision == "changes_requested" and round_no <= max_fix:
        pr = gh("GET", f"/repos/{repo()}/pulls/{number}")
        issue = get_issue(issues[0]) if issues else None
        try:
            task = start_fix_task(pr, issue, round_no, body_md, cfg)
            # Bot-authored on purpose: Copilot ignores it, so it does not start a second session.
            comment(number, "\n".join([
                marker,
                f"## Agent review round {round_no}/{max_fix} - changes requested",
                f"<sub>fix dispatched to `{task['agent']}` with model `{task['model']}`"
                + (f" - [session]({task['url']})" if task["url"] else "") + f" - {credits} AI credits</sub>",
                "",
                body_md,
            ]))
        except GitHubError as exc:
            print(f"::warning::Agent task API failed, falling back to @copilot: {exc}")
            comment(number, "\n".join([
                f"@copilot please address the blocking findings below (agent review round "
                f"{round_no}/{max_fix}). Keep the PR description template up to date and re-run verification.",
                marker,
                "",
                f"> Note: the fixer model could not be forced (agent task API: `{str(exc)[:200]}`); "
                "this round inherits the PR's model. Grant `AGENT_PAT` the *Agent tasks: read and write* "
                "permission (agent-hub docs/setup.md).",
                "",
                body_md,
            ]), token=pat())
        for target in [number, *issues]:
            set_status(target, "to-check", cfg)
        summary(f"Review round {round_no} on PR #{number}: changes requested ({credits} AI credits)")
        return 0

    total = round(sum(h["credits"] for h in review_history(number)) + credits, 2)
    if decision == "approve":
        header = "## Agent review complete - ready for your review"
    elif decision == "changes_requested":
        header = "## Agent review rounds exhausted - blocking findings remain"
    else:
        header = "## Agent review could not produce a verdict - please review manually"
    comment(number, "\n".join([
        marker.replace(" -->", " final=1 -->"),
        header,
        f"<sub>reviewer - `{cfg['models']['reviewer']['model']}` - round {round_no} - "
        f"{total} AI credits for all review rounds</sub>",
        "",
        body_md,
        "",
        "---",
        "**Next:** review and merge, comment `@copilot <request>` for more changes, or `/review` for "
        "another automated pass.",
    ]))
    mark_ready(number)
    for target in [number, *issues]:
        set_status(target, "in-review", cfg)
    summary(f"Review finished on PR #{number}: {decision} ({total} AI credits total)")
    return 0


# --------------------------------------------------------------------------- labels

def final_answer(events: list[dict]) -> str:
    """Pick the main agent's final answer from Copilot CLI `--output-format json` events.

    Text mode renders Markdown for the terminal on some runners (fences and headings are lost),
    so the raw `assistant.message` content is the only stable machine interface.
    """
    messages = [e["data"]["content"] for e in events
                if e.get("type") == "assistant.message"
                and (e.get("data") or {}).get("content", "").strip()
                and not e["data"].get("parentToolCallId")]
    for text in reversed(messages):
        if "```agent-" in text:
            return text
    return messages[-1] if messages else ""


def cmd_extract_response(args: list[str]) -> int:
    src, out = Path(args[0]), Path(args[1])
    events = []
    if src.exists():
        for line in src.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    answer = final_answer(events)
    out.write_text(answer, encoding="utf-8")
    print(f"extracted {len(answer)} characters from {len(events)} events")
    return 0


def cmd_role_config(args: list[str]) -> int:
    role = load_config()["models"][args[0]]
    set_output(model=role.get("model", "auto"), fusion_tier=role.get("fusion_tier", ""),
               effort=role.get("reasoning_effort", ""), max_credits=str(role.get("max_ai_credits", 100)))
    return 0

def cmd_sync_labels(_args: list[str]) -> int:
    labels = json.loads((HERE / "labels.json").read_text(encoding="utf-8"))
    existing = {lbl["name"] for lbl in gh("GET", f"/repos/{repo()}/labels?per_page=100", paginate=True)}
    for lbl in labels:
        payload = {"color": lbl["color"], "description": lbl["description"]}
        if lbl["name"] in existing:
            gh("PATCH", f"/repos/{repo()}/labels/{urllib.parse.quote(lbl['name'], safe='')}", payload)
        else:
            gh("POST", f"/repos/{repo()}/labels", {"name": lbl["name"], **payload})
    print(f"Synced {len(labels)} labels")
    return 0


COMMANDS = {
    "route": cmd_route,
    "plan-prompt": cmd_plan_prompt,
    "plan-publish": cmd_plan_publish,
    "approve": cmd_approve,
    "dispatch": cmd_dispatch,
    "review-prompt": cmd_review_prompt,
    "review-publish": cmd_review_publish,
    "closed": cmd_closed,
    "track": cmd_track,
    "sync-labels": cmd_sync_labels,
    "role-config": cmd_role_config,
    "extract-response": cmd_extract_response,
}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(__doc__)
        return 2
    try:
        return COMMANDS[argv[1]](argv[2:])
    except GitHubError as exc:
        print(f"::error::{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
