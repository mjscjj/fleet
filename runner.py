"""The fleet runner: one long-running process on every machine.

It keeps one request open to the hub (a long poll), runs what the hub hands it
on this machine, and reports back. The hub never connects to a machine; every
connection starts here, so a Mac nobody can SSH into, a container, or a box
whose IP keeps moving all work the same way.

What it can be handed: run a task, send a follow-up, stop, answer an approval,
answer a query (sessions / logs / probe), upgrade itself. After a restart it
watches again the Paseo sessions it was watching.
Every command carries an id; the runner acknowledges ids on its next poll and
ignores ids it has already seen, so a reply lost on the way (some networks drop
an idle connection silently) is simply sent again. Reports to the hub go
through an outbox that survives restarts.

Sessions run on a backend: the machine's own Paseo daemon (local CLI, no
relay), or an ACP agent the runner starts itself (TRAE CLI, Claude Code,
Codex, ...). Standard library only.
"""

import fcntl
import http.client
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import acp

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("FLEET_CONFIG", Path.home() / ".config" / "fleet" / "node.json")).expanduser()
DATA = Path(os.environ.get("FLEET_DATA", Path.home() / "fleet")).expanduser()
STATE = DATA / "runner"
PATH_HINTS = ["~/.local/node/bin", "~/.local/bin", "/usr/local/bin", "/opt/homebrew/bin"]
ADAPTERS = Path.home() / ".local" / "share" / "fleet" / "acp"
SKILL_DIRS = [".agents/skills", ".claude/skills", ".codex/skills", ".trae/skills"]

POLL_WAIT = 30         # seconds the hub may hold a poll; links that idle much longer get cut silently
HEARTBEAT_EVERY = 120
WATCH_EVERY = 5
TASK_LIMIT = 6 * 60 * 60
SILENT_GRACE = 5 * 60
NO_TEXT = "（这一轮没有留下文字结果，去对方机器上看过程）"

# Default ACP commands per provider; a machine can add or override them in node.json ("acp").
ACP_AGENTS = {
    "traecli": ["traecli", "acp", "serve"],
    "claude": ["claude-agent-acp"],
    "codex": ["codex-acp"],
    "cursor": ["cursor-agent", "acp"],
}
# CLIs with no "never ask" mode of their own: what to add to the command line for
# mode `force`, so a fleet task does not stop on every command it runs.
ACP_FORCE = {"cursor": ["--force"]}
FORCE_MODES = ("force", "yolo")


def code_version():
    try:
        return subprocess.run(["git", "-C", str(HERE), "log", "-1", "--format=%h"], capture_output=True, text=True,
                              timeout=5).stdout.strip() or "dev"
    except Exception:
        return "dev"


VERSION = code_version()


def stamp():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def log(message):
    print(f"{stamp()} {message}", flush=True)


def load_config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:6]}.tmp")  # several writers never share a temp file
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def parse_agent(text, mode=None, default_backend=None):
    """`[backend:]provider[/model...]`, e.g. acp:traecli/gpt-6.1-sol/high."""
    backend, sep, rest = text.partition(":")
    if not sep or "/" in backend:
        backend, rest = default_backend, text
    provider, _, model = rest.partition("/")
    agent = {"backend": backend} if backend else {}
    agent["provider"] = provider
    if model:
        agent["model"] = model
    if mode:
        agent["mode"] = mode
    return agent


def format_agent(agent):
    text = "/".join(x for x in (agent.get("provider"), agent.get("model")) if x)
    if agent.get("backend"):
        text = f"{agent['backend']}:{text}"
    return text + (f" ({agent['mode']})" if agent.get("mode") else "")


# ---- this machine ------------------------------------------------------------

_env_cache = {}


def shell_env(config):
    """The user's login environment (PATH, proxies, API settings): cron and
    launchd start the runner with almost nothing, and the agents need it."""
    if "env" in _env_cache:
        return dict(_env_cache["env"])
    env = {k: v for k, v in os.environ.items() if not k.startswith("PASEO_")}  # set inside a Paseo session
    shell = os.environ.get("SHELL") or ("/bin/zsh" if sys.platform == "darwin" else "/bin/bash")
    marker = "__FLEET_ENV__"
    try:
        out = subprocess.run([shell, "-lic", f"printf '\\n{marker}\\n'; env -0"], capture_output=True, timeout=20,
                             stdin=subprocess.DEVNULL).stdout.decode(errors="ignore")
        for item in out.split(f"\n{marker}\n", 1)[-1].split("\0"):
            key, sep, value = item.partition("=")
            if sep and key and key not in ("PWD", "OLDPWD", "SHLVL", "_") and not key.startswith("PASEO_"):
                env[key] = value
    except Exception as error:
        log(f"login environment not read ({error}); using the runner's own")
    hints = [os.path.expanduser(p) for p in config.get("path", PATH_HINTS)] + [str(ADAPTERS / "node_modules" / ".bin")]
    env["PATH"] = os.pathsep.join(hints + [env.get("PATH", "")])
    _env_cache["env"] = env
    return dict(env)


def addresses():
    found = []
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["ifconfig"], capture_output=True, text=True).stdout
            found = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out)
        else:
            found = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    except Exception:
        pass
    return [ip for ip in found if not ip.startswith("127.")]


def link_skill():
    source = HERE / "skills" / "fleet"
    for folder in SKILL_DIRS:
        base = Path.home() / folder
        if not base.is_dir():
            continue
        target = base / "fleet"
        if target.is_symlink() or not target.exists():
            if target.is_symlink():
                target.unlink()
            target.symlink_to(source)


# ---- backends ----------------------------------------------------------------
#
# Same shape for both: start / send / stop / state / replies / failure / logs /
# sessions / close / answer. Sessions are known by id only.

class PaseoLocal:
    """This machine's own Paseo daemon, through its CLI."""
    name = "paseo"

    def __init__(self, config, env):
        self.binary = config.get("paseo") or shutil.which("paseo", path=env.get("PATH")) or "paseo"
        self.env = env

    def available(self):
        return shutil.which(self.binary, path=self.env.get("PATH")) is not None or Path(self.binary).exists()

    def call(self, args, timeout=120):
        result = subprocess.run([self.binary] + args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, env=self.env, cwd=str(Path.home()))
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()[:500] or f"paseo {args[0]} failed")
        return json.loads(result.stdout) if result.stdout.strip().startswith(("{", "[")) else result.stdout

    def status(self):
        try:
            return self.call(["status", "--json"], timeout=30)
        except Exception:
            return {}

    def start(self, prompt, title, cwd, agent, label):
        args = ["run", "--no-wait", "--json", "--title", title, "--cwd", cwd, "--label", label]
        args += ["--provider", agent["provider"]] if agent.get("provider") else []
        args += ["--model", agent["model"]] if agent.get("model") else []
        args += ["--mode", agent["mode"]] if agent.get("mode") else []
        return self.call(args + [prompt], timeout=180)["agentId"]

    def send(self, session, prompt):
        # Only sent to an idle session, so the default delivery interrupts nothing.
        self.call(["send", session, "--no-wait", "--prompt", prompt], timeout=180)

    def set_mode(self, session, mode):
        """Switch a session that is already open to `mode` (a task handed to it runs with full access too)."""
        self.call(["agent", "mode", session, mode], timeout=60)

    def stop(self, session):
        self.call(["stop", session])

    def state(self, session):
        """(status, the approval it waits on or None), the same shape as the ACP backend."""
        state = self.call(["inspect", session, "--json"])
        status = (state.get("Status") or "").lower()
        if not state.get("PendingPermissions"):
            return status, None
        pending = [p for p in self.call(["permit", "ls", "--json"], timeout=60) if p.get("agentId") == session]
        if not pending:
            return status, None
        request = pending[0]
        title = " · ".join(x for x in (request.get("name"), request.get("description")) if x and x != "-")
        try:  # Paseo names only the tool; what it is about to run is in the newest tool call of its log
            calls = [i for i in self.call(["logs", session, "--json", "--tail", "10"]).get("items", []) if i.get("type") == "tool_call"]
            detail = (calls[-1].get("detail") or {}) if calls else {}
            what = detail.get("command") or detail.get("text") or detail.get("path") or ""
            if what:
                title = f"{title} · {what}"
        except Exception:
            pass
        return status, {"id": request["id"], "title": title[:500],
                        "options": [{"id": "allow", "name": "允许", "kind": "allow_once"},
                                    {"id": "deny", "name": "拒绝", "kind": "reject_once"}]}

    def replies(self, session):
        logs = self.call(["logs", session, "--json"])
        return [i["text"].strip() for i in logs.get("items", []) if i.get("type") == "assistant_message" and i.get("text", "").strip()]

    def failure(self, session):
        return None

    def logs(self, session, tail):
        return self.call(["logs", session, "--json", "--tail", str(tail)], timeout=90)

    def sessions(self):
        return [a | {"backend": "paseo"} for a in self.call(["ls", "-g", "--json"], timeout=60)]

    def running(self):
        try:
            return sum(1 for a in self.call(["ls", "--json"], timeout=30) if a.get("status") == "running")
        except Exception:
            return 0

    def close(self, session, work_dir, in_use):
        """Archive the session (its whole workspace when it was alone there) and drop
        the shared work_dir project once nothing there is live and no other task
        needs it. A reply still reaches an archived session; it comes back on its own."""
        agents = self.call(["ls", "-g", "--background", "--json"])
        mine = next((a for a in agents if a["id"] == session), None)
        workspace = mine and mine.get("workspaceId")
        # Archive the session itself every time: after a reply the workspace may still be
        # archived from the first round, and archiving it again leaves the session out.
        self.call(["archive", session])
        if workspace and not any(a["workspaceId"] == workspace and a["id"] != session for a in agents):
            self.call(["workspace", "archive", workspace])
        if work_dir and not in_use and not any(w.get("cwd") == work_dir for w in self.call(["workspace", "ls", "--json"])):
            for project in self.call(["project", "ls", "--json"]):
                if project.get("path") == work_dir:
                    self.call(["project", "delete", project["projectId"]])

    def answer(self, session, request, option):
        self.call(["permit", "allow" if option == "allow" else "deny", session, request])


class Turn:
    """One prompt on one ACP session, in its own agent process."""

    def __init__(self, backend, record):
        self.backend, self.record = backend, record
        self.status = "running"
        self.asks = {}  # pending approvals by request id, oldest first: {"info", "event", "choice"}
        self.cancelled, self.loading = False, False
        self.conn, self.thread, self.saved_at = None, None, 0
        # The record is changed by the agent's reader thread and saved from others.
        self.lock = threading.RLock()

    @property
    def ask(self):
        return next((slot["info"] for slot in list(self.asks.values())), None)

    def update(self, update):
        if self.loading:  # session/load replays the history; the record already has it
            return
        with self.lock:
            if not self.apply(update):
                return
            due = time.time() - self.saved_at > 2
        if due:
            self.save()

    def apply(self, update):
        kind, items = update.get("sessionUpdate"), self.record["items"]
        content = update.get("content")
        text = content.get("text", "") if isinstance(content, dict) else ""
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            item_type = "assistant_message" if kind == "agent_message_chunk" else "thought"
            last = items[-1] if items else None
            if last and last["type"] == item_type and last.get("mid") == update.get("messageId"):
                last["text"] += text
            else:
                items.append({"type": item_type, "text": text, "mid": update.get("messageId"), "at": stamp()})
        elif kind == "tool_call":
            raw = update.get("rawInput") or {}
            command = raw.get("command") if isinstance(raw, dict) else None
            items.append({"type": "tool_call", "id": update.get("toolCallId"), "name": update.get("kind") or "tool",
                          "status": update.get("status") or "pending", "metadata": {"title": update.get("title")},
                          "detail": {"text": " ".join(command) if isinstance(command, list) else command or update.get("title") or ""},
                          "at": stamp()})
        elif kind == "tool_call_update":
            item = next((i for i in reversed(items) if i.get("type") == "tool_call" and i.get("id") == update.get("toolCallId")), None)
            if item:
                if update.get("status"):
                    item["status"] = update["status"]
                if update.get("title"):
                    item["metadata"]["title"] = update["title"]
                out = "\n".join(c.get("content", {}).get("text", "") for c in update.get("content") or []
                                if isinstance(c, dict) and isinstance(c.get("content"), dict)).strip()
                if out:
                    item["detail"]["text"] = (item["detail"].get("text") or "") + "\n\n" + out[:20000]
                if update.get("status") == "failed":
                    item["error"] = out[:2000] or True
        elif kind == "plan":
            items[:] = [i for i in items if i.get("type") != "plan"] + [{"type": "plan", "entries": update.get("entries"), "at": stamp()}]
        else:
            return False
        return True

    def save(self):
        with self.lock:
            self.saved_at = time.time()
            save_json(self.backend.path(self.record["id"]), self.record)

    def permission(self, params):
        """Wait for someone to answer through the hub. Each request has its own slot,
        so several pending at once are answered one by one."""
        if self.cancelled:
            return None
        options = params.get("options") or []
        slot = {"info": {"id": uuid.uuid4().hex[:8], "title": (params.get("toolCall") or {}).get("title") or "",
                         "options": [{"id": o.get("optionId"), "name": o.get("name"), "kind": o.get("kind")} for o in options]},
                "event": threading.Event(), "choice": None}
        self.asks[slot["info"]["id"]] = slot
        try:
            slot["event"].wait(TASK_LIMIT)
        finally:
            self.asks.pop(slot["info"]["id"], None)
        return None if self.cancelled else slot["choice"]

    def answer(self, request, option):
        slot = self.asks.get(request)
        if not slot:
            raise RuntimeError("这个审批已经不在等了")
        slot["choice"] = option
        slot["event"].set()

    def begin(self, conn, prompt):
        self.conn = conn
        with self.lock:
            self.record["items"].append({"type": "user_message", "text": prompt, "at": stamp()})
            self.record["status"], self.record["error"] = "running", ""
        self.save()
        self.thread = threading.Thread(target=self.run, args=(prompt,), daemon=True)
        self.thread.start()

    def run(self, prompt):
        final, error = "idle", ""
        try:
            reply = self.conn.request("session/prompt", {"sessionId": self.record["id"], "prompt": [{"type": "text", "text": prompt}]},
                                      timeout=None)
            with self.lock:
                self.record["stop_reason"] = reply.get("stopReason")
        except Exception as failure:
            if not self.cancelled:
                final, error = "error", str(failure)
        finally:
            # Only once the process is gone and the record is on disk does the session
            # read as idle: a follow-up sent right after "done" must not find it busy.
            try:
                self.conn.close(tree=self.cancelled)
                with self.lock:
                    self.record["status"], self.record["error"] = final, error
                self.save()
            except Exception as failure:
                log(f"acp {self.record['id'][:8]}: closing the turn: {failure}")
            finally:
                self.backend.done(self)
                self.status = final

    def cancel(self):
        self.cancelled = True
        for slot in list(self.asks.values()):
            slot["event"].set()
        try:
            self.conn.notify("session/cancel", {"sessionId": self.record["id"]})
        except Exception:
            pass
        if self.thread:
            self.thread.join(15)
        if self.thread and self.thread.is_alive():
            self.conn.close(tree=True)
            self.thread.join(5)

    def kill(self):
        """For a runner on its way out: no waiting, the process just goes."""
        self.cancelled = True
        for slot in list(self.asks.values()):
            slot["event"].set()
        if self.conn:
            self.conn.kill()


class AcpLocal:
    """ACP agents started by the runner itself. A session's record (agent,
    working directory, everything said and done) lives in runner/acp/<id>.json;
    each turn runs in a fresh agent process that loads the session first."""
    name = "acp"
    INTERRUPTED = "这一轮被打断了（这台机器的 fleet runner 重启或退出），追问可以让它接着干"

    def __init__(self, config, env):
        self.commands = {**ACP_AGENTS, **(config.get("acp") or {})}
        self.env = env
        self.dir = STATE / "acp"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.live, self.lock = {}, threading.Lock()

    def available(self):
        return [p for p, cmd in self.commands.items() if shutil.which(cmd[0], path=self.env.get("PATH"))]

    def command(self, provider, mode=None):
        cmd = self.commands.get(provider)
        found = cmd and shutil.which(cmd[0], path=self.env.get("PATH"))
        if not found:
            raise RuntimeError(f"这台机器没有 {provider} 的 ACP 命令（{' '.join(cmd or ['?'])}）；装了再试，或换一个 Agent")
        force = ACP_FORCE.get(provider, []) if mode in FORCE_MODES else []
        return [found] + force + cmd[1:]

    @staticmethod
    def session_mode(mode):
        """`force` is handled on the command line; the session keeps its default mode."""
        return None if mode in FORCE_MODES else mode

    def path(self, session):
        return self.dir / (re.sub(r"[^A-Za-z0-9_.-]", "_", session) + ".json")

    def load(self, session):
        turn = self.live.get(session)
        if turn:
            return turn.record
        try:
            return json.loads(self.path(session).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise RuntimeError(f"这台机器上没有 ACP 会话 {session}")

    def interrupted(self, session, record):
        """Saved as running but no turn here: the process went away with an earlier runner."""
        return record.get("status") == "running" and session not in self.live

    def done(self, turn):
        with self.lock:
            if self.live.get(turn.record["id"]) is turn:
                del self.live[turn.record["id"]]

    def open(self, provider, cwd, turn, mode=None):
        return acp.Connection(self.command(provider, mode), cwd, self.env, on_update=turn.update, on_permission=turn.permission,
                              stderr=open(STATE / "acp-agents.log", "a"))

    def start(self, prompt, title, cwd, agent, label):
        Path(cwd).mkdir(parents=True, exist_ok=True)
        record = {"provider": agent.get("provider"), "agent": agent, "cwd": cwd, "title": title, "label": label,
                  "created": stamp(), "items": []}
        turn = Turn(self, record)
        conn = self.open(agent.get("provider"), cwd, turn, agent.get("mode"))
        try:
            acp.initialize(conn)
            offered = conn.request("session/new", {"cwd": cwd, "mcpServers": []})
            record["id"] = offered["sessionId"]
            record["missed"] = acp.configure(conn, record["id"], offered, agent.get("model"), self.session_mode(agent.get("mode")))
        except Exception:
            conn.close()
            raise
        turn.conn = conn
        with self.lock:
            self.live[record["id"]] = turn
        turn.begin(conn, prompt)
        return record["id"]

    def send(self, session, prompt):
        record = self.load(session)
        if session in self.live:
            raise RuntimeError("这个会话还在跑，等它这一轮结束")
        turn = Turn(self, record)
        turn.loading = True
        agent = record.get("agent") or {}
        conn = self.open(record["provider"], record["cwd"], turn, agent.get("mode"))
        try:
            acp.initialize(conn)
            offered = conn.request("session/load", {"sessionId": session, "cwd": record["cwd"], "mcpServers": []})
            turn.loading = False
            acp.configure(conn, session, offered, agent.get("model"), self.session_mode(agent.get("mode")))
        except Exception:
            conn.close()
            raise
        turn.conn = conn
        with self.lock:
            self.live[session] = turn
        turn.begin(conn, prompt)

    def stop(self, session):
        turn = self.live.get(session)
        if turn:
            turn.cancel()

    def state(self, session):
        turn = self.live.get(session)
        if turn:
            return turn.status, turn.ask
        record = self.load(session)
        return ("error" if self.interrupted(session, record) else record.get("status") or "idle"), None

    def replies(self, session):
        return [i["text"].strip() for i in self.load(session)["items"] if i["type"] == "assistant_message" and i["text"].strip()]

    def failure(self, session):
        record = self.load(session)
        return self.INTERRUPTED if self.interrupted(session, record) else record.get("error") or None

    def logs(self, session, tail):
        return {"items": self.load(session)["items"][-tail:]}

    def sessions(self):
        found = []
        for file in sorted(self.dir.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:200]:
            try:
                record = json.loads(file.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            task = re.match(r"fleet_task=(\d+)", record.get("label") or "")
            status = "running" if record["id"] in self.live else "error" if self.interrupted(record["id"], record) else record.get("status") or "idle"
            found.append({"id": record["id"], "status": status,
                          "backend": "acp", "provider": record.get("provider"), "name": record.get("title"), "cwd": record.get("cwd"),
                          "created": record.get("created"), "labels": {"fleet_task": task.group(1)} if task else {}})
        return found

    def running(self):
        return len(self.live)

    def close(self, session, work_dir, in_use):
        self.stop(session)  # nothing stays open between turns; only a turn still going needs ending

    def answer(self, session, request, option):
        turn = self.live.get(session)
        if not turn:
            raise RuntimeError("这个会话现在没有在等审批")
        turn.answer(request, option)


# ---- hub ---------------------------------------------------------------------

class HubError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class Hub:
    def __init__(self, config):
        self.base = config["hub"].rstrip("/")
        self.headers = {"X-Fleet-Node": config.get("node_id", "")}
        if config.get("token"):
            self.headers["Authorization"] = f"Bearer {config['token']}"
        # The hub is on our own network (or through a tunnel); never through a proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method, path, body=None, timeout=20, raw=False):
        """JSON in and out; raw=True sends and returns Markdown text (the knowledge base)."""
        data = (body.encode() if raw else json.dumps(body).encode()) if body is not None else None
        kind = "text/markdown" if raw else "application/json"
        request = urllib.request.Request(self.base + path, method=method, data=data, headers=self.headers | {"Content-Type": kind})
        try:
            with self.opener.open(request, timeout=timeout) as response:
                content = response.read()
                return content.decode() if raw and method == "GET" else json.loads(content or b"null")
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read()).get("error")
            except Exception:
                message = str(error)
            raise HubError(message or str(error), error.code)
        except (OSError, ValueError, http.client.HTTPException) as error:  # incl. a reply cut off halfway
            raise HubError(f"连不上中心 {self.base}：{error}")


def gather(config, backends=None):
    """What the heartbeat tells the hub about this machine."""
    paseo = (backends or {}).get("paseo") or PaseoLocal(config, shell_env(config))
    status = paseo.status() if paseo.available() else {}
    agents = [f"paseo:{p['provider']}" for p in status.get("providers", []) if p.get("available")]
    acp_backend = (backends or {}).get("acp")
    if acp_backend:
        agents += [f"acp:{p}" for p in acp_backend.available()]
    return {
        "hostname": socket.gethostname(),
        "platform": f"{platform.system()} {platform.machine()}",
        "ips": addresses(),
        "paseo_version": status.get("daemonVersion"),
        "agent": config.get("agent"),
        "agents": agents,
        **({"runner": VERSION} if backends else {}),  # only the runner itself says it is there
        "cwd": str(DATA / "work"),
        "labels": config.get("labels", {}),
        "running": (paseo.running() if status else 0) + (acp_backend.running() if acp_backend else 0),
    }


def pull_code(config, env):
    """Take the hub's own checkout (it serves it at /git/): every machine runs what
    the hub runs, and only ever needs to reach the hub."""
    if config.get("token"):  # through the environment, so it never shows on a command line
        env = env | {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                     "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {config['token']}"}
    # Never through a proxy: git's curl reads http_proxy from the environment even with http.proxy unset
    # (a Mac with a local proxy had every fetch reset).
    env = env | {"no_proxy": "*", "NO_PROXY": "*"}
    fetched = subprocess.run(["git", "-c", "http.proxy=", "-C", str(HERE), "fetch", config["hub"].rstrip("/") + "/git/", "HEAD"],
                             capture_output=True, text=True, timeout=180, env=env)
    if fetched.returncode != 0:
        return fetched
    return subprocess.run(["git", "-C", str(HERE), "merge", "--ff-only", "FETCH_HEAD"], capture_output=True, text=True, timeout=60, env=env)


# ---- the runner --------------------------------------------------------------

class Runner:
    def __init__(self, config):
        self.config = config
        self.env = shell_env(config)
        self.hub = Hub(config)
        self.backends = {"paseo": PaseoLocal(config, self.env), "acp": AcpLocal(config, self.env)}
        self.lock = threading.RLock()
        self.state_path = STATE / "state.json"
        try:
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            self.state = {}
        for key, empty in (("seen", []), ("tasks", {}), ("stops", {}), ("outbox", [])):
            self.state.setdefault(key, empty)
        self.flush_now = threading.Event()
        self.starting = 0       # commands between being taken and their prompt going in
        self.draining = False   # an upgrade is waiting for those; take no new work meanwhile

    def reload(self):
        """A new token or a re-join since we started: read the config again."""
        try:
            self.config = load_config()
            self.hub = Hub(self.config)
        except Exception as error:
            log(f"config not reloaded: {error}")

    # -- local state

    def save(self):
        with self.lock:
            self.state["seen"] = self.state["seen"][-1000:]
            save_json(self.state_path, self.state)

    def track(self, task, round_no, **fields):
        with self.lock:
            self.state["tasks"][task] = {"round": round_no, **fields}
            self.save()

    def tracked(self, task):
        with self.lock:
            return dict(self.state["tasks"].get(task) or {})

    def untrack(self, task, round_no):
        with self.lock:
            if (self.state["tasks"].get(task) or {}).get("round") == round_no:
                del self.state["tasks"][task]
                self.save()

    def stopped(self, task, round_no):
        with self.lock:
            return self.state["stops"].get(task) == round_no

    def backend(self, name):
        if name not in self.backends:
            raise RuntimeError(f"这台机器没有 {name} 后端")
        return self.backends[name]

    # -- talking to the hub

    def report(self, task, round_no, status=None, **fields):
        with self.lock:
            self.state["outbox"].append({"task": task, "round": round_no, "status": status, **fields})
            self.save()
        self.flush_now.set()

    def flush(self):
        """Send reports oldest first. Hub away: try later. Token or identity refused:
        reload the config and try later (never drop a result for that). Report
        refused as wrong: drop it. One the hub keeps failing on: drop it after a
        while, so it cannot hold up everything behind it."""
        failures = {}
        while True:
            self.flush_now.wait(5)
            self.flush_now.clear()
            try:
                while True:
                    with self.lock:
                        if not self.state["outbox"]:
                            break
                        item = self.state["outbox"][0]
                    try:
                        self.hub.call("POST", f"/api/tasks/{item['task']}/report", item)
                    except HubError as error:
                        if error.code in (401, 403):
                            self.reload()
                            break
                        if error.code is None:
                            break
                        if error.code >= 500:
                            failures[id(item)] = failures.get(id(item), 0) + 1
                            if failures[id(item)] < 20:
                                break
                            log(f"report for #{item['task']} dropped after {failures[id(item)]} hub errors: {error}")
                        else:
                            log(f"report for #{item['task']} refused: {error}")
                    with self.lock:
                        if self.state["outbox"] and self.state["outbox"][0] is item:
                            self.state["outbox"].pop(0)
                            self.save()
            except Exception as error:
                log(f"flush: {error}")

    def heartbeat(self):
        while True:
            self.keep_paseo()
            try:
                self.hub.call("POST", "/api/heartbeat", {"node_id": self.config["node_id"], "info": gather(self.config, self.backends)},
                              timeout=60)
            except HubError as error:
                log(f"heartbeat: {error}")
            except Exception as error:
                log(f"heartbeat failed: {error}")
            time.sleep(HEARTBEAT_EVERY)

    def keep_paseo(self):
        """A Paseo daemon that `fleet join --with-paseo` installed is ours to keep running."""
        paseo = self.backends["paseo"]
        # A stopped daemon still answers `paseo status` (localDaemon: stopped); a running one has a version.
        if not self.config.get("paseo_managed") or not paseo.available() or paseo.status().get("daemonVersion"):
            return
        try:
            paseo.call(["daemon", "start"], timeout=300)
            log("Paseo daemon was down; started it again")
        except Exception as error:
            log(f"Paseo daemon could not be started: {error}")

    def poll(self):
        acks, quiet = [], 0
        while True:
            try:
                query = urllib.parse.urlencode({"wait": POLL_WAIT, "ack": ",".join(acks)})
                try:
                    commands = self.hub.call("GET", f"/api/nodes/{self.config['name']}/inbox?{query}", timeout=POLL_WAIT + 15)
                    quiet = 0
                except HubError as error:
                    if error.code in (401, 403):
                        self.reload()
                    quiet = min(quiet + 1, 6)
                    log(f"poll: {error}")
                    time.sleep(2 * quiet)
                    continue
                acks, deferred = [], False
                for command in commands or []:
                    if self.draining and command.get("type") not in ("stop", "answer", "query"):
                        deferred = True  # upgrading: new work waits on the hub for the new code
                        continue
                    acks.append(command["id"])
                    with self.lock:
                        if command["id"] in self.state["seen"]:
                            continue
                        self.state["seen"].append(command["id"])
                        self.save()
                    self.dispatch(command)
                if deferred:
                    time.sleep(5)  # what was left is handed out again at once; do not spin on it
            except Exception as error:  # whatever happens, keep asking
                log(f"poll failed: {error}")
                time.sleep(5)

    def dispatch(self, command):
        kind = command.get("type")
        target = {"run": self.execute, "send": self.execute, "watch": self.execute, "stop": self.stop,
                  "answer": self.answer, "query": self.query, "upgrade": self.upgrade}.get(kind)
        if not target:
            log(f"unknown command {kind}")
            return
        threading.Thread(target=target, args=(command,), daemon=True).start()

    # -- commands

    def execute(self, command):
        """run (new session, or hand over to one already open), send (a follow-up) or
        watch (adopt a session already working), then watch it to the end.

        `delivered` in the tracked entry says whether this round's prompt has gone in:
        a stop before that only drops the prompt (the session may be someone's), a
        stop after it stops the session. The stop flag is checked again right after
        the prompt goes in, so a stop that arrives meanwhile is never missed."""
        task, round_no = str(command["task"]), int(command["round"])
        agent = command.get("agent") or {}
        keep = bool(command.get("keep"))
        session = command.get("session")
        with self.lock:
            self.starting += 1
        starting = True
        try:
            backend = self.backend(command.get("backend") or agent.get("backend") or "paseo")
            entry = {"backend": backend.name, "keep": keep}
            self.track(task, round_no, **entry, session=session, delivered=False)
            if command["type"] == "run" and not session:
                if self.stopped(task, round_no):
                    return
                session = backend.start(command["prompt"], command.get("title") or f"#{task}", command.get("cwd") or str(DATA / "work"),
                                        agent, f"fleet_task={task}")
                baseline = 0
                self.track(task, round_no, **entry, session=session, delivered=True, baseline=baseline)
                self.report(task, round_no, "running", session=session, backend=backend.name, started=True)
                missed = backend.load(session).get("missed") if backend.name == "acp" else None
                if missed:  # say so: a mode that did not take usually means stopping at every approval
                    self.report(task, round_no, None, note=f"{'、'.join(missed)} 没设上（这个 Agent 不认），按它自己的默认跑")
                if self.stopped(task, round_no):  # stopped while the session was being created
                    backend.stop(session)
                    if not keep:
                        self.close(backend, task, session)
                    return
                log(f"task #{task} running as {backend.name}:{session[:8]}")
            elif command["type"] in ("run", "send"):
                if command.get("wait_idle") and not self.wait_idle(backend, task, round_no, session):
                    return
                if self.stopped(task, round_no):
                    return
                baseline = len(backend.replies(session))
                self.track(task, round_no, **entry, session=session, delivered=False, baseline=baseline)
                if command["type"] == "run" and agent.get("mode") and hasattr(backend, "set_mode"):
                    try:  # a handed-over session keeps whatever mode it was opened in unless switched here
                        backend.set_mode(session, agent["mode"])
                    except Exception as error:
                        self.report(task, round_no, None, note=f"会话没能切到 {agent['mode']}（{str(error)[:120]}），按它原来的模式跑，可能会停下等审批")
                backend.send(session, command["prompt"])
                self.track(task, round_no, **entry, session=session, delivered=True, baseline=baseline)
                if self.stopped(task, round_no):  # the stop came while the prompt was going in
                    backend.stop(session)
                    if not keep:
                        self.close(backend, task, session)
                    return
                self.report(task, round_no, "running", session=session, backend=backend.name, started=command["type"] == "run")
                log(f"task #{task} round {round_no} sent to {backend.name}:{session[:8]}")
            else:
                baseline = command.get("baseline")
                self.track(task, round_no, **entry, session=session, delivered=True, baseline=baseline)
            with self.lock:
                self.starting -= 1
            starting = False
            self.watch(backend, task, round_no, session, baseline, keep)
        except Exception as error:
            log(f"task #{task} failed: {error}")
            if not self.stopped(task, round_no):
                self.report(task, round_no, "failed", result=f"派活失败：{error}", session=session)
        finally:
            if starting:
                with self.lock:
                    self.starting -= 1
            self.untrack(task, round_no)

    def wait_idle(self, backend, task, round_no, session):
        """A message to a running session would interrupt it; wait for its turn to end."""
        while True:
            try:
                if backend.state(session)[0] != "running":
                    return True
            except Exception as error:
                log(f"wait idle {session[:8]}: {error}")
            for _ in range(20):
                time.sleep(1)
                if self.stopped(task, round_no):
                    return False

    def watch(self, backend, task, round_no, session, baseline, keep):
        begun, last = time.time(), None
        while time.time() - begun < TASK_LIMIT:
            for _ in range(WATCH_EVERY):
                time.sleep(1)
                if self.stopped(task, round_no):
                    return
            try:
                status, ask = backend.state(session)
            except Exception as error:
                log(f"task #{task} state: {error}")
                continue
            if status in ("idle", "error", "closed"):
                try:
                    said = backend.replies(session)
                except Exception as error:  # a one-off failure reading the log is not the task failing
                    log(f"task #{task} replies: {error}")
                    continue
                fresh = len(said) > baseline if baseline is not None else bool(said)
                # Idle with nothing new usually means the turn has not started yet.
                if status == "idle" and not fresh and time.time() - begun < SILENT_GRACE:
                    continue
                final = "done" if status == "idle" else "failed"
                result = said[-1] if fresh else (backend.failure(session) or NO_TEXT)
                if self.stopped(task, round_no):
                    return
                self.report(task, round_no, final, result=result)
                log(f"task #{task} {final}")
                if not keep:
                    self.close(backend, task, session)
                return
            current = ("blocked", ask.get("id")) if ask else ("running", None)
            if current != last:  # a new approval counts as a change even while already waiting
                if last is not None or ask:
                    self.report(task, round_no, current[0], ask=ask)
                last = current
        self.report(task, round_no, "failed", result="超过 6 小时没有结束，不再等待；Agent 可能还在跑，去那台机器上看")

    def close(self, backend, task, session):
        with self.lock:
            in_use = any(t != task for t in self.state["tasks"])
        try:
            backend.close(session, str(DATA / "work"), in_use)
        except Exception as error:
            log(f"task #{task} close failed: {error}")
            self.report(task, None, None, note=f"归档失败：{error}"[:300])

    def stop(self, command):
        task, round_no = str(command["task"]), command.get("round")
        with self.lock:
            self.state["stops"][task] = round_no
            self.state["stops"] = dict(list(self.state["stops"].items())[-500:])
            self.save()
        mine = self.tracked(task)
        if mine:
            if not mine.get("delivered"):
                return  # still waiting to go in: execute sees the stop and drops the prompt
            session, backend_name = mine.get("session"), mine.get("backend")
        else:
            if command.get("ours") is False:
                return  # a handed-over session's own turn is not ours to stop
            session, backend_name = command.get("session"), command.get("backend")
        if not session:
            return
        backend = self.backend(backend_name or "paseo")
        try:
            backend.stop(session)
            log(f"task #{task} stopped")
        except Exception as error:
            self.report(task, round_no, None, note=f"没停掉对方的 Agent，它可能还在跑：{error}"[:400])
            return
        if not command.get("keep"):
            self.close(backend, task, session)

    def answer(self, command):
        try:
            self.backend(command.get("backend") or "paseo").answer(command["session"], command["request"], command["option"])
        except Exception as error:
            self.report(str(command["task"]), command.get("round"), None, note=f"审批没送到：{error}"[:300])

    def query(self, command):
        what, args = command.get("what"), command.get("args") or {}
        try:
            if what == "sessions":
                data = []
                if self.backends["paseo"].available():
                    try:
                        data += self.backends["paseo"].sessions()
                    except Exception as error:
                        log(f"paseo sessions: {error}")
                data += self.backends["acp"].sessions()
            elif what == "logs":
                data = self.backend(args.get("backend") or "paseo").logs(args["session"], int(args.get("tail") or 300))
            elif what == "probe":
                status = self.backends["paseo"].status() if self.backends["paseo"].available() else {}
                data = {"version": VERSION, "paseo_version": status.get("daemonVersion"),
                        "agents": gather(self.config, self.backends)["agents"], "running": len(self.state["tasks"])}
            else:
                raise RuntimeError(f"不认识的查询 {what}")
            body = {"ok": True, "data": data}
        except Exception as error:
            body = {"ok": False, "error": str(error)[:1000]}
        try:
            self.hub.call("POST", f"/api/replies/{command['id']}", body, timeout=30)
        except HubError as error:
            log(f"query reply: {error}")

    def upgrade(self, command):
        """Take no new work, let what is starting go in and ACP turns finish (Paseo
        sessions live in the daemon and carry on), pull, and come back as the new code.
        Commands not taken meanwhile wait on the hub; nothing is lost."""
        self.draining = True
        try:
            for _ in range(720):  # up to an hour
                with self.lock:
                    # An ACP task is done only once its result is reported (it leaves `tasks`),
                    # not when its turn ends: the watcher may not have looked yet.
                    busy = self.starting or any(t.get("backend") == "acp" for t in self.state["tasks"].values())
                if not busy:
                    break
                time.sleep(5)
            result = pull_code(self.config, self.env)
            log(f"upgrade: {(result.stdout + result.stderr).strip()[:300]}")
            if result.returncode != 0:
                return
            link_skill()
            self.save()
            log("restarting on the new code")
            self.end_turns()
            os.execv(sys.executable, [sys.executable, str(HERE / "fleet"), "runner"])
        finally:
            self.draining = False  # only reached when the upgrade did not happen

    # -- start and end

    def end_turns(self):
        for turn in list(self.backends["acp"].live.values()):
            try:
                turn.kill()
            except Exception:
                pass

    def terminate(self, signum, frame):
        try:
            log("stopping")
            self.end_turns()
            self.save()
        finally:
            os._exit(0)

    def resume(self):
        """Sessions this runner was watching before it restarted."""
        for task, mine in list(self.state["tasks"].items()):
            round_no, session = mine["round"], mine.get("session")
            if self.stopped(task, round_no) or not mine.get("delivered"):
                self.untrack(task, round_no)  # stopped, or its prompt never went in
                if not mine.get("delivered") and not self.stopped(task, round_no):
                    self.report(task, round_no, "failed", session=session,
                                result="这台机器的 fleet runner 重启时，这一轮还没交给 Agent。请重新派（已经有会话的可以直接追问）。")
            elif session and mine.get("backend") == "paseo":
                log(f"task #{task}: watching {session[:8]} again")
                self.dispatch({"type": "watch", "id": "", "task": task, "round": round_no, "session": session,
                               "backend": "paseo", "keep": mine.get("keep"), "baseline": mine.get("baseline")})
            else:
                self.untrack(task, round_no)
                self.report(task, round_no, "failed", session=session,
                            result="这台机器的 fleet runner 重启了，这一轮中断。追问可以让它在同一个会话里接着干。")

    def run(self):
        STATE.mkdir(parents=True, exist_ok=True)
        log(f"fleet runner {VERSION} for {self.config['name']} → {self.config['hub']}")
        signal.signal(signal.SIGTERM, self.terminate)
        threading.Thread(target=self.flush, daemon=True).start()
        threading.Thread(target=self.heartbeat, daemon=True).start()
        self.resume()
        self.poll()


def main(ensure=False):
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "runner.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if ensure:
            return
        sys.exit("fleet runner 已经在跑了")
    (STATE / "runner.pid").write_text(str(os.getpid()))
    Runner(load_config()).run()
