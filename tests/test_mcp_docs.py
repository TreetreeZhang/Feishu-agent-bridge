"""Feishu document tools for members: the write policy, lark-cli arguments, and the MCP plumbing."""

import io
import json
import subprocess
import sys
import unittest
from unittest import mock

from feishu_bridge.mcp_docs import (
    LARK_CLI_ENV,
    OWNERS_ENV,
    REQUESTER_ENV,
    DocError,
    DocsServer,
    DocTools,
    claude_docs_args,
    lark_call,
)
from feishu_bridge.mcp_permission import SOCKET_ENV, TOKEN_ENV
from feishu_bridge.runners.base import ApprovalChannel, DocAccess
from feishu_bridge.runners.claude import readonly_args

DOC_URL = "https://example.feishu.cn/wiki/WikiNodeToken123"


class FakeLark:
    """Answers lark-cli calls by subcommand and records them (args, stdin)."""

    def __init__(self, owner: str = "ou_member", doc_type: str = "docx") -> None:
        self.owner = owner
        self.doc_type = doc_type
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args, *, stdin=None):
        self.calls.append((list(args), stdin))
        if args[:2] == ["drive", "+inspect"]:
            return {"token": "DocxToken12345", "type": self.doc_type, "title": "实验记录", "url": "https://x/docx/D"}
        if args[:3] == ["drive", "metas", "batch_query"]:
            return {"metas": [{"doc_token": "DocxToken12345", "owner_id": self.owner, "title": "实验记录"}]}
        if args[:2] == ["docs", "+fetch"]:
            return {"document": {"content": "# 标题"}}
        if args[:2] == ["docs", "+update"]:
            return {"revision_id": 7}
        raise AssertionError(f"unexpected lark call {args}")

    def commands(self) -> list[str]:
        return [" ".join(args[:2]) for args, _ in self.calls]


def tools(lark: FakeLark, answer=None, *, broker: bool = True):
    asked = []

    def ask(summary, tool_input):
        asked.append((summary, tool_input))
        return answer or {"behavior": "deny", "message": "主人拒绝"}

    return DocTools("ou_member", frozenset({"ou_owner"}), lark, ask if broker else None), asked


class DocToolsTests(unittest.TestCase):
    def test_read_runs_as_bot_with_single_argument_flags(self) -> None:
        lark = FakeLark()
        doc_tools, _ = tools(lark)
        text = doc_tools.read({"doc": DOC_URL, "scope": "keyword", "keyword": "--as=user"})
        self.assertEqual(json.loads(text), {"document": {"content": "# 标题"}})
        args, stdin = lark.calls[0]
        self.assertEqual(
            args,
            [
                "docs",
                "+fetch",
                "--as=bot",
                f"--doc={DOC_URL}",
                "--doc-format=markdown",
                "--scope=keyword",
                "--keyword=--as=user",  # stays the keyword's value, never a flag of its own
            ],
        )
        self.assertIsNone(stdin)

    def test_rejects_bad_arguments_before_calling_lark(self) -> None:
        lark = FakeLark()
        doc_tools, _ = tools(lark)
        for arguments in (
            {"doc": "--as=user"},
            {"doc": ""},
            {"doc": DOC_URL, "scope": "everything"},
            {"doc": DOC_URL, "start_block_id": "a b"},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(DocError):
                doc_tools.read(arguments)
        with self.assertRaises(DocError):
            doc_tools.update({"doc": DOC_URL, "command": "delete_everything"})
        self.assertEqual(lark.calls, [])

    def test_requester_edits_own_document(self) -> None:
        lark = FakeLark(owner="ou_member")
        doc_tools, asked = tools(lark)
        result = json.loads(doc_tools.update({"doc": DOC_URL, "command": "append", "content": "新的一段"}))
        self.assertEqual(result["updated"], "实验记录")
        self.assertEqual(asked, [])
        self.assertEqual(lark.commands(), ["drive +inspect", "drive metas", "docs +update"])
        args, stdin = lark.calls[-1]
        self.assertEqual(
            args,
            [
                "docs",
                "+update",
                "--as=bot",
                "--doc=DocxToken12345",  # the resolved docx, not the wiki link
                "--command=append",
                "--content=-",
                "--doc-format=markdown",
            ],
        )
        self.assertEqual(stdin, "新的一段")
        self.assertIn("--user-id-type=open_id", lark.calls[1][0])

    def test_owner_document_needs_owner_approval(self) -> None:
        lark = FakeLark(owner="ou_owner")
        doc_tools, asked = tools(lark, {"behavior": "allow", "updatedInput": {}})
        doc_tools.update({"doc": DOC_URL, "command": "str_replace", "pattern": "旧", "content": "新"})
        self.assertEqual(asked, [("修改主人的文档《实验记录》（str_replace）", {"链接": "https://x/docx/D"})])
        self.assertEqual(lark.commands()[-1], "docs +update")
        self.assertIn("--pattern=旧", lark.calls[-1][0])

        lark = FakeLark(owner="ou_owner")
        doc_tools, asked = tools(lark)  # the owner says no
        with self.assertRaisesRegex(DocError, "主人拒绝"):
            doc_tools.update({"doc": DOC_URL, "command": "append", "content": "x"})
        self.assertEqual(len(asked), 1)
        self.assertNotIn("docs +update", lark.commands())

    def test_owner_document_refused_without_approval_service(self) -> None:
        lark = FakeLark(owner="ou_owner")
        doc_tools, _ = tools(lark, broker=False)
        with self.assertRaisesRegex(DocError, "审批服务没有开启"):
            doc_tools.update({"doc": DOC_URL, "command": "append", "content": "x"})
        self.assertNotIn("docs +update", lark.commands())

    def test_someone_elses_document_is_refused(self) -> None:
        for owner in ("ou_colleague", "ou_bot", ""):
            with self.subTest(owner=owner):
                lark = FakeLark(owner=owner)
                doc_tools, asked = tools(lark, {"behavior": "allow"})
                with self.assertRaises(DocError):
                    doc_tools.update({"doc": DOC_URL, "command": "overwrite", "content": "x"})
                self.assertEqual(asked, [])
                self.assertNotIn("docs +update", lark.commands())

    def test_only_docx_is_writable(self) -> None:
        lark = FakeLark(doc_type="sheet")
        doc_tools, _ = tools(lark)
        with self.assertRaisesRegex(DocError, "docx"):
            doc_tools.update({"doc": DOC_URL, "command": "append", "content": "x"})
        self.assertEqual(lark.commands(), ["drive +inspect"])

    def test_bare_token_is_inspected_as_docx(self) -> None:
        lark = FakeLark()
        doc_tools, _ = tools(lark)
        doc_tools.update({"doc": "DocxToken12345", "command": "block_delete", "block_id": "doxcnA,doxcnB"})
        self.assertIn("--type=docx", lark.calls[0][0])
        args, stdin = lark.calls[-1]
        self.assertIn("--block-id=doxcnA,doxcnB", args)
        self.assertNotIn("--content=-", args)
        self.assertIsNone(stdin)


class DocsServerTests(unittest.TestCase):
    def serve(self, *messages, lark=None) -> list[dict]:
        doc_tools, _ = tools(lark or FakeLark())
        reader = io.StringIO("".join(json.dumps(message) + "\n" for message in messages))
        writer = io.StringIO()
        server = DocsServer(reader, writer, environ={}, tools=doc_tools)
        server.serve()
        server.join(5)
        return [json.loads(line) for line in writer.getvalue().splitlines()]

    def test_lists_and_calls_tools(self) -> None:
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_doc", "arguments": {"doc": DOC_URL}},
            },
        )
        by_id = {reply["id"]: reply for reply in replies}
        self.assertEqual([tool["name"] for tool in by_id[1]["result"]["tools"]], ["read_doc", "update_doc"])
        self.assertFalse(by_id[2]["result"]["isError"])
        self.assertIn("标题", by_id[2]["result"]["content"][0]["text"])

    def test_refusal_is_a_tool_error_and_unknown_tool_is_rejected(self) -> None:
        replies = self.serve(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "update_doc", "arguments": {"doc": DOC_URL, "command": "append", "content": "x"}},
            },
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "approve", "arguments": {}}},
            lark=FakeLark(owner="ou_colleague"),
        )
        by_id = {reply["id"]: reply for reply in replies}
        self.assertTrue(by_id[3]["result"]["isError"])
        self.assertIn("所有者不是你", by_id[3]["result"]["content"][0]["text"])
        self.assertEqual(by_id[4]["error"]["code"], -32602)


class LarkCallTests(unittest.TestCase):
    def fake_run(self, outcomes):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs.get("input")))
            ok = outcomes.pop(0)
            body = {"ok": True, "data": {"n": len(calls)}} if ok else {"ok": False, "error": {"type": "network"}}
            return subprocess.CompletedProcess(command, 0 if ok else 1, json.dumps(body), "")

        return run, calls

    def test_reads_retry_network_errors_but_edits_do_not(self) -> None:
        run, calls = self.fake_run([False, True])
        with mock.patch("subprocess.run", run):
            data = lark_call("lark-cli", pause=0)(["docs", "+fetch", "--doc=x"])
        self.assertEqual((data, len(calls)), ({"n": 2}, 2))

        run, calls = self.fake_run([False, True])
        with mock.patch("subprocess.run", run), self.assertRaises(DocError):
            lark_call("lark-cli", pause=0)(["docs", "+update", "--doc=x", "--content=-"], stdin="正文")
        self.assertEqual(calls, [(["lark-cli", "docs", "+update", "--doc=x", "--content=-"], "正文")])


class ClaudeDocsArgsTests(unittest.TestCase):
    def test_server_config_carries_identity_and_approval_channel(self) -> None:
        docs = DocAccess("ou_member", ("ou_a", "ou_b"), "/opt/lark-cli")
        args = claude_docs_args(docs, ApprovalChannel("/run/a.sock", "tok"), readonly_args)
        self.assertIn("--restricted", args)
        self.assertEqual(
            args[args.index("--allowedTools") + 1],
            "WebFetch,WebSearch,mcp__feishu_docs__read_doc,mcp__feishu_docs__update_doc",
        )
        self.assertIn("Bash", args[args.index("--disallowedTools") + 1])
        server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["feishu_docs"]
        self.assertEqual(server["command"], sys.executable)
        env = server["env"]
        self.assertEqual(
            (env[REQUESTER_ENV], env[OWNERS_ENV], env[LARK_CLI_ENV], env[SOCKET_ENV], env[TOKEN_ENV]),
            ("ou_member", "ou_a,ou_b", "/opt/lark-cli", "/run/a.sock", "tok"),
        )
        without = json.loads(claude_docs_args(docs, None, readonly_args)[-1])["mcpServers"]["feishu_docs"]["env"]
        self.assertNotIn(SOCKET_ENV, without)


if __name__ == "__main__":
    unittest.main()
