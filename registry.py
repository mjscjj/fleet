#!/usr/bin/env python3
"""Fleet registry, run on the hub only.

Keeps who is in the fleet and records every task sent through it as one
Markdown file. The hub never connects to a machine: each machine's runner
(runner.py) keeps a long poll open here, takes its commands from a queue kept
per machine, runs them on its own backend (its Paseo daemon or an ACP agent)
and reports back. The hub writes those reports into the task files, and asks
runners anything only they can answer (open sessions, a session's log, a probe).

It also serves the knowledge base: a folder of Markdown files (kb/) every
agent in the fleet reads and edits through the hub; the console (console/,
static files, no build step) with the event stream behind it; and its own
checkout over git's plain HTTP protocol, so machines that cannot reach the
code's home upgrade from here.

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
OFFLINE_AFTER = 6 * 60
DONE = {"done", "failed", "stopped"}
NO_RESULT = "（还没完成）"

lock = threading.RLock()
running = set()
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


def merge_report(node, info):
    name = node.get("name")
    if node.get("last_seen"):
        if (node.get("ips") or []) != (info.get("ips") or []):
            event("ip", name, text=f"{', '.join(node.get('ips') or []) or '无'} → {', '.join(info.get('ips') or []) or '无'}")
        if time.time() - node["last_seen"] >= OFFLINE_AFTER:
            event("online", name, text="恢复心跳")
    offline_noted.discard(name)
    if info.get("runner") and info["runner"] != node.get("runner"):
        event("runner", name, text=f"fleet runner {node.get('runner') or '装上了'} → {info['runner']}")
    for key in LEGACY_KEYS:  # how the hub used to dial machines; nothing dials any more
        node.pop(key, None)
    for key, value in info.items():
        if key not in ("node_id", "name", "joined_at") and key not in LEGACY_KEYS:
            node[key] = value
    node["last_seen"] = time.time()
    return node


LEGACY_KEYS = ("via", "endpoint", "pairing_url", "pairing_server", "server_id", "listen")


def public_node(node):
    # node_id is the machine's credential for its inbox and reports: only `join` hands it back.
    view = {k: v for k, v in node.items() if k not in ("role", "ssh", "node_id") + LEGACY_KEYS}
    seen = node.get("last_seen") or 0
    view["online"] = time.time() - seen < OFFLINE_AFTER
    view["last_seen_at"] = stamp(datetime.fromtimestamp(seen).astimezone()) if seen else None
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
    node_or_fail(name)
    return ask(name, "sessions", timeout=90)


def probe_node(name):
    node_or_fail(name)
    begun = time.time()
    try:
        found = ask(name, "probe", timeout=30)
    except Exception as error:
        return {"ok": False, "ms": int((time.time() - begun) * 1000), "error": str(error)}
    return {"ok": True, "ms": int((time.time() - begun) * 1000), **found}


def remove_node(name):
    with lock:
        nodes = load_nodes()
        if name not in nodes:
            raise ValueError(f"没有叫 {name} 的机器")
        del nodes[name]
        save_nodes(nodes)
    forget_machine(name, "这台机器被移出机群，活没干完")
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
        tmp = counter.with_suffix(".tmp")
        tmp.write_text(str(value))
        tmp.replace(counter)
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
    text = path.read_bytes().decode()  # no newline translation: the layout counts "\n" only
    meta, body = {}, text
    if text.startswith("---\n"):
        head, _, body = text[4:].partition("\n---\n")
        for line in head.split("\n"):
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


def one_line(value):
    return " ".join(str(value or "").splitlines())


def lines_of(value):
    return re.sub(r"\r\n?", "\n", str(value or "")).strip()


def write_task(path, meta):
    prompt, history = lines_of(meta.get("prompt")), lines_of(meta.get("history"))
    layout = f"{len(prompt.split(chr(10)))},{len(history.split(chr(10))) if history else 0}"
    lines = ["---"] + [f"{key}: {layout if key == 'layout' else one_line(meta.get(key))}" for key in FIELDS] + ["---"]
    lines += ["## 任务", "", prompt, ""]
    if history:
        lines += ["## 往来", "", history, ""]
    lines += ["## 结果", "", lines_of(meta.get("result")) or NO_RESULT, ""]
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
    agent = {"backend": (node.get("agent") or {}).get("backend") or "paseo"} | agent
    session = (data.get("session") or "").strip()
    if session:  # hand over to a session already open on that machine
        matches = [a for a in node_agents(target) if a["id"].startswith(session)]
        if len(matches) > 1:
            raise ValueError(f"{target} 上有 {len(matches)} 个会话以 {session} 开头，多写几位")
        found = matches[0] if matches else None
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
        "session": session, "backend": agent.get("backend") or "", "via": "runner",
        "from_task": old["id"] if old else "",
    }
    with lock:
        write_task(path, meta)
    log(f"task #{task_id} {meta['from']} -> {target}: {title}")
    event("queued", target, task_id, f"{meta['from']} 派活：{title}" + (f"（转派自 #{old['id']}）" if old else ""))
    enqueue(target, {"type": "run", "task": task_id, "round": 1, "title": f"#{task_id} {title}"[:60], "cwd": meta["cwd"],
                     "agent": agent, "keep": bool(meta["keep"]), "session": session, "wait_idle": bool(session),
                     "prompt": handoff_prompt(meta) if session else first_prompt(meta)})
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
        if meta.get("handoff") and not meta.get("started"):  # stopped before the handoff went out
            prompt = f"{meta['prompt']}\n\n---\n\n{prompt}"
        enqueue(meta["to"], {"type": "send", "task": int(task_id), "round": rounds + 1, "session": meta["session"],
                             "backend": meta.get("backend") or "paseo", "keep": bool(meta.get("keep")),
                             # A kept or handed-over session may be in use again since the last round.
                             "wait_idle": bool(meta.get("keep")), "prompt": reply_prompt(meta, prompt)})
    log(f"task #{task_id} reply from {data.get('from')}")
    event("reply", meta["to"], int(task_id), f"{data.get('from') or 'unknown'} 追问（第 {rounds + 1} 轮）")
    return read_task(path)


def stop_task(task_id):
    """Marked stopped at once; the machine's runner stops the session when it gets
    the word. Work that never left the hub is simply taken back."""
    path = find_task(task_id)
    if not path:
        raise ValueError("没有这个任务")
    meta = read_task(path)
    if meta.get("status") in DONE:
        return meta
    task_id, round_no = int(meta["id"]), int(meta.get("rounds") or 1)
    with lock:
        known = meta["to"] in load_nodes()
    with lock:  # same lock as reply, so a follow-up is either withdrawn here or already queued before this stop
        taken = withdraw(meta["to"], task_id)
        if known and not taken:
            # A handed-over session's own turn is not ours: the runner stops the session only
            # once this round's prompt has gone in, otherwise it just drops the waiting prompt.
            enqueue(meta["to"], {"type": "stop", "task": task_id, "round": round_no, "session": meta.get("session") or "",
                                 "backend": meta.get("backend") or "paseo", "keep": bool(meta.get("keep")),
                                 "ours": not (meta.get("handoff") and not meta.get("started"))})
    note = ("" if taken or runner_online(meta["to"]) else "（对方现在不在线，它连上中心后会停掉）") if known else \
        "（这台机器已移出机群，没法停掉对方的会话，它可能还在跑）"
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
    with lock:
        current = read_task(path)
        if json.loads(current.get("ask") or "null") == ask:  # a newer approval may have arrived meanwhile
            return update_task(path, ask="")
        return current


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
            changes |= {"status": status, "ask": json.dumps(data["ask"]) if data.get("ask") else ""}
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


def task_logs(task_id, tail):
    path = find_task(task_id)
    if not path:
        raise ValueError("没有这个任务")
    meta = read_task(path)
    if not meta.get("session"):
        return {"items": [], "note": "还没派出去，没有过程"}
    node_or_fail(meta["to"])
    return ask(meta["to"], "logs", {"session": meta["session"], "backend": meta.get("backend") or "paseo", "tail": tail}, timeout=90)


def resume():
    """Runners keep watching their own tasks across a hub restart. A task from
    before runners (the hub used to watch it) is handed to its machine's runner."""
    for path in task_files():
        meta = read_task(path)
        if meta.get("status") in DONE or meta.get("via") == "runner" or meta.get("to") not in load_nodes():
            continue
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
    query_id = uuid.uuid4().hex[:12]
    slot = answers[query_id] = {"done": threading.Event()}  # before enqueueing: a fast answer must find it
    command = enqueue(name, {"id": query_id, "type": "query", "what": what, "args": args or {}, "expires": time.time() + timeout})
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


def forget_machine(name, why):
    """Drop a departed machine's queue and close its unfinished tasks, so nothing
    waits for it forever and nothing queued goes to a later machine of that name."""
    with queue:
        if inbox.pop(name, None):
            save_inbox()
    for path in task_files():
        meta = read_task(path)
        if meta.get("to") == name and meta.get("status") not in DONE:
            update_task(path, status="failed", finished=stamp(), result=why, ask="")
            event("failed", name, int(meta["id"]), why)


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
            "home": str(HOME), "offline_after": OFFLINE_AFTER,
            "self": next((n["name"] for n in load_nodes().values() if n.get("hostname") == socket.gethostname()), None),
            "auth": bool(TOKEN)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, kind="application/json"):
        data = (json.dumps(body, ensure_ascii=False) if kind == "application/json" else body).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the caller hung up, e.g. a runner killed mid-poll; commands it never acknowledged go out again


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
        rel = unquote(rel)
        if not (rel == "HEAD" or rel.startswith(("info/", "objects/"))):
            return self.send(404, "not found", "text/plain")
        if rel == "info/refs":  # the checkout may have been pulled or repacked since the hub started
            subprocess.run(["git", "-C", str(HERE), "update-server-info"], capture_output=True)
        target = (root / rel).resolve()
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
        with lock:
            nodes = load_nodes()
            known = nodes.get(name)
            if known and known.get("node_id") != data.get("node_id"):
                raise ValueError(f"{name} 已经被另一台机器占用，换个名字")
            node = known or {"name": name, "node_id": data.get("node_id") or uuid.uuid4().hex, "joined_at": stamp()}
            nodes[name] = merge_report(node, info)
            save_nodes(nodes)
        log(f"joined: {name}")
        event("join", name, text="加入" if not known else "重新 join")
        self.send(200, public_node(node) | {"node_id": node["node_id"]})

    def heartbeat(self, data):
        info = data.get("info") or {}
        with lock:
            nodes = load_nodes()
            node = next((n for n in nodes.values() if n.get("node_id") == data.get("node_id")), None)
            if not node:
                return self.send(404, {"error": "中心不认识这台机器，重新 fleet join"})
            merge_report(node, info)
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
            forget_machine(name, "这台机器 fleet leave 离开了机群，活没干完")
            event("leave", name, text="fleet leave")
        self.send(200, {"removed": gone})


class DualStackServer(ThreadingHTTPServer):
    """Listen on IPv4 and IPv6: some machines reach the hub only over one of them."""
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main():
    global TOKEN
    (HOME / "tasks").mkdir(parents=True, exist_ok=True)
    kb_dir().mkdir(parents=True, exist_ok=True)
    token_file = HOME / "token"
    TOKEN = os.environ.get("FLEET_TOKEN") or (token_file.read_text().strip() if token_file.exists() else None)
    subprocess.run(["git", "-C", str(HERE), "update-server-info"], capture_output=True)  # for /git/
    load_inbox()
    resume()
    threading.Thread(target=watch_offline, daemon=True).start()
    log(f"fleet registry on :{PORT}, data in {HOME}")
    DualStackServer(("::", PORT), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(main())
