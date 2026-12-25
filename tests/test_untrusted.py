"""What Claude's container and its test cases leave behind is untrusted."""
import inspect
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import adversarial
import auth_proxy
import bot
import errata_bot as eb
import pytest
from conftest import fix, verdict


def session(kind):
    """A Claude whose saved conversation is odd."""
    def claude(work, prompt, name, session_dir, *args, **kw):
        file = session_dir / "projects/-work/s1.jsonl"
        file.parent.mkdir(parents=True)
        if kind == "pipe":
            os.mkfifo(file)
        elif kind == "half a line":
            file.write_text('{"type":"assistant","mess')
        else:
            file.write_text('{"type":"assistant","message":{"model":"claude-opus-5-5` <!channel> <https://x|y> `"}}')
        if kind == "200 MB":
            (session_dir / "large").write_bytes(bytes(200_000_000))
        return fix(work)
    return claude


@pytest.mark.parametrize("kind", ["pipe", "half a line", "markup", "200 MB"])
def test_an_odd_session_costs_the_footer_at_most(mention, kind):
    reply = mention(session(kind))
    assert "https://github.com/o/course/pull/2" in reply
    assert "<" not in reply and ("ctx" in reply) == (kind in ("markup", "200 MB"))
    assert (bot.SESSIONS / "1-2").exists() == (kind != "200 MB")


def test_long_text_is_cut():
    out = eb.normalise_verdict(verdict(slack_reply="x" * 100_000, pr_summary=["x" * 100_000], related_issue=7), "")
    assert len(out["slack_reply"]) == 60_000 and "pr_summary" not in out and out["related_issue"] == 7


@pytest.mark.parametrize("check", [eb.parse_check, bot.ALL["self"].check, bot.ALL["slides"].check])
def test_the_checks_have_a_time_limit(monkeypatch, tmp_path, check):
    limits = []
    monkeypatch.setattr(eb.subprocess, "run", lambda *args, timeout=None, **kw: limits.append(timeout) or SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    assert check(tmp_path, ["master_0_1.py"]) == "" and limits == [300]


def test_a_check_that_crashes_is_a_failed_check(tmp_path):
    (tmp_path / "a.py").write_text("x = " + "-" * 100_000 + "1\n")
    assert bot.ALL["self"].check(tmp_path, ["a.py"]) == "a.py (the check crashed)"


def test_only_the_end_of_a_cases_output_is_kept(monkeypatch, tmp_path):
    # In place of docker: runs the container's command here.
    (tmp_path / "docker").write_text(f"""#!{sys.executable}
import os, sys
command = [a.replace("/adv/", "{tmp_path}/") for a in sys.argv[sys.argv.index("--entrypoint") + 1:]]
os.execvp(command[0], command[:1] + command[2:])
""")
    (tmp_path / "docker").chmod(0o755)
    (tmp_path / "run_case.py").write_text("import sys\nfor _ in range(50_000): print('a line')\nsys.stderr.write('the reason')\nsys.exit(1)\n")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    run, printed = adversarial.subprocess.run, []
    monkeypatch.setattr(adversarial.subprocess, "run", lambda *args, **kw: printed.append(run(*args, **kw)) or printed[-1])
    code, _, output = adversarial.run_case("image", tmp_path, tmp_path, "wrong.py", "name")
    assert code == 1 and output.endswith("the reason")
    assert len(printed[0].stdout) < 100_000


def test_texts_on_github_notify_nobody(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(bot, "github", lambda method, path, token, body=None: sent.append((body or {}).get("body")) or {
        "slug": "bot", "id": 1, "number": 2, "html_url": ""})
    monkeypatch.setattr(bot, "git", lambda *args, **kw: " ```\n+@decorator")
    text = "@someone, use `@property`:\n```python\n@t.no_grad()\ndef f(): ...\n```"
    course = bot.TARGETS["course"]
    bot.push_and_open_pr(course, tmp_path, [], {"pr_title": "", "pr_summary": text}, "errata-bot/1-2", "", "", "token")
    bot.file_issue(course, {"decision": "BUILD_FAILED", "slack_reply": "", "issue_body": text}, tmp_path, ["a.py"], "", "token", {})
    case = adversarial.Case("wrong.py", "fail", "@someone", ["@someone"], "@t.no_grad()\ndef f(): ...", exit=1)
    bot.flag_on_pr("o/course", 2, adversarial.Result(cases=[case], rounds=["@someone"]), {}, "token")
    texts = [body for body in sent if body]
    assert len(texts) == 3 and not any("@someone" in body for body in texts)
    assert all("\n@t.no_grad()\ndef f()" in body for body in texts) and "`@property`" in texts[0]
    assert "\n````diff\n ```\n+@decorator\n````\n" in texts[1]


@pytest.mark.parametrize("text", ["<!channel>", "<@U9>", "<!chan<!here>nel>", "<!sub<!here>team^S1>", "<@U0<@STR>ANGER>"])
def test_only_people_in_the_thread_are_tagged(text):
    out = eb.safe_mentions(f"<@U2|Ann> {text} <@U1>", {"U1", "U2"})
    assert out.startswith("<@U2|Ann> ") and out.endswith(" <@U1>") and "<" not in out[10:-6]


@pytest.fixture
def forwarder(monkeypatch, tmp_path):
    """connect(request) sends a request to the forwarder; `upstream` takes the place of the connection to Anthropic."""
    upstream = MagicMock()
    upstream.getresponse.return_value = SimpleNamespace(status=200, getheaders=list, read1=lambda size: b"")
    monkeypatch.setattr(auth_proxy, "_connect", lambda: upstream)
    auth_proxy.serve(tmp_path / "sock", ["token"])

    def connect(request=""):
        client = socket.socket(socket.AF_UNIX)
        client.connect(str(tmp_path / "sock"))
        client.settimeout(9)
        if request:
            client.sendall(request.encode())
        return client

    return connect, upstream


def test_only_claude_codes_requests_are_forwarded(forwarder):
    connect, upstream = forwarder

    def ask(method, path, length=2):
        return connect(f"{method} {path} HTTP/1.1\r\nContent-Length: {length}\r\n\r\n{{}}").recv(12)

    connect("POST /v1/messages HTTP/1.1\r\nContent-Length: 9\r\n\r\n{}").close()  # half a request from a container that is gone
    for path in ("/v1/messages?beta=true", "/v1/messages/count_tokens"):
        assert ask("POST", path) == b"HTTP/1.1 200"
    for method, path in [("GET", "/v1/messages"), ("DELETE", "/v1/files/1"), ("POST", "/v1/messages/batches"), ("POST", "/api/x")]:
        assert ask(method, path) == b"HTTP/1.1 403"
    assert ask("POST", "/v1/messages", 3_000_000_000) == b"HTTP/1.1 403"
    assert upstream.request.call_count == 2


def test_the_forwarder_does_a_few_things_at_a_time(forwarder):
    connect, upstream = forwarder
    done = threading.Event()
    upstream.request.side_effect = lambda *args, **kw: done.wait(5)
    clients = [connect("POST /v1/messages HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}") for _ in range(8)]
    clients += [connect() for _ in range(150)]
    time.sleep(0.5)
    assert upstream.request.call_count <= 4 and threading.active_count() <= 100
    done.set()
    assert all(client.recv(12) == b"HTTP/1.1 200" for client in clients[:8])


def test_only_the_start_of_what_a_container_prints_is_kept(monkeypatch, tmp_path):
    (tmp_path / "docker").write_text("#!/bin/sh\nhead -c 50000000 /dev/zero\nhead -c 50000000 /dev/zero >&2\nexit 3\n")
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert len(bot.run_claude(tmp_path, "", "name", tmp_path, None, "opus")) == 5_000_000
    p = adversarial.run_capped(["docker"])
    assert (p.returncode, len(p.stderr)) == (3, 20_000)


def test_files_that_have_grown_a_lot_are_refused(tmp_path):
    clean, work = tmp_path / "clean", tmp_path / "work"
    for folder, size in ((clean, 1), (work, 600_000)):
        folder.mkdir()
        for name in ("a.py", "b.py"):
            (folder / name).write_bytes(bytes(size))
    subprocess.run("git init -q && git add .", shell=True, cwd=clean, check=True)
    with pytest.raises(RuntimeError, match="grown by more than 1 MB"):
        eb.changed_allowed_files(work, clean)


def test_no_more_case_files_are_read_than_run(monkeypatch, tmp_path):
    (tmp_path / "cases").mkdir()
    for i in range(100):
        (tmp_path / f"cases/{i}.py").touch()
    read = []
    monkeypatch.setattr(adversarial, "safe_read", lambda path: read.append(path) or "# EXPECT: pass")
    assert len(adversarial.load_cases(tmp_path)) == len(read) == adversarial.MAX_CASES


@pytest.mark.skipif(os.getuid() == 0, reason="root can enter every folder")
def test_locked_folders_are_deleted(mention):
    def claude(work, prompt, name, session_dir, *args, **kw):
        for folder in (work, session_dir):
            (folder / "locked/x").mkdir(parents=True)
            (folder / "locked").chmod(0)
        return fix(work)

    mention(claude)
    assert list(bot.RUNS_DIR.iterdir()) == list(bot.SESSIONS.iterdir()) == []


def test_the_session_of_a_failed_first_run_is_deleted_in_time(mention, monkeypatch):
    mention(lambda *args, **kw: "no verdict")
    os.utime(bot.SESSIONS / "1-2", (4e9, 4e9))  # the container can do this
    bot.prune_sessions()
    assert (bot.SESSIONS / "1-2").exists() and not bot.THREADS.exists()
    monkeypatch.setattr(bot, "SESSION_MAX_AGE", -1)
    bot.prune_sessions()
    assert not (bot.SESSIONS / "1-2").exists()


def test_testing_one_fix_ends_after_an_hour(monkeypatch, tmp_path):
    sessions, work = [], tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(adversarial, "MAX_SECONDS", 0.25)
    monkeypatch.setattr(adversarial, "run_case", lambda *args: time.sleep(0.1) or (0, 0.1, ""))  # every wrong solution gets through

    def claude(folder, prompt, name, *args, **kw):
        sessions.append(name)
        (folder / "cases").mkdir()
        for i in range(20):
            (folder / f"cases/{i}.py").write_text("# EXPECT: fail\n")
        (folder / "run_case.py").write_text("")
        return "{}"

    trees = {k: work for k in ("work", "orig", "before") if k in inspect.signature(adversarial.run).parameters}
    res = adversarial.run(**trees, run_dir=tmp_path / "run", name="n", verdict={}, raw="", model="",
                          attack_model="", image="", here=Path(bot.__file__).parent, session_dir=tmp_path, run_claude=claude, take_slot=lambda: True,
                          changed_files=list, log=bot.log)
    assert sessions == ["n-attack1"] and 1 <= len(res.cases) <= 3 and not any(c.before for c in res.cases)
    assert res.note == "stopped early: testing took over an hour" and not res.ok



def test_a_case_is_over_when_its_program_ends(monkeypatch, tmp_path):
    # `docker` here ends with the first process of the "container", like the real one, and takes the others with it
    (tmp_path / "docker").write_text('#!/bin/bash\nwhile [ "$1" != -c ]; do shift; done\n'
                                     'setsid bash -c "${2//\\/adv/$ADV}" & wait $!; code=$?; kill -9 -- -$!; exit $code\n')
    (tmp_path / "docker").chmod(0o755)
    (tmp_path / "python").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("ADV", str(tmp_path))
    (tmp_path / "run_case.py").write_text("import subprocess, sys\nsubprocess.Popen(['sleep', '9'])\nprint('x' * 6_000_000)\n"
                                          "print('one')\nprint('two', file=sys.stderr)\nprint('three')\nsys.exit(1)\n")
    code, seconds, output = adversarial.run_case("image", tmp_path, tmp_path, "case.py", "name")
    assert code == 1 and seconds < 9 and output.endswith("x\none\ntwo\nthree")



def test_the_footer_shows_the_last_call_of_a_long_conversation(mention):
    def claude(work, prompt, name, session_dir, *args, **kw):
        call = '{"type":"assistant","message":{"model":"claude-%s-5-5"}}\n'
        file = session_dir / "projects/-work/s1.jsonl"
        file.parent.mkdir(parents=True)
        file.write_text(call % "haiku" + "x" * 25_000_000 + "\n" + call % "opus")  # some 20 pictures take as much
        return fix(work)

    assert "`opus5.5 high" in mention(claude)
