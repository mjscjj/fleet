# fleet：机群总控

几台机器组成一个机群：一台中心登记所有机器、知道怎么连到每台的 Paseo；任何人或任何 Agent 都通过中心把活派给某台机器的默认 Agent，每个活记成中心上的一个 Markdown 文件，可以追问、叫停。执行完全交给 Paseo，这里只补登记、连法和记录。中心还放着一个知识中心：一组所有 Agent 共用的 Markdown 文件（机器、账号、密钥、模型等），任何机器用 `fleet kb` 读写。中心自带一个管理后台（机群总控）。只用 Python 标准库，页面是静态文件、没有构建步骤。

## 组成

| 文件 | 在哪跑 | 作用 |
|---|---|---|
| `registry.py` | 只在中心 | HTTP 服务（6780，IPv4+IPv6）：节点登记与心跳、派活 / 追问 / 叫停接口、任务记录、知识中心、事件流水、后台页面 |
| `console/` | 只在中心 | 后台页面（Preact + htm、marked，都放在 `console/vendor/`），`registry.py` 直接提供 |
| `docs/help.md` | 只在中心 | 后台每个 ⓘ 的说明，一个 `## 名字` 对应一个 ⓘ；改说明只改这里 |
| `fleet` | 每台机器 | 命令行：`join` / `leave` / `nodes` / `run` / `reply` / `stop` / `ls` / `show` / `kb` / `report` |
| `skills/fleet/SKILL.md` | 每台机器 | 告诉 Agent 怎么看机群、怎么派活、收到机群任务怎么交结果；`join` 时软链进 `~/.agents/skills`、`~/.claude/skills`、`~/.codex/skills`、`~/.trae/skills`（存在的才链） |
| `systemd/fleet-registry.service` | 只在中心 | 用户服务 |
| `systemd/fleet-tunnel@.service` | 只在中心 | 给连不到中心的机器开反向 SSH 隧道，让它在自己的 `127.0.0.1:6780` 访问中心 |

## 加入和心跳

每台机器（包括中心自己）`fleet join` 后每 2 分钟上报一次（Linux 用 crontab，Mac 用 launchd）：IP、Paseo 的监听地址和配对链接、可用的 CLI、默认 Agent、在跑几个。IP 会变的机器（WiFi）靠这个保持最新；6 分钟没心跳算离线。

连不到中心、但中心连得到的机器（如公网机器）：中心开一条反向 SSH 隧道 `fleet-tunnel@<ssh 别名>`，那台机器用 `http://127.0.0.1:6780` 加入，之后和别的机器完全一样。

## 中心怎么连到每台的 Paseo

- 中心自己：本机 daemon。
- 对方 Paseo 监听 `0.0.0.0` 且中心连得通：直连 `IP:端口`。连不上时（Mac 的 VPN 地址常在两次心跳之间变）自动改走下面的中转。
- 其他（只监听本机、IP 会变、连不进来的）：用它上报的配对链接走 Paseo 中转，IP 变了也不影响。

## 派活和记录

`fleet run <机器> "任务"` → 中心写 `~/fleet/tasks/<日期>/<编号>-<机器>-<标题>.md`（`queued`）→ 在目标 daemon 上用它的默认 Agent 创建一个 Agent，工作目录默认是对方的 `~/fleet/work`（`running`，记下 Paseo agent id）→ 每 20 秒看一次，结束后把 Agent 最后一条消息写进「结果」（`done` / `failed`；等审批时是 `blocked`）。中心重启后会接着跟进没结束的任务。

活结束（完成、失败、叫停）后，中心把对方 Paseo 里这次的 Agent 归档（工作区里只有它就归档整个工作区）；`~/fleet/work` 这个项目在那台机器没有别的活、没有活着的工作区时删掉，下次派活会自动再建。追问照样能发给已归档的 Agent，它会自己回来，这一轮结束后再归档。要看过程去 Paseo 的归档里找，任务文件里有 `paseo_agent`。

- `fleet run ... --keep`：干完不归档这次新开的会话（默认归档，用户明确要求才用）。
- `fleet run <机器> ... --session <会话 id 或前缀>`：不新开会话，交给对方机器上已经开着的会话（`fleet sessions <机器>` 列出来挑）。中心等那个会话空闲了再发，避免打断它正在跑的一轮；任务照样记录、可追问、可叫停；已有会话不是机群开的，干完一律不归档。任务文件里 `keep: yes` 表示不归档，`handoff: yes` 表示交给了已有会话。
- `fleet reply <编号> "..."`：干完后接着问同一个 Agent。上一轮结果和这次追问移进「往来」，新结果写进「结果」，`rounds` 加一。还在干的活不能追问，先等或者 `fleet stop`。
- `fleet stop <编号>`：停掉对方的 Agent，状态 `stopped`。

一次派给多台（`POST /api/tasks` 的 `to` 是列表）时，每台一个活，用同一个 `batch` 串起来。

任务文件开头是 `id / title / from / to / agent / status / created / started / finished / rounds / cwd / paseo_agent / batch`，正文是「任务」「往来」（有追问才有）「结果」。`from` 是派活机器名，从 Paseo Agent 里派时带上那个 Agent 的短 id。

## 知识中心

中心的 `~/fleet/kb/` 是一组 Markdown 文件，`README.md` 写原则和目录。接口：`GET /api/kb`（文件列表）、`GET /api/kb/<文件>`（原文）、`PUT /api/kb/<文件>`（整篇替换，不存在就新建）；后台「知识中心」页可以看和改（旧的 `/kb` 链接会跳过去）。只能读写 kb 目录里的 `.md`。命令行 `fleet kb [文件] [--ls] [--put]`。内容只在中心，不进本仓库（本仓库是公开的）。

## 后台

中心的 `/`：`http://<中心IP>:6780/`，或 https://jarvisx.bytedance.net/fleet/ （jarvisx 网关 `amz/product-demo/gateway.py` 去掉 `/fleet` 前缀转到 6780，页面里全用相对路径）。

- 总览：要处理的活（等审批、24 小时内失败、跑超过 1 小时）、在干的活、机器表（心跳余量条、最近 10 个活）、最近任务和事件。
- 机器：点开看全部字段；现查对方 Paseo 里的 Agent（`GET /api/nodes/<名>/agents`）、测连通（`POST …/probe`）、复制加入命令、移出机群（`POST …/remove`）。
- 任务：筛选、搜索、按批次看；详情里看结果、往来、原文、现拉的执行过程（`GET /api/tasks/<编号>/logs`）和原始记录；追问、叫停、再派一次。
- 事件：中心的流水，存在 `~/fleet/events.jsonl`（`GET /api/events`），只用来看。
- 知识中心：看和改 `kb/`。

后台没有登录，和 6780 端口一样，能打开就能派活。

## 安装

各机把本仓库 clone 到 `~/.local/fleet`（`git clone https://github.com/mjscjj/fleet.git ~/.local/fleet`），升级就 `git -C ~/.local/fleet pull`；中心升级后还要 `systemctl --user restart fleet-registry`。

中心：

```bash
mkdir -p ~/.config/systemd/user && ln -sf ~/.local/fleet/systemd/fleet-registry.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now fleet-registry
ln -sf ~/.local/fleet/fleet ~/.local/bin/fleet
fleet join http://<中心IP>:6780 --name <名字> --agent <provider>/<model> --mode <权限模式>
```

其他机器：

```bash
ln -sf ~/.local/fleet/fleet ~/.local/bin/fleet
fleet join http://<中心IP>:6780 --name <名字> --agent traecli/gpt-6.2-sol/high --mode bypass_permissions
```

连不到中心的机器：中心先配好免密 SSH 和别名，`ln -sf ~/.local/fleet/systemd/fleet-tunnel@.service ~/.config/systemd/user/ && systemctl --user enable --now fleet-tunnel@<别名>`，那台机器再用 `http://127.0.0.1:6780` join。

`--agent` 的模型名按那台机器 `paseo provider models <provider>` 列出的写（Codex 的模型名可能带机器自己的前缀）。`paseo` 不在常见位置时加 `--paseo <完整路径>`。改默认 Agent 就重新 `fleet join --agent …`；不带参数的 `fleet join` 沿用本机现在的配置，只重装心跳定时器和技能软链（换了代码位置时用）。离开用 `fleet leave`。

## 排障

- `fleet nodes` 里离线：看那台机器的 `~/fleet/report.log`，或手动 `fleet report`。
- 派出去一直 `queued` 或 `failed`：中心日志 `journalctl --user -u fleet-registry`；连法是 relay 时先在中心试 `paseo ls --host '<配对链接>'`。
- 数据都在中心 `~/fleet/`：`nodes.json`（节点表）、`counter`、`tasks/`、`kb/`、`events.jsonl`。
