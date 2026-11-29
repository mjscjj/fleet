#!/usr/bin/env python3
"""Fleet registry, run on the hub only.

Keeps who is in the fleet and how to reach each machine's Paseo daemon, and
records every task sent through it as one Markdown file. Dispatch goes
through the target machine's backend (Paseo for now): the hub starts a session
there with that machine's default agent, writes the result back into the task
file, and can carry on the same conversation (reply) or stop it.

It also serves the knowledge base: a folder of Markdown files (kb/) every
agent in the fleet reads and edits through the hub; and the console
(console/, static files, no build step) with the event stream behind it:
joins, IP changes, nodes going offline, every task state change.

Standard library only. Data lives in $FLEET_HOME (default ~/fleet).
"""

import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
CONSOLE = HERE / "console"
HELP = HERE / "docs" / "help.md"
HOME = Path(os.environ.get("FLEET_HOME", Path.home() / "fleet")).expanduser()
PORT = int(os.environ.get("FLEET_PORT", "6780"))
PASEO = os.environ.get("FLEET_PASEO", "paseo")
OFFLINE_AFTER = 6 * 60
POLL_EVERY = 20
TASK_LIMIT = 6 * 60 * 60
SILENT_GRACE = 5 * 60
DONE = {"done", "failed", "stopped"}
NO_RESULT = "（还没完成）"

lock = threading.RLock()
running = set()
SELF_SERVER = None
TOKEN = None
offline_noted = set()


def now():
    return datetime.now().astimezone()


def stamp(moment=None):
    return (moment or now()).strftime("%Y-%m-%d %H:%M:%S")


def log(message):
    print(f"{stamp()} {message}", flush=True)


# ---- knowledge base --------------------------------------------------------

def kb_dir():
    return HOME / "kb"


def kb_path(name):
    """A Markdown file under kb/; anything else is rejected."""
    name = unquote(name).strip("/") or "README.md"
    path = (kb_dir() / name).resolve()
    if path.suffix != ".md" or kb_dir().resolve() not in path.parents:
        raise ValueError("只能读写 kb 目录里的 .md 文件")
    return path


def kb_list():
    root = kb_dir()
    return [{"path": str(f.relative_to(root)), "size": f.stat().st_size, "modified": stamp(datetime.fromtimestamp(f.stat().st_mtime).astimezone())}
            for f in sorted(root.rglob("*.md"))]


def kb_write(name, text):
    path = kb_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(text)
    tmp.replace(path)
    return {"path": str(path.relative_to(kb_dir().resolve())), "size": len(text.encode())}

# ---- events ----------------------------------------------------------------
#
# One JSON line per thing that happened, newest last: the console's 事件 page
# and each machine's history. Nothing reads it back to decide anything.

def events_path():
    return HOME / "events.jsonl"


def event(kind, node=None, task=None, text=""):
    line = json.dumps({"ts": time.time(), "at": stamp(), "kind": kind, "node": node, "task": task, "text": text},
                      ensure_ascii=False)
    with lock:
        with events_path().open("a") as out:
            out.write(line + "\n")


def list_events(query):
    limit = int(query.get("limit", ["300"])[0])
    wanted = {key: query[key][0] for key in ("node", "kind", "task") if query.get(key)}
    try:
        with events_path().open("rb") as source:
            size = source.seek(0, os.SEEK_END)
            source.seek(max(0, size - 2_000_000))  # the newest ~2 MB is far more than any page shows
            lines = source.read().decode(errors="ignore").splitlines()[1 if size > 2_000_000 else 0:]
    except FileNotFoundError:
        return []
    items = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if any(str(item.get(key)) != value for key, value in wanted.items()):
            continue
        items.append(item)
        if len(items) >= limit:
            break
    return items


def watch_offline():
    """Note a machine going quiet once; its next heartbeat notes it coming back."""
    with lock:
        offline_noted.update(n["name"] for n in load_nodes().values()
                             if time.time() - (n.get("last_seen") or 0) >= OFFLINE_AFTER)
    while True:
        time.sleep(30)
        # Under the lock, so a heartbeat landing meanwhile cannot be reported as offline.
        with lock:
            for node in load_nodes().values():
                quiet = time.time() - (node.get("last_seen") or 0) >= OFFLINE_AFTER
                if quiet and node["name"] not in offline_noted:
                    offline_noted.add(node["name"])
                    event("offline", node["name"], text=f"{OFFLINE_AFTER // 60} 分钟没有心跳")


# ---- nodes ---------------------------------------------------------------

def nodes_path():
    return HOME / "nodes.json"


def load_nodes():
    try:
        return json.loads(nodes_path().read_text())
    except FileNotFoundError:
        return {}


def save_nodes(nodes):
    tmp = nodes_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(nodes, ensure_ascii=False, indent=2))
    tmp.replace(nodes_path())


def own_server_id():
    try:
        out = subprocess.run([PASEO, "status", "--json"], capture_output=True, text=True, timeout=30).stdout
        return json.loads(out).get("serverId")
    except Exception:
        return None


def direct_endpoint(info):
    """A daemon listening beyond localhost is dialled directly when the hub can reach it."""
    listen = info.get("listen") or ""
    if listen.startswith("127.") or listen.startswith("localhost") or ":" not in listen:
        return None
    port = int(listen.rsplit(":", 1)[1])
    for ip in info.get("ips") or []:
        if ":" in ip:
            continue
        try:
            with socket.create_connection((ip, port), timeout=1.5):
                return f"{ip}:{port}"
        except OSError:
            continue
    return None


def merge_report(node, info, direct):
    name = node.get("name")
    if node.get("last_seen"):
        if (node.get("ips") or []) != (info.get("ips") or []):
            event("ip", name, text=f"{', '.join(node.get('ips') or []) or '无'} → {', '.join(info.get('ips') or []) or '无'}")
        if time.time() - node["last_seen"] >= OFFLINE_AFTER:
            event("online", name, text="恢复心跳")
    offline_noted.discard(name)
    if info.get("runner") and info["runner"] != node.get("runner"):
        event("runner", name, text=f"fleet runner {node.get('runner') or '无'} → {info['runner']}，以后它自己来中心取活")
    before = node.get("via")
    for key, value in info.items():
        if key not in ("node_id", "name", "joined_at"):
            node[key] = value
    node["last_seen"] = time.time()
    if SELF_SERVER and node.get("server_id") == SELF_SERVER:
        node["endpoint"], node["via"] = None, "local"
    elif direct:
        node["endpoint"], node["via"] = direct, "direct"
    else:
        node["endpoint"], node["via"] = node.get("pairing_url"), "relay"
    if before and before != node["via"]:
        event("via", name, text=f"连法 {before} → {node['via']}")
    return node


def public_node(node):
    view = {k: v for k, v in node.items() if k not in ("pairing_url", "role", "ssh")}
    seen = node.get("last_seen") or 0
    view["online"] = time.time() - seen < OFFLINE_AFTER
    view["last_seen_at"] = stamp(datetime.fromtimestamp(seen).astimezone()) if seen else None
    if node.get("via") == "relay":
        view["endpoint"] = "relay"
    if node.get("runner"):
        view["runner_online"] = runner_online(node["name"])
        view["polled_ago"] = int(time.time() - polled[node["name"]]) if node["name"] in polled else None
    return view


def roster():
    with lock:
        return [public_node(n) for n in sorted(load_nodes().values(), key=lambda n: n["name"])]


def node_or_fail(name):
    with lock:
        node = load_nodes().get(name)
    if not node:
        raise ValueError(f"没有叫 {name} 的机器")
    return node


def node_agents(name):
    """What is open on that machine right now, fleet tasks or not."""
    node = node_or_fail(name)
    return ask(name, "sessions", timeout=90) if runs_itself(node) else backend(node).sessions()


def probe_node(name):
    node = node_or_fail(name)
    begun = time.time()
    try:
        found = ({"via": "runner"} | ask(name, "probe", timeout=30)) if runs_itself(node) else backend(node).probe()
    except Exception as error:
        return {"ok": False, "ms": int((time.time() - begun) * 1000), "via": "runner" if runs_itself(node) else node.get("via"),
                "error": str(error)}
    return {"ok": True, "ms": int((time.time() - begun) * 1000), **found}


def remove_node(name):
    with lock:
        nodes = load_nodes()
        if name not in nodes:
            raise ValueError(f"没有叫 {name} 的机器")
        del nodes[name]
        save_nodes(nodes)
    with queue:
        if inbox.pop(name, None):
            save_inbox()
    event("removed", name, text="从中心移出，它的心跳会被拒绝，重新 fleet join 才回来")
    return {"removed": name}


# ---- task files ------------------------------------------------------------
#
# ---
# id / title / from / to / agent / status / created / started / finished / rounds / cwd / session / backend /
# via / batch / keep / handoff / from_task / ask
# ---
# ## 任务        what was asked first
# ## 往来        follow-ups and earlier results, oldest first (only after a reply)
# ## 结果        the latest result
#
# session is the id on the target machine's backend (paseo: a Paseo agent; acp: an
# ACP session the runner keeps); via=runner marks tasks the machine's runner runs.

FIELDS = ["id", "title", "from", "to", "agent", "status", "created", "started", "finished", "rounds", "cwd", "session", "backend",
          "via", "batch", "keep", "handoff", "from_task", "ask", "layout"]


def tasks_dir():
    return HOME / "tasks"


def next_id():
    counter = HOME / "counter"
    with lock:
        value = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(value))
        return value


def slug(text):
    text = re.sub(r"[\s/\\:*?\"<>|#]+", "-", text.strip())[:40].strip("-")
    return text or "task"


def task_files():
    return sorted(tasks_dir().glob("*/*.md"), reverse=True)


def find_task(task_id):
    prefix = f"{int(task_id):04d}-"
    for path in task_files():
        if path.name.startswith(prefix):
            return path
    return None


def read_task(path):
    text = path.read_text()
    meta, body = {}, text
    if text.startswith("---\n"):
        head, _, body = text[4:].partition("\n---\n")
        for line in head.splitlines():
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    if meta.get("paseo_agent") and not meta.get("session"):  # written before sessions had backends
        meta["session"], meta["backend"] = meta["paseo_agent"], meta.get("backend") or "paseo"
    meta.pop("paseo_agent", None)
    # layout = line counts of 任务 / 往来, so a "## 结果" quoted inside them never splits the file.
    counts = meta.pop("layout", "").split(",")
    if len(counts) == 2 and all(c.isdigit() for c in counts):
        lines, n_task, n_history = body.split("\n"), int(counts[0]), int(counts[1])
        at = 2 + n_task + 1
        meta["prompt"] = "\n".join(lines[2:2 + n_task]).strip()
        meta["history"] = "\n".join(lines[at + 2:at + 2 + n_history]).strip() if n_history else ""
        at += n_history + 3 if n_history else 0
        meta["result"] = "\n".join(lines[at + 2:]).strip()
    else:  # files written before layout existed
        before, _, result = body.partition("\n## 结果\n")
        task, _, history = before.partition("\n## 往来\n")
        meta["prompt"] = task.split("## 任务\n", 1)[-1].strip()
        meta["history"] = history.strip()
        meta["result"] = result.strip()
    meta["path"] = str(path)
    return meta


def write_task(path, meta):
    prompt, history = (meta.get("prompt") or "").strip(), (meta.get("history") or "").strip()
    layout = f"{len(prompt.split(chr(10)))},{len(history.split(chr(10))) if history else 0}"
    lines = ["---"] + [f"{key}: {str(layout if key == 'layout' else meta.get(key) or '').replace(chr(10), ' ')}" for key in FIELDS] + ["---"]
    lines += ["## 任务", "", prompt, ""]
    if history:
        lines += ["## 往来", "", history, ""]
    lines += ["## 结果", "", (meta.get("result") or NO_RESULT).strip(), ""]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines))
    tmp.replace(path)


def update_task(path, **changes):
    with lock:
        meta = read_task(path)
        meta.update(changes)
        write_task(path, meta)
        return meta


def parse_agent(text, default_backend=None):
    """`[backend:]provider[/model...]`, e.g. acp:traecli/gpt-6.1-sol/high."""
    backend, sep, rest = text.partition(":")
    if not sep or "/" in backend:
        backend, rest = default_backend, text
    provider, _, model = rest.partition("/")
    return {**({"backend": backend} if backend else {}), "provider": provider, **({"model": model} if model else {})}


def format_agent(agent):
    text = agent.get("provider", "") + (f"/{agent['model']}" if agent.get("model") else "")
    if agent.get("backend"):
        text = f"{agent['backend']}:{text}"
    return text + (f" ({agent['mode']})" if agent.get("mode") else "")


DELIVER = "干完后，最后一条消息写清楚结果：做了什么、产物在哪（路径或链接）、还有什么没做完。这段会原样记进任务记录。"


def first_prompt(meta):
    return f"[机群任务 #{meta['id']}] 来自 {meta['from']}。\n\n{meta['prompt']}\n\n---\n{DELIVER}"


def handoff_prompt(meta):
    return f"[机群任务 #{meta['id']}] 来自 {meta['from']}，交接给你接着干。\n\n{meta['prompt']}\n\n---\n{DELIVER}"


def reply_prompt(meta, reply):
    return f"[机群任务 #{meta['id']} 追问]\n\n{reply}\n\n---\n干完后最后一条消息照样写清楚结果。"


def transfer_prompt(old, note):
    """A task carried over from another one (another machine, or back home): the
    whole record goes along, so the new agent starts where the old one stopped."""
    parts = [f"[转派自机群任务 #{old['id']}，原来在 {old['to']} 上，状态 {old.get('status')}]"]
    if note:
        parts.append(note)
    parts.append(f"## 原任务\n\n{old.get('prompt', '')}")
    if old.get("history"):
        parts.append(f"## 往来\n\n{old['history']}")
    if old.get("result") and old["result"] != NO_RESULT:
        parts.append(f"## 原来那边的最新结果\n\n{old['result']}")
    return "\n\n".join(parts)


def create_tasks(data):
    """`to` may list several machines: one task each, tied by a shared batch."""
    targets = data.get("to")
    if not isinstance(targets, list):
        return create_task(data)
    targets = [t.strip() for t in targets if t and t.strip()]
    if not targets or not ((data.get("prompt") or "").strip() or data.get("from_task")):
        raise ValueError("to 和 prompt 都要填")
    with lock:
        missing = [t for t in targets if t not in load_nodes()]
    if missing:
        raise ValueError(f"没有这些机器：{', '.join(missing)}")
    batch = uuid.uuid4().hex[:6] if len(targets) > 1 else ""
    return [create_task(data | {"to": target, "batch": batch}) for target in targets]


def create_task(data):
    target = (data.get("to") or "").strip()
    prompt = (data.get("prompt") or "").strip()
    old = None
    if data.get("from_task"):
        found = find_task(data["from_task"])
        if not found:
            raise ValueError(f"没有任务 #{data['from_task']}")
        old = read_task(found)
        prompt = transfer_prompt(old, prompt)
    if not target or not prompt:
        raise ValueError("to 和 prompt 都要填")
    with lock:
        node = load_nodes().get(target)
    if not node:
        raise ValueError(f"没有叫 {target} 的机器，先看 fleet nodes")
    agent = data.get("agent") or node.get("agent") or {}
    if isinstance(agent, str):
        agent = parse_agent(agent)
    if runs_itself(node):
        agent = {"backend": (node.get("agent") or {}).get("backend") or "paseo"} | agent
    session = (data.get("session") or "").strip()
    if session:  # hand over to a session already open on that machine
        found = next((a for a in node_agents(target) if a["id"].startswith(session)), None)
        if not found:
            raise ValueError(f"{target} 上没有会话 {session}，先看 fleet sessions {target}")
        session = found["id"]
        kind = found.get("provider") or ""
        agent = parse_agent(kind[4:]) | {"backend": "acp"} if kind.startswith("acp:") else parse_agent(kind) | {"backend": "paseo"}
        data = data | {"cwd": found.get("cwd") or data.get("cwd")}
    task_id = next_id()
    note = (data.get("prompt") or "").strip()
    title = (data.get("title") or (note.splitlines()[0] if note else f"转派 #{old['id']}：{old['title']}") if old else data.get("title") or prompt.splitlines()[0])[:60]
    folder = tasks_dir() / now().strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{task_id:04d}-{target}-{slug(title)}.md"
    meta = {
        "id": task_id, "title": title, "from": data.get("from") or "unknown", "to": target,
        "agent": format_agent(agent), "status": "queued", "created": stamp(), "rounds": 1,
        "cwd": data.get("cwd") or node.get("cwd") or "", "prompt": prompt, "batch": data.get("batch") or "",
        # An existing session is not ours to close; a new one is closed when done unless asked to keep it.
        "keep": "yes" if session or data.get("keep") else "", "handoff": "yes" if session else "",
        "session": session, "backend": agent.get("backend") or "", "via": "runner" if runs_itself(node) else "",
        "from_task": old["id"] if old else "",
    }
    with lock:
        write_task(path, meta)
    log(f"task #{task_id} {meta['from']} -> {target}: {title}")
    event("queued", target, task_id, f"{meta['from']} 派活：{title}" + (f"（转派自 #{old['id']}）" if old else ""))
    if runs_itself(node):
        enqueue(target, {"type": "run", "task": task_id, "round": 1, "title": f"#{task_id} {title}"[:60], "cwd": meta["cwd"],
                         "agent": agent, "keep": bool(meta["keep"]), "session": session, "wait_idle": bool(session),
                         "prompt": handoff_prompt(meta) if session else first_prompt(meta)})
    else:
        start_worker(path)
    return read_task(path)


def reply_task(task_id, data):
    path = find_task(task_id)
    prompt = (data.get("prompt") or "").strip()
    if not path or not prompt:
        raise ValueError("没有这个任务，或者追问内容是空的")
    with lock:
        meta = read_task(path)
        node = load_nodes().get(meta["to"])
        if not meta.get("session"):
            raise ValueError("这个任务还没派出去，不能追问")
        if meta.get("status") not in DONE:
            raise ValueError("它还在干，等干完再追问，或者先 fleet stop")
        if not node:
            raise ValueError(f"{meta['to']} 已经不在机群里了")
        rounds = int(meta.get("rounds") or 1)
        earlier = meta.get("history", "")
        if meta.get("result") and meta["result"] != NO_RESULT:
            earlier += f"\n\n### 第 {rounds} 轮结果\n\n{meta['result']}"
        earlier += f"\n\n### 追问 · {stamp()} · {data.get('from') or 'unknown'}\n\n{prompt}"
        update_task(path, history=earlier.strip(), result="", status="running", finished="", rounds=rounds + 1, ask="")
    log(f"task #{task_id} reply from {data.get('from')}")
    event("reply", meta["to"], int(task_id), f"{data.get('from') or 'unknown'} 追问（第 {rounds + 1} 轮）")
    if runs_itself(node):
        if meta.get("handoff") and not meta.get("started"):  # stopped before the handoff went out
            prompt = f"{meta['prompt']}\n\n---\n\n{prompt}"
        enqueue(meta["to"], {"type": "send", "task": int(task_id), "round": rounds + 1, "session": meta["session"],
                             "backend": meta.get("backend") or "paseo", "keep": bool(meta.get("keep")),
                             # A kept or handed-over session may be in use again since the last round.
                             "wait_idle": bool(meta.get("keep")), "prompt": reply_prompt(meta, prompt)})
    else:
        start_worker(path, reply=prompt)
    return read_task(path)


def stop_task(task_id):
    path = find_task(task_id)
    if not path:
        raise ValueError("没有这个任务")
    meta = read_task(path)
    if meta.get("status") in DONE:
        return meta
    with lock:
        node = load_nodes().get(meta["to"])
    if node and runs_itself(node):
        return stop_by_runner(path, meta)
    note = ""
    undelivered = meta.get("handoff") and not meta.get("started")  # the session's running turn is not ours to stop
    if meta.get("session") and not undelivered:
        if not node:
            note = "（这台机器已移出机群，没法停掉对方的 Agent，它可能还在跑）"
        else:
            try:
                backend(node).stop(meta["session"])
            except Exception as error:
                note = f"（没停掉对方的 Agent，它可能还在跑：{error}）"[:400]
    with lock:
        current = read_task(path)
        if current.get("status") in DONE:  # the worker got there while the stop ran
            return current
        earlier = meta.get("result") if meta.get("result") != NO_RESULT else ""
        stopped = update_task(path, status="stopped", finished=stamp(), result=(earlier or "被叫停") + note, ask="")
    log(f"task #{task_id} stopped{note}")
    event("stopped", meta["to"], int(task_id), "被叫停" + note)
    if meta.get("session") and node and not note:
        threading.Thread(target=tidy, args=(stopped, node), daemon=True).start()
    return stopped


def stop_by_runner(path, meta):
    """Marked stopped at once; the runner stops the session when it gets the word.
    Work that never left the hub is simply taken back."""
    task_id, round_no = int(meta["id"]), int(meta.get("rounds") or 1)
    taken = withdraw(meta["to"], task_id)
    undelivered = meta.get("handoff") and not meta.get("started")  # the session's running turn is not ours to stop
    if not taken and not undelivered:
        enqueue(meta["to"], {"type": "stop", "task": task_id, "round": round_no, "session": meta.get("session") or "",
                             "backend": meta.get("backend") or "paseo", "keep": bool(meta.get("keep"))})
    note = "" if taken or runner_online(meta["to"]) else "（对方现在不在线，它连上中心后会停掉）"
    with lock:
        current = read_task(path)
        if current.get("status") in DONE:
            return current
        earlier = meta.get("result") if meta.get("result") != NO_RESULT else ""
        stopped = update_task(path, status="stopped", finished=stamp(), result=(earlier or "被叫停") + note, ask="")
    log(f"task #{task_id} stopped{note}")
    event("stopped", meta["to"], task_id, "被叫停" + note)
    return stopped


def answer_task(task_id, data):
    path = find_task(task_id)
    if not path:
        raise ValueError("没有这个任务")
    meta = read_task(path)
    ask = json.loads(meta.get("ask") or "null")
    if meta.get("status") != "blocked" or not ask or ask.get("id") != data.get("request"):
        raise ValueError("这个任务现在没有在等这条审批")
    if data.get("option") not in [o.get("id") for o in ask.get("options") or []]:
        raise ValueError("没有这个选项")
    enqueue(meta["to"], {"type": "answer", "task": int(task_id), "round": int(meta.get("rounds") or 1), "session": meta["session"],
                         "backend": meta.get("backend") or "acp", "request": data["request"], "option": data["option"]})
    choice = next((o.get("name") for o in ask["options"] if o.get("id") == data["option"]), data["option"])
    event("answer", meta["to"], int(task_id), f"{data.get('from') or 'console'} 审批：{choice}")
    return update_task(path, ask="")


def apply_report(task_id, node_name, data):
    """What a runner says about one of its tasks. Only the current round of a task
    that has not been stopped changes state; a session id is always kept, so a
    task stopped while its session was being created can still be followed up."""
    path = find_task(task_id)
    if not path:
        raise ValueError("没有这个任务")
    status, note = data.get("status"), data.get("note")
    with lock:
        meta = read_task(path)
        if meta.get("to") != node_name:
            raise ValueError("这不是派给这台机器的活")
        changes = {}
        if data.get("session") and meta.get("session") != data["session"]:
            changes |= {"session": data["session"], "backend": data.get("backend") or meta.get("backend") or ""}
        current = bool(status) and meta.get("status") != "stopped" and str(meta.get("rounds") or 1) == str(data.get("round"))
        before = meta.get("status")
        if current and status in ("running", "blocked"):
            changes |= {"status": status, "ask": json.dumps(data["ask"], ensure_ascii=False) if data.get("ask") else ""}
            if data.get("started") and not meta.get("started"):
                changes["started"] = stamp()
        elif current and status in ("done", "failed"):
            changes |= {"status": status, "finished": stamp(), "result": data.get("result") or "", "ask": ""}
        if changes:
            update_task(path, **changes)
    if current and status in ("done", "failed"):
        result = data.get("result") or ""
        log(f"task #{task_id} {status}")
        event(status, node_name, int(task_id), result.strip().splitlines()[0][:200] if result.strip() else "")
    elif current and status == "running" and data.get("started") and before == "queued":
        log(f"task #{task_id} running on {node_name} as {(data.get('session') or meta.get('session') or '')[:8]}")
        what = "交给已有会话" if meta.get("handoff") else "对方 Agent"
        event("running", node_name, int(task_id), f"{what} {(data.get('session') or meta.get('session') or '')[:8]} 开始干")
    elif current and status != before and status in ("running", "blocked") and before in ("running", "blocked"):
        event(status, node_name, int(task_id), "等审批" if status == "blocked" else "审批已处理，继续干")
    if note:
        event("tidy_failed" if note.startswith("归档失败") else "note", node_name, int(task_id), note[:300])
    return {"ok": True}


def list_tasks(query):
    items = []
    limit = int(query.get("limit", ["50"])[0])
    words = (query.get("q") or [""])[0].lower()
    for path in task_files():
        meta = read_task(path)
        if any(query.get(key) and meta.get(key) != query[key][0] for key in ("to", "status", "batch")):
            continue
        sender = (query.get("from") or [""])[0]
        if sender and meta.get("from") != sender and not meta.get("from", "").startswith(sender + "/"):
            continue
        if words and words not in " ".join(meta.get(k, "") for k in ("title", "prompt", "result", "history")).lower():
            continue
        for key in ("prompt", "history"):
            meta.pop(key, None)
        meta["result"] = meta.get("result", "")[:200]
        items.append(meta)
        if len(items) >= limit:
            break
    return items


# ---- backends --------------------------------------------------------------
#
# Everything the hub asks of a machine goes through its backend: start a
# session, send it a message, stop it, read its state and what it said, list
# what is open there, close a finished one. The hub above only knows sessions
# by id; how a session is reached is the backend's business. Paseo is the only
# backend for now.

def dialable(endpoint):
    host, _, port = (endpoint or "").rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=1.5):
            return True
    except (OSError, ValueError):
        return False


class PaseoBackend:
    """A machine's Paseo daemon: the hub's own, its address when the hub can dial
    it, else its pairing link through the relay. A direct address that stops
    answering (a Mac's VPN address moves between heartbeats) falls back to the
    relay; only when the connection itself failed, so nothing runs twice."""

    UNREACHABLE = ("Cannot connect to daemon", "DAEMON_UNREACHABLE", "DAEMON_NOT_RUNNING")
    # Set inside a Paseo session; a hub started from one would otherwise send its
    # own workspace along to every machine (WORKSPACE_NOT_FOUND there).
    AMBIENT = ("PASEO_WORKSPACE_ID", "PASEO_AGENT_ID", "PASEO_AGENT_CWD")

    def __init__(self, node):
        self.node = node

    @classmethod
    def run(cls, args, endpoint, timeout):
        command = [PASEO] + args + (["--host", endpoint] if endpoint else [])
        env = {k: v for k, v in os.environ.items() if k not in cls.AMBIENT}
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()[:500] or f"paseo {args[0]} failed")
        return json.loads(result.stdout) if result.stdout.strip().startswith(("{", "[")) else result.stdout

    def call(self, args, timeout=120, route=None):
        node = self.node
        if node.get("via") != "local" and not node.get("endpoint") and not node.get("pairing_url"):
            raise RuntimeError(f"还不知道怎么连 {node.get('name')}（等它下次心跳带上 Paseo 地址或配对链接）")
        if node.get("via") == "direct" and node.get("pairing_url") and not dialable(node.get("endpoint")):
            if route is not None:
                route.append("relay")
            return self.run(args, node["pairing_url"], timeout)
        try:
            return self.run(args, node.get("endpoint"), timeout)
        except RuntimeError as error:
            if node.get("via") != "direct" or not node.get("pairing_url") or not any(m in str(error) for m in self.UNREACHABLE):
                raise
            if route is not None:
                route.append("relay")
            return self.run(args, node["pairing_url"], timeout)

    def start(self, prompt, title, cwd, agent, label):
        """A new session working on prompt; returns its id."""
        args = ["run", "--no-wait", "--json", "--title", title, "--cwd", cwd, "--label", label]
        args += ["--provider", agent["provider"]] if agent.get("provider") else []
        args += ["--model", agent["model"]] if agent.get("model") else []
        args += ["--mode", agent["mode"]] if agent.get("mode") else []
        return self.call(args + [prompt], timeout=180)["agentId"]

    def send(self, session, prompt):
        # Only sent to an idle session, so the default delivery interrupts nothing.
        self.call(["send", session, "--no-wait", "--prompt", prompt], timeout=180)

    def stop(self, session):
        self.call(["stop", session])

    def state(self, session):
        """(status, waiting for an approval); status is running, idle, error or closed."""
        state = self.call(["inspect", session, "--json"])
        return (state.get("Status") or "").lower(), bool(state.get("PendingPermissions"))

    def replies(self, session):
        """Everything the session has said, oldest first."""
        logs = self.call(["logs", session, "--json"])
        return [i["text"].strip() for i in logs.get("items", []) if i.get("type") == "assistant_message" and i.get("text", "").strip()]

    def logs(self, session, tail):
        return self.call(["logs", session, "--json", "--tail", str(tail)], timeout=90)

    def sessions(self):
        return self.call(["ls", "-g", "--json"], timeout=60)

    def probe(self):
        route = []
        state = self.call(["status", "--json"], timeout=60, route=route)
        return {"via": route[-1] if route else self.node.get("via"), "fell_back": bool(route),
                "version": state.get("daemonVersion"), "server_id": state.get("serverId"),
                "providers": [p["provider"] for p in state.get("providers", []) if p.get("available")]}

    def close(self, session, work_dir, in_use):
        """Archive the session (its whole workspace when it was alone there) and drop
        the shared work_dir project once nothing there is live and no other task
        (in_use) still needs it. A reply still reaches an archived session; it
        comes back on its own."""
        agents = self.call(["ls", "-g", "--background", "--json"])
        mine = next((a for a in agents if a["id"] == session), None)
        workspace = mine and mine.get("workspaceId")
        if workspace and not any(a["workspaceId"] == workspace and a["id"] != session for a in agents):
            self.call(["workspace", "archive", workspace])
        else:
            self.call(["archive", session])
        if work_dir and not in_use and not any(w.get("cwd") == work_dir for w in self.call(["workspace", "ls", "--json"])):
            for project in self.call(["project", "ls", "--json"]):
                if project.get("path") == work_dir:
                    self.call(["project", "delete", project["projectId"]])


def backend(node):
    return PaseoBackend(node)


# ---- dispatch ------------------------------------------------------------

def tidy(meta, node):
    """A finished task leaves nothing open on the target machine, unless kept."""
    if meta.get("keep"):
        return
    try:
        busy = any(read_task(p).get("status") not in DONE and read_task(p).get("to") == meta["to"] and read_task(p).get("id") != meta["id"]
                   for p in task_files()[:200])
        backend(node).close(meta.get("session"), node.get("cwd"), busy)
    except Exception as error:
        log(f"task #{meta.get('id')} tidy failed: {error}")
        event("tidy_failed", meta.get("to"), int(meta.get("id") or 0), f"归档失败：{error}"[:300])


def start_worker(path, reply=None):
    key = str(path)
    # A reply can land just after the last round was marked done, while its
    # worker is still on the way out; give that worker a moment to leave.
    for _ in range(50 if reply else 1):
        with lock:
            if key not in running:
                running.add(key)
                break
        time.sleep(0.2)
    else:
        if reply:
            update_task(path, status="failed", finished=stamp(), result="追问没发出去：上一轮还没收尾，稍后再试")
        return
    threading.Thread(target=work, args=(path, reply), daemon=True).start()


def owned(path, round_no):
    """A worker owns its round until someone stops the task or a reply starts a new round."""
    meta = read_task(path)
    return meta.get("status") != "stopped" and int(meta.get("rounds") or 1) == round_no


def finish(path, round_no, status, result):
    """Write the end of a round, unless the round is no longer ours."""
    with lock:
        if not owned(path, round_no):
            return False
        update_task(path, status=status, finished=stamp(), result=result)
        return True


def wait_idle(path, round_no, agent_id, node):
    """A person's message interrupts a running turn, so wait for the session to go idle.
    False when the round was stopped or replaced meanwhile."""
    while True:
        try:
            if backend(node).state(agent_id)[0] != "running":
                return True
        except Exception as error:  # a relay hiccup; try again next round
            log(f"wait idle {agent_id[:8]}: {error}")
        for _ in range(POLL_EVERY):
            time.sleep(1)
            if not owned(path, round_no):
                return False


def work(path, reply=None):
    meta = read_task(path)
    round_no = int(meta.get("rounds") or 1)
    try:
        with lock:
            node = load_nodes().get(meta["to"])
        if not node:
            if finish(path, round_no, "failed", "目标机器已不在机群里"):
                event("failed", meta["to"], int(meta["id"]), "目标机器已不在机群里")
            return
        agent_id = meta.get("session")
        baseline = None  # assistant messages before this round; unknown when resuming after a restart
        if not agent_id:
            agent = parse_agent(meta["agent"].split(" (")[0]) if meta.get("agent") else {}
            mode = re.search(r"\((.+)\)$", meta.get("agent", ""))
            if mode:
                agent["mode"] = mode.group(1)
            prompt = (
                f"[机群任务 #{meta['id']}] 来自 {meta['from']}。\n\n{meta['prompt']}\n\n---\n"
                "干完后，最后一条消息写清楚结果：做了什么、产物在哪（路径或链接）、还有什么没做完。这段会原样记进任务记录。"
            )
            agent_id = backend(node).start(prompt, f"#{meta['id']} {meta['title']}"[:60],
                                           meta.get("cwd") or node.get("cwd") or "/tmp", agent, f"fleet_task={meta['id']}")
            baseline = 0
            with lock:
                stopped_early = not owned(path, round_no)
                update_task(path, session=agent_id, backend="paseo", **({} if stopped_early else {"status": "running", "started": stamp()}))
            if stopped_early:  # stopped while the session was still being created
                log(f"task #{meta['id']} stopped before it started; stopping {agent_id}")
                backend(node).stop(agent_id)
                tidy(meta | {"session": agent_id}, node)
                return
            log(f"task #{meta['id']} running on {meta['to']} as {agent_id}")
            event("running", meta["to"], int(meta["id"]), f"对方 Agent {agent_id[:8]} 开始干")
        elif meta.get("handoff") and round_no == 1 and not meta.get("started"):
            if not wait_idle(path, round_no, agent_id, node):
                return
            baseline = len(backend(node).replies(agent_id))
            backend(node).send(agent_id,
                               f"[机群任务 #{meta['id']}] 来自 {meta['from']}，交接给你接着干。\n\n{meta['prompt']}\n\n---\n"
                               "干完后，最后一条消息写清楚结果：做了什么、产物在哪（路径或链接）、还有什么没做完。这段会原样记进任务记录。")
            with lock:
                if owned(path, round_no):
                    update_task(path, status="running", started=stamp())
            log(f"task #{meta['id']} handed to {meta['to']} session {agent_id}")
            event("running", meta["to"], int(meta["id"]), f"交给已有会话 {agent_id[:8]}")
        elif reply:
            # A kept or handed-over session may be in use again since the last round.
            if meta.get("keep") and not wait_idle(path, round_no, agent_id, node):
                return
            if meta.get("handoff") and not meta.get("started"):  # stopped before the handoff went out
                reply = f"{meta['prompt']}\n\n---\n\n{reply}"
            baseline = len(backend(node).replies(agent_id))
            backend(node).send(agent_id, f"[机群任务 #{meta['id']} 追问]\n\n{reply}\n\n---\n干完后最后一条消息照样写清楚结果。")
        begun = time.time()
        while time.time() - begun < TASK_LIMIT:
            for _ in range(POLL_EVERY):  # wait in small steps: a stop or a new round frees us at once
                time.sleep(1)
                if not owned(path, round_no):
                    return
            # Re-read the way in each round: a Mac on WiFi can change IP mid-task.
            with lock:
                node = load_nodes().get(meta["to"]) or node
            try:
                status, asking = backend(node).state(agent_id)
            except Exception as error:
                log(f"task #{meta['id']} inspect failed: {error}")
                continue
            if status in ("idle", "error", "closed"):
                said = backend(node).replies(agent_id)
                fresh = len(said) > baseline if baseline is not None else bool(said)
                # Idle with nothing new usually means this round has not started yet.
                if status == "idle" and not fresh and time.time() - begun < SILENT_GRACE:
                    continue
                final = "done" if status == "idle" else "failed"
                result = said[-1] if fresh else "（这一轮没有留下文字结果，去 Paseo 里看过程）"
                if not finish(path, round_no, final, result):  # stopped or replied to while we looked
                    return
                log(f"task #{meta['id']} {final}")
                event(final, meta["to"], int(meta["id"]), result.strip().splitlines()[0][:200] if result.strip() else "")
                tidy(meta | {"session": agent_id}, node)
                return
            current = "blocked" if asking else "running"
            with lock:
                if not owned(path, round_no):
                    return
                before = read_task(path).get("status")
                if before != current:
                    update_task(path, status=current)
            if before != current:
                event(current, meta["to"], int(meta["id"]), "等审批" if current == "blocked" else "审批已处理，继续干")
        if finish(path, round_no, "failed", "超过 6 小时没有结束，中心不再等待；Agent 可能还在跑，去 Paseo 里看"):
            event("failed", meta["to"], int(meta["id"]), "超过 6 小时没有结束")
    except Exception as error:
        log(f"task #{meta.get('id')} failed: {error}")
        if finish(path, round_no, "failed", f"派活失败：{error}"):
            event("failed", meta.get("to"), int(meta.get("id") or 0), f"派活失败：{error}"[:300])
    finally:
        with lock:
            running.discard(str(path))


def task_logs(task_id, tail):
    path = find_task(task_id)
    if not path:
        raise ValueError("没有这个任务")
    meta = read_task(path)
    if not meta.get("session"):
        return {"items": [], "note": "还没派出去，没有过程"}
    node = node_or_fail(meta["to"])
    if runs_itself(node):
        return ask(meta["to"], "logs", {"session": meta["session"], "backend": meta.get("backend") or "paseo", "tail": tail}, timeout=90)
    return backend(node).logs(meta["session"], tail)


def resume():
    """Unfinished tasks after a restart. A machine with a runner keeps watching its
    own; a task the hub was watching the old way is handed to that machine's
    runner if it has one now."""
    for path in task_files():
        meta = read_task(path)
        if meta.get("status") in DONE:
            continue
        node = load_nodes().get(meta.get("to"))
        if not node or not runs_itself(node):
            start_worker(path)
        elif meta.get("via") != "runner":
            update_task(path, via="runner")
            round_no = int(meta.get("rounds") or 1)
            if meta.get("session"):
                enqueue(meta["to"], {"type": "watch", "task": int(meta["id"]), "round": round_no, "session": meta["session"],
                                     "backend": meta.get("backend") or "paseo", "keep": bool(meta.get("keep"))})
            else:
                agent = {"backend": "paseo"} | parse_agent(meta["agent"].split(" (")[0]) if meta.get("agent") else {}
                mode = re.search(r"\((.+)\)$", meta.get("agent", ""))
                enqueue(meta["to"], {"type": "run", "task": int(meta["id"]), "round": round_no, "title": f"#{meta['id']} {meta['title']}"[:60],
                                     "cwd": meta.get("cwd") or "", "agent": agent | ({"mode": mode.group(1)} if mode else {}),
                                     "keep": bool(meta.get("keep")), "prompt": first_prompt(meta)})


# ---- runners -----------------------------------------------------------------
#
# A machine with a runner (it says so in its heartbeat) is never dialled: its
# runner keeps a long poll open on /api/nodes/<name>/inbox and gets its work
# from a per-machine queue here. Each command has an id and stays queued until
# the runner acknowledges it on a later poll, so one lost on the way (some links
# drop an idle connection without telling either end) is sent again; the runner
# ignores ids it has seen. Queries (sessions / logs / probe) are answered by the
# runner posting to /api/replies/<id> and are not kept across a hub restart.

queue = threading.Condition()
inbox = {}          # machine -> [command]
polled = {}         # machine -> last time its runner asked for work
answers = {}        # query id -> {"done": Event, "body": ...}
POLL_MAX = 60       # longer holds get cut by some networks without anyone noticing
RUNNER_GONE = 90


def inbox_path():
    return HOME / "inbox.json"


def save_inbox():
    kept = {name: [c for c in items if c["type"] != "query"] for name, items in inbox.items()}
    tmp = inbox_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({k: v for k, v in kept.items() if v}, ensure_ascii=False))
    tmp.replace(inbox_path())


def load_inbox():
    try:
        inbox.update(json.loads(inbox_path().read_text()))
    except FileNotFoundError:
        pass


def runs_itself(node):
    return bool(node and node.get("runner"))


def runner_online(name):
    return time.time() - polled.get(name, 0) < RUNNER_GONE


def enqueue(name, command):
    command = {"id": uuid.uuid4().hex[:12], "at": time.time(), "sent": 0, **command}
    with queue:
        inbox.setdefault(name, []).append(command)
        if command["type"] != "query":
            save_inbox()
        queue.notify_all()
    return command


def withdraw(name, task_id):
    """Take back a task's run / send that its runner has not been handed yet."""
    with queue:
        items = inbox.get(name, [])
        taken = [c for c in items if c.get("task") == task_id and c["type"] in ("run", "send") and not c["sent"]]
        if taken:
            inbox[name] = [c for c in items if c not in taken]
            save_inbox()
        return bool(taken)


def take(name, acked, wait):
    deadline = time.time() + max(0, min(wait, POLL_MAX))
    with queue:
        polled[name] = time.time()
        items = inbox.get(name, [])
        if acked:
            kept = [c for c in items if c["id"] not in acked]
            if len(kept) != len(items):
                inbox[name] = items = kept
                save_inbox()
        while True:
            items = [c for c in inbox.get(name, []) if c["type"] != "query" or c.get("expires", 0) > time.time()]
            inbox[name] = items
            if items or time.time() >= deadline:
                break
            queue.wait(deadline - time.time())
        polled[name] = time.time()
        for c in items:
            c["sent"] += 1
        return [{k: v for k, v in c.items() if k not in ("sent", "at")} for c in items]


def ask(name, what, args=None, timeout=60):
    """A question only that machine can answer, answered by its runner."""
    if not runner_online(name):
        raise ValueError(f"{name} 的 fleet runner 现在没连着中心（最近 {RUNNER_GONE} 秒没来取活）")
    command = enqueue(name, {"type": "query", "what": what, "args": args or {}, "expires": time.time() + timeout})
    slot = answers[command["id"]] = {"done": threading.Event()}
    try:
        if not slot["done"].wait(timeout):
            raise RuntimeError(f"{name} 没在 {timeout} 秒内回答")
    finally:
        answers.pop(command["id"], None)
    body = slot["body"]
    if not body.get("ok"):
        raise RuntimeError(body.get("error") or "对方出错了")
    return body.get("data")


def answer_query(query_id, body):
    slot = answers.get(query_id)
    if slot:
        slot["body"] = body
        slot["done"].set()


def upgrade_node(name):
    node_or_fail(name)
    enqueue(name, {"type": "upgrade"})
    event("upgrade", name, text="叫它的 fleet runner 拉最新代码并重启")
    return {"queued": name, "online": runner_online(name)}


# ---- http ----------------------------------------------------------------

def help_sections():
    """docs/help.md, one `## key` section per ⓘ in the console."""
    sections, key = {}, None
    for line in HELP.read_text().splitlines():
        if line.startswith("## "):
            key = line[3:].strip()
            sections[key] = []
        elif key:
            sections[key].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def code_version():
    try:
        return subprocess.run(["git", "-C", str(HERE), "log", "-1", "--format=%h %cs"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


VERSION = code_version()  # the code only changes with a restart


def meta_info():
    version = VERSION
    offset = now().utcoffset()
    return {"now": time.time(), "utc_offset": int(offset.total_seconds()) if offset else 0, "version": version,
            "home": str(HOME), "offline_after": OFFLINE_AFTER, "poll_every": POLL_EVERY, "task_limit": TASK_LIMIT,
            "self": next((n["name"] for n in load_nodes().values()
                          if n.get("via") == "local" or n.get("hostname") == socket.gethostname()), None),
            "auth": bool(TOKEN)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, kind="application/json"):
        data = (json.dumps(body, ensure_ascii=False) if kind == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def static(self, rel):
        target = (CONSOLE / rel).resolve()
        if CONSOLE.resolve() not in target.parents or not target.is_file():
            return self.send(404, "not found", "text/plain")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (mimetypes.guess_type(target.name)[0] or "application/octet-stream") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        """With a token set (FLEET_TOKEN, or $FLEET_HOME/token) every /api call carries it."""
        if not TOKEN or not urlparse(self.path).path.startswith(("/api/", "/git/")):
            return True
        if self.headers.get("Authorization") == f"Bearer {TOKEN}":
            return True
        self.send(401, {"error": "要中心的令牌（Authorization: Bearer …）"})
        return False

    def machine(self):
        """The machine a runner call comes from, by the node id only it knows."""
        node_id = self.headers.get("X-Fleet-Node") or ""
        with lock:
            node = next((n for n in load_nodes().values() if node_id and n.get("node_id") == node_id), None)
        if not node:
            raise PermissionError("中心不认识这台机器，重新 fleet join")
        return node["name"]

    def git_file(self, rel):
        """This checkout over git's plain HTTP protocol, read-only: machines that
        cannot reach the code's home (GitHub) upgrade from the hub instead."""
        root = (HERE / ".git").resolve()
        target = (root / unquote(rel)).resolve()
        if root not in target.parents or not target.is_file():
            return self.send(404, "not found", "text/plain")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.allowed():
            return
        try:
            return self.route_get()
        except PermissionError as error:
            self.send(403, {"error": str(error)})
        except ValueError as error:
            self.send(400, {"error": str(error)})
        except Exception as error:
            self.send(502, {"error": str(error)})

    def route_get(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            return self.static("index.html")
        if url.path.startswith("/console/"):
            return self.static(url.path[len("/console/"):])
        if url.path.startswith("/git/"):
            return self.git_file(url.path[len("/git/"):])
        if url.path == "/api/meta":
            return self.send(200, meta_info())
        if url.path == "/api/help":
            return self.send(200, help_sections())
        if url.path == "/api/events":
            return self.send(200, list_events(query))
        match = re.fullmatch(r"/api/nodes/([^/]+)/inbox", url.path)
        if match:
            if self.machine() != match.group(1):
                raise PermissionError("只能取自己的活")
            acked = {i for i in (query.get("ack") or [""])[0].split(",") if i}
            return self.send(200, take(match.group(1), acked, float((query.get("wait") or ["30"])[0])))
        match = re.fullmatch(r"/api/nodes/([^/]+)/agents", url.path)
        if match:
            return self.send(200, node_agents(match.group(1)))
        match = re.fullmatch(r"/api/tasks/(\d+)/logs", url.path)
        if match:
            return self.send(200, task_logs(match.group(1), int(query.get("tail", ["300"])[0])))
        if url.path == "/kb" or url.path.startswith("/kb/"):
            # The old plain page moved into the console; keep its links working, relative so /fleet/ still works.
            rest = url.path[len("/kb"):].strip("/")
            depth = url.path.count("/") - 1
            self.send_response(302)
            self.send_header("Location", "../" * depth + "./#/kb" + (f"/{rest}" if rest else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path == "/api/kb":
            return self.send(200, kb_list())
        if url.path.startswith("/api/kb/"):
            path = kb_path(url.path[len("/api/kb/"):])
            return self.send(200, path.read_text(), "text/markdown") if path.exists() else self.send(404, {"error": "没有这个文件"})
        if url.path == "/api/nodes":
            return self.send(200, roster())
        if url.path == "/api/tasks":
            return self.send(200, list_tasks(query))
        match = re.fullmatch(r"/api/tasks/(\d+)", url.path)
        if match:
            path = find_task(match.group(1))
            return self.send(200, read_task(path) | {"text": path.read_text()}) if path else self.send(404, {"error": "没有这个任务"})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.allowed():
            return
        try:
            data = self.body()
            path = urlparse(self.path).path
            if path == "/api/join":
                return self.join(data)
            if path == "/api/heartbeat":
                return self.heartbeat(data)
            if path == "/api/leave":
                return self.leave(data)
            if path == "/api/tasks":
                return self.send(201, create_tasks(data))
            match = re.fullmatch(r"/api/nodes/([^/]+)/(probe|remove|upgrade)", path)
            if match:
                name, action = match.groups()
                return self.send(200, {"probe": probe_node, "remove": remove_node, "upgrade": upgrade_node}[action](name))
            match = re.fullmatch(r"/api/tasks/(\d+)/(reply|stop|answer)", path)
            if match:
                task_id, action = match.groups()
                if action == "stop":
                    return self.send(200, stop_task(task_id))
                return self.send(200, reply_task(task_id, data) if action == "reply" else answer_task(task_id, data))
            match = re.fullmatch(r"/api/tasks/(\d+)/report", path)
            if match:
                return self.send(200, apply_report(match.group(1), self.machine(), data))
            match = re.fullmatch(r"/api/replies/([0-9a-f]+)", path)
            if match:
                self.machine()
                answer_query(match.group(1), data)
                return self.send(200, {"ok": True})
            self.send(404, {"error": "not found"})
        except PermissionError as error:
            self.send(403, {"error": str(error)})
        except ValueError as error:
            self.send(400, {"error": str(error)})
        except Exception as error:
            self.send(500, {"error": str(error)})

    def do_PUT(self):
        if not self.allowed():
            return
        try:
            path = urlparse(self.path).path
            if not path.startswith("/api/kb/"):
                return self.send(404, {"error": "not found"})
            text = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            with lock:
                written = kb_write(path[len("/api/kb/"):], text)
            log(f"kb written: {written['path']}")
            event("kb", text=f"改了 {written['path']}（{written['size']} 字节）")
            self.send(200, written)
        except ValueError as error:
            self.send(400, {"error": str(error)})
        except Exception as error:
            self.send(500, {"error": str(error)})

    def join(self, data):
        name = (data.get("name") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", name):
            raise ValueError("名字只能用字母、数字、点、横线、下划线，最长 32 个字符")
        info = data.get("info") or {}
        direct = direct_endpoint(info)  # dial outside the lock: it can take seconds
        with lock:
            nodes = load_nodes()
            known = nodes.get(name)
            if known and known.get("node_id") != data.get("node_id"):
                raise ValueError(f"{name} 已经被另一台机器占用，换个名字")
            node = known or {"name": name, "node_id": data.get("node_id") or uuid.uuid4().hex, "joined_at": stamp()}
            nodes[name] = merge_report(node, info, direct)
            save_nodes(nodes)
        log(f"joined: {name}")
        event("join", name, text=f"加入，连法 {node.get('via')}" if not known else f"重新 join，连法 {node.get('via')}")
        self.send(200, public_node(node) | {"node_id": node["node_id"]})

    def heartbeat(self, data):
        info = data.get("info") or {}
        direct = direct_endpoint(info)
        with lock:
            nodes = load_nodes()
            node = next((n for n in nodes.values() if n.get("node_id") == data.get("node_id")), None)
            if not node:
                return self.send(404, {"error": "中心不认识这台机器，重新 fleet join"})
            merge_report(node, info, direct)
            save_nodes(nodes)
        self.send(200, {"ok": True})

    def leave(self, data):
        with lock:
            nodes = load_nodes()
            gone = [k for k, n in nodes.items() if n.get("node_id") == data.get("node_id")]
            for key in gone:
                del nodes[key]
            save_nodes(nodes)
        log(f"left: {gone}")
        for name in gone:
            event("leave", name, text="fleet leave")
        self.send(200, {"removed": gone})


class DualStackServer(ThreadingHTTPServer):
    """Listen on IPv4 and IPv6: some machines reach the hub only over one of them."""
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main():
    global SELF_SERVER, TOKEN
    (HOME / "tasks").mkdir(parents=True, exist_ok=True)
    kb_dir().mkdir(parents=True, exist_ok=True)
    token_file = HOME / "token"
    TOKEN = os.environ.get("FLEET_TOKEN") or (token_file.read_text().strip() if token_file.exists() else None)
    SELF_SERVER = own_server_id()
    subprocess.run(["git", "-C", str(HERE), "update-server-info"], capture_output=True)  # for /git/
    load_inbox()
    resume()
    threading.Thread(target=watch_offline, daemon=True).start()
    log(f"fleet registry on :{PORT}, data in {HOME}, self {SELF_SERVER}")
    DualStackServer(("::", PORT), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(main())
