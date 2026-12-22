"""Stdio MCP server: Feishu document tools for non-owners' read-only Claude runs.

A non-owner's Claude run has no Bash, so it cannot reach lark-cli. With `folders[].member_docs` the bridge
adds this server, configured by the bridge (the agent cannot change it), with two tools:

- read_doc: fetch a document as the bot;
- update_doc: edit a docx as the bot, only after checking who owns it:
  the requester's own document -> allowed; a bridge owner's document -> allowed only after an owner
  approves it in the topic (through the approval broker, like `/ok`); anyone else's -> refused.

Everything fails closed: an unknown owner, a non-docx target, or an unreachable broker refuses the write.
The bot can read whatever has been shared with it (or with the whole tenant), so reads are not limited.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from feishu_bridge.mcp_permission import SOCKET_ENV, TOKEN_ENV, PermissionServer, ask_broker

if TYPE_CHECKING:
    from feishu_bridge.runners.base import ApprovalChannel, DocAccess

REQUESTER_ENV = "FEISHU_BRIDGE_DOCS_REQUESTER"
OWNERS_ENV = "FEISHU_BRIDGE_DOCS_OWNERS"
LARK_CLI_ENV = "FEISHU_BRIDGE_LARK_CLI"

UPDATE_COMMANDS = (
    "str_replace",
    "block_delete",
    "block_insert_after",
    "block_copy_insert_after",
    "block_replace",
    "block_move_after",
    "overwrite",
    "append",
)
READ_SCOPES = ("full", "outline", "range", "keyword", "section")
DOC_FORMATS = ("markdown", "xml")
# A document URL, or a bare token (letters and digits). Passed as `--flag=value`, so it can never become a flag.
_DOC_PATTERN = re.compile(r"^(https?://[^\s]+|[A-Za-z0-9]{10,64})$")
_BLOCK_IDS_PATTERN = re.compile(r"^-?[A-Za-z0-9_,-]{1,2000}$")

SHARE_HINT = "如果是权限不足：请文档所有者在文档右上角「分享」里把应用「Feishu CLI」加为可编辑协作者。"


class DocError(RuntimeError):
    """A refusal or failure, reported to the agent as a tool error."""


@dataclass(frozen=True)
class DocInfo:
    token: str
    doc_type: str
    title: str
    url: str
    owner_id: str


LarkCall = Callable[..., dict[str, Any]]  # (args, *, stdin=None) -> data
AskOwner = Callable[[str, dict[str, Any]], dict[str, Any]]  # (summary, input) -> {"behavior": ...}


def claude_docs_args(docs: DocAccess, approval: ApprovalChannel | None, readonly_args: Callable[..., list[str]]):
    """`claude -p` permission arguments for a read-only run that also gets this server's tools."""
    from feishu_bridge.runners.base import DOCS_MCP_SERVER, DOCS_MODULE, DOCS_READ_TOOL, DOCS_UPDATE_TOOL

    package_root = str(Path(__file__).resolve().parent.parent)
    # Same bootstrap as the approval server: never import from the agent's workspace.
    bootstrap = (
        "import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
        f"sys.path.insert(0, {package_root!r}); from {DOCS_MODULE} import main; main()"
    )
    env = {
        REQUESTER_ENV: docs.requester,
        OWNERS_ENV: ",".join(docs.owners),
        LARK_CLI_ENV: docs.lark_cli,
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    if approval is not None:
        env[SOCKET_ENV] = approval.socket_path
        env[TOKEN_ENV] = approval.token
    config = {
        "mcpServers": {
            DOCS_MCP_SERVER: {"type": "stdio", "command": sys.executable, "args": ["-c", bootstrap], "env": env}
        }
    }
    tools = tuple(f"mcp__{DOCS_MCP_SERVER}__{tool}" for tool in (DOCS_READ_TOOL, DOCS_UPDATE_TOOL))
    return readonly_args(allowed=tools, mcp_config=json.dumps(config, ensure_ascii=False))


def _text(value: Any, name: str, *, required: bool = False) -> str:
    if value is None or value == "":
        if required:
            raise DocError(f"缺少参数 {name}")
        return ""
    if not isinstance(value, str):
        raise DocError(f"参数 {name} 必须是字符串")
    return value


def _choice(value: Any, name: str, choices: tuple[str, ...], default: str) -> str:
    value = _text(value, name) or default
    if value not in choices:
        raise DocError(f"参数 {name} 只能是 {'/'.join(choices)}")
    return value


def _doc_ref(value: Any) -> str:
    doc = _text(value, "doc", required=True).strip()
    if not _DOC_PATTERN.match(doc):
        raise DocError("doc 必须是飞书文档链接或文档 token")
    return doc


def _block_ids(value: Any, name: str) -> str:
    value = _text(value, name).strip()
    if value and not _BLOCK_IDS_PATTERN.match(value):
        raise DocError(f"参数 {name} 格式不对")
    return value


class DocTools:
    """The policy and the lark-cli calls behind read_doc / update_doc (no MCP here, so it can be tested)."""

    def __init__(self, requester: str, owners: frozenset[str], lark: LarkCall, ask_owner: AskOwner | None) -> None:
        self.requester = requester
        self.owners = owners
        self.lark = lark
        self.ask_owner = ask_owner

    def read(self, arguments: dict[str, Any]) -> str:
        doc = _doc_ref(arguments.get("doc"))
        args = [
            "docs",
            "+fetch",
            "--as=bot",
            f"--doc={doc}",
            f"--doc-format={_choice(arguments.get('doc_format'), 'doc_format', DOC_FORMATS, 'markdown')}",
            f"--scope={_choice(arguments.get('scope'), 'scope', READ_SCOPES, 'full')}",
        ]
        keyword = _text(arguments.get("keyword"), "keyword")
        if keyword:
            args.append(f"--keyword={keyword}")
        for name, flag in (("start_block_id", "--start-block-id"), ("end_block_id", "--end-block-id")):
            value = _block_ids(arguments.get(name), name)
            if value:
                args.append(f"{flag}={value}")
        data = self.lark(args)
        return json.dumps(data, ensure_ascii=False)

    def resolve(self, doc: str) -> DocInfo:
        """Canonical docx token (wiki links unwrapped), title and owner, as the bot sees them."""
        inspect_args = ["drive", "+inspect", "--as=bot", f"--url={doc}"]
        if not doc.startswith(("http://", "https://")):
            inspect_args.append("--type=docx")
        info = self.lark(inspect_args)
        token, doc_type = str(info.get("token") or ""), str(info.get("type") or "")
        if not token or not doc_type:
            raise DocError("无法识别这个文档链接")
        if doc_type != "docx":
            raise DocError(f"只能修改飞书云文档（docx），这个链接是 {doc_type}")
        body = {"request_docs": [{"doc_token": token, "doc_type": "docx"}], "with_url": False}
        metas = self.lark(
            ["drive", "metas", "batch_query", "--as=bot", "--user-id-type=open_id", f"--data={json.dumps(body)}"]
        ).get("metas")
        meta = metas[0] if isinstance(metas, list) and metas and isinstance(metas[0], dict) else {}
        owner_id = str(meta.get("owner_id") or "")
        if not owner_id:
            raise DocError("查不到这个文档的所有者，不能修改")
        title = str(info.get("title") or meta.get("title") or token)
        return DocInfo(token, doc_type, title, str(info.get("url") or ""), owner_id)

    def check_write(self, info: DocInfo, command: str) -> None:
        """Raise DocError unless the requester may edit `info` now."""
        if self.requester and info.owner_id == self.requester:
            return
        if info.owner_id in self.owners:
            if self.ask_owner is None:
                raise DocError(f"《{info.title}》是主人的文档，修改需要主人批准，但审批服务没有开启，已拒绝")
            answer = self.ask_owner(f"修改主人的文档《{info.title}》（{command}）", {"链接": info.url or info.token})
            if answer.get("behavior") != "allow":
                raise DocError(str(answer.get("message") or "主人没有批准修改这篇文档"))
            return
        raise DocError(f"只能修改你自己是所有者的文档；《{info.title}》的所有者不是你")

    def update(self, arguments: dict[str, Any]) -> str:
        doc = _doc_ref(arguments.get("doc"))
        command = _choice(arguments.get("command"), "command", UPDATE_COMMANDS, "")
        content = _text(arguments.get("content"), "content")
        args_tail: list[str] = [f"--command={command}"]
        if content or command in {"overwrite", "append", "block_insert_after", "block_replace", "str_replace"}:
            doc_format = _choice(arguments.get("doc_format"), "doc_format", DOC_FORMATS, "markdown")
            args_tail += ["--content=-", f"--doc-format={doc_format}"]
        pattern = _text(arguments.get("pattern"), "pattern")
        if pattern:
            args_tail.append(f"--pattern={pattern}")
        for name, flag in (
            ("block_id", "--block-id"),
            ("start_block_id", "--start-block-id"),
            ("end_block_id", "--end-block-id"),
            ("src_block_ids", "--src-block-ids"),
        ):
            value = _block_ids(arguments.get(name), name)
            if value:
                args_tail.append(f"{flag}={value}")
        info = self.resolve(doc)
        self.check_write(info, command)
        stdin = content if "--content=-" in args_tail else None
        data = self.lark(["docs", "+update", "--as=bot", f"--doc={info.token}", *args_tail], stdin=stdin)
        return json.dumps({"updated": info.title, "url": info.url, "result": data}, ensure_ascii=False)


def lark_call(cli: str, *, attempts: int = 3, pause: float = 1.0) -> LarkCall:
    """Run lark-cli; reads that fail to reach Feishu are tried again, an edit never (it may have landed)."""
    from feishu_bridge.lark import LarkError, _call

    def call(args: list[str], *, stdin: str | None = None) -> dict[str, Any]:
        run = functools.partial(subprocess.run, input=stdin) if stdin is not None else subprocess.run
        tries = 1 if args[:2] == ["docs", "+update"] else attempts
        for attempt in range(1, tries + 1):
            try:
                return _call(cli, args, run=run, timeout=120)
            except LarkError as exc:
                if exc.kind == "network" and attempt < tries:
                    time.sleep(pause * attempt)
                    continue
                hint = "" if exc.kind == "network" else f"。{SHARE_HINT}"
                raise DocError(f"{exc}{hint}") from None
        raise AssertionError("unreachable")

    return call


class DocsServer(PermissionServer):
    """read_doc / update_doc over the MCP stdio transport (reuses the approval server's JSON-RPC plumbing)."""

    def __init__(
        self,
        reader: TextIO,
        writer: TextIO,
        environ: dict[str, str] | None = None,
        tools: DocTools | None = None,
    ) -> None:
        from feishu_bridge.runners.base import DOCS_MCP_SERVER, DOCS_READ_TOOL, DOCS_UPDATE_TOOL

        environ = dict(os.environ if environ is None else environ)
        super().__init__(reader, writer, environ)
        self.server_name = DOCS_MCP_SERVER
        self.read_tool, self.update_tool = DOCS_READ_TOOL, DOCS_UPDATE_TOOL
        if tools is None:
            owners = frozenset(item for item in environ.get(OWNERS_ENV, "").split(",") if item)
            ask = None
            if self.socket_path and self.token:
                ask = functools.partial(ask_broker, self.socket_path, self.token)
            tools = DocTools(
                environ.get(REQUESTER_ENV, ""), owners, lark_call(environ.get(LARK_CLI_ENV) or "lark-cli"), ask
            )
        self.tools = tools

    def tool_definitions(self) -> list[dict[str, Any]]:
        doc = {"type": "string", "description": "飞书文档链接（docx 或 wiki）或 docx token"}
        fmt = {"type": "string", "enum": list(DOC_FORMATS), "description": "默认 markdown"}
        return [
            {
                "name": self.read_tool,
                "description": "以机器人身份读取一篇飞书文档（机器人能看到的文档都能读）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "doc": doc,
                        "scope": {"type": "string", "enum": list(READ_SCOPES), "description": "默认 full"},
                        "keyword": {"type": "string", "description": "scope=keyword 时的关键词"},
                        "start_block_id": {"type": "string"},
                        "end_block_id": {"type": "string"},
                        "doc_format": fmt,
                    },
                    "required": ["doc"],
                },
            },
            {
                "name": self.update_tool,
                "description": (
                    "以机器人身份修改一篇飞书云文档（docx）。只能修改请求人自己是所有者的文档；"
                    "主人的文档要主人在话题里批准；其他人的文档会被拒绝。需要块 ID 时先用 read_doc 并传 "
                    "doc_format=xml 查看。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "doc": doc,
                        "command": {"type": "string", "enum": list(UPDATE_COMMANDS)},
                        "content": {"type": "string", "description": "写入的内容；格式由 doc_format 决定"},
                        "doc_format": fmt,
                        "pattern": {"type": "string", "description": "str_replace 要替换的原文"},
                        "block_id": {"type": "string"},
                        "start_block_id": {"type": "string"},
                        "end_block_id": {"type": "string"},
                        "src_block_ids": {"type": "string"},
                    },
                    "required": ["doc", "command"],
                },
            },
        ]

    def call_tool(self, request_id: Any, name: str, arguments: dict[str, Any]) -> None:
        handler = self.tools.read if name == self.read_tool else self.tools.update
        try:
            text, is_error = handler(arguments), False
        except DocError as exc:
            text, is_error = str(exc), True
        except Exception as exc:  # noqa: BLE001 - report, never crash the server
            text, is_error = f"文档工具出错：{exc}", True
        self._result(request_id, {"content": [{"type": "text", "text": text}], "isError": is_error})


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    DocsServer(sys.stdin, sys.stdout).serve()


if __name__ == "__main__":
    main()
