# Contributing

The current deployment target is Linux with Python 3.10 or newer. You can run the
unit and subprocess tests without Feishu credentials or paid agent requests.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
ruff check .
ruff format --check .
python -m unittest discover -s tests -v
python -m build
```

Keep changes focused. Add regression tests for authorization, persistence,
concurrency, and subprocess lifecycle changes. Agent adapters implement
`AgentRunner.run(RunRequest, RunHooks)` and `resume_command`, honour all three
access levels, the per-run `cancel` event and the global `cancel_event`, and raise
`TransientAgentError` only for failures that are safe to retry; use sanitized
JSONL fixtures when adding CLI event formats. Never include real configuration,
chat/user IDs, credentials, database files, or private transcripts.

Document changed configuration keys, migration behavior, and CLI compatibility.
Do not call real services in automated tests. See SECURITY.md for private reports.
