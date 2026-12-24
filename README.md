# Personal AI Core

A local workflow for AI agents that keep working while the conversation moves on. A planner can delegate a check to a worker, prepare the next step in parallel, and route the result directly to the reviewer. Each run leaves a receipt that another session can inspect and claim.

```mermaid
flowchart LR
    Plan[Agreed plan] --> Checks[Independent checks]
    Plan --> Prep[Prepare next step]
    Checks --> Run[Run receipt]
    Prep -->|Attach notes| Run
    Run -->|Check and claim| Review[Reviewer]
```

## Try a handoff

Run these commands from the repository root with Python 3.10+. Each command runs in a fresh process. The names below are local role aliases. This walkthrough exercises the handoff protocol with a simulated external worker.

```sh
python workflow.py start review v1 --by planner --executor worker --to reviewer --goal "Review an API contract"
python workflow.py update review v1 --note "Check the response shape first"
python workflow.py update review v1 --status completed --note "Ready for review"
python workflow.py list --for reviewer
python workflow.py update review v1 --claim reviewer
python workflow.py update review v1 --handled reviewer --note "Reviewed"
python workflow.py list --for reviewer
```

The last list is empty on a fresh checkout. Add `--all` to see the handled run. Repeating the same completion or acknowledgement reuses the receipt. Use a new batch ID for another run.

## Run work in the background

[workflow.py](workflow.py) reads a trusted local plan at `.local/tasks/<task>/plan.json`. Each named step has one action. The plan below starts a local check while waiting for an external response.

```json
{
  "local": { "check": ["expected.json", "local.json"] },
  "incoming": { "wait": "response.json", "timeout": 120 },
  "compare": { "check": ["expected.json", "@incoming"], "after": ["incoming"] },
  "review": { "next": "Review both results", "prepare": "Gather acceptance criteria", "after": ["local", "compare"] }
}
```

Place the plan and both local inputs in `.local/tasks/contract/`. Run `python workflow.py plan contract` to inspect dependencies and preparation hints, then `python workflow.py start contract v1 --to reviewer`. The worker returns control immediately. A producer supplies the response by atomically placing it at `.local/tasks/contract/runs/v1/events/response.json`. Run `python workflow.py check contract v1` to revalidate evidence and see the handoff.

- **Execution** — Independent steps run concurrently. Checks sharing a build tree run in sequence. A failure blocks its dependents. `prepare` and `next` describe work for the host agent.
- **Routing** — `--executor` records a worker launched by the host. `--to` selects a local recipient. An explicit `--thread` can request a callback through a compatible Codex CLI with `queue --resume`. Queue acceptance and result handling have separate receipts.
- **Recovery** — A changed plan, modified evidence or superseded batch invalidates the result. Use `list` to recover pending work and `check` before acting. Cancellation stops scheduling successors. Already launched processes may finish.

## Development guidance

Start with the [working agreement](instructions.md). Load each skill when its decision comes up. The skill guides are in Chinese. For hosts that discover skills by directory, save each `<name>-SKILL.md` as `skills/<name>/SKILL.md`.

| Decision | Skill |
| --- | --- |
| What does the evidence establish? | [Investigate](ask-SKILL.md) |
| Which contracts and responsibilities need agreement? | [Design](design-SKILL.md) |
| Where should the change be made? | [Develop](dev-SKILL.md) |
| What is missing, redundant or risky? | [Review](review-SKILL.md) |
| Which observations establish acceptance? | [Test](test-SKILL.md) |
| Which version actually reached the target? | [Release](release-SKILL.md) |
| What should a later session pick up? | [Follow up](todo-SKILL.md) |

## Tools and local state

- [contract.py](contract.py) compares JSON fields, types and values, including JSON encoded inside a string.
- [worktree.py](worktree.py) creates isolated Git worktrees and reports branch changes separately from working edits.
- [verify.py](verify.py) checks targeted Maven results against fresh Surefire reports and a Git snapshot. Java sample execution also needs a JDK.
- [todo.py](todo.py) stores local follow-ups with explicit client and session aliases.

The core uses the Python standard library. Task records, logs and notes live under `.local/`. Use trusted plans, repositories and input files. Each optional integration runs with the local user's permissions.
