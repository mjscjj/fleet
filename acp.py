"""A small ACP (Agent Client Protocol) client: JSON-RPC over an agent's stdio.

Enough for the runner to drive TRAE CLI, Claude Code, Codex or any other ACP
agent: start or load a session, pick model and mode, send a prompt, cancel it,
and pass permission requests up. The agent does its own file and terminal work
(no fs / terminal capabilities offered). Standard library only.
"""

import json
import os
import signal
import subprocess
import threading


class AcpError(RuntimeError):
    pass


class Connection:
    """One agent process. on_update(update) gets every session/update;
    on_permission(params) returns an optionId, or None to cancel the request.
    Both run on their own threads, so they may block."""

    def __init__(self, command, cwd, env=None, on_update=None, on_permission=None, stderr=None):
        self.proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=stderr or subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                     bufsize=1, start_new_session=True)
        self.on_update = on_update or (lambda update: None)
        self.on_permission = on_permission or (lambda params: None)
        self.pending, self.next_id = {}, 0
        self.write_lock, self.closed = threading.Lock(), threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _send(self, message):
        with self.write_lock:
            if self.proc.poll() is not None:
                raise AcpError("agent 进程已经退出")
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()

    def request(self, method, params, timeout=120):
        with self.write_lock:
            self.next_id += 1
            request_id = self.next_id
        slot = self.pending[request_id] = {"done": threading.Event()}
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while not slot["done"].wait(1):
            if self.closed.is_set():
                raise AcpError(f"{method}：agent 进程退出了")
            timeout = None if timeout is None else timeout - 1
            if timeout is not None and timeout <= 0:
                self.pending.pop(request_id, None)
                raise AcpError(f"{method} 超时")
        self.pending.pop(request_id, None)
        if "error" in slot["reply"]:
            error = slot["reply"]["error"]
            raise AcpError(f"{method}：{error.get('message') or error}")
        return slot["reply"].get("result") or {}

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _answer(self, request_id, result=None, error=None):
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, **({"error": error} if error else {"result": result})})
        except (AcpError, OSError):
            pass

    def _permission(self, message):
        try:
            choice = self.on_permission(message["params"])
        except Exception:
            choice = None
        outcome = {"outcome": "selected", "optionId": choice} if choice else {"outcome": "cancelled"}
        self._answer(message["id"], {"outcome": outcome})

    def _read(self):
        try:
            for line in self.proc.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                method = message.get("method")
                if method is None and "id" in message:
                    slot = self.pending.get(message["id"])
                    if slot:
                        slot["reply"] = message
                        slot["done"].set()
                elif method == "session/update":
                    try:
                        self.on_update(message["params"].get("update") or {})
                    except Exception:
                        pass
                elif method == "session/request_permission":
                    threading.Thread(target=self._permission, args=(message,), daemon=True).start()
                elif "id" in message:
                    self._answer(message["id"], error={"code": -32601, "message": f"{method} not supported"})
        finally:
            self.closed.set()

    def kill(self):
        """Kill the agent and everything it started, without waiting."""
        signal_all(self.proc.pid, signal.SIGKILL)
        self.closed.set()

    def close(self, tree=False):
        """End the agent. With tree=True (a stop) everything it started goes too:
        agents run tool commands in process groups of their own, and one ended
        before it cleans up leaves them running. After a turn that simply finished,
        only the agent's own group goes, so what it left running on purpose stays."""
        if self.proc.poll() is None:
            if not tree:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                    self.proc.wait(5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(self.proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                self.closed.set()
                return
            tree = signal_all(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                pass
            for pid in tree:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        self.closed.set()


def descendants(pid):
    """Every process below pid, from `ps` (works on Linux and macOS)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def signal_all(pid, sig):
    """Signal pid's process group and every process below it (found before any of
    them dies, since orphans move to init). Returns the pids below it."""
    tree = descendants(pid)
    try:
        os.killpg(pid, sig)
    except OSError:
        pass
    for child in tree:
        try:
            os.kill(child, sig)
        except OSError:
            pass
    return tree


def initialize(conn):
    return conn.request("initialize", {
        "protocolVersion": 1,
        "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
        "clientInfo": {"name": "fleet", "version": "1"},
    }, timeout=60)


def configure(conn, session, offered, model=None, mode=None):
    """Pick model and mode with whatever the agent offers: its model list, or a
    `model` config option plus an effort option for a trailing /high, [high] etc.
    Returns what could not be applied, for the record."""
    missed = []
    options = offered.get("configOptions") or []

    def option(*keys):
        return next((o for o in options if o.get("id") in keys or o.get("category") in keys), None)

    def values(opt):
        return [v.get("value") for v in opt.get("options") or []]

    def set_option(opt, value):
        conn.request("session/set_config_option", {"sessionId": session, "configId": opt["id"], "value": value})

    if model:
        listed = [m.get("modelId") for m in (offered.get("models") or {}).get("availableModels") or []]
        model_opt = option("model")
        # Some agents (Cursor) name models with parameters: `claude-opus-5-5[context=300k,…]`.
        # A bare name picks the one variant that starts with it.
        variants = [v for v in (values(model_opt) if model_opt else listed) if v and v.startswith(model + "[")]
        if model in listed:
            conn.request("session/set_model", {"sessionId": session, "modelId": model})
        elif model_opt and model in values(model_opt):
            set_option(model_opt, model)
        elif len(variants) == 1:
            if model_opt:
                set_option(model_opt, variants[0])
            else:
                conn.request("session/set_model", {"sessionId": session, "modelId": variants[0]})
        else:
            base, _, effort = model.rpartition("/")
            effort_opt = option("effort", "reasoning_effort", "thought_level")
            if base and model_opt and base in values(model_opt) and effort_opt and effort in values(effort_opt):
                set_option(model_opt, base)
                set_option(effort_opt, effort)
            else:
                missed.append(f"模型 {model}")
    if mode:
        modes = [m.get("id") for m in (offered.get("modes") or {}).get("availableModes") or []]
        mode_opt = option("mode")
        if mode in modes:
            conn.request("session/set_mode", {"sessionId": session, "modeId": mode})
        elif mode_opt and mode in values(mode_opt):
            set_option(mode_opt, mode)
        else:
            missed.append(f"模式 {mode}")
    return missed
