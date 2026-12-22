# Security policy

This project runs local coding-agent CLIs on behalf of Feishu chat users. Deploy
it as a dedicated, unprivileged Linux user with access only to intended projects.
Agent authentication, tools, network access, and readable files are inherited
from that user. A working directory is not an isolation boundary. Topic members
share agent context; do not mix mutually untrusted users in one topic.

## Authorization

- Only bound chats and messages mentioning the bot are handled, plus owners' private
  chats with the bot when `direct_messages` is set (no mention needed there). Private
  messages from anyone else are ignored, and with no owner known nobody can use them.
  Those runs are owner runs in the `direct_messages` folder, with the same access as
  in a bound chat.
- `folders[].allowed_senders`, when nonempty, restricts all bridge commands and
  requests in that chat. An empty or omitted list allows any sender in the chat.
- Owners (`owners`, legacy `write_senders`) get write execution and profile/model
  administration. When `owners` is omitted, the bridge uses the user logged in to
  `lark-cli` on the host; if that cannot be detected, nobody gets write access.
- `folders[].writers` lists non-owners whose runs in that folder's chat get write
  execution like an owner's (with approvals on, an owner answers their prompts).
  It applies only in that chat and grants no owner commands (profile/model
  switching, `/new`, `/sessions`, `/follow`, `/ok`). Writers are always admitted,
  also when `allowed_senders` is set.
- Everyone else admitted by the chat allowlist gets read-only execution. Their Claude runs may
  still change the attachments of their topic (see "Attachments and buttons").
- A read-only member's run can ask the owners for write access: its answer ends with a plan, which the bridge posts as
  a card. An owner's 允许 starts one run with that owner's access, in the topic's session. The card shows the plan
  whole and as plain text, and the run is told to do only that, but this is an instruction to the agent, not a
  technical limit: the session also holds everything members wrote, and they may have changed the topic's attachments
  since. Allow it only when you would send the same request yourself. Each request can be answered once, within 7 days.
- `/stop` is allowed for owners and for the sender of the running task. `/ok` and
  `/no` are owner-only. Retrying a pending request requires its original sender and
  uses their current permissions. A retry is a new execution and can repeat partial
  side effects.
- A request that quotes a message passes that message's text and files to the agent, whoever in the chat wrote it,
  so an owner's writable run can read text from people who may not use the bot. It is labelled with its sender and
  every line is prefixed with `> `, which marks it as quoted but does not stop prompt injection: read a message
  before quoting it to the bot.
- With `auto_bind`, a group the bot is added to is bound only when an owner added the
  bot or @-mentions it there. When anyone else adds it, nothing runs until an owner
  presses 开通 on a private card; meanwhile members' @ get at most a waiting notice.
  A new group's members run read-only in a new, empty folder, plus what
  `auto_bind.folder` grants (its options go into the group's folders[] entry
  verbatim, so `writers` or `member_docs` there apply to every such group). 开通,
  忽略 and the group card's buttons (owners only / all members / unbind) are
  owner-only. These actions rewrite the config file. Removing the bot unbinds the
  group; its folder stays on disk.

## Execution modes

- Claude Code read-only runs keep only Read, Grep, Glob, WebFetch and WebSearch,
  confine file tools to the bound folder (`--restricted`), ignore user MCP servers
  and user/project settings files, and deny Bash and editing tools explicitly. This
  is enforced by the CLI's permission system, not by an OS sandbox: anything inside
  the folder can be read and posted to the topic by any admitted user.
- With `folders[].member_docs`, those read-only Claude runs also get a local MCP server
  (`feishu_bridge.mcp_docs`) with two Feishu document tools, configured by the bridge
  with the sender's open_id (the agent cannot change it). Both call lark-cli as the
  bot, never as the logged-in user. `read_doc` reads anything the bot can read
  (documents shared with the bot or with the whole tenant), so members can read an
  owner's documents that the bot can see. `update_doc` resolves the target to a
  docx and its owner first: the sender's own document is edited; a bridge owner's
  document only after an owner approves it in the topic through the approval
  broker (denied when the broker is not running); anything else, including
  documents owned by the bot or by other members, is refused. Arguments are passed
  as single `--flag=value` items, edits are never retried, and any lookup failure
  refuses the edit.
- Codex and Cursor read-only runs rely on their bubblewrap sandbox. With
  `disable_agent_sandbox` true (or `auto` on a host where bwrap cannot create a
  network namespace), read-only requests to these agents are refused; the bridge
  never silently falls back to unsandboxed read-only execution.
- Owner runs are unrestricted: Claude uses `bypassPermissions`, Codex uses
  `workspace-write` with approvals disabled (or the bypass flag without a sandbox),
  Cursor uses `--force`. Prompts are not a security boundary.
- With approvals enabled, owners' Claude runs route permission prompts through a
  local MCP server to the topic. Requests travel over a unix socket (mode 0600)
  with a per-run random token; unanswered requests are denied after 10 minutes
  (shorter when `idle_timeout_seconds` is shorter), and any broker failure denies
  the request. Only owners can answer. If the approval service cannot start,
  owners' Claude runs in approval-enabled folders fall back to read-only, never to
  unrestricted execution. Agent output cannot @-mention anyone: mention tags in it
  are neutralised before posting.

## Attachments and buttons

- Images and files sent in a topic are downloaded as the bot into `<db>.attachments/`
  (directories 0700, sanitised names, size limits) and kept for 7 days. A run can
  read only its own topic's attachments plus its outbox if it has one; read-only
  Claude runs stay confined to the repository and those directories.
- In a topic that has attachments, a member's Claude run may change that topic's attachment
  directory and its own outbox. The directory is the unit: any member can change files
  someone else sent to the same topic, owners included, so an owner should not have the
  agent run a script from there that members could have edited. The files are the bridge's
  copies; the originals in Feishu do not change. Runs that are read-only because the
  approval service is down do not get this.
  - Edit and Write are pre-approved by path rules for those directories; `dontAsk` denies them
    elsewhere, the bound folder included.
  - Commands go through `feishu_bridge.confine` (Landlock and seccomp, inherited by every child
    process). They run as the bridge's user but can open only system directories (read-only) and
    those two directories, and have no sockets, network, `/proc`, links, or access to other
    processes. chmod, chown and setting times are reported as done without effect, because
    Landlock does not cover them. Existence and metadata of other paths can still be probed
    (`stat`). A command ends after at most 10 minutes, with everything it started, or when
    less than 5 GB of disk is free. Hosts without Landlock ABI 6 (Linux 6.12) or x86-64 get no
    commands; nothing falls back to unconfined execution.
  - Before every run in the topic, hidden names (`.claude/`, `.git/`) and agent instruction
    files in the directory are renamed, so a member cannot leave instructions, settings or git
    hooks for an owner's later run.
- Any admitted member can send up to 1 GB per attachment and 2 GB per message. Zips are
  unpacked next to the download (at most 5000 files and 2 GB; links are left out, paths
  cannot leave the directory, `.claude/` and agent instruction files are renamed). Nothing
  from an attachment is executed by the bridge.
- Owner runs, and members' runs that may change attachments, get an outbox. Files the agent
  puts there are posted to the topic after the answer; anything placed there is visible to every member of the group.
- Card buttons carry no authority of their own: each click is checked against the
  clicking user's open_id with the same rules as the text commands (approve/deny:
  and members' write requests: owners; stop: owners or the task's sender; retry: the original sender).
- With the "receive all group messages" scope, Feishu delivers every message of every
  group the bot is in; the bridge acts only on replies inside topics it already
  handles in bound chats, and still ignores messages that mention only other people.

## Stored data

SQLite contains message identifiers, pending prompts, session mappings, errors,
handoff summaries, and members' write requests with their plans. Approval requests of running tasks are kept in memory
only. Agent CLIs also keep their own session histories. Keep
configuration, databases, backups, credentials, and service logs out of Git.
Raw CLI errors may appear in chat replies; use only trusted chats and avoid
putting secrets in command arguments or prompts. Protect the service user's home.

## Reporting a vulnerability

Do not open public issues containing credentials, private prompts, or exploit
instructions. Use the repository host's private vulnerability reporting feature
when enabled. Maintainers should enable it before the first public release.
There is no guaranteed response SLA during the preview stage.

## Local session takeover and experimental Codex mirroring

`/sessions`, `/follow` and `/bind` require an owner. Following a Claude session posts
every later human prompt and final reply of that session to the topic, visible to all
members; tool output, thinking and injected content are never posted. Topic requests
continue that session with the requester's access level. Only sessions whose recorded
working directory matches the group's folder can be followed.


`/bind` and `/sync` require an owner admitted by the chat allowlist.
Binding exports future completed local turns to all members of the topic, including
users who cannot invoke the bot. Verify audience and transcript sensitivity first.
Only session UUIDs under the configured Codex session directory are accepted;
metadata must match the group working directory. Logs are read, never edited.
The watcher skips history and bridge-originated turns; it does not forward tools
or reasoning. Treat the local service user and all processes able to write its
rollouts as trusted. File paths, metadata and origin markers are not defenses
against a malicious process running as the same user.

A log-based busy check cannot lock the desktop client. Do not submit tasks from
both clients concurrently. The feature continues session history using the CLI;
it does not guarantee immediate live display or inject messages into an open GUI.
