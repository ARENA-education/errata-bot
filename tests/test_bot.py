import io
import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import adversarial
import bot
import errata_bot as eb
import invite_watch
import pytest
from bot import run_claude
from conftest import fix, verdict


def test_a_follow_up_gets_a_new_pr_if_its_pr_was_merged_meanwhile(mention, monkeypatch):
    first, pushed = "https://github.com/o/course/pull/1", []
    monkeypatch.setattr(bot, "git", lambda *args, **kw: pushed.append(args[-1]) if "push" in args else "")
    assert f"Updated the fix PR (needs a maintainer's review before it is merged): {first}" in mention(pr_url=first)
    assert pushed.pop() == "HEAD:refs/heads/errata-bot/1-2"

    github = bot.github
    monkeypatch.setattr(bot, "github", lambda *args: {**github(*args), "state": "closed"})
    assert "\nFix PR (needs a maintainer's review before it is merged): https://github.com/o/course/pull/2" in mention(pr_url=first)
    assert pushed.pop().startswith("HEAD:refs/heads/errata-bot/1-2-")


def test_the_fix_goes_on_top_of_what_landed_meanwhile(monkeypatch, tmp_path):
    def git(*args, cwd="github"):
        return bot.git("-c", "user.name=x", "-c", "user.email=x@x", *args, cwd=tmp_path / cwd).strip()

    def land(branch, name, text):  # somebody else's commit, on GitHub
        git("checkout", "-q", branch)
        (tmp_path / "github" / name).write_text(text)
        git("add", ".")
        git("commit", "-qm", "x")
        git("checkout", "-q", "--detach")  # so that the bot can push to the branch

    def push(branch, text, pr_url=""):
        (tmp_path / branch / "notes.md").write_text(text)
        (tmp_path / branch / "master.ipynb").write_text("rewritten by the build check")
        bot.push_and_open_pr(bot.TARGETS["course"], tmp_path / branch, ["notes.md"], {"pr_title": "A fix"}, f"errata-bot/{branch}", pr_url, "", "")

    monkeypatch.setattr(bot, "github", lambda *args: {"state": "open", "slug": "bot", "id": 1, "html_url": "https://github.com/o/course/pull/2"})
    (tmp_path / "github").mkdir()
    git("init", "-q", "-b", "main")
    (tmp_path / "github/master.ipynb").write_text("old")
    git("add", ".")
    git("commit", "-qm", "x")
    land("main", "notes.md", "old")
    for branch in ("other-file", "same-fix", "conflict"):
        git("clone", "-q", "github", branch, cwd=".")
        git("config", f"url.{tmp_path}/github.insteadOf", "https://github.com/o/course.git", cwd=branch)

    land("main", "ci.yml", "new")  # GitHub refuses a new branch that has an older workflow file than main
    push("other-file", "new")
    assert git("diff", "--name-only", "main", "errata-bot/other-file") == "notes.md"

    land("errata-bot/other-file", "more.md", "by a maintainer")  # and a push that would drop somebody's commit
    push("other-file", "newer", pr_url="https://github.com/o/course/pull/2")
    assert git("show", "errata-bot/other-file:more.md") == "by a maintainer"
    assert git("show", "errata-bot/other-file:notes.md") == "newer"

    land("main", "notes.md", "new")
    push("same-fix", "new")
    assert git("rev-list", "--count", "main..errata-bot/same-fix") == "1"  # GitHub opens no PR without a commit

    push("conflict", "different")  # a PR with a conflict is better than none
    assert git("show", "errata-bot/conflict:notes.md") == "different"


def test_a_thread_goes_on_with_its_second_pr(monkeypatch, tmp_path):
    def pr(number, label):
        return {"number": number, "title": "", "html_url": f"https://github.com/o/course/pull/{number}", "user": {"login": "bot"},
                "head": {"label": label, "ref": (label or "").split(":")[-1]}}

    prs = [pr(9, None), pr(8, "fork:errata-bot/1-2-77"), pr(7, "o:errata-bot/1-2-55")]  # no label: a deleted account
    monkeypatch.setattr(bot, "github", lambda method, path, token: [] if "head=" in path else prs)
    monkeypatch.setattr(bot, "pr_comments", lambda *args: ("", [], set()))
    monkeypatch.setattr(bot, "app_token", lambda repo: "token")
    without_login = []
    monkeypatch.setattr(bot, "git", lambda *args, token=None, **kw: token or without_login.append(args[0]) or "")
    for name in ("ensure_clone", "open_items"):
        monkeypatch.setattr(bot, name, lambda *args, **kw: "")
    monkeypatch.setattr(bot.subprocess, "run", lambda *args, **kw: SimpleNamespace(stdout=b""))
    w = bot.prepare(bot.TARGETS["course"], "1.2", tmp_path, tmp_path / "prs", {})
    assert (w.branch, w.pr_url) == ("errata-bot/1-2-55", "https://github.com/o/course/pull/7")
    assert not without_login  # each may have to fetch files that the clone left out, also from a private repo


def test_a_revision_that_was_cut_off_is_dropped(monkeypatch, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "tests.py").write_text("the version that was tested")
    monkeypatch.setattr(adversarial, "run_case", lambda *args: (0, 0.1, ""))  # so the wrong solution gets through

    def claude(folder, prompt, name, *args, **kw):
        if "-attack" in name:
            (folder / "cases").mkdir()
            (folder / "cases/wrong.py").write_text("# EXPECT: fail\n")
            (folder / "run_case.py").write_text("")
            return "{}"
        (work / "tests.py").write_text("half a revi")
        return json.dumps({"is_error": True})

    res = adversarial.run(work=work, orig=work, before=work, run_dir=tmp_path / "run", name="n", verdict={}, raw="", model="",
                          attack_model="", image="", here=Path(bot.__file__).parent, session_dir=tmp_path, run_claude=claude, take_slot=lambda: True,
                          changed_files=list, log=bot.log)
    assert res.note == "the fixer did not return a revised fix"
    assert (work / "tests.py").read_text() == "the version that was tested"


def test_the_reply_points_to_no_certificate_when_there_is_no_pr(mention, monkeypatch):
    raw = verdict(decision="NEEDS_HUMAN", slack_reply="A maintainer should decide this.")
    monkeypatch.setattr(adversarial, "run", lambda **kw: adversarial.Result(
        json.loads(raw), raw, [adversarial.Case("wrong.py", "fail", "", [], "", exit=0)]))
    assert mention(lambda work, *args, **kw: fix(work) and verdict(testing="cpu")).startswith("A maintainer should decide this.")


@pytest.mark.parametrize("name, text", [("tests.py", "def f(:\n"), ("labels.json", "[1, 2")])
def test_the_build_check_reads_every_python_and_json_file(tmp_path, name, text):
    (tmp_path / name).write_text(text)
    assert bot.TARGETS["course"].check(tmp_path, [name]).startswith(f"{name} (")


def test_a_follow_up_over_the_time_limit_runs_once(mention, monkeypatch, tmp_path):
    mention()
    (tmp_path / "docker").write_text('#!/bin/sh\n[ "$1" = kill ] || exec sleep 9\n')
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(bot, "CLAUDE_TIMEOUT", 0.2)
    runs = []
    reply = mention(lambda *args, **kw: runs.append(kw.get("resume")) or run_claude(*args, **kw))
    assert runs == ["s1"] and "(stopped after 20 minutes)" in reply


def test_a_lost_connection_is_not_a_used_up_allowance():
    def decision(message):
        return eb.normalise_verdict(json.dumps({"is_error": True, "result": message}), "")["decision"]

    assert decision("API Error: Unable to connect to API (ECONNRESET)") == "ERROR"
    assert decision("You're out of extra usage · resets 3pm (UTC)") == "USAGE_LIMIT"


def test_a_long_thread_arrives_whole(monkeypatch):
    thread = [{"ts": f"{i}.0", "user": "U1", "text": "a message"} for i in range(1, 131)]
    thread += [{"ts": "131.0", "user": "U2", "text": "<@UBOT> is <@U1> right?"}]
    monkeypatch.setattr(eb, "slack", lambda method, limit, **kw: {"messages": thread[:limit]})
    assert eb.read_thread("C1", "131.0", "1.0").endswith("respond to this one\n<@UBOT> is <@U1> right?\n")
    assert eb.thread_users("C1", "131.0", "1.0") == {"U1", "U2"}


def test_once_the_pr_is_open_only_the_reply_itself_may_fail(mention, monkeypatch):
    github, slack, opened = bot.github, eb.slack, []

    def no_labels(method, path, *args):
        if path.endswith("/pulls"):
            opened.append(path)
        if path.endswith("/labels"):
            raise TimeoutError
        return github(method, path, *args)

    def then_only_posting(method, **kw):
        if opened and method != "chat.postMessage":
            raise TimeoutError
        return slack(method, **kw)

    monkeypatch.setattr(bot, "github", no_labels)
    monkeypatch.setattr(eb, "slack", then_only_posting)
    assert "https://github.com/o/course/pull/2" in mention()


def test_tag_and_title(tmp_path):
    config = tmp_path / "infrastructure/core/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text('  "4.1":\n    exercise_dir: "part1_a"\n  "4.5":\n    exercise_dir: "part5_b"\n'
                      'chapters:\n    exercise_dir: "part1_a"\n    exercise_dir: "part5_b"\n')
    title = "Pass the attention mask, and pad on the right, in the exercises on steering vectors and on model organisms"
    assert eb.pr_title({"pr_title": title}, ["chapter4_x/exercises/part1_a/tests.py"], tmp_path) == f"[errata-bot][4.1] {title}"
    assert len(eb.pr_title({"pr_title": "x" * 300}, [], tmp_path)) == 250


def test_the_build_check_uses_the_converter_from_main(monkeypatch, tmp_path):
    def commit(**files):
        for name, text in files.items():
            (core / f"{name}.py").write_text(text)
        subprocess.run("git add . && git -c user.name=x -c user.email=x commit -qm x", shell=True, cwd=tmp_path, check=True)

    core = tmp_path / "infrastructure/core"
    core.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    commit(main="import argparse; open('ran-main', 'w')", master_0_1="x = 1")
    bot.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=tmp_path)
    commit(main="open('ran-branch', 'w')", argparse="open('ran-branch', 'w')")  # someone pushes to the PR's branch
    assert bot.TARGETS["course"].check(tmp_path, ["infrastructure/core/master_0_1.py"]) == ""
    assert (core / "ran-main").exists() and not (core / "ran-branch").exists()
    assert bot.git("diff", "--cached", "--name-only", cwd=tmp_path) == ""  # and the bot's own commit has none of this
    issues = []
    monkeypatch.setattr(bot, "github", lambda method, path, token, body: issues.append(body["body"]) or {"number": 1, "html_url": ""})
    bot.file_issue(bot.TARGETS["course"], {"decision": "BUILD_FAILED", "slack_reply": ""}, tmp_path, ["notes.md"], "", "", {})
    assert "Attempted diff" in issues[0] and "ran-branch" not in issues[0]  # nor has the issue about a failed check


def test_a_follow_up_says_on_the_pr_what_changed(mention, monkeypatch):
    github, comments = bot.github, []

    def keep_comments(method, path, token, body=None):
        if path.endswith("/comments"):
            comments.append(body["body"])
        return github(method, path, token, body)

    monkeypatch.setattr(bot, "github", keep_comments)
    mention()
    assert not comments  # the first summary is the PR's description
    mention(pr_url="https://github.com/o/course/pull/1")
    assert len(comments) == 1 and comments[0].startswith("It was wrong.")


def test_a_large_diff_is_kept_whole(monkeypatch, tmp_path):
    diff = "+a line\n" * 90_000 + "-the old text"  # about as long as in the course's largest PRs
    pr = {"number": 9, "title": "", "html_url": "", "head": {"ref": "x", "sha": "1"}}
    monkeypatch.setattr(bot, "github", lambda method, path, token: [pr] if "/pulls" in path else [])
    monkeypatch.setattr(bot.urllib.request, "urlopen", lambda request, timeout: io.BytesIO(diff.encode()))
    bot.PR_CACHE.mkdir(parents=True, exist_ok=True)
    (bot.PR_CACHE / "pr-9-1.diff").write_text("cut off by an earlier version")
    bot.open_items(bot.TARGETS["course"], "token", "", tmp_path)
    assert (tmp_path / "pr-9.md").read_text().endswith("-the old text")


def test_an_invite_check_that_fails_for_a_day_says_so_once(monkeypatch, tmp_path):
    posts, hours = [], iter(range(60))
    monkeypatch.setattr(invite_watch, "current_link", lambda: None)
    monkeypatch.setattr(invite_watch.time, "sleep", lambda seconds: next(hours))
    with pytest.raises(StopIteration):
        invite_watch.loop(tmp_path / "invite.json", posts.append)
    assert len(posts) == 1 and "has been failing for a day" in posts[0]


def test_a_fix_it_cannot_test_is_handed_to_a_maintainer(mention, monkeypatch):
    github, sent = bot.github, []
    monkeypatch.setattr(bot, "github", lambda method, path, token, body=None: sent.append(str(body)) or github(method, path, token, body))
    monkeypatch.setattr(eb, "MAINTAINERS", {"U9"})  # who has not written in the thread
    reply = mention(lambda work, *args, **kw: fix(work) and verdict(testing="gpu", test_plan="Needs an API key."))
    assert "<@U9>: I could not fully test this fix" in reply
    assert any("## Needs testing by a maintainer" in body for body in sent)


def test_on_a_follow_up_before_the_fix_is_main(mention, monkeypatch):
    def git(*args, **kw):
        if args[:2] == ("worktree", "add"):
            Path(args[-2]).mkdir()
            (Path(args[-2]) / "notes.md").write_text(args[-1])
        return ""

    def claude(work, prompt, name, *args, **kw):
        if "-attack" not in name:
            return fix(work) and verdict(testing="cpu")
        (work / "cases").mkdir()
        (work / "cases/wrong.py").write_text("# EXPECT: fail\n")
        (work / "run_case.py").write_text("")
        return "{}"

    ran_on = []
    monkeypatch.setattr(bot, "git", git)
    monkeypatch.setattr(adversarial, "run_case", lambda image, tree, *args: ran_on.append((tree / "notes.md").read_text()) or (1, 0.1, ""))
    mention(claude)
    mention(claude, "https://github.com/o/course/pull/1")
    assert ran_on == ["new\n", "old\n", "new\n", "origin/main"]  # with the fix and before it, twice


def test_only_what_people_say_on_the_pr_is_news(monkeypatch):
    said = [{"created_at": "", "id": i, "user": {"login": who}, "body": f"by {who}"} for i, who in enumerate(["errata-bot[bot]", "ann"])]
    monkeypatch.setattr(bot, "github", lambda method, path, token: said if "/issues/" in path else [])
    text, ids, _ = bot.pr_comments("o/course", 1, "token")
    assert ids == ["c1"] and "by errata-bot" in text


def test_the_summary_claims_only_what_was_checked():
    def summary(*messages):
        cases = [adversarial.Case("wrong.py", "fail", "", message, "", exit=1, output="the bias") for message in messages]
        return adversarial.slack_summary(adversarial.Result(cases=cases, rounds=[""]))

    assert "every wrong one is caught with a message that names the problem." in summary(["bias"])
    assert "every wrong one is caught." in summary(["bias"], [])


def test_claude_hears_about_files_it_cannot_open(monkeypatch):
    thread = [{"ts": "1.0", "user": "U1", "text": "", "files": [{"id": "F1"}, {"id": "F2"}]}, {"ts": "2.0", "user": "U1", "text": "is this right?"}]
    monkeypatch.setattr(eb, "slack", lambda method, **kw: {"messages": thread})
    text = eb.read_thread("C1", "2.0", "1.0", images={"F1": "F1.png"})
    assert text.count("/images/F1.png") == text.count("an attachment you can't open") == 1
    assert eb.read_thread("C1", "2.0", "1.0").count("an attachment you can't open") == 2


def test_an_update_whose_image_cannot_be_built_changes_nothing(tmp_path):
    # deploy/install.sh with its folders in tmp_path, and stand-ins for the commands that need root or Docker
    (tmp_path / "opt/errata-bot/venv/bin").mkdir(parents=True)  # what a first run without python3-venv leaves behind
    for name, does in {"id": "", "install": "", "docker": "exit 1", "python3": 'ln -s "$(which true)" "$3/bin/pip"'}.items():
        (tmp_path / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {tmp_path}/log\n{does}\n')
        (tmp_path / name).chmod(0o755)
    script = (Path(bot.__file__).parent / "deploy/install.sh").read_text()
    (tmp_path / "install.sh").write_text(re.sub(r"(?<!\w)/(?=(opt|etc|var)/)", f"{tmp_path}/", script))
    p = subprocess.run(["bash", str(tmp_path / "install.sh")], env={"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    ran = (tmp_path / "log").read_text()
    assert p.returncode == 1 and "docker build" in ran and "bot.py" not in ran


def test_a_restart_first_answers_the_mentions_already_taken(monkeypatch):
    answered, over = [], threading.Event()
    monkeypatch.setenv("SLACK_APP_TOKEN", "x")
    monkeypatch.setattr(bot, "handle", lambda job: time.sleep(0.1) or answered.append(job["ts"]) or "")
    for module, names in ((bot, "react unreact prune_sessions ensure_clone"), (bot.auth_proxy, "serve tokens_from_env"),
                          (invite_watch, "start"), (bot.model_watch, "start")):
        for name in names.split():
            monkeypatch.setattr(module, name, lambda *args: None)
    for ts in "123":
        bot.jobs.put({"channel": "C1", "ts": ts, "thread_ts": ts, "text": ""})

    def stop():
        while not over.wait(0.02):
            os.kill(os.getpid(), signal.SIGTERM)

    before, stopper = signal.signal(signal.SIGTERM, lambda *_: None), threading.Thread(target=stop)
    stopper.start()
    bot.main()
    over.set()
    stopper.join()
    signal.signal(signal.SIGTERM, before)
    assert answered == ["1", "2", "3"]


def test_in_a_channel_it_is_not_set_up_for_it_says_so(monkeypatch):
    said = []
    monkeypatch.setattr(bot, "reply", lambda *args: said.append(args))
    event = {"type": "app_mention", "channel": "CNEW", "ts": "1.2"}
    bot.on_request(MagicMock(), SimpleNamespace(type="events_api", envelope_id="1", payload={"event": event}))
    assert len(said) == 1 and said[0][:2] == ("CNEW", "1.2") and "CNEW" in said[0][2] and bot.jobs.empty()
