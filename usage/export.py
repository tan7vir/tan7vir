"""Collect the AI usage of one machine and send it to the `usage-data` branch of tan7vir/tan7vir.

    python3 usage/export.py --machine mac --loc          # the Mac: usage and lines added
    py -3 usage\\export.py --machine phoenix-pc           # the Windows PC: usage only
    python3 usage/export.py --machine mac --out <folder>  # trial run: write the files there, push nothing

Reads Claude Code transcripts and T3 Code's scan cache, keeps a local history of old days, writes `machines/<name>.json`
(and with `--loc` the file `loc.json`), and pushes the bytes that changed with `gh api`. Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_usage_card import history, summarise as summary_module  # noqa: E402
from ai_usage_card.claude import load_claude_records  # noqa: E402
from ai_usage_card.history import Ledger, Row  # noqa: E402
from ai_usage_card.load import UsageRecord, load_t3  # noqa: E402
from ai_usage_card.pricing import load_rates  # noqa: E402
from ai_usage_card.render import fmt_cost, fmt_tokens  # noqa: E402
from ai_usage_card.summarise import (FREEZE_AFTER_DAYS, TIMEZONE, freeze, history_start, last_frozen_day, live_days,  # noqa: E402
                                     local_day, window_first, window_start_ms)

REPO = "tan7vir/tan7vir"
BRANCH = "usage-data"
WORKFLOW = "profile.yml"
CLEANUP_DAYS = 400  # keep the days that the transcripts still hold, not only the last 60
# ~/.claude-proxy and the other Claude folders T3 uses set no cleanupPeriodDays, so Claude Code deletes their
# transcripts after 30 days (the default). Freeze a day well before that: at 7 days, or at 20 when T3's caches lag.
FREEZE_AFTER_DAYS_LOCAL = 7
FORCE_FREEZE_DAYS_LOCAL = 20
FILE_SLACK_MS = 36 * 3600 * 1000  # T3 reads transcripts modified up to 36 hours before the window
SEARCH_LIMIT = 1000  # GitHub search returns at most 1000 results for one query
RELEASE_HEADS = frozenset({"main", "master", "development", "develop", "dev"})
RELEASE_TITLES = ("release", "promote", "merge")
SEARCH = "author:tan7vir is:pr is:merged merged:%s..%s"
QUERY = ("query($q:String!,$first:Int!,$endCursor:String){search(query:$q,type:ISSUE,first:$first,after:$endCursor)"
         "{issueCount pageInfo{hasNextPage endCursor} nodes{... on PullRequest{mergedAt additions deletions title headRefName baseRefName"
         " repository{defaultBranchRef{name}}}}}}")

log = logging.getLogger("tan7vir-usage")


class LocError(Exception):
    """The lines-added count cannot be trusted."""


class GhError(Exception):
    """A `gh` call failed."""


def check_machine(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", name):
        raise ValueError("machine name %r must be lower case letters, digits and dashes" % name)
    return name


def is_release_pr(head: str, title: str) -> bool:
    """True for a release or sync pull request. Its lines were already counted by the pull requests it carries."""
    head, title = head.strip().lower(), title.strip().lower()
    return (head in RELEASE_HEADS or head.startswith("release/") or ("sync" in head and "main" in head)
            or title.startswith(RELEASE_TITLES))


def counts_pr(head: str, base: str, default: str, title: str) -> bool:
    """True when the lines of this pull request count. A pull request into a feature branch is left out, because its
    lines count again when that branch merges into the default or an integration branch. Release and sync pull
    requests are left out too (`is_release_pr`)."""
    base = base.strip().lower()
    if base != default.strip().lower() and base not in RELEASE_HEADS:
        return False
    return not is_release_pr(head, title)


# ---- lines added -----------------------------------------------------------------------------------------------------

Graphql = Callable[[str, int, Optional[str]], Dict[str, Any]]


def gh_graphql(search: str, first: int, cursor: Optional[str]) -> Dict[str, Any]:
    """One page of the search. The cursor variable is named `endCursor`; the pages are walked by the caller."""
    args = ["api", "graphql", "-f", "query=" + QUERY, "-f", "q=" + search, "-F", "first=%d" % first]
    if cursor:
        args += ["-f", "endCursor=" + cursor]
    for attempt in range(5):  # the search answers 502 or 504 now and then
        try:
            answer = json.loads(_gh(args))
            break
        except GhError as error:
            if attempt == 4 or not re.search(r"HTTP 50[234]", str(error)):
                raise
            time.sleep(5 * (attempt + 1))
    if answer.get("errors"):
        raise LocError("GitHub search refused: %s" % answer["errors"][0].get("message", "unknown"))
    found = answer["data"]["search"]
    return {"issueCount": found["issueCount"], "hasNext": found["pageInfo"]["hasNextPage"],
            "cursor": found["pageInfo"]["endCursor"], "nodes": found["nodes"]}


def _ranges(graphql: Graphql, low: date, high: date) -> List[Tuple[date, date]]:
    """Date ranges that each hold fewer than 1000 results."""
    count = graphql(SEARCH % (low, high), 1, None)["issueCount"]
    if count < SEARCH_LIMIT:
        return [(low, high)]
    if low == high:
        raise LocError("%d merged pull requests on %s: more than one search can return" % (count, low))
    middle = low + (high - low) // 2
    return _ranges(graphql, low, middle) + _ranges(graphql, middle + timedelta(days=1), high)


def fetch_loc(graphql: Graphql, first: date, last: date) -> Dict[str, Dict[str, int]]:
    """Lines added and deleted by day (Dhaka date of the merge) for the merged pull requests of the window, without
    release and sync pull requests. Refuses when the rows read differ from the counts GitHub reports."""
    rows = []  # type: List[Dict[str, Any]]
    expected = 0
    # GitHub dates the merge in UTC, the card in Dhaka (UTC+6): ask one day early, then cut by the Dhaka date.
    for low, high in _ranges(graphql, first - timedelta(days=1), last):
        cursor, page = None, None
        read = 0
        while True:
            page = graphql(SEARCH % (low, high), 100, cursor)
            rows.extend(page["nodes"])
            read += len(page["nodes"])
            if not page["hasNext"]:
                break
            cursor = page["cursor"]
        if read != page["issueCount"]:
            raise LocError("read %d pull requests for %s..%s, GitHub counts %d" % (read, low, high, page["issueCount"]))
        expected += page["issueCount"]
    if len(rows) != expected:
        raise LocError("read %d pull requests, GitHub counts %d" % (len(rows), expected))
    days = {}  # type: Dict[str, Dict[str, int]]
    for item in rows:
        default = ((item.get("repository") or {}).get("defaultBranchRef") or {}).get("name") or ""
        if not item.get("mergedAt") or not counts_pr(item.get("headRefName") or "", item.get("baseRefName") or "",
                                                     default, item.get("title") or ""):
            continue
        day = datetime.fromisoformat(item["mergedAt"].replace("Z", "+00:00")).astimezone(TIMEZONE).date()
        if not first <= day <= last:
            continue
        cell = days.setdefault(day.isoformat(), {"prs": 0, "added": 0, "deleted": 0})
        cell["prs"] += 1
        cell["added"] += int(item.get("additions") or 0)
        cell["deleted"] += int(item.get("deletions") or 0)
    return days


def loc_text(days: Dict[str, Dict[str, int]]) -> str:
    return json.dumps({"version": 1, "days": dict(sorted(days.items()))}, indent=1) + "\n"


# ---- the machine file ------------------------------------------------------------------------------------------------

def machine_ledger(saved: Ledger, live: Dict[date, List[Row]], today: date) -> Ledger:
    """Every frozen day and every live day of the window. A frozen day is never replaced by live data."""
    first = window_first(today)
    days = {day: rows for day, rows in saved.days.items() if first <= day <= today}
    for day, rows in live.items():
        if first <= day <= today and day not in days and (saved.start is None or day >= saved.start):
            days[day] = rows
    return Ledger(days, saved.start if saved.start is not None else (min(days) if days else today))


def gather(userdata: Path, now: datetime) -> Tuple[List[UsageRecord], Optional[int]]:
    """The records of the window and the time T3 Code's caches are complete up to. Claude Code comes from the transcripts
    (every Claude folder that exists, and those T3 lists), T3's own Claude records are dropped."""
    now_ms = int(now.timestamp() * 1000)
    floor_ms = window_start_ms(now.astimezone(TIMEZONE).date()) - FILE_SLACK_MS
    in_range = lambda r: floor_ms <= r.timestamp_ms <= now_ms
    t3_records, t3_claude_folders, cursor_until, _ = load_t3(userdata, floor_ms, now_ms - FREEZE_AFTER_DAYS * 86400 * 1000)
    t3 = [r for r in t3_records if in_range(r)]
    scan_newest = max((r.timestamp_ms for r in t3 if r.provider != "cursor"), default=None)
    t3_newest = scan_newest if cursor_until is None or scan_newest is None else min(scan_newest, cursor_until)
    home = Path.home()
    roots = [home / ".claude" / "projects", home / ".claude-proxy" / "projects"] + [Path(f) for f in t3_claude_folders]
    roots = [root for root in roots if root.is_dir()]
    claude = [r for r in load_claude_records(roots, floor_ms) if in_range(r)] if roots else []
    if not claude and any(r.provider == "claude" for r in t3):
        raise RuntimeError("T3 Code has Claude Code usage in the window but the transcripts gave none")
    return [r for r in t3 if r.provider != "claude"] + claude, t3_newest


# ---- GitHub ----------------------------------------------------------------------------------------------------------

def _gh(args: List[str], body: Optional[Dict[str, Any]] = None) -> str:
    try:
        done = subprocess.run(["gh"] + args, input=json.dumps(body) if body is not None else None, capture_output=True,
                              text=True, encoding="utf-8", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GhError("gh did not run (%s)" % type(error).__name__)
    if done.returncode != 0:
        raise GhError((done.stderr or done.stdout).strip()[:300])
    return done.stdout


def _api(method: str, route: str, body: Optional[Dict[str, Any]] = None) -> Any:
    args = ["api", "--method", method, route] + (["--input", "-"] if body is not None else [])
    return json.loads(_gh(args, body) or "null")


def gh_branch(args: Tuple[str, ...], body: Optional[Dict[str, Any]] = None) -> Any:
    """The calls `push_file` makes, as `gh api` calls on the usage-data branch."""
    kind = args[0]
    base = "repos/%s" % REPO
    if kind == "has-branch":
        try:
            _api("GET", "%s/git/ref/heads/%s" % (base, BRANCH))
            return True
        except GhError as error:
            if "404" in str(error) or "Not Found" in str(error):
                return False
            raise
    if kind == "get-file":
        try:
            return _api("GET", "%s/contents/%s?ref=%s" % (base, args[1], BRANCH))
        except GhError as error:
            if "404" in str(error) or "Not Found" in str(error):
                return None
            raise
    if kind == "put-file":
        return _api("PUT", "%s/contents/%s" % (base, args[1]), body)
    if kind == "create-branch":  # an orphan branch: a commit with no parent that holds the first file
        blob = _api("POST", base + "/git/blobs", {"content": body["content"], "encoding": "base64"})
        tree = _api("POST", base + "/git/trees", {"tree": [{"path": args[1], "mode": "100644", "type": "blob", "sha": blob["sha"]}]})
        commit = _api("POST", base + "/git/commits", {"message": body["message"], "tree": tree["sha"], "parents": []})
        _api("POST", base + "/git/refs", {"ref": "refs/heads/" + BRANCH, "sha": commit["sha"]})
        return True
    raise ValueError(kind)


def push_file(gh: Callable[..., Any], path: str, data: bytes) -> bool:
    """Put `data` at `path` on the branch. Returns False, and sends nothing, when the bytes did not change."""
    content = base64.b64encode(data).decode("ascii")
    message = "Usage data for %s" % path
    if not gh(("has-branch",)):
        try:
            gh(("create-branch", path), {"message": message, "content": content})
            return True
        except GhError as error:  # another machine made the branch a moment ago
            log.warning("branch not created (%s); writing to it", error)
    for attempt in range(3):
        current = gh(("get-file", path))
        if current and base64.b64decode(current.get("content", "")) == data:
            return False
        body = {"message": message, "content": content, "branch": BRANCH}
        if current:
            body["sha"] = current["sha"]
        try:
            gh(("put-file", path), body)
            return True
        except GhError as error:  # two machines write to one branch: the old blob sha can be stale
            if attempt == 2 or not ("409" in str(error) or "422" in str(error) or "does not match" in str(error)):
                raise
            log.warning("push of %s met a newer commit, trying again", path)
    return False


def trigger_workflow() -> None:
    try:
        _gh(["workflow", "run", WORKFLOW, "--repo", REPO, "--ref", "main"])
        log.info("started workflow %s", WORKFLOW)
    except GhError as error:
        log.warning("workflow %s was not started: %s", WORKFLOW, error)


# ---- the run ---------------------------------------------------------------------------------------------------------

def default_history() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "tan7vir-usage" / "history.json"
    return Path.home() / "Library" / "Application Support" / "tan7vir-usage" / "history.json"


def main(argv: Optional[List[str]] = None, now: Optional[datetime] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--machine", required=True, help="name of this machine, for example mac or phoenix-pc")
    parser.add_argument("--loc", action="store_true", help="also count lines added in merged pull requests")
    parser.add_argument("--out", type=Path, help="write the files here and push nothing (loc.json goes one folder up)")
    parser.add_argument("--history", type=Path, help="the local history file (default: %s)" % default_history())
    parser.add_argument("--userdata", type=Path, default=Path.home() / ".t3" / "userdata", help="T3 Code's userdata folder")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        machine = check_machine(args.machine)
        summary_module.CLEANUP_DAYS = CLEANUP_DAYS  # tan7vir: keep the older days that the transcripts still hold
        summary_module.FREEZE_AFTER_DAYS = FREEZE_AFTER_DAYS_LOCAL  # tan7vir: freeze before the 30-day cleanup
        summary_module.FORCE_FREEZE_DAYS = FORCE_FREEZE_DAYS_LOCAL
        now = now or datetime.now(TIMEZONE)
        today = now.astimezone(TIMEZONE).date()
        history_path = args.history or default_history()
        saved = history.load(history_path)  # a bad file stops the run here, before anything can write over it
        records, t3_newest = gather(args.userdata, now)
        if not records:
            raise RuntimeError("no usage records found")
        rates = load_rates(args.userdata)
        through = local_day(t3_newest) - timedelta(days=1) if t3_newest is not None else None
        frozen = freeze(records, rates, today, saved, through)
        if frozen != saved and not (args.out and not args.history):
            history.save(history_path, frozen)
            log.info("saved %d new days to %s", len(frozen.days) - len(saved.days), history_path)
        start = history_start(records, frozen, today)
        window = machine_ledger(replace(frozen, start=start), live_days(records, rates), today)
        files = {"machines/%s.json" % machine: _file_bytes(window)}
        tokens = sum(r.tokens for rows in window.days.values() for r in rows)
        cost = sum(r.cost_usd for rows in window.days.values() for r in rows)
        log.info("%s: %d days from %s, %s tokens, %s API-equivalent", machine, len(window.days), min(window.days),
                 fmt_tokens(tokens), fmt_cost(cost))
        failed = False
        if args.loc:
            try:
                days = fetch_loc(gh_graphql, window_first(today), today)
                files["loc.json"] = loc_text(days).encode("utf-8")
                log.info("lines added: %d in %d merged pull requests", sum(d["added"] for d in days.values()),
                         sum(d["prs"] for d in days.values()))
            except (LocError, GhError, ValueError, KeyError) as error:
                log.error("lines added not counted: %s: %s", type(error).__name__, error)
                failed = True
        if args.out:
            for name, data in files.items():
                target = args.out / Path(name).name if name != "loc.json" else args.out.parent / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            log.info("wrote %d files, pushed nothing", len(files))
            return 1 if failed else 0
        pushed = [name for name, data in files.items() if push_file(gh_branch, name, data)]
        log.info("pushed %s" % (", ".join(pushed) if pushed else "nothing: no file changed"))
        if pushed:
            trigger_workflow()
        return 1 if failed else 0
    except Exception as error:
        log.error("refused: %s: %s", type(error).__name__, error)
        return 1


def _file_bytes(ledger: Ledger) -> bytes:
    """The machine file in the history layout, written by `history.save` (which checks it) and read back."""
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "machine.json"
        history.save(target, ledger)
        return target.read_bytes()


if __name__ == "__main__":
    sys.exit(main())
