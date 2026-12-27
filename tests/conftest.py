"""Stand-ins for Slack, GitHub and Claude. The tests need only pytest: `python -m pytest tests/`."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

STATE = tempfile.TemporaryDirectory()
os.environ.update(GH_REPO="o/course", ERRATA_CHANNELS="C1", ERRATA_APP_CLIENT_ID="x", ERRATA_APP_KEY_FILE=__file__,
                  STATE_DIRECTORY=STATE.name)
for name in ("jwt", "yaml", "slack_sdk", "slack_sdk.socket_mode", "slack_sdk.socket_mode.request", "slack_sdk.socket_mode.response"):
    sys.modules[name] = MagicMock()
sys.path.insert(0, str(Path(__file__).parents[1]))

import bot
import errata_bot as eb

bot.REPO_DIR.mkdir()


def verdict(**kw) -> str:
    """What Claude Code prints when it is done."""
    return json.dumps({"session_id": "s1", "structured_output": {
        "decision": "FIXED", "slack_reply": "Fixed it.", "pr_title": "A fix", "pr_summary": "It was wrong.", **kw}})


def fix(work: Path, *args, **kw) -> str:
    (work / "notes.md").write_text("new\n")
    return verdict()


@pytest.fixture
def mention(monkeypatch, tmp_path):
    """mention(claude, pr_url) runs bot.handle on a mention and returns the bot's reply. `claude` takes the place of
    bot.run_claude; `pr_url` is the thread's open PR."""
    for name in ("RUNS_DIR", "SESSIONS", "THREADS", "HISTORY"):
        monkeypatch.setattr(bot, name, tmp_path / name)
    clean, said = tmp_path / "clean", []
    clean.mkdir()

    def slack(method, **kw):
        if method == "chat.postMessage":
            said.append(kw["text"])
        return {"permalink": "https://slack/1", "messages": [{"ts": "1.2", "user": "U1", "text": "<@UBOT> a typo"}]}

    def github(method, path, token, body=None):
        return {"state": "open", "slug": "bot", "id": 1, "number": 2, "html_url": "https://github.com/o/course/pull/2",
                "title": "Old title", "body": "Old text"}

    monkeypatch.setattr(eb, "slack", slack)
    monkeypatch.setattr(bot, "github", github)
    monkeypatch.setattr(bot, "git", lambda *args, **kw: "")

    def run(claude=fix, pr_url=""):
        def prepare(t, thread_ts, run_dir, prs_dir, state):
            (clean / "notes.md").write_text("old\n")
            subprocess.run("git init -q && git add .", shell=True, cwd=clean, check=True)
            shutil.copytree(clean, run_dir / "work")
            return bot.Workspace(t, "token", "errata-bot/1-2", clean, run_dir / "work", b"", "",
                                 {"title": "Old title", "body": "Old text"}, pr_url)

        monkeypatch.setattr(bot, "prepare", prepare)
        monkeypatch.setattr(bot, "run_claude", claude)
        bot.handle({"channel": "C1", "ts": "1.2", "thread_ts": "1.2", "text": ""})
        return said[-1]

    return run
