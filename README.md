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
| `skills/fleet/SKILL.md` | 每台机器 | 告诉 Agent 怎么看机群、派活、交接（交结果的要求由中心写在每个任务的提示里）；`fleet join` 时软链进 `~/.agents/skills` 等目录 |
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
  --name dev1 --agent claude/claude-opus-5 --mode bypassPermissions [--token <令牌>] [--label net=intranet]
```

想让这台机器的会话也出现在 Paseo App 里，加 `--with-paseo`：从 npm 把 Paseo 装进 `~/.local/share/fleet/paseo`（要 Node.js 20.11+，不动全局 npm），启动它的后台进程，本机有 TRAE CLI 就顺手登记进 Paseo（Paseo 自己只认得 Claude Code、Codex、Cursor 这些），以后后台进程停了 runner 会拉起来。手机上要看，再执行一次它提示的 `paseo daemon pair --relay` 配对（这一步会打开 Paseo 自己的中转，fleet 本身不需要）。

`fleet join` 会写 `~/.config/fleet/node.json`，链好 Skill，并让 runner 常驻：Linux 用 cron 每 2 分钟确认一次（容器里没有 systemd 也行），macOS 用 launchd。再执行一次 `fleet join`（不带参数）就是用当前代码重装重启。离开用 `fleet leave`。

**连不到中心、但中心连得到的机器**（比如一台公网机器）：中心配好免密 SSH 和别名，然后 `ln -sf ~/.local/fleet/systemd/fleet-tunnel@.service ~/.config/systemd/user/ && systemctl --user enable --now fleet-tunnel@<别名>`，那台机器用 `http://127.0.0.1:6780` 加入。

**升级**：先升级中心：`git -C ~/.local/fleet pull && systemctl --user restart fleet-registry`。再 `fleet upgrade --all`，各台 runner 会换成中心现在这份代码并原地重启：已经在跑的 Paseo 会话不受影响，自己开的 ACP 会话等这一轮干完再重启。中心在 `/git/` 用 git 的普通 HTTP 协议提供它自己这份代码（只读，设了令牌就要令牌），runner 只从这里拉，所以每台机器只需要连得到中心。ACP 会话最多等 1 小时，到点还没干完就强制结束。拉不下来时（比如那台机器的代码被人改过）不会升级，原因只写在它的 `runner.log` 里。连不到 GitHub 的新机器，安装时可以直接从中心拉代码：`FLEET_REPO=http://<中心>:6780/git/ sh install.sh join …`（中心设了令牌时不行）。

## Agent 和后端

Agent 写成 `[后端:]provider/model`，比如 `claude/claude-opus-5`、`acp:codex/<模型>/high`、`acp:cursor/<模型>`。`fleet join --agent` 不写后端时，装了 Paseo 的机器用 `paseo`，否则用 `acp`；`fleet run --agent` 不写后端时，沿用那台机器默认 Agent 的后端。

- **paseo**：runner 在本机调 `paseo` 命令开会话，会话在 Paseo App 里也看得到、能接手。provider 和模型名按 `paseo provider models <provider>` 写。
- **acp**：runner 自己起 ACP Agent，每一轮一个进程，会话记录在 `~/fleet/runner/acp/`。内置四种：`traecli`（`traecli acp serve`）、`cursor`（`cursor-agent acp`）、`claude`（`claude-agent-acp`）、`codex`（`codex-acp`）。TRAE CLI 和 Cursor CLI 自带 ACP，装好登录就能用；Claude Code 和 Codex 要用 `fleet acp-install` 装适配器（要 npm）。Cursor 没有“从不询问”的权限模式，`force` 会给它加上 `--force`。别的 ACP Agent 在 `node.json` 里加 `"acp": {"gemini": ["gemini", "--experimental-acp"]}`。

**派出去的活一律用最大权限**：对方机器前没有人批，所以中心按 Agent 自动选它“从不询问”的模式（`registry.py` 的 `FULL_ACCESS`），不管那台机器默认 Agent 设的是什么；Cursor 走 Paseo 每次都会问，所以改走 ACP。想收紧才写 `--mode`。表里没有的 Agent 用那台机器自己设的模式。交给已有会话的活也一样：Paseo 会话交过去之前先切到这个模式（手开的 Codex 会话默认会问）。后台「再派一次」带上旧任务特意设的模式，但不带旧记录里会询问的 `auto`。

模型和权限模式用 Agent 自己报的选项设置：模型名在它的模型列表里就直接用；Cursor 这类带参数的模型名（`gpt-5.6-sol[context=272k,…]`）只写前半段，唯一匹配到的那个就用；否则把结尾的 `/high` 拆出来当推理强度。模型或模式对不上时不会报错，Agent 按它自己的默认跑，同时任务里会记一条备注说哪个没设上（模式没设上通常意味着每条命令都要审批）。账号没开通的模型，Agent 会直接回一句提示（Cursor 是 “Check your settings to continue”），换一个就行。每台机器能用哪些 Agent 看 `fleet nodes --json` 里的 `agents`，或后台的「可用 Agent」。

中心不运行 Agent、也不决定用哪个：默认 Agent 是每台机器 `fleet join --agent` 定的，派活时可以 `--agent` 换。

## 用法

```
fleet nodes                               有哪些机器、在不在线、默认 Agent、在跑几个
fleet run <机器> "任务" [--wait]            派活（- 从标准输入读）；--agent / --mode / --cwd / --keep
                                          默认最大权限、不用审批，想收紧才写 --mode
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
- 派出去的活默认是最大权限，能在那台机器上做任何事。
- runner 用那台机器用户的登录环境（PATH、代理、API 配置）启动 Agent。
- 知识中心是明文 Markdown。

## 配置

| 在哪 | 名字 | 作用 |
|---|---|---|
| 中心环境变量 | `FLEET_HOME` | 数据目录，默认 `~/fleet` |
| | `FLEET_PORT` | 端口，默认 6780 |
| | `FLEET_TOKEN` | 令牌；也可以写在 `$FLEET_HOME/token` |
| 机器环境变量 | `FLEET_CONFIG` | 本机配置，默认 `~/.config/fleet/node.json` |
| | `FLEET_DATA` | 本机数据目录，默认 `~/fleet` |
| `install.sh` | `FLEET_DIR`、`FLEET_REPO` | 代码装到哪、从哪拉 |
| `node.json` | `hub`、`name`、`node_id` | 中心地址、本机名字、身份（`fleet join` 写，别手改 `node_id`） |
| | `agent` | 默认 Agent：`backend`、`provider`、`model`、`mode` |
| | `token`、`labels`、`paseo`、`path` | 令牌、标签、`paseo` 命令路径、补充到 PATH 的目录（只在改过时才写） |
| | `paseo_managed` | `--with-paseo` 装的 Paseo，runner 负责让它一直在跑 |
| | `acp` | 额外或覆盖的 ACP 命令，如 `{"gemini": ["gemini", "--experimental-acp"]}` |

## 数据

中心 `~/fleet/`：`nodes.json`（机器表）、`counter`、`tasks/`、`inbox.json`（还没确认的指令）、`kb/`、`events.jsonl`、`token`（可选）。
每台机器 `~/fleet/`：`work/`（默认工作目录）、`runner.log`、`runner/state.json`（在盯的活、发件箱、见过的指令）、`runner/acp/`（ACP 会话记录）、`runner/acp-agents.log`（ACP Agent 的标准错误输出）、`runner/runner.pid`、`runner/runner.lock`；`~/.local/share/fleet/acp/`（Claude Code / Codex 的 ACP 适配器）、`~/.local/share/fleet/paseo/`（`--with-paseo` 装的 Paseo）。

## 中心接口

runner 用的：

| 接口 | 说明 |
|---|---|
| `POST /api/join`、`/api/heartbeat`、`/api/leave` | 加入、每 2 分钟心跳（带可用 Agent、runner 版本）、离开 |
| `GET /api/nodes/<名>/inbox?wait=30&ack=<id,…>` | 取指令，`ack` 确认上一批。指令：`run` `send` `stop` `answer` `query` `upgrade` |
| `POST /api/tasks/<编号>/report` | 回报：`round`（只认当前这一轮）、`status`（running / blocked / done / failed）、`started`、`session`、`backend`、`result`、`ask`（待审批）、`note` |
| `POST /api/replies/<id>` | 回答 `query`（sessions / logs / probe） |
| `GET /git/…` | 中心这份代码，git 普通 HTTP 协议，升级用 |

命令行和后台用的：

| 接口 | 说明 |
|---|---|
| `GET /api/nodes`、`POST /api/nodes/<名>/probe\|remove\|upgrade`、`GET /api/nodes/<名>/sessions` | 机器列表、测连通、移出、升级、现查开着的会话 |
| `GET /api/tasks?to=&from=&status=&batch=&q=&limit=`、`GET /api/tasks/<编号>` | 任务列表、单个任务（含原文 `text`） |
| `POST /api/tasks` | 派活：`to`（名字或名字列表）、`prompt`、`title`、`agent`（`[后端:]provider/model`）、`mode`、`cwd`、`keep`、`session`、`from_task`、`from` |
| `POST /api/tasks/<编号>/reply\|stop\|answer`、`GET /api/tasks/<编号>/logs?tail=` | 追问、叫停、回答审批（`request`、`option`）、执行过程 |
| `GET /api/kb`、`GET\|PUT /api/kb/<文件>` | 知识中心 |
| `GET /api/events`、`/api/meta`、`/api/help` | 事件流水、中心信息、后台说明 |

runner 的请求带 `X-Fleet-Node: <node_id>`，中心据此认机器，只认自己的收件箱、只能回报派给自己的活；设了令牌时所有 `/api/` 和 `/git/` 请求再带 `Authorization: Bearer <令牌>`。

## 设计取舍和已知限制

- **机器连中心，不是中心连机器。** 只要机器能访问中心（直接、经 VPN 或经 SSH 隧道），就能干活；中心不需要知道机器的地址，也不需要任何中转服务。代价是两边都连不到对方的机器（比如没开 VPN 的笔记本）这段时间只能离线，指令在中心排着。
- **长轮询 30 秒。** 实测有的网络会悄悄掐断空闲约 5 分钟的连接，两头都不知道；30 秒以内很稳。指令要 runner 确认才删，所以就算被掐也只会重发、不会丢。
- **会话不跨机器搬。** 会话和路径、环境绑定，不同 CLI 之间也不通用；交接和转派靠把记录和说明带过去开新会话。
- **ACP 会话每一轮一个进程。** 一轮结束 Agent 就退出，下一轮用会话加载接着干，runner 不用常驻一堆进程；代价是 runner 重启会打断正在跑的那一轮（追问可以接着干）。
- **审批**：派出去的活默认最大权限，一般不会停；真停了（个别工具在最大权限下也会问），Paseo 和 ACP 会话都能在中心统一回答：`fleet answer` 或后台任务里的按钮。
- **ACP 会话记录不会自动清理**，在 `~/fleet/runner/acp/` 里越攒越多，需要时手动删。
- 中心是单点、单进程，数据都是文件，适合几台到几十台机器的个人或小团队机群。

## 开发和测试

不碰正在用的中心和本机配置，起一套测试的：

```bash
# 测试中心：独立的数据目录和端口
FLEET_HOME=/tmp/fleet-hub FLEET_PORT=16795 python3 registry.py &
# 测试机器：独立的配置和数据目录；--no-service 不装 cron / launchd、不动技能软链
export FLEET_CONFIG=/tmp/fleet-t1/node.json FLEET_DATA=/tmp/fleet-t1/data
./fleet join http://127.0.0.1:16795 --name t1 --agent acp:claude/claude-opus-5 --mode bypassPermissions --no-service
./fleet runner &
./fleet run t1 "只回复 OK" --wait
```

默认 Agent 用 `acp:` 后端，测试就不会在本机正在用的 Paseo 里开会话。在一个 Paseo 会话里起测试中心或 runner 时，环境里会有 `PASEO_WORKSPACE_ID` 等变量，代码会自己剔除，不用管。没有测试框架；改完至少跑一遍派活、追问、叫停，用 ACP 再跑一遍审批（`--mode default` 让它写工作区外的文件）。

## 排障

- `fleet nodes` 里离线（它的 runner 最近 90 秒没来取活）：看那台机器的 `~/fleet/runner.log`；`fleet join`（不带参数）重装重启。
- 派出去一直排队：那台机器的 runner 没连上，指令在中心 `inbox.json` 里等着。
- 中心日志：`journalctl --user -u fleet-registry`。

## License

Apache-2.0
