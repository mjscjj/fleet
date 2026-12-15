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
  --name dev1 --agent claude/claude-opus-5 --mode bypassPermissions [--token <token>] [--label net=intranet]
```

Add `--with-paseo` to have this machine's sessions show up in the Paseo app. It installs Paseo from npm into `~/.local/share/fleet/paseo` (needs Node.js 20.11+, leaves global npm alone) and starts its daemon. If TRAE CLI is present it is registered with Paseo too, since Paseo only finds Claude Code, Codex, Cursor and the like by itself. From then on the runner restarts the daemon whenever it is down. To watch from a phone, run the `paseo daemon pair --relay` it prints; that turns on Paseo's own relay, which fleet itself does not need.

`fleet join` writes `~/.config/fleet/node.json`, links the agent Skill, and keeps the runner alive: cron checks every 2 minutes on Linux (works in containers without systemd), launchd on macOS. A bare `fleet join` reinstalls and restarts it from the current code; `fleet leave` leaves.

A machine that cannot reach the hub, but that the hub can reach over SSH: on the hub, `systemctl --user enable --now fleet-tunnel@<ssh-alias>` (see `systemd/`), then join that machine with `http://127.0.0.1:6780`.

Upgrade the hub first: `git -C ~/.local/fleet pull && systemctl --user restart fleet-registry`. Then run `fleet upgrade --all`: each runner switches to the hub's current code and re-execs itself. Running Paseo sessions are unaffected; ACP turns are allowed to finish first. The hub serves its own checkout read-only at `/git/` over git's plain HTTP protocol (token required when one is set), and runners pull only from there. So every machine only ever needs to reach the hub. ACP turns get up to an hour before they are ended. A machine whose checkout cannot fast-forward (local edits) stays on its version; the reason is only in its `runner.log`. A new machine without GitHub access can install straight from the hub: `FLEET_REPO=http://<hub>:6780/git/ sh install.sh join …` (not when the hub has a token).

## Agents and backends

An agent is `[backend:]provider/model`, e.g. `claude/claude-opus-5`, `acp:codex/<model>/high`, `acp:cursor/<model>`. Without a backend, `fleet join --agent` picks `paseo` when Paseo is installed, otherwise `acp`; `fleet run --agent` keeps the machine's default backend.

- **paseo**: the runner calls the local `paseo` CLI. Sessions also show up in the Paseo app.
- **acp**: the runner starts the agent itself, one process per turn; session records live in `~/fleet/runner/acp/`. Built in: `traecli` (`traecli acp serve`), `cursor` (`cursor-agent acp`), `claude` (`claude-agent-acp`) and `codex` (`codex-acp`). TRAE CLI and Cursor CLI speak ACP themselves; Claude Code and Codex need `fleet acp-install` (needs npm). Cursor has no never-ask mode; `force` adds its `--force`. Add others in `node.json`, e.g. `"acp": {"gemini": ["gemini", "--experimental-acp"]}`.

**Tasks run with full access.** Nobody is there to approve anything, so the hub picks each agent's never-ask mode (`FULL_ACCESS` in `registry.py`) whatever the machine's default agent is set to; Cursor always asks through Paseo, so it goes through ACP. Pass `--mode` only to tighten it. Agents not in the table keep the machine's own mode, and an open Paseo session a task is handed to is switched to that mode first (a Codex session opened by hand starts in a mode that asks). Re-dispatching from the console keeps a mode the old task set on purpose, but not an old record's asking `auto`.

Model and permission mode are set from what the agent itself offers: a model name it lists is used as is; for parameterised names (Cursor's `gpt-5.6-sol[context=272k,…]`) a bare `gpt-5.6-sol` picks the one variant that matches; otherwise a trailing `/high` is split off as the reasoning effort. A model or mode the agent does not take is not an error: it runs with its own default, and the task gets a note saying what did not take (a mode that did not take usually means an approval prompt for every command). `fleet nodes --json` (`agents`) shows what each machine can run.

The hub runs no agent and picks none. Each machine's default comes from its own `fleet join --agent`, and `--agent` on `fleet run` overrides it.

## Usage

```
fleet nodes                                machines, online or not, default agent, running sessions
fleet run <machine> "task" [--wait]        hand out work (- reads stdin); --agent / --mode / --cwd / --keep
                                           full access by default; give --mode only to tighten it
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

## Configuration

Hub: `FLEET_HOME` (data, default `~/fleet`), `FLEET_PORT` (6780), `FLEET_TOKEN` (or `$FLEET_HOME/token`).
Machines: `FLEET_CONFIG` (default `~/.config/fleet/node.json`), `FLEET_DATA` (default `~/fleet`). `install.sh`: `FLEET_DIR`, `FLEET_REPO`.
`node.json`: `hub`, `name`, `node_id` (written by `fleet join`), `agent` (`backend` / `provider` / `model` / `mode`), `token`, `labels`, `paseo`, `path`, and `acp` for extra ACP commands.

## Design choices and known limits

- **Machines connect to the hub, never the other way.** A machine that can reach the hub (directly, over VPN or through an SSH tunnel) can work; the hub needs no addresses and no relay. A machine that neither side can reach is offline until it can, and its commands wait on the hub.
- **30-second long polls.** Some networks silently drop connections that stay idle for around five minutes; under 30 seconds was solid. Commands are deleted only once acknowledged, so a dropped one is resent, never lost.
- **Sessions do not move between machines.** They are tied to paths and environment and differ between CLIs. Handoffs and transfers carry the record and a note into a new session.
- **One process per ACP turn.** The agent exits when the turn ends and the next turn loads the session again. A runner restart therefore interrupts only a turn in flight, and a follow-up continues it.
- Approvals: tasks run with full access by default, but some tools still ask; Paseo and ACP sessions alike are answered through the hub (`fleet answer`, or the buttons on the task in the console).
- ACP session records in `~/fleet/runner/acp/` are never pruned.
- The hub is a single process with file storage: fine for a personal or small-team fleet of a few to a few dozen machines.

## Development

```bash
FLEET_HOME=/tmp/fleet-hub FLEET_PORT=16795 python3 registry.py &
export FLEET_CONFIG=/tmp/fleet-t1/node.json FLEET_DATA=/tmp/fleet-t1/data
./fleet join http://127.0.0.1:16795 --name t1 --agent acp:claude/claude-opus-5 --mode bypassPermissions --no-service
./fleet runner &
./fleet run t1 "reply OK" --wait
```

`--no-service` installs no cron / launchd entry and leaves skill links alone; an `acp:` default agent keeps the test away from the machine's own Paseo. There is no test suite; after a change, at least run, follow up and stop a task, and run an approval through ACP (`--mode default` and a write outside the workspace).

## Hub API (used by runners)

| Endpoint | |
|---|---|
| `POST /api/join`, `/api/heartbeat`, `/api/leave` | join; heartbeat every 2 min (available agents, runner version); leave |
| `GET /api/nodes/<name>/inbox?wait=30&ack=<id,…>` | take commands, acknowledging the previous batch: `run` `send` `stop` `answer` `query` `upgrade` |
| `POST /api/tasks/<id>/report` | `status` (running / blocked / done / failed), `session`, `result`, `ask` (pending approval) |
| `POST /api/replies/<id>` | answer a `query` (sessions / logs / probe) |
| `GET /git/…` | the hub's own checkout, for upgrades |

Runner calls carry `X-Fleet-Node: <node_id>`; a runner can only read its own inbox and report on its own tasks. With a token, every `/api/` and `/git/` call also carries `Authorization: Bearer <token>`. The console and CLI use the rest of `/api/` (nodes, tasks, reply / stop / answer, logs, kb, events); see the Chinese README for the full table.

## License

Apache-2.0
