# Feishu Agent Bridge

在飞书（Lark）话题群里 @机器人，把任务派给工作站上的编码 agent：**Claude Code**、**Codex** 或 **Cursor Agent**。
运行过程实时显示在话题里，完成后 @你 推送结果，可以在同一话题里接着指挥。

- 一个仓库对应一个话题群，一个话题对应一个持久 agent session。
- 运行时状态消息实时刷新：已用时长、执行到第几步（命令、读写了哪些文件，连续的同类步骤合并成一行）、agent 最新的输出。
  文字状态消息受飞书每条最多编辑 20 次的限制，刷新间隔会逐渐拉长，约一小时后暂停；开通卡片回调后状态是卡片，不受此限。
- 完成后另发一条新回复并 @发起人，手机端会收到推送。开通卡片回调后，运行中的状态卡片保留下来，变成“✅ 完成”
  加用时、步数，完整过程（agent 的每段说明和每一步操作）折叠在里面，点开查看；回答是紧跟在下面的一张新卡片，不撤回任何消息。
  回答太长（超过约 5800 字）或卡片发送失败时，回答按 Markdown 分段发送。
- 随时可以 `/stop` 中止、`/status` 查看进度、`/use codex` 换 agent、`/model opus` 换模型。
- 模型繁忙或连接中断时自动重试一次；任务没有固定时长上限，只有长时间没有任何输出才会被终止。
- 群主人可以改代码，其他成员只读（只能改话题里的附件）；可选开启审批，让 Claude 执行命令前先在话题里征得同意。
- 可选让其他成员通过机器人读飞书文档、改自己的文档；改主人的文档要主人在话题里批准。

## 快速开始

需要 Linux、Python 3.10+，以及已登录的 [`lark-cli`](https://github.com/larksuite/cli) 和至少一个 agent CLI
（`claude`、`codex` 或 `cursor-agent`）。桥接器复用当前用户的 CLI 登录状态，不保存任何密钥。

```bash
python3 -m pip install .                 # 安装 feishu-bridge 命令
feishu-bridge add ~/projects/my-repo     # 自动建话题群、拉你进群、写好配置
feishu-bridge install-service            # 安装并启动 systemd 用户服务
```

然后在新群里发一个话题：`@机器人 帮我看看测试为什么挂了`。

`add` 会用机器人身份创建私有话题群“Agent · my-repo”，把 `lark-cli` 当前登录的用户拉进群并设为主人。
已经有群时用 `feishu-bridge add ~/projects/my-repo --chat-id oc_xxx`。

**之后接入新项目不用再回终端**：在任意已接入的群（建议留一个群专门做管理）里发
`@机器人 /new ~/projects/other-repo`，或只写项目名 `@机器人 /new other-repo`（在已接入项目的上级目录里找），
机器人会建好话题群、拉你进群、写入配置，新群立即可用，不用重启服务。
服务运行时在终端执行 `feishu-bridge add` 也一样，几秒内自动生效。

飞书应用需要机器人能力，订阅 `im.message.receive_v1`（长连接），并具备群内收发消息、编辑消息、
添加表情的权限。应用权限和发布范围由租户管理员配置。

## 在话题里使用

在话题群里新建话题并 @机器人 描述任务，就会开启一个新 session；在同一话题里继续 @机器人 就是接着聊。
同一话题内的消息按顺序处理，正在运行时发的新消息会被加上“稍等”表情，轮到它时换成“处理中”（加不上表情时改发“已排队”提示）。

- **话题里不用每句都 @**：机器人已经在处理的话题里，直接回复就会交给 agent（需要开通“获取群组中所有消息”权限，见下文）。
  新开话题仍要 @机器人；只 @ 了别人的消息不会被当成给机器人的。
- **按钮**：需要批准的操作会发一张带“允许 / 拒绝”的卡片，运行中的状态卡片上有“⏹ 停止”，失败或中止的结果卡片上有
  “🔁 重试”（需要开通卡片回调，见下文；没开通时照常用 `/ok`、`/stop` 等文字命令）。
  发起人自己停止时不另发消息，状态卡片原地变成“⏹ 已停止”并带“🔁 重试”；别人停止时会另发结果卡片 @发起人。
- **转发**：回答、结果和菜单卡片可以转发给同事（转发的是当时的样子，上面的按钮点不了）。显示运行过程的状态卡片和待批准的
  卡片不能转发：飞书在消息发出时就定了能否转发，它们发出时还在变化，之后的更新改不了。
- **常用功能菜单**：只 @机器人（或 `/menu`、`/help`）会回一张“🧰 常用功能”卡片：📊 状态、⏹ 停止、🔁 重试、
  🔀 切换 agent（每个 profile 一个按钮），以及主人用的 📁 已接入项目、💻 本地会话、💰 花费，下面折叠着全部命令。
  按钮作用于卡片所在的话题，和输入对应命令一样检查权限，结果回复在卡片下面；卡片一直留着，可以反复点。
  重试和已开始会话的切换会先回一条“🔁 重试上一条请求”/“🔀 切换到 …”，运行状态接在它下面。
  没开通卡片回调时，这些指令照常回复文字版命令列表。
- **图片和文件**：截图、日志、PDF 等可以直接发给 agent（和文字一起发时记得 @机器人；单独发图片需要“免 @”生效）。
  先发文件、再**引用（回复）**这条文件消息 @机器人 提问，文件也会一起交给 agent，之后在回答的话题里接着聊还是同一个对话。
  引用文字消息（比如同事发的文档链接）提问也一样，被引用的原文会一起交给 agent。
  单个附件最大 1 GB（一条消息合计 2 GB）；大文件要等下载完才开始处理，300 MB 约一分钟。zip 会自动解压（最多 5000 个文件、
  解压后 2 GB，有密码的不解），所以只读成员也能让 agent 查看里面的内容，还能让 Claude 修改这些附件，改好的文件发回话题。
  agent 生成的图表、报告也会作为图片或文件发回话题（需要开通 `im:resource` 权限）。

| 指令 | 作用 |
| --- | --- |
| `/help` | 列出所有指令（开通卡片回调后连同常用功能按钮一起发） |
| `/menu`（或只 @机器人） | 常用功能按钮卡片，全部命令折叠在下面 |
| `/status` | 当前 agent、模型、session、运行进度，以及在本机终端接着这个 session 的命令 |
| `/stop` | 中止正在运行的任务 |
| `/use <agent或profile>` | 切换 agent，例如 `/use codex`；已有对话时先生成交接摘要再切换 |
| `/model <模型>` | 切换模型，例如 `/model opus`；`/model default` 还原，不带参数查看当前模型 |
| `/retry`（或“重试”） | 重新执行最近一次失败或中断的请求（仅原发送者） |
| `/ok`、`/no [原因]` | 批准或拒绝 agent 的操作请求（开启审批时） |
| `/profiles` | 列出可用的 agent/profile |
| `/sessions` | 列出本项目最近的本地 Claude 会话（仅主人） |
| `/follow <编号或session-id>` | 新开话题跟踪一个本地会话：本地每轮同步过来，话题里可续聊（仅主人） |
| `/bind <session-id>` | 在当前新话题里接管并跟踪本机已有的 Claude 或 Codex 会话 |
| `/new <路径或项目名> [群名]` | 接入新项目：自动建话题群、拉你进群、写配置（仅主人） |
| `/projects` | 列出已接入的项目（仅主人） |
| `/cost [天数]` | 最近几天（默认 7 天）的花费：合计、按项目、按模型、最贵的几次（仅主人） |

指令都要 @机器人。`/help`、`/menu`、`/status`、`/stop`、`/ok`、`/no`、`/new`、`/projects`、`/sessions`、`/follow`、`/cost` 会立即处理，
不会排在正在运行的任务后面。

**回到电脑前继续**：每次回答（以及失败、停止的结果）底部都有一行“本地继续”，给出类似
`cd ~/projects/my-repo && claude --resume <id>` 的命令（`/status` 里也有），在终端执行就能接着同一个 session 工作；反过来，用 `/sessions` + `/follow` 可以把本机会话接到话题里继续，见[在飞书跟踪本地会话](#在飞书跟踪本地会话)。
同一 session 不要两端同时操作。

## 私聊机器人

不想为一件小事建群时，可以直接私聊机器人派任务（查资料、发消息、跑个脚本之类）。在配置里指定一个工作目录即可开启：

```json
{ "direct_messages": { "path": "~/feishu-scratch" } }
```

- **只认主人**：其他人私聊机器人一律不处理，也不回复。
- 不用 @：直接发消息就交给 agent。每条新消息开一个新 session，机器人在这条消息的话题里回复；
  在那个话题里接着回复就是继续同一个 session。
- agent 在 `path` 目录里运行，权限和主人在群里一样（可写；开了审批就照样审批）；指令、按钮、图片和文件也都能用。
- 改了 `direct_messages` 要重启服务；目录要先建好。应用需要 `im:message.p2p_msg:readonly`（读取用户发给机器人的单聊消息），
  `lark-cli event consume im.message.receive_v1 --as bot --dry-run` 显示 `scopes_granted: ok` 即可。

## 拉机器人进群自动接入

配置里加上 `auto_bind`，把机器人拉进群就能用，不用再手改 `folders`：

```json
{ "auto_bind": { "root": "~/bridge-workspaces", "folder": { "member_docs": true } } }
```

- **主人拉的群**：立刻绑定。在 `root` 下按群名建一个新目录（只取群名里的英文和数字，「Calibration & R2S」→
  `calibration-r2s`；没有就用 `group-<群 ID 尾号>`），写进配置的 `folders`，群里发一张“👋 本群已接入”卡片。
  主人在没绑定的群里 @机器人 也一样：立刻绑定，再回答这条消息（机器人进群时 bridge 恰好没在运行也不影响）。
- **别人拉的群**：先不绑定。机器人私聊每位主人一张“🔔 新群等你确认”卡片（谁拉的、是否外部群、将来的目录），
  点“开通”就绑定，点“忽略”就不理会；群里会说明在等主人确认。忽略后成员 @机器人 没有回应，主人之后在群里 @机器人 仍可开通。
- 新群所有成员都可以 @机器人 提问：主人的任务可写，其他人只读（能读、能改他们发来或引用的文件，不能改其他本地文件）。
  `folder` 里的字段原样写进新群的 `folders[]` 条目（如 `member_docs`、`profile`、`allowed_senders`）。
- “👋”卡片上的按钮只对主人有效：“仅主人可用 / 所有成员可用”切换 `allowed_senders`，“解除绑定”移除这条绑定（目录保留）。
- **机器人被移出群**：自动解除绑定，目录和里面的文件保留；以后再拉进来，用回原来的目录和设置。
- 需要在开发者后台订阅两个事件，见[飞书后台需要开通的权限](#飞书后台需要开通的权限)；改了 `auto_bind` 要重启服务。

## 跨群总览：标记和多维表格看板

项目一多，话题散在各个群里。两样东西帮你不用挨个翻群：

**标记：哪些话题在等你。** 配置里加 `"flag_topics": true` 后，你发起的任务完成或失败时，机器人用你的身份把这个话题放进
飞书左侧的「标记」列表（所有群的都在一起，点一下直接进话题）；你在那个话题里再发消息，它就移出。只标你自己发起的任务，
别人发起的、你自己停止的不标。需要给 `lark-cli` 用户授权 `im:feed.flag:write`：

```bash
lark-cli auth login --scope "im:feed.flag:write"
```

没授权时不打标记，`feishu-bridge check` 会提示；授权后十分钟内自动开始，不用重启。

**多维表格看板：全局一览。** 运行一次：

```bash
feishu-bridge dashboard          # 以 lark-cli 用户的身份建多维表格“Agent 看板”，写进配置
```

然后重启服务。之后 bridge 自动把每个话题和每次运行写进去（任务开始、结束后几秒内更新，每十分钟再对一次）：

- **话题**表：一个话题一行：状态（运行中、已完成、失败、已停止、空闲）、项目、最近请求、发起人、agent 和模型、最后活动、
  运行次数、花费、**进入话题**的链接（直接打开那个话题）、本地继续的命令。自带“看板”（按状态分列）和“按项目”视图，
  都按最后活动排序。**优先级**、**备注**、**归档**三列留给你填，bridge 不会改；勾上归档的话题在视图里隐藏。
  在表里删掉的行，这个话题下次有动静时会重新出现，想隐藏就用归档。
- **运行记录**表：每次运行一行：请求、结果、花费、轮数、用时。
- **统计**仪表盘：运行中的话题数、总花费、每天花费、各项目花费、运行结果分布。

多维表格属于 `lark-cli` 登录的用户，可以像普通多维表格一样分享、加视图、加字段（新字段 bridge 不会碰）。
`feishu-bridge dashboard --new` 另建一个并替换配置里的。

## 权限

| 谁 | 能做什么 |
| --- | --- |
| 主人（`owners`，默认是 `lark-cli` 登录的用户） | 改代码、跑命令、切换 agent 和模型 |
| 某个群的可写成员（`folders[].writers`） | 只在这个群里和主人一样改代码、跑命令；切换 agent、模型等主人专用指令仍不能用 |
| 群里其他成员 | 只读：读代码、回答问题；Claude 可以改本话题的附件，不能改其他文件 |
| 私聊机器人的人 | 只有主人会被处理（开启 `direct_messages` 时），其他人的私聊直接忽略 |
| 群里的其他机器人（`folders[].bots`） | 默认忽略。列进 `bots` 后，它 @ 本机器人的消息按群成员处理（`writers` 为 `["*"]` 时可写）；不 @ 的回复不处理，回答里不 @ 它，同一话题每小时最多处理 6 条机器人消息，避免两个机器人互相回复停不下来 |

- Claude 的只读通过工具限制实现：只保留读文件、搜索和查网页，文件访问限定在该仓库目录内，
  不加载用户的 MCP 服务和 Claude 设置文件；不依赖系统沙箱。
- 话题里有附件时，其他成员的 Claude 任务可以修改附件目录（机器人下载的副本，飞书里的原文件不变），不区分附件是谁发的；
  改好的文件和主人的任务一样发回话题。除了编辑工具，还能在这个目录里跑命令（改图、转换、打包等，用系统自带的程序）：
  命令由内核的 Landlock 和 seccomp 限制，读写不到其他文件，也不能联网。需要 x86-64 和 Linux 6.12 以上，
  不满足时只能用编辑工具改文本，`feishu-bridge check` 会提示。
- 其他成员的请求超出只读权限时（比如要改项目文件），agent 先回答能回答的部分，再在话题里发一张 @主人 的“🔐 需要批准”卡片，
  写明谁提的请求、打算做什么。主人点“允许”，任务就在同一个会话里以主人的权限继续，不用重新说一遍；点“不允许”会告诉请求人。
  每次批准只管这一个请求，7 天内有效，不占用话题。没开通卡片回调时，主人在话题里回复“可以改”即可。
- Codex、Cursor 的只读依赖 bubblewrap 沙箱。本机沙箱不可用时（`feishu-bridge check` 会提示），
  其他成员不能使用这两个 agent，主人不受影响。
- 开启审批（`"approvals": true`）后，主人的 Claude 任务在改文件、执行非只读命令等操作前，会在话题里发
  “🔐 需要批准”，主人回复 `@机器人 /ok` 或 `/no [原因]` 即可；`ls`、`git status` 这类只读命令不用批准，
  10 分钟没人答复自动拒绝（`idle_timeout_seconds` 更短时随之缩短）。审批服务启动失败时，主人的 Claude 任务改为只读运行，
  `feishu-bridge check` 会提示原因。Codex、Cursor 不支持审批。
- 群里的人共享同一个话题的 agent 上下文。不要把不互信的人放进同一个群。详见 [安全策略](SECURITY.md)。

## 飞书后台需要开通的权限

基础功能只需要“快速开始”里列出的权限。下面几项是可选的增强，在飞书开发者后台为应用开通后，**创建并发布新版本**才会生效，
除自动接入群外不需要改配置；按钮在开通后 10 分钟内自动可用（或重启服务立即可用）。

| 功能 | 在开发者后台开通 |
| --- | --- |
| 卡片按钮（允许 / 拒绝 / 停止 / 重试、常用功能菜单） | 事件与回调 → 回调配置：选择“使用长连接接收回调”，添加 `card.action.trigger`（卡片回传交互） |
| 话题里不用 @ | 权限管理：`im:message.group_msg`（获取群组中所有消息，需要管理员审批）或 `im:message.group_msg:readonly` |
| agent 把文件发回话题 | 权限管理：`im:resource`（获取与上传图片或文件资源） |
| 拉机器人进群自动接入（`auto_bind`） | 事件与回调 → 事件配置：使用长连接，添加 `im.chat.member.bot.added_v1`（机器人进群）和 `im.chat.member.bot.deleted_v1`（机器人被移出群）；权限管理：`im:chat.members:bot_access` |

开通后可以用 `lark-cli event consume card.action.trigger --as bot --dry-run` 检查卡片回调是否就绪。

## 配置

`add` 生成的配置就是全部必需内容，默认路径 `~/.config/feishu-codex-bridge/config.json`：

```json
{
  "owners": ["ou_xxx"],
  "folders": [
    { "path": "~/projects/my-repo", "chat_id": "oc_xxx" }
  ]
}
```

机器人 open_id、主人、默认 agent、沙箱状态都会自动探测。只有需要改变默认行为时才加下面的可选项：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `owners` | `lark-cli` 登录用户 | 主人 open_id 列表（旧名 `write_senders` 仍可用） |
| `folders[].allowed_senders` | 空（群里所有人） | 只允许这些 open_id 使用该群的机器人 |
| `folders[].writers` | 空 | 在这个群里可以改代码、跑命令的非主人 open_id（自动算进 `allowed_senders`）；开了审批时由主人批准。写 `["*"]` 时群里能用机器人的人都可写（谁能用仍由 `allowed_senders` 决定） |
| `folders[].bots` | 空 | 这个群里会被回答的其他机器人的 open_id；`["*"]` 表示群里所有机器人。只处理 @ 本机器人的消息，每个话题每小时最多 6 条 |
| `folders[].profile` | 空（用 `default_profile`） | 这个群新话题使用的 agent/profile，比如让某个群默认用 Codex；已开始的话题不变，主人仍可 `/use` 切换 |
| `folders[].approvals` / `approvals` | `false` | 主人的 Claude 任务执行操作前先审批 |
| `folders[].member_docs` | `false` | 其他成员的（只读）Claude 任务可以读飞书文档、改自己是所有者的 docx；改主人的文档要主人 `/ok`，别人的文档一律拒绝。都以机器人身份调用，成员要先把自己的文档分享给机器人（可编辑） |
| `default_profile` | 已安装的第一个：claude → codex → cursor | 新话题使用的 agent/profile |
| `agent_profiles` | 内置 `claude`、`codex`、`cursor` | 自定义 profile，见下 |
| `idle_timeout_seconds` | `3600` | agent 多久没有任何输出就终止；`null` 关闭 |
| `agent_timeout_seconds` | `null` | 单次运行总时长上限 |
| `agent_memory_max` | `null`（不单独限制） | 每次运行的内存上限，如 `"60%"`（占本机内存）或 `"36G"`；每次运行在自己的 systemd scope 里，用满时系统只终止这次运行里最占内存的进程（通常是它跑的测试或构建），不会拖垮整台机器或整个服务。只在以 systemd 用户服务运行时生效 |
| `max_concurrent_tasks` | `4` | 不同话题最多同时运行的任务数 |
| `claude_cli` / `codex_cli` / `cursor_cli` / `lark_cli` | 命令名 | CLI 路径；systemd 下找不到时填绝对路径 |
| `disable_agent_sandbox` | `"auto"` | 是否跳过 Codex/Cursor 的 bwrap 沙箱；`auto` 按本机探测结果决定 |
| `bot_open_id` | 自动探测 | 机器人 open_id |
| `direct_messages` | 关闭 | `{"path": "<目录>"}`：主人可以私聊机器人派任务，在这个目录里运行，见[私聊机器人](#私聊机器人) |
| `auto_bind` | 关闭 | `{"root": "<目录>", "folder": {...}}`（或 `true`：目录 `~/bridge-workspaces`）：机器人被拉进群时自动绑定一个新目录，见[拉机器人进群自动接入](#拉机器人进群自动接入) |
| `flag_topics` | `false` | 你发起的任务结束时把话题放进你的飞书「标记」列表，见[跨群总览](#跨群总览标记和多维表格看板) |
| `dashboard` | 无 | 多维表格看板的位置，由 `feishu-bridge dashboard` 写入，不用手填 |

服务运行时改了配置文件里的 `folders`（`feishu-bridge add` 新加的群、手动增删目录、`allowed_senders`、
`writers`、`bots`、`approvals`），几秒内自动生效，不用重启；文件写错时保留原来的绑定，日志里有警告。其他配置项改了要重启服务；
原来所有目录都没开审批、现在第一次打开时，也要重启一次才会启动审批服务。

自定义 profile 用来固定某个 agent 和模型组合，名字与内置 profile 相同时覆盖内置：

```json
{
  "default_profile": "opus",
  "agent_profiles": {
    "opus": { "agent": "claude", "model": "opus" },
    "gpt": { "agent": "codex", "model": "your-codex-model", "model_provider": "custom" }
  }
}
```

`model_provider` 仅 Codex 支持，必须已在 `~/.codex/config.toml` 中定义。

## 命令行

| 命令 | 作用 |
| --- | --- |
| `feishu-bridge add <path> [--chat-id oc_xxx] [--name 群名]` | 绑定仓库，必要时创建话题群 |
| `feishu-bridge install-service [--no-start] [--dry-run]` | 生成并启动 systemd 用户服务，记录当前 PATH |
| `feishu-bridge check`（或 `doctor`） | 逐项检查 CLI、机器人身份、主人、群绑定和沙箱 |
| `feishu-bridge dashboard [--name 名字] [--new]` | 建多维表格看板，汇总所有话题和运行，见[跨群总览](#跨群总览标记和多维表格看板) |
| `feishu-bridge run` | 前台运行 |

`install-service` 生成 `~/.config/systemd/user/feishu-codex-bridge.service`，把当前 shell 的 PATH 写进
服务，解决 nvm 等路径在 systemd 下找不到 CLI 的问题。查看日志：
`journalctl --user -u feishu-codex-bridge.service -f`。需要退出登录后继续运行时，由管理员为该用户启用 linger。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| @机器人 没反应 | `feishu-bridge check`；确认群已绑定、应用已发布、机器人在群里，看服务日志 |
| CLI 找不到或未登录 | 重新执行 `feishu-bridge install-service`，或在配置里填 CLI 绝对路径；以服务用户登录各 CLI |
| 其他成员用 Codex 被拒绝 | 本机 bwrap 沙箱不可用；修复宿主机沙箱，或让他们 `/use claude` |
| 模型不可用或繁忙 | 桥接器已自动重试一次；仍失败就 `/model` 换模型后 `/retry` |
| 任务卡住 | `/stop`；超过 `idle_timeout_seconds` 没有输出会自动终止 |
| 运行“被信号 9 终止”或测试被 Killed | 设了 `agent_memory_max` 时多半是这次运行用满了内存上限；调大上限，或让 agent 少并行 |
| `another bridge instance` | 同一个数据库只能运行一个服务实例，停掉重复的那个 |

## 运行与数据

- agent 在飞书里运行时和你在终端里运行一样，会加载你的全局和项目 `CLAUDE.md`、`AGENTS.md`，
  里面要求每次回复都做的事（例如固定前缀、写工作日志）在飞书任务里也会照做。

- SQLite（默认 `~/.local/state/feishu-codex-bridge/bridge.sqlite3`）保存话题与 session 的映射、
  消息去重、待重试请求和交接摘要。agent 自己的会话记录由各 CLI 保存。
- 服务重启、崩溃或断电打断的任务，会在服务 6 小时内恢复后**自动继续一次**（同一个 session，话题里会提示“▶️ 继续上次被中断的任务”）；
  超时或再次被打断时提示原发送者 `/retry`。自动继续和 `/retry` 都不保证外部副作用只发生一次。
- 不同 agent 不共享上下文；`/use` 通过交接摘要转移上下文，不复制或修改工作目录文件。

## 在飞书跟踪本地会话

在电脑上用 Claude Code 干活，离开工位后想在手机上看进展、接着指挥：

1. 在项目群里 `@机器人 /sessions`，列出这个项目最近的本地 Claude 会话（标题、最近活动时间、是否开着）。
1. `@机器人 /follow 2`（或完整 session id），机器人会在群里新开一个话题“📎 本地会话「标题」”，
   先补上这个会话最近的 10 轮对话。
1. 之后本地每完成一轮，你的提问和 Claude 的最终回复都会同步到这个话题（不含工具输出和中间过程）。
1. 在这个话题里 @机器人 就是接着同一个 session 继续。回到电脑前用 `/status` 给出的 `claude --resume <id>` 重新打开，
   就能看到话题里的对话；一直开着的终端窗口不会自动刷新出这些内容。

注意：

- 两端请轮流使用。本地这一轮还没结束时，话题里的请求会被拒绝，等本地完成后 `/retry`。
  打算在话题里继续时，最好先退出终端里开着的那个会话；之后回到电脑前再 `claude --resume <id>`，
  否则终端里的会话看不到话题里的对话，下一句会从它自己的记录分叉。
- 话题里发起的回合不会再同步回话题；`/follow` 只补最近 10 轮本地对话，更早的请在本地查看。
- 同步内容对群里所有人可见，只跟踪适合这个群看的会话。
- `/sync off` 暂停同步（话题仍可续聊），`/sync on` 从当前位置恢复，`/sync status` 查看状态。
- Codex 会话用 `/bind codex <session-id>` 在新话题里跟踪，行为相同（实验）。

## 开发

见 [贡献指南](CONTRIBUTING.md)、[安全策略](SECURITY.md)、[更新日志](CHANGELOG.md)。本项目采用 [MIT 许可证](LICENSE)。

```text
feishu_bridge/
├── cli.py            # run / check / add / install-service
├── setup.py          # 建群、写配置、生成 systemd 服务
├── config.py         # 配置解析、默认值和自动探测
├── bridge/           # 路由、指令、权限、运行状态（routing / control / topic_commands / runs 等模块）
├── events.py         # 事件监听、快速通道和按话题排队
├── lark.py           # lark-cli 消息封装和实时状态消息
├── approval.py       # 审批请求的收发
├── mcp_permission.py # 供 Claude 调用的审批 MCP 服务
├── store.py          # SQLite
├── sync.py           # 本地 Claude/Codex 会话同步到话题
└── runners/          # claude / codex / cursor 适配
```
