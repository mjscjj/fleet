# fleet: run coding agents across your machines

[中文](README.md)

A handful of machines form a fleet. One hub keeps track of them; anyone, person or agent, hands work to an agent on any machine through the hub (TRAE CLI, Claude Code, Codex, ...), follows up, stops it, answers its approval prompts, or hands it over to another machine. Every task is one Markdown file on the hub. The hub also serves a knowledge base every agent shares, and a console.

- **No relay.** A `fleet runner` on each machine pulls its work from the hub; the hub never connects to a machine. Macs nobody can SSH into, containers and laptops whose IP keeps changing all work the same way.
- **Not tied to one agent.** Which CLI and model a machine uses is that machine's setting. The backend is either the machine's own [Paseo](https://paseo.sh) daemon or any [ACP](https://agentclientprotocol.com) agent the runner starts itself.
- **Python standard library only**; the console is static files with no build step.

## How it works

```
        fleet run / console                     on every machine
  person or agent ─────────▶  hub (registry.py) ◀──────── fleet runner
                              · machines, heartbeats        long poll (≤30 s)
                              · task ledger (Markdown)      reports state and results
                              · one command queue per machine   │
                              · knowledge base, console          ▼
                                                    Paseo (local) or an ACP agent
                                                    TRAE CLI · Claude Code · Codex …
```

1. `fleet run <machine> "task"`: the hub writes `~/fleet/tasks/<date>/<id>-<machine>-<title>.md` (queued) and queues a `run` for that machine.
2. The machine's runner, already waiting on a long poll, gets it at once, starts a session locally and reports `running` with the session id.
3. The runner checks the session every 5 s; when the turn ends it reports the last message as the result and closes the session (unless `--keep`).
4. Follow-ups, stops and approval answers are commands too; for a machine that is offline they wait on the hub until it connects.

Reliability rules:

- A long poll is held for at most 30 s (the hub caps it at 60 s). Some networks silently cut connections that stay idle for a few minutes, and neither end notices.
- Each command has an id. The runner acknowledges it on its next poll, and the hub deletes it only then; unacknowledged commands are sent again, and the runner skips ids it has already run.
- Reports go through a local outbox that survives restarts and hub outages.
- After a restart the runner resumes watching its Paseo sessions. An ACP turn it was running counts as interrupted; a follow-up continues the same session.

## Install

Python 3.9+ and git.

Hub (Linux, systemd user service):

```bash
curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- hub
```

To require a token, write `~/fleet/token` (or set `FLEET_TOKEN`) before starting it. Every API call, the CLI and the console then need it.

Every machine (the hub's own included):

```bash
curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- join http://<hub>:6780 \
  --name dev1 --agent traecli/gpt-6.1-sol/high --mode bypass_permissions [--token <token>] [--label net=intranet]
```

`fleet join` writes `~/.config/fleet/node.json`, links the agent Skill, and keeps the runner alive: cron checks every 2 minutes on Linux (works in containers without systemd), launchd on macOS. A bare `fleet join` reinstalls and restarts it from the current code; `fleet leave` leaves.

A machine that cannot reach the hub, but that the hub can reach over SSH: on the hub, `systemctl --user enable --now fleet-tunnel@<ssh-alias>` (see `systemd/`), then join that machine with `http://127.0.0.1:6780`.

Upgrade: on the hub `git -C ~/.local/fleet pull && systemctl --user restart fleet-registry`; then `fleet upgrade --all` (each runner pulls and re-execs itself).

## Agents and backends

An agent is `[backend:]provider/model`, e.g. `traecli/gpt-6.1-sol/high`, `acp:claude/claude-opus-5`, `acp:codex/gpt-6.1-sol[high]`. Without a backend, a machine with Paseo uses `paseo`, otherwise `acp`.

- **paseo**: the runner calls the local `paseo` CLI. Sessions also show up in the Paseo app.
- **acp**: the runner starts the agent itself, one process per turn; session records live in `~/fleet/runner/acp/`. Built in: `traecli` (`traecli acp serve`), `claude` (`claude-agent-acp`) and `codex` (`codex-acp`). The last two install with `fleet acp-install` (needs npm). Add others in `node.json`, e.g. `"acp": {"gemini": ["gemini", "--experimental-acp"]}`.

Model and permission mode are set from what the agent itself offers: a model name it lists is used as is; otherwise a trailing `/high` or `[high]` is taken as the reasoning effort. `fleet nodes --json` (`agents`) shows what each machine can run.

The hub runs no agent and picks none. Each machine's default comes from its own `fleet join --agent`, and `--agent` on `fleet run` overrides it.

## Usage

```
fleet nodes                                machines, online or not, default agent, running sessions
fleet run <machine> "task" [--wait]        hand out work (- reads stdin); --agent / --mode / --cwd / --keep
fleet run <machine> - --session <id>       hand it to a session already open there (see fleet sessions <machine>)
fleet run <machine> "next" --from-task N   transfer: carry task N's prompt, history and result over
fleet reply <id> "more" [--wait]           continue in the same session
fleet stop <id>                            stop (waits for an offline machine; work not handed out is withdrawn)
fleet show <id> / fleet answer <id> <opt>  read a task; answer its pending approval
fleet ls [--to N] [--status S]             task list
fleet kb [file] [--ls] [--put]             knowledge base
fleet upgrade [machine ...|--all]          upgrade and restart runners
```

Handing work between machines, local to remote or back: sessions are not moved, since they are tied to paths and environment and differ between CLIs. Write a handoff note and start a new session with it: goal, where things stand, findings and dead ends, where the files are, next step, what done looks like. Push code to a branch and name it in the note. To move a task that is already out, use `--from-task`.

## Security

- Without a token the hub has no login: anyone who can reach its port can hand out work. Set a token unless the network is fully trusted.
- Default agents usually run without approval prompts, so a task can do anything on its machine.
- The runner starts agents with the machine user's login environment (PATH, proxies, API settings).
- The knowledge base is plain Markdown.

## Hub API (used by runners)

| Endpoint | |
|---|---|
| `POST /api/join`, `/api/heartbeat` | join; heartbeat every 2 min (available agents, runner version) |
| `GET /api/nodes/<name>/inbox?wait=30&ack=<id,…>` | take commands, acknowledging the previous batch: `run` `send` `watch` `stop` `answer` `query` `upgrade` |
| `POST /api/tasks/<id>/report` | `status` (running / blocked / done / failed), `session`, `result`, `ask` (pending approval) |
| `POST /api/replies/<id>` | answer a `query` (sessions / logs / probe) |

Runner calls carry `X-Fleet-Node: <node_id>`; with a token, every call also carries `Authorization: Bearer <token>`.

## License

Apache-2.0
