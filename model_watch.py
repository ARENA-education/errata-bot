"""
Weekly check that OpenRouter still serves every model the course calls through an API.

Each day of the course that calls API models lists them, as OpenRouter ids, under `models:` in the course repo's
infrastructure/core/system_requirements.yaml (arena_lib.setup() checks the same list when a learner starts that day).
Once a week this reads that file from the course repo's main branch and OpenRouter's public model list (one request,
no key), and finds each listed model that OpenRouter no longer serves, or will stop serving within WARN_DAYS (its
`expiration_date`).

While any model needs attention there is one open issue on the course repo listing them all, rewritten each week.
When the list gains a model (or a model's problem changes), it posts in ALERT_CHANNEL tagging ALERT_USER, with a link
to the issue. When nothing needs attention any more, it closes the issue. If a check keeps failing for a day (GitHub
or OpenRouter unreachable), it says so in ALERT_CHANNEL once.

Off unless ERRATA_MODEL_ALERT_CHANNEL is set. Reads one data file (as YAML data, never as code) and OpenRouter's
public list; nothing here is passed to Claude.
"""
import base64
import datetime as dt
import json
import logging
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

import yaml

import errata_bot as eb

log = logging.getLogger("errata-bot.models")

ALERT_CHANNEL = os.environ.get("ERRATA_MODEL_ALERT_CHANNEL", "").strip()
ALERT_USER = os.environ.get("ERRATA_MODEL_ALERT_USER", "").strip()  # a Slack member id (U...), tagged in each post
WARN_DAYS = int(os.environ.get("ERRATA_MODEL_WARN_DAYS", "45") or 45)  # same window as arena_lib's
REQUIREMENTS = "infrastructure/core/system_requirements.yaml"
OPENROUTER_MODELS = "https://openrouter.ai/api/v1/models"
ISSUE_TITLE = "Models the course calls that OpenRouter no longer serves, or soon won't"
INTERVAL = 7 * 86400  # weekly
POLL = 3600  # how often the thread wakes: to see whether a check is due, or to retry a failed one
FAILURE_ALERT_AFTER = 86400  # say so in Slack once a check has been failing this long


def models_by_day(requirements_yaml: str) -> dict[str, list[str]]:
    """OpenRouter id -> the days whose `models:` list it."""
    used: dict[str, list[str]] = {}
    for day, req in (yaml.safe_load(requirements_yaml) or {}).items():
        for model in (req or {}).get("models") or []:
            used.setdefault(model, []).append(str(day))
    return used


def served_models() -> dict[str, dict]:
    """OpenRouter's model list as {id: entry}, dated ids included (`canonical_slug`)."""
    req = urllib.request.Request(OPENROUTER_MODELS, headers={"User-Agent": "arena-errata-bot (model check)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read(), strict=False)["data"]  # descriptions can hold raw control characters
    served = {}
    for m in data:
        served[m["id"]] = m
        if m.get("canonical_slug"):
            served.setdefault(m["canonical_slug"], m)
    return served


def find_problems(used: dict[str, list[str]], served: dict[str, dict], today: dt.date) -> dict[str, str]:
    """Model -> what's wrong with it, for each listed model that is gone or ends within WARN_DAYS. The same rule as
    arena_lib._models_going_away in the course repo."""
    out = {}
    for model in sorted(used):
        if model not in served:
            out[model] = "no longer served"
        elif expires := served[model].get("expiration_date"):
            try:
                end = dt.date.fromisoformat(expires[:10])
            except ValueError:  # can't tell: don't report
                continue
            if (end - today).days <= WARN_DAYS:
                out[model] = f"OpenRouter stops serving it on {end}"
    return out


def issue_body(problems: dict[str, str], used: dict[str, list[str]], today: dt.date) -> str:
    rows = [f"| `{m}` | {p} | {', '.join(used[m])} |" for m, p in sorted(problems.items())]
    return "\n".join([
        f"{len(problems)} of the {len(used)} models listed under `models:` in `{REQUIREMENTS}` need attention:",
        "", "| Model | Problem | Days |", "| --- | --- | --- |", *rows, "",
        "Swap each for a model that is served (https://openrouter.ai/models) in those days, and in their `models:` "
        "line; then re-run the affected exercises, since stored outputs and API costs in the text may change too.",
        "", f"_Rewritten by the errata-bot's weekly model check ({today}); it closes this issue once every listed "
        "model is served._",
    ])


def find_open_issue(gh: Callable, repo: str, known: int | None) -> dict | None:
    """The open tracking issue: the one we opened last time if it's still open, else any open issue with our title."""
    if known:
        issue = gh("GET", f"/repos/{repo}/issues/{known}")
        if issue.get("state") == "open":
            return issue
    for page in range(1, 4):
        batch = gh("GET", f"/repos/{repo}/issues?state=open&per_page=100&page={page}")
        for issue in batch:
            if issue.get("title") == ISSUE_TITLE and "pull_request" not in issue:
                return issue
        if len(batch) < 100:
            return None
    return None


def run_once(state: dict, repo: str, gh: Callable, post: Callable[[str], None], served: dict, today: dt.date) -> dict:
    """One weekly check, given OpenRouter's list: update the issue, post if something is new. Returns the new state."""
    content = gh("GET", f"/repos/{repo}/contents/{REQUIREMENTS}?ref=main")
    used = models_by_day(base64.b64decode(content["content"]).decode("utf-8"))
    problems = find_problems(used, served, today)
    issue = find_open_issue(gh, repo, state.get("issue"))
    if not problems:
        if issue:
            gh("POST", f"/repos/{repo}/issues/{issue['number']}/comments", {"body": "Every listed model is served again."})
            gh("PATCH", f"/repos/{repo}/issues/{issue['number']}", {"state": "closed"})
            log.info("every listed model is served; closed #%s", issue["number"])
        return {**state, "reported": {}, "issue": None}
    body = issue_body(problems, used, today)
    if issue:
        issue = gh("PATCH", f"/repos/{repo}/issues/{issue['number']}", {"body": body})
    else:
        issue = gh("POST", f"/repos/{repo}/issues", {"title": ISSUE_TITLE, "body": body})
    new = {m: p for m, p in problems.items() if state.get("reported", {}).get(m) != p}
    if new:
        tag = f"<@{ALERT_USER}> " if ALERT_USER else ""
        lines = "\n".join(f"• `{m}`: {p} ({', '.join(used[m])})" for m, p in sorted(new.items()))
        more = len(problems) - len(new)
        many = len(new) > 1
        post(f"{tag}:warning: The weekly model check found {len(new)} {'models' if many else 'model'} the course "
             f"calls that {'are' if many else 'is'} going away:\n{lines}\n"
             f"{f'({more} more already reported.) ' if more else ''}"
             f"All of them, with what to do: <{issue['html_url']}|{repo}#{issue['number']}>")
        log.info("posted %d new model problem(s); issue #%s", len(new), issue["number"])
    return {**state, "reported": problems, "issue": issue["number"]}


def loop(state_file: Path, repo: str, gh: Callable, post: Callable[[str], None]) -> None:
    time.sleep(120)  # let the connection come up first
    failing_since, failure_posted = None, False
    while True:
        try:
            state = json.loads(state_file.read_text())
        except (OSError, ValueError):
            state = {}
        if time.time() - state.get("last", 0) >= INTERVAL:
            try:
                today = dt.datetime.now(dt.timezone.utc).date()
                state = run_once(state, repo, gh, post, served_models(), today)
                state["last"] = time.time()
                state_file.write_text(json.dumps(state))  # after posting: a failed post is retried
                failing_since, failure_posted = None, False
            except Exception as e:
                log.exception("model check failed; will retry in an hour")
                failing_since = failing_since or time.time()
                if not failure_posted and time.time() - failing_since >= FAILURE_ALERT_AFTER:
                    try:
                        tag = f"<@{ALERT_USER}> " if ALERT_USER else ""
                        post(f"{tag}The weekly model check has been failing for a day, so it can't say whether the "
                             f"course's models are still served. Last error: `{type(e).__name__}: {str(e)[:300]}` "
                             "(full log: `journalctl -u errata-bot` on the server).")
                        failure_posted = True
                    except Exception:
                        log.exception("could not post about the failing model check")
        time.sleep(POLL)


def start(state_file: Path, repo: str, github: Callable, app_token: Callable[[str], str]) -> None:
    """Start the weekly watcher thread, if configured. `github(method, path, token, body)` and `app_token(repo)` are
    bot.py's: each call gets a fresh token limited to `repo`."""
    if not ALERT_CHANNEL:
        return
    if not ALERT_USER:
        log.warning("ERRATA_MODEL_ALERT_USER is unset: model alerts will tag no one")

    def gh(method: str, path: str, body: dict | None = None):
        return github(method, path, app_token(repo), body)

    def post(text: str) -> None:
        eb.slack("chat.postMessage", channel=ALERT_CHANNEL, text=text, unfurl_links="false")

    threading.Thread(target=loop, args=(state_file, repo, gh, post), daemon=True).start()
    log.info("checking %s's listed models weekly; alerts go to %s", repo, ALERT_CHANNEL)
