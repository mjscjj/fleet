# fleet：多机器 Agent 总控

[English](README.en.md)

几台机器组成一个机群。一台中心登记所有机器；任何人或任何 Agent 都通过中心把活派给某台机器上的 Agent（TRAE CLI、Claude Code、Codex……），可以追问、叫停、审批、把活交接或转派到另一台机器。每个活在中心记成一个 Markdown 文件。中心还带一个所有 Agent 共用的知识中心和一个管理后台。

- **不需要中转。** 每台机器上的 `fleet runner` 主动连中心取活，中心从不连机器。连不进去的 Mac、容器、IP 常变的笔记本都一样能用。
- **不绑定 Agent。** 每台机器用什么 CLI、什么模型，是那台机器自己的配置。执行后端可以是本机的 [Paseo](https://paseo.sh)，也可以是任何支持 [ACP](https://agentclientprotocol.com) 的 Agent，由 runner 直接驱动。
- **只用 Python 标准库**，后台是静态页面，没有构建步骤。

## 怎么工作

```
         fleet run / 后台                         每台机器
  人或 Agent ──────────────▶  中心（registry.py） ◀──────── fleet runner
                              · 机器表、心跳           长轮询取活（≤30 秒一次）
                              · 任务账本（Markdown）     回报状态和结果
                              · 每台机器一个指令队列        │
                              · 知识中心、后台             ▼
                                                    Paseo（本机） 或 ACP Agent
                                                    TRAE CLI · Claude Code · Codex …
```

1. `fleet run <机器> "任务"`：中心写 `~/fleet/tasks/<日期>/<编号>-<机器>-<标题>.md`（排队），在那台机器的队列里放一条 `run`。
2. 那台机器的 runner 正挂着一个请求在等（长轮询），立刻拿到，在本机开会话开始干，回报「在干」和会话 id。
3. runner 每 5 秒看一次会话；这一轮结束就把最后一条消息作为结果报回中心，然后收掉会话（`--keep` 时保留）。
4. 追问、叫停、审批都是同样的指令；机器不在线时在中心排着，它连上再执行。

可靠性上的几个约定：

- 每次长轮询最多 30 秒（中心上限 60 秒）。实测有的网络会悄悄掐断空闲几分钟的连接，两头都察觉不到。
- 每条指令有 id，runner 下一次来取时确认，中心才删；没确认就重发，runner 认得已经执行过的 id。
- runner 的回报先进本地发件箱，中心不在时存着，回来再补。
- runner 重启后接着盯它正在跑的 Paseo 会话；它自己开的 ACP 会话那一轮记为中断，追问会在原会话里接着干。

## 组成

| 文件 | 在哪跑 | 作用 |
|---|---|---|
| `registry.py` | 中心 | HTTP 服务（默认 6780，IPv4+IPv6）：机器登记与心跳、指令队列、任务账本、知识中心、事件流水、后台 |
| `fleet` | 每台机器 | 命令行，见下 |
| `runner.py` | 每台机器 | `fleet runner` 的实现：长轮询、执行、回报；Paseo 和 ACP 两个后端 |
| `acp.py` | 每台机器 | 最小的 ACP 客户端（stdio 上的 JSON-RPC） |
| `console/` | 中心 | 后台页面（Preact + htm、marked，都在 `console/vendor/`） |
| `docs/help.md` | 中心 | 后台每个 ⓘ 的说明 |
| `skills/fleet/SKILL.md` | 每台机器 | 告诉 Agent 怎么看机群、派活、交接、收到机群任务怎么交结果；`fleet join` 时软链进 `~/.agents/skills` 等目录 |
| `systemd/` | 中心 | 中心的用户服务；给连不到中心的机器开反向 SSH 隧道的服务 |
| `install.sh` | 任意 | 一条命令装中心或加入机群 |

## 安装

要 Python 3.9+ 和 git。

**中心**（Linux，用 systemd 用户服务）：

```bash
curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- hub
```

装到 `~/.local/fleet`，`fleet` 链到 `~/.local/bin`，起 `fleet-registry` 用户服务，数据在 `~/fleet/`。要令牌就在启动前写 `~/fleet/token`（或设 `FLEET_TOKEN`），之后所有接口、命令行、后台都要带上它。

**每台机器**（包括中心自己）：

```bash
curl -fsSL https://raw.githubusercontent.com/mjscjj/fleet/master/install.sh | sh -s -- join http://<中心>:6780 \
  --name dev1 --agent traecli/gpt-6.1-sol/high --mode bypass_permissions [--token <令牌>] [--label net=intranet]
```

`fleet join` 会写 `~/.config/fleet/node.json`，链好 Skill，并让 runner 常驻：Linux 用 cron 每 2 分钟确认一次（容器里没有 systemd 也行），macOS 用 launchd。再执行一次 `fleet join`（不带参数）就是用当前代码重装重启。离开用 `fleet leave`。

**连不到中心、但中心连得到的机器**（比如一台公网机器）：中心配好免密 SSH 和别名，然后 `ln -sf ~/.local/fleet/systemd/fleet-tunnel@.service ~/.config/systemd/user/ && systemctl --user enable --now fleet-tunnel@<别名>`，那台机器用 `http://127.0.0.1:6780` 加入。

**升级**：中心 `git -C ~/.local/fleet pull && systemctl --user restart fleet-registry`；各机器 `fleet upgrade --all`（runner 自己 `git pull` 并原地重启）。

## Agent 和后端

Agent 写成 `[后端:]provider/model`，比如 `traecli/gpt-6.1-sol/high`、`acp:claude/claude-opus-5`、`acp:codex/gpt-6.1-sol[high]`。不写后端时，装了 Paseo 的机器用 `paseo`，否则用 `acp`。

- **paseo**：runner 在本机调 `paseo` 命令开会话，会话在 Paseo App 里也看得到、能接手。provider 和模型名按 `paseo provider models <provider>` 写。
- **acp**：runner 自己起 ACP Agent，每一轮一个进程，会话记录在 `~/fleet/runner/acp/`。内置三种：`traecli`（`traecli acp serve`）、`claude`（`claude-agent-acp`）、`codex`（`codex-acp`）；后两个用 `fleet acp-install` 装（要 npm）。别的 ACP Agent 在 `node.json` 里加 `"acp": {"gemini": ["gemini", "--experimental-acp"]}`。

模型和权限模式用 Agent 自己报的选项设置：模型名在它的模型列表里就直接用；否则把结尾的 `/high`、`[high]` 当推理强度。每台机器能用哪些 Agent 看 `fleet nodes --json` 里的 `agents`，或后台的「可用 Agent」。

中心不运行 Agent、也不决定用哪个：默认 Agent 是每台机器 `fleet join --agent` 定的，派活时可以 `--agent` 换。

## 用法

```
fleet nodes                               有哪些机器、在不在线、默认 Agent、在跑几个
fleet run <机器> "任务" [--wait]            派活（- 从标准输入读）；--agent / --mode / --cwd / --keep
fleet run <机器> - --session <会话>         交给那台机器上已经开着的会话（fleet sessions <机器> 列出来挑）
fleet run <机器> "接着做什么" --from-task N   转派：把任务 N 的原文、往来、最新结果带到这台机器接着干
fleet reply <编号> "追问" [--wait]           同一个会话接着干
fleet stop <编号>                          叫停（对方不在线就等它连上再停；还没交出去的直接收回）
fleet show <编号> / fleet answer <编号> <选项>  看记录；等审批时回答
fleet ls [--to N] [--status S]            派活记录
fleet kb [文件] [--ls] [--put]             知识中心
fleet upgrade [机器 ...|--all]             让 runner 升级并重启
```

**交接**（本机干了一半放到远端，或者远端干完拿回本机）：会话不跨机器搬（会话和路径、环境绑定，不同 CLI 之间也不通），而是写一份交接说明开新会话：目标、做到哪、结论和没走通的路、文件在哪、下一步、怎么算做完。代码改动推到一个分支，在交接里写分支名。已经派出去的活要换地方接着干，用 `--from-task`。

## 知识中心

中心的 `~/fleet/kb/` 是一组 Markdown 文件，放所有 Agent 都要用的通用知识：机器怎么连、账号、密钥、模型等。`fleet kb` 读写，后台「知识中心」页能看能改，只能读写 kb 目录里的 `.md`。内容只在中心，不进仓库。

## 后台

中心的 `/`。可以挂在反向代理的子路径下（页面里全用相对路径）。

- 总览：要处理的活（等审批、24 小时内失败、跑超过 1 小时）、在干的活、机器表、最近任务和事件。
- 机器：全部字段、可用 Agent、现查那台机器开着的会话、测连通、升级 runner、复制加入命令、移出机群。
- 任务：筛选、搜索、按批次看；结果、往来、原文、执行过程（在干时每 5 秒刷新）、原始记录；追问、叫停、审批、再派一次、转派。
- 事件、知识中心。

## 安全

- 中心默认没有登录：能连上端口的人都能派活。不在完全可信的网络里，一定要设令牌。
- 各机默认 Agent 一般设成免审批模式，派出去的活能在那台机器上做任何事。
- runner 用那台机器用户的登录环境（PATH、代理、API 配置）启动 Agent。
- 知识中心是明文 Markdown。

## 数据

中心 `~/fleet/`：`nodes.json`（机器表）、`counter`、`tasks/`、`inbox.json`（还没确认的指令）、`kb/`、`events.jsonl`、`token`（可选）。
每台机器 `~/fleet/`：`work/`（默认工作目录）、`runner/state.json`（在盯的活、发件箱、见过的指令）、`runner/acp/`（ACP 会话记录）、`runner.log`。

## 中心接口（runner 用）

| 接口 | 说明 |
|---|---|
| `POST /api/join`、`/api/heartbeat` | 加入、每 2 分钟心跳（带可用 Agent、runner 版本） |
| `GET /api/nodes/<名>/inbox?wait=30&ack=<id,…>` | 取指令；`ack` 确认上一批。指令：`run` `send` `watch` `stop` `answer` `query` `upgrade` |
| `POST /api/tasks/<编号>/report` | 回报：`status`（running / blocked / done / failed）、`session`、`result`、`ask`（待审批） |
| `POST /api/replies/<id>` | 回答 `query`（sessions / logs / probe） |

runner 的请求带 `X-Fleet-Node: <node_id>`，中心据此认机器；设了令牌时所有请求再带 `Authorization: Bearer <令牌>`。

## 排障

- `fleet nodes` 里「runner 断」或离线：看那台机器的 `~/fleet/runner.log`；`fleet join`（不带参数）重装重启。
- 派出去一直排队：那台机器的 runner 没连上，指令在中心 `inbox.json` 里等着。
- 中心日志：`journalctl --user -u fleet-registry`。

## License

Apache-2.0
