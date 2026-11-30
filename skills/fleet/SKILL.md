---
name: fleet
description: 机群协作：查看机群里有哪些机器、把活派给别的机器上的 Agent、追问或叫停派出去的活、交接或转派、查看派活记录和结果。当任务需要另一台机器的环境（内网、公网、别人的登录态或仓库），想让别的 Agent 并行干活，或者用户点名让另一台机器去做、提到机群时使用。要找某台机器的连法、账号、密码、密钥、API Key、模型时也读一下。
---

# 机群

几台机器组成一个机群。中心登记每台机器，把每个派出去的活记成一个 Markdown 文件；每台机器上的 fleet runner 主动连中心取活、在本机让 Agent 干、把结果报回来。每台机器有一个默认 Agent（`后端:provider/model`，后端是 `paseo` 或 `acp`），派过去的活默认由它来干。

## 看

- `fleet nodes`：有哪些机器、在不在线、默认 Agent、标签、在跑几个（`--json` 里的 `agents` 是那台机器能用的全部 Agent）
- `fleet ls`（可加 `--to <机器>`、`--status running`）、`fleet show <编号>`：派活记录、来回追问和结果

## 派活

```
fleet run <机器> "任务" [--wait]     # 任务长就写 - 从标准输入读；不加 --wait 派出去就继续干别的
fleet reply <编号> "追问" [--wait]   # 干完后让同一个会话接着干，它记得上下文
fleet stop <编号>                   # 叫停；对方不在线就等它连上再停
fleet run <机器> "任务" --agent acp:claude/claude-opus-5 --mode bypassPermissions   # 换 Agent
fleet show <编号> / fleet answer <编号> <选项>   # 卡在审批上时看选项、替它回答（只对 acp 会话；paseo 会话的审批要去那台机器的 Paseo 里点，告诉用户）
```

对方看不到你的对话和文件。任务（交接也一样）要写到它单独也能干完、知道怎么算做完；路径写对方机器上的，要在某个仓库里干就写明路径或加 `--cwd`。

挑机器看 `fleet nodes` 的标签、知识中心和用户说过的话；对方离线就换一台或告诉用户。不派给自己。

换 Agent 时 `--mode` 要一起写，对方默认的免审批模式不会沿用（各家、各后端写法不同，acp 下 TRAE `bypass_permissions`、Claude `bypassPermissions`、Codex `agent-full-access`、Cursor `force`；paseo 下照对方默认 Agent 的写法）；只写 `--mode` 就是用对方的默认 Agent、换个模式。模型名以那台机器 CLI 列出的为准。

干完默认归档对方新开的 Paseo 会话（追问仍能接上）；用户要留着才加 `--keep`。

**交接给已有会话**：用户点名要交给某个已经开着的会话时，`fleet sessions <机器>` 找到它，再 `fleet run <机器> - --session <会话> < handoff.md`。它在跑就等这一轮结束再发，不打断它。

**换台机器接着干**：`fleet run <机器> "接着要做什么" --from-task <编号>`，原任务的原文、往来和最新结果整个带过去。原来那边还在干就先 `fleet stop`。要拿回本机接着干，`fleet show <编号>` 读结果自己干就行。会话不跨机器搬；代码改动先推到一个分支，交接里写清仓库和分支。

派活一律走 `fleet`，不要直接用 Paseo 工具在别的机器上建 Agent，那样不进记录。

## 知识中心

机器、账号、密码、密钥、API Key、模型这类所有 Agent 都用得到的通用知识，放在中心的一组 Markdown 文件里（全部明文）。`fleet kb` 先看原则和目录，`fleet kb <文件>` 读，`fleet kb <文件> --put < 新内容.md` 整篇替换。

要连机器、找账号或 Key 时先查这里，不要自己去试；发现别的 Agent 也该知道的事，就改对应文件。
