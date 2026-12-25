# Changelog

## Unreleased

### Added

- `folders[].bots`: other bots in the chat (open_ids, or `["*"]` for all) whose messages that @-mention this bot
  are answered like a member's, writable when the folder's `writers` is `["*"]`. A bot's reply without the @ is
  not a request, the answer does not @ the bot back, and a topic takes at most 6 bot messages per rolling hour, so
  two bots cannot keep answering each other.
- Members can ask the owners for more than read-only: when a member's request needs it (e.g. editing project files),
  the agent does what it can and ends its answer with a plan, which the bridge posts in the topic as a 🔐 card that
  @-mentions the owners. 允许 continues in the same session as a run of that owner, told to do only the plan; 不允许
  tells the member. The topic is not blocked meanwhile, a request is answered once and expires after 7 days, and the
  member's later messages are read-only again. While the topic is busy, a clicked card shows ⏳. Without card
  callbacks the request is a message and the owner replies "可以改".
- `auto_bind`: groups the bot is added to bind themselves. When an owner adds the bot, or @-mentions it in a group
  that is not bound (which also covers an addition the bridge missed), the group gets a new folder under
  `auto_bind.root` (default `~/bridge-workspaces`), named after the ASCII words of the group's name, with the
  folders[] options of `auto_bind.folder`. The config file is rewritten and re-read at once, and a 👋 card in the group
  shows the folder and who may ask, with owner-only buttons to switch between owners only and all members, or to
  unbind. When anyone else adds the bot, each owner gets a private 开通/忽略 card and the group is told it waits;
  after 忽略 members' @ stay unanswered, while an owner's @ still binds it. When the bot is removed from a group, the
  binding goes; the folder stays and, with the binding's options, is used again if the group comes back. Needs the
  `im.chat.member.bot.added_v1` and `im.chat.member.bot.deleted_v1` events (long connection) and
  `im:chat.members:bot_access`; `feishu-bridge check` shows whether it is on.
- `feishu-bridge dashboard`: creates a Feishu Base as the lark-cli user and saves it in the config (`dashboard`); a
  running bridge then mirrors every topic and every finished run into it, a few seconds after a run starts or ends
  and every ten minutes. The 话题 table has a row per topic (status, project, latest request, who asked, agent and
  model, last activity, runs, cost, a link that opens the topic, the command that continues it locally) with a kanban
  by status and a view by project; its 优先级, 备注 and 归档 columns are the user's and never written (archived
  topics are hidden in the views). The 运行记录 table has a row per run, and the 统计 dashboard charts them. Only
  rows that changed are written; a row deleted in the Base comes back at its topic's next change. Titles and links
  come from each topic's root message, looked up once. `feishu-bridge check` and the startup log show it.
- `flag_topics`: when a run the lark-cli user started is done or failed, its topic goes into that user's Feishu 标记
  list (a feed flag, as the user), where every flagged topic of every group is one click away; their next message in
  the topic removes it. Needs `im:feed.flag:write` for the lark-cli user; without it flagging pauses for ten minutes
  at a time, so granting the scope needs no restart. `feishu-bridge check` probes the scope.
- `folders[].writers`: open_ids of non-owners whose runs in that folder's chat may write, as an owner's do. Only in
  that chat, and without owner commands (switching agent or model, `/new`, `/sessions`, `/follow`, approving).
  Writers are admitted even when `allowed_senders` lists others; the list reloads without a restart like the rest of
  `folders`.
- `folders[].profile`: the profile new topics in that folder's chat start with, instead of `default_profile`, so one
  group can default to Codex while the rest stay on Claude. Started topics keep theirs and owners can still `/use`;
  `/status` and `/use` show it, and an undefined name is a config error. Reloads without a restart like the rest of
  `folders`.
- `folders[].writers` accepts `["*"]`: everyone the chat admits may write there, as listed writers do; who is admitted
  is still up to `allowed_senders`.
- Member documents: with `"member_docs": true` on a folder, other members' (read-only) Claude runs there also get two
  Feishu document tools, served by a local MCP server the bridge configures (`feishu_bridge.mcp_docs`): `read_doc`
  reads a document as the bot, and `update_doc` edits a docx as the bot only after checking its owner. The
  requester's own documents can be edited; an owner's document needs an owner's `/ok` in the topic (the approval
  request @-mentions the owners); anyone else's document, a non-docx target or an unknown owner is refused. Runs keep
  no Bash or file editing. The approval service now also starts when a folder sets `member_docs`.
- Private chats: with `"direct_messages": {"path": "<folder>"}`, owners can message the bot directly, without an @.
  Each new message starts a session in that folder, answered in the message's thread; replies in the thread continue
  it. Other people's private messages are ignored. Commands, card buttons, attachments and auto-resume work there as
  in topics (private chats the bridge has answered are remembered so their clicks and resumes find the folder).
  `feishu-bridge check` and the startup log show whether it is on. Needs `im:message.p2p_msg:readonly`.
- `/cost [days]` (`/花费`, owners): what the agent runs of the last days (default 7) cost, in total, by project
  (private chats as 私聊) and by agent and model, and the three dearest runs with the start of their request. Every
  run, and every `/use` handover (its summary and the new session together), is now recorded in the `run_stats`
  table with its outcome, cost, turns and timing; runs from before this version are not counted. Runs that failed or
  were stopped, and agents that report no cost, are counted without a cost. The 常用功能 card has a 💰 花费 button.
  Claude reports what its whole session has cost so far (`total_cost_usd` keeps counting across resumes), so a run
  is counted, and shown on its answer card, as the difference to the session's total after its previous run
  (`session_costs` keeps the last total of each session). Rows recorded with the session total are converted at
  startup; a topic's first recorded run whose session had already run before has no cost, since its share is unknown.
- `agent_memory_max` (e.g. `"60%"` or `"36G"`): each agent run gets its own systemd scope with that memory limit (no
  swap), bound to the bridge service. When a run fills it, the kernel kills the hungriest process in that run only,
  usually a test or build the agent started, instead of the machine swapping to a halt or the whole service being
  killed with every other run. Scopes left by an earlier instance (a restart does not reach them) are stopped at
  startup, before interrupted runs resume. Only under a systemd user service; the startup log and
  `feishu-bridge check` show whether it is on, and a run killed by signal 9 mentions the limit.
- 🧰 常用功能 card: a bare @bot, `/menu` (`/菜单`) or `/help` replies with buttons for the topic's common commands
  (📊 状态, ⏹ 停止, 🔁 重试, a 🔀 button per profile, and 📁 已接入项目 / 💻 本地会话 for owners), with the full command
  list folded below (unfolded for `/help`). A click is handled like the text command it stands for, with the same
  checks, and answered under the card, which stays and can be clicked again. 重试, and a switch that hands a started
  session over, first post a short "🔁 重试上一条请求" / "🔀 切换到 …" reply that the run's status card follows. Without
  the `card.action.trigger` callback these commands send the text command list, as `/help` did before.

- Members can have the attachments of their topic changed: in a topic with attachments, other members' (read-only)
  Claude runs may edit, create, move, delete and pack files in that topic's attachment directory, and files left in
  the outbox are posted to the topic as for owners. Everything else stays read-only. Edit and Write are limited by
  path rules; commands (a `run` tool served by `feishu_bridge.mcp_files`) are confined to the same directories by
  Landlock and seccomp (`feishu_bridge.confine`), which need no root and work where bubblewrap does not. They have no
  network and cannot read the project or the home directory. On hosts without Landlock ABI 6 (Linux 6.12) or x86-64
  only Edit and Write are offered. `/status` and `feishu-bridge check` show it.

### Changed

- Attachments may be up to 1 GB each and 2 GB per message (were 50 MB and 100 MB), with 15 minutes to download, and
  zips are unpacked next to the download. A read-only member asking about a 319 MB zip got "未下载": the bridge had
  skipped it, and a read-only agent has no shell to download or unzip it itself.
- Answer, result, decided-approval and 常用功能 cards can be forwarded. Forwarding was off for every card, so recipients
  only saw 不支持查看. A forwarded copy shows the card as it was, with buttons that do not call back. A run's status
  card and a pending approval stay unforwardable: Feishu fixes forwarding when a message is sent, and a later update
  cannot turn it on.
- `/follow` starts the new topic with the local session's latest turns (up to 10, each your prompt and Claude's final
  reply), so the conversation so far is there; the intro says how many. Before, only turns after `/follow` were
  mirrored. `/sync on` still resumes from the current position.

### Fixed

- Quoting a message again retries its attachments when none of them could be downloaded; the empty directory left by
  the failure counted as received. A request none of whose attachments arrived no longer says they were downloaded.
- A request that quotes (replies to) a text message now carries that text. "分析一下这个文档" quoting a colleague's
  message with the link reached the agent without the link, because only the quoted message's files were used. The
  text is added after the request with its sender, every line prefixed with `> ` (same chat only, at most 8000
  characters), and kept for `/retry` and a resumed run. When the quoted message cannot be read the agent is told so
  instead of nothing. Plain follow-ups in a thread repeat nothing.
- A request that quotes (replies to) a message with images or files gets those files too. Feishu sends a file and a
  question about it as two messages, and only the question @-mentions the bot, so the agent never saw the file; it
  now downloads the quoted message's attachments (same chat only, once per conversation), including for read-only
  members. Replies in the thread opened under such a request now continue its conversation instead of starting a
  new one with no context.
- A brief network failure no longer drops a request. Feishu calls that cannot reach Feishu (lark-cli reports a
  `network` error: DNS, TLS handshake timeout, EOF) are retried three times, after 2, 5 and 15 seconds, with the same
  idempotency key, so a reply that did go through is not sent twice. Before, one failed call could end the run, for
  example before the agent even started, and only a "处理失败" notice came back. Other errors are still raised at once.

### Fixed

- A followed local session whose file disappeared was retried every 2 seconds forever, logging a traceback each
  time. Failing links now back off (up to 5 minutes) and log now and then; a session file found elsewhere is followed
  from its end; one that stays missing, or a link that no longer validates, is switched off after 3 tries with one
  notice in the topic (`/sync on` re-enables it).

## 0.5.0

### Added

- Every answer, failure and stop notice ends with a small "本地继续" line: the terminal command that continues the
  topic's session (`cd <folder> && claude --resume <id>`, or the Codex/Cursor equivalent), also at the end of long
  answers sent as Markdown. Left out before the session exists and when a restart will continue the run itself.
- Folder bindings reload while the service runs: groups added by `feishu-bridge add` and hand edits to `folders`
  (new or removed folders, `allowed_senders`, `approvals`) take effect within seconds, without a restart. An invalid
  file keeps the current bindings and logs a warning; other settings still need a restart.

### Changed

- Card mode keeps the run's whole process (each narration and every step, in order) on the status card: when the run
  ends it becomes "✅ 完成" (or ❌/⏹) with the totals and a folded "完整过程" section. The answer follows as a new
  card without a header that mentions the requester; nothing is recalled. Answers over ~5800 characters, or a card
  Feishu refuses, go out as Markdown replies instead.
- Stopping your own run sends nothing new: the status card turns into "⏹ 已停止" with 🔁 重试. A stop by someone else
  still notifies the requester. A typed `/stop` gets an OK reaction instead of "正在停止…" when the status is a card.
- Consecutive steps of one kind share a row on the status message ("读取 ×5: a.py, b.py, c.py 等 5 个"); the
  "前 N 步已省略" line is gone (the header keeps the total).
- Messages queued behind a running task get a "稍等" (OneSecond) reaction instead of a "已排队" reply; the reply is the
  fallback when reactions fail.

## 0.4.0

### Added

- Images and files: attachments sent in a topic (images, files, audio/video, images inside rich text) are downloaded
  and handed to the agent, also for read-only Claude runs; files an owner's agent puts in its outbox are posted back
  as image/file replies after the answer (needs the `im:resource` scope). `/retry` and auto-resume reuse the files.
- Interrupted runs continue automatically: a run cut off by a redeploy, crash, reboot or power loss resumes once in the
  same session after the bridge is back (within 6 hours), under a "▶️ 继续上次被中断的任务" notice.
- Card buttons: approval requests get 允许/拒绝, the live status message becomes a card with ⏹ 停止 (card updates are
  not limited to 20 edits, so live progress no longer pauses after an hour), failed or stopped results get 🔁 重试.
  Needs the `card.action.trigger` callback; until then everything falls back to Markdown and text commands.
- No @ needed inside topics the bridge already works in (needs the receive-all-group-messages scope); new topics still
  need @bot, and messages that mention only other people are ignored.

### Changed

- `feishu_bridge/bridge.py` is now the `feishu_bridge.bridge` package (routing, control, topic commands, runs,
  approvals, profiles, prompts, buttons, resume).
- Approval requests can be resolved by id (card buttons) as well as oldest-first (`/ok`, `/no`).

## 0.3.0

Renamed the distribution to `feishu-agent-bridge`; the `feishu-bridge` command, module, config path and
service name are unchanged.

### Added

- Claude Code agent (`claude -p --output-format stream-json`): session resume, model selection, cost and
  turn reporting. Read-only access is enforced with tool restrictions and needs no OS sandbox.
- Built-in `claude`, `codex` and `cursor` profiles; the default is the first installed CLI.
- Live status message: elapsed time, recent tool steps (commands, files read/changed) and the latest agent text.
- Final answers arrive as a new Markdown reply that mentions the requester, so Feishu sends a notification.
- `/stop`, `/status`, `/help`, `/use`, `/ok`, `/no`; control commands bypass the per-topic queue.
  Messages queued behind a running task get a "queued" notice.
- Optional approvals: owners' Claude runs ask in the topic before permission-requiring actions.
- `/bind` for existing local Claude sessions (takeover without mirroring); `/status` prints the local resume command.
- Follow local Claude Code sessions in Feishu: `/sessions` lists recent interactive sessions of the group's folder
  (title, last activity, live state); `/follow <n|id>` opens a topic that mirrors each completed local turn
  (prompt + final reply) and continues the same session from Feishu. `/bind claude` now mirrors too.
- `/new <path|name> [group name]` in any connected group (owners): creates a topic group for another folder,
  invites the requester, saves it to the config and starts routing it without a restart; `/projects` lists folders.
- `feishu-bridge add` (creates the topic group and writes config), `install-service` (captures PATH),
  `doctor` alias for `check` with a readable checklist.

### Changed

- A complete config is now just `folders`; bot open_id, owners (`lark-cli` user), default profile and
  sandbox availability are detected. `write_senders` is now `owners` (old key still accepted).
- No wall-clock limit by default; `idle_timeout_seconds` (3600) stops runs that stop producing output.
- Model capacity, rate limits and dropped streams trigger one automatic retry.
- Agent stderr noise is filtered from error messages.
- `/model` and `/use` work before the first request of a topic.

### Fixed

- The event consumer restarts immediately after its periodic timeout instead of waiting up to 60 s
  (the bot was deaf about 5% of the time).
- A missing `lark-cli` no longer crashes the service; it logs an actionable error and retries.
- The leading bot mention is no longer sent to the agent as part of the prompt.

### Previously unreleased

- Add experimental `/bind <profile> <session_id>` and `/sync on|off|status` for local
  Codex sessions: mirror future completed turns to a topic and resume the same
  session from topic requests, with persisted cursors, origin filtering, directory
  checks, and best-effort busy detection. No desktop injection or Cursor watcher.

- Enforce per-chat sender allowlists and original-sender-only retries.
- Reject read-only agent execution when the internal sandbox is disabled.
- Renew processing leases and reclaim idle topic locks.
- Bound event and stdout queues, cancel agents during shutdown, and stop idle
  event consumers without waiting for their normal subscription timeout.
- Prevent two CLI service instances from sharing one database.
- Parse slash commands only at message start after a mention prefix.
- Validate sandbox booleans, timeout/restart values, queue size, and duplicate chats.
- Provide safer public configuration, CI, security and contribution documentation.

## 0.2.0

- Split the bridge into configuration, storage, messaging, orchestration, and runners.
- Add Codex and Cursor Agent profiles, model selection, and session handoff.
