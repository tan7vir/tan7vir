"""Tests for the parts of the card that are local to tan7vir: merge, lines added, release rule, colours, push."""
from __future__ import annotations

import base64
import json
import re
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import export
import render as render_cli
from ai_usage_card import history
from ai_usage_card.history import Ledger, LedgerError, Row
from ai_usage_card.render import DARK, LIGHT, render, render_phone
from ai_usage_card.summarise import TIMEZONE, Summary, summarise

TODAY = date(2026, 12, 8)
OPUS = "claude-opus-5-5"


def machine_file(path, days, start):
    history.save(path, Ledger(days, start))


def row(tool, model, tokens, cost):
    return Row(tool, model, tokens, cost)


class MergeTests(unittest.TestCase):
    def test_same_day_tool_and_model_add_up_and_other_days_stay(self):
        a = Ledger({date(2026, 12, 1): [row("claude", OPUS, 100, 1.5), row("codex", "gpt-5", 10, 0.1)],
                    date(2026, 12, 2): [row("claude", OPUS, 5, 0.5)]}, date(2026, 11, 20))
        b = Ledger({date(2026, 12, 1): [row("claude", OPUS, 40, 0.5)],
                    date(2026, 12, 3): [row("claude", OPUS, 7, 0.7)]}, date(2026, 12, 1))
        merged = render_cli.merge([a, b])
        self.assertEqual(merged.start, date(2026, 11, 20))
        self.assertEqual(merged.days[date(2026, 12, 1)], [row("claude", OPUS, 140, 2.0), row("codex", "gpt-5", 10, 0.1)])
        self.assertEqual(merged.days[date(2026, 12, 2)], [row("claude", OPUS, 5, 0.5)])
        self.assertEqual(merged.days[date(2026, 12, 3)], [row("claude", OPUS, 7, 0.7)])

    def test_a_merge_of_nothing_is_empty(self):
        self.assertEqual(render_cli.merge([]), Ledger.empty())


class FinalDayTests(unittest.TestCase):
    def test_a_day_younger_than_30_days_comes_from_the_merged_data_when_final(self):
        day = TODAY - timedelta(days=2)
        ledger = Ledger({day: [row("claude", OPUS, 900, 3.0)]}, TODAY - timedelta(days=10))
        old = summarise([], {}, TODAY, None, ledger)
        self.assertEqual(old.total_tokens, 0)  # the default still waits 30 days
        final = summarise([], {}, TODAY, None, ledger, final=True)
        self.assertEqual((final.total_tokens, final.total_cost_usd), (900, 3.0))
        self.assertEqual(final.first_day, TODAY - timedelta(days=10))

    def test_a_day_in_the_future_is_still_left_out(self):
        ledger = Ledger({TODAY + timedelta(days=1): [row("claude", OPUS, 900, 3.0)]}, TODAY)
        self.assertEqual(summarise([], {}, TODAY, None, ledger, final=True).total_tokens, 0)


def summary(lines):
    ledger = Ledger({TODAY - timedelta(days=3): [row("claude", OPUS, 2_000_000, 12.5), row("codex", "gpt-5", 1_000, 1.0)]},
                    TODAY - timedelta(days=5))
    return render_cli.with_lines(summarise([], {}, TODAY, None, ledger, final=True), lines)


class LinesAddedTests(unittest.TestCase):
    def test_the_summary_field_is_last_and_none_by_default(self):
        fields = list(Summary.__dataclass_fields__)
        self.assertEqual(fields[-1], "lines_added")
        self.assertIsNone(summarise([], {}, TODAY).lines_added)

    def test_both_layouts_show_the_number_and_label_when_set(self):
        s = summary(2_700_000)
        for theme in (LIGHT, DARK):
            for draw in (render, render_phone):
                svg = draw(s, theme)
                ET.fromstring(svg)
                self.assertIn(">2.7M<", svg)
                self.assertIn(">lines added<", svg)

    def test_both_layouts_are_unchanged_when_it_is_none(self):
        s = summary(None)
        for draw in (render, render_phone):
            svg = draw(s, DARK)
            self.assertNotIn("lines added", svg)
        self.assertEqual(render_phone(s, DARK), render_phone(summary(None), DARK))

    def test_a_real_zero_is_drawn(self):
        self.assertIn(">0<", render(summary(0), DARK))

    def test_the_count_covers_first_day_to_last_day(self):
        loc = {"version": 1, "days": {"2026-12-04": {"prs": 2, "added": 100, "deleted": 5},
                                      "2026-12-08": {"prs": 1, "added": 11, "deleted": 0},
                                      "2026-11-01": {"prs": 9, "added": 999, "deleted": 0},
                                      "2026-12-09": {"prs": 9, "added": 777, "deleted": 0}}}
        s = summary(None)
        self.assertEqual(render_cli.lines_in_window(loc, s.first_day, s.last_day), 111)

    def test_the_longest_numbers_stay_inside_the_phone_card(self):
        s = render_cli.with_lines(summary(None), 123_400_000)
        svg = render_phone(s, DARK)
        for x in re.findall(r'<text x="([\d.]+)"', svg):
            self.assertLess(float(x), 400)


def luminance(hex_colour):
    channels = []
    for i in (1, 3, 5):
        v = int(hex_colour[i:i + 2], 16) / 255
        channels.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


class ThemeTests(unittest.TestCase):
    def test_the_colours_follow_the_profile(self):
        self.assertEqual((DARK.bg_from, DARK.text, DARK.bars), ("#0a0a0b", "#f5f2ea", "#ff7a1a"))
        self.assertEqual((LIGHT.bg_from, LIGHT.text, LIGHT.bars), ("#f5f2ea", "#111111", "#c45a0e"))

    def test_text_has_4_5_to_1_and_bars_3_to_1_on_both_ends_of_the_gradient(self):
        for t in (LIGHT, DARK):
            for bg in (t.bg_from, t.bg_to):
                for name in ("text", "muted", "cost"):
                    self.assertGreaterEqual(contrast(getattr(t, name), bg), 4.5, (t.name, name, bg))
                for colour in (t.bars, t.models, t.border, *t.tools.values()):
                    if colour != t.border:
                        self.assertGreaterEqual(contrast(colour, bg), 3.0, (t.name, colour, bg))


class ReleaseRuleTests(unittest.TestCase):
    def test_release_and_sync_pull_requests_are_left_out(self):
        for head in ("main", "master", "development", "develop", "dev", "release/dev-into-main", "Release/1.2", "sync-main-into-dev",
                     "chore/main-sync", "Sync_Main"):
            self.assertTrue(export.is_release_pr(head, "Add a thing"), head)
        for title in ("Release 1.2", "release: v3", "Promote development to main", "promote", "Merge main into feature", "merge branch"):
            self.assertTrue(export.is_release_pr("feat/x", title), title)

    def test_a_feature_pull_request_stays(self):
        for head, title in (("feat/x", "Add a thing"), ("fix/main-menu", "Fix the main menu"), ("feat/sync", "Sync the clock"),
                            ("devops/x", "Tune it"), ("feat/release-notes", "Write release notes"), ("hotfix/x", "Unrelease the unmerge")):
            self.assertFalse(export.is_release_pr(head, title), (head, title))


class StackedRuleTests(unittest.TestCase):
    def test_a_pull_request_into_a_feature_branch_is_left_out(self):
        # A builder PR into feat/clinic is counted again when feat/clinic merges into development.
        self.assertFalse(export.counts_pr("feat/a", "feat/clinic", "main", "Add a thing"))

    def test_a_pull_request_into_the_default_or_integration_branch_stays(self):
        for base in ("main", "development", "develop", "dev"):
            self.assertTrue(export.counts_pr("feat/a", base, "main", "Add a thing"), base)
        self.assertTrue(export.counts_pr("feat/a", "trunk", "trunk", "Add a thing"))

    def test_a_release_pull_request_into_the_default_branch_is_left_out(self):
        self.assertFalse(export.counts_pr("development", "main", "main", "Release: development into main"))

    def test_fetch_loc_skips_stacked_pull_requests(self):
        prs = [pr(date(2026, 12, 1), 3, 10, 1), pr(date(2026, 12, 1), 4, 500, 0, base="feat/clinic")]
        graphql = lambda search, first, cursor: {"issueCount": 2, "hasNext": False, "cursor": None, "nodes": prs}
        days = export.fetch_loc(graphql, date(2026, 12, 1), date(2026, 12, 1))
        self.assertEqual(days, {"2026-12-01": {"prs": 1, "added": 10, "deleted": 1}})


class FreezeWindowTests(unittest.TestCase):
    def test_days_freeze_before_the_30_day_transcript_cleanup(self):
        # ~/.claude-proxy has no cleanupPeriodDays, so Claude Code deletes its transcripts after 30 days.
        self.assertLess(export.FREEZE_AFTER_DAYS_LOCAL, 30)
        self.assertLess(export.FORCE_FREEZE_DAYS_LOCAL, 30)
        self.assertLess(export.FREEZE_AFTER_DAYS_LOCAL, export.FORCE_FREEZE_DAYS_LOCAL)


def pr(day, hour, added, deleted, head="feat/a", title="Add", base="main"):
    when = datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)
    return {"mergedAt": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "additions": added, "deletions": deleted, "headRefName": head, "title": title,
            "baseRefName": base, "repository": {"defaultBranchRef": {"name": "main"}}}


class FakeGitHub:
    """A search that, like GitHub, reports the true count but returns at most 1000 rows per query."""

    def __init__(self, prs, drop_one=False):
        self.prs, self.drop_one, self.queries = prs, drop_one, []

    def __call__(self, search, first, cursor):
        self.queries.append((search, first, cursor))
        low, high = re.search(r"merged:(\d{4}-\d\d-\d\d)\.\.(\d{4}-\d\d-\d\d)", search).groups()
        hits = [p for p in self.prs if low <= p["mergedAt"][:10] <= high]
        start = int(cursor or 0)
        page = hits[start:min(start + first, 1000)]
        if self.drop_one and len(page) > 1:
            page = page[:-1]
        end = start + first
        return {"issueCount": len(hits), "hasNext": end < min(len(hits), 1000), "cursor": str(end), "nodes": page}


class LinesCountTests(unittest.TestCase):
    first, last = TODAY - timedelta(days=181), TODAY

    def test_a_window_with_more_than_1000_results_is_split_and_the_rows_equal_the_counts(self):
        prs = []
        for i in range(2600):
            prs.append(pr(self.first + timedelta(days=i % 182), 10, 10, 1))
        github = FakeGitHub(prs)
        days = export.fetch_loc(github, self.first, self.last)
        self.assertEqual(sum(d["prs"] for d in days.values()), 2600)
        self.assertEqual(sum(d["added"] for d in days.values()), 26000)
        self.assertGreater(len({q[0] for q in github.queries}), 3)  # it split the window

    def test_a_missing_row_refuses_the_run(self):
        prs = [pr(self.first + timedelta(days=i % 182), 10, 10, 1) for i in range(50)]
        with self.assertRaises(export.LocError):
            export.fetch_loc(FakeGitHub(prs, drop_one=True), self.first, self.last)

    def test_one_day_with_1000_results_refuses_the_run(self):
        prs = [pr(self.last, 10, 1, 0) for _ in range(1000)]
        with self.assertRaises(export.LocError):
            export.fetch_loc(FakeGitHub(prs), self.first, self.last)

    def test_the_day_is_the_dhaka_date_and_release_prs_are_left_out(self):
        prs = [pr(date(2026, 12, 1), 20, 30, 4),  # 20:00 UTC is 02:00 on 2 Dec in Dhaka
               pr(date(2026, 12, 1), 5, 7, 1),
               pr(date(2026, 12, 1), 6, 99999, 0, head="release/dev-into-main"),
               pr(date(2026, 12, 1), 6, 88888, 0, title="Merge main into dev")]
        days = export.fetch_loc(FakeGitHub(prs), self.first, self.last)
        self.assertEqual(days, {"2026-12-01": {"prs": 1, "added": 7, "deleted": 1},
                                "2026-12-02": {"prs": 1, "added": 30, "deleted": 4}})

    def test_the_file_holds_no_names_and_no_numbers_of_pull_requests(self):
        text = export.loc_text({"2026-12-01": {"prs": 1, "added": 7, "deleted": 1}})
        self.assertEqual(json.loads(text), {"version": 1, "days": {"2026-12-01": {"prs": 1, "added": 7, "deleted": 1}}})

    def test_a_pull_request_before_the_window_is_not_counted(self):
        prs = [pr(self.first - timedelta(days=1), 3, 5, 5), pr(self.first, 3, 6, 0)]
        days = export.fetch_loc(FakeGitHub(prs), self.first, self.last)
        self.assertEqual(sum(d["added"] for d in days.values()), 6)


class RetryTests(unittest.TestCase):
    ANSWER = json.dumps({"data": {"search": {"issueCount": 3, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}})

    def test_a_502_from_github_is_tried_again(self):
        calls = [export.GhError("gh: HTTP 502"), export.GhError("gh: HTTP 504"), self.ANSWER]

        def fake(args, body=None):
            item = calls.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        with mock.patch.object(export, "_gh", fake), mock.patch.object(export.time, "sleep") as sleep:
            self.assertEqual(export.gh_graphql("q", 1, None)["issueCount"], 3)
        self.assertEqual(sleep.call_count, 2)

    def test_another_error_is_not_tried_again(self):
        with mock.patch.object(export, "_gh", side_effect=export.GhError("gh: HTTP 401")), mock.patch.object(export.time, "sleep"):
            with self.assertRaises(export.GhError):
                export.gh_graphql("q", 1, None)


class MachineFileTests(unittest.TestCase):
    def test_the_file_holds_frozen_days_and_live_days_of_the_window_only(self):
        saved = Ledger({date(2026, 11, 1): [row("claude", OPUS, 5, 0.5)], date(2025, 1, 1): [row("claude", OPUS, 1, 0.1)]},
                       date(2025, 1, 1))
        live = {date(2026, 11, 1): [row("claude", OPUS, 99, 9.0)], date(2026, 12, 7): [row("codex", "gpt-5", 8, 0.8)]}
        out = export.machine_ledger(saved, live, TODAY)
        self.assertEqual(sorted(out.days), [date(2026, 11, 1), date(2026, 12, 7)])
        self.assertEqual(out.days[date(2026, 11, 1)], [row("claude", OPUS, 5, 0.5)])  # a frozen day is never replaced by live data
        self.assertLessEqual(out.start, date(2026, 11, 1))
        history.parse(history.dump(out))  # the layout loads again

    def test_a_bad_machine_file_refuses_the_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "machines").mkdir()
            (tmp / "machines" / "a.json").write_text('{"version": 1, "days": {"2026-12-01": [{"tool": "/Users/x", "model": "m", "tokens": 1, "cost_usd": 0}]}}')
            with self.assertRaises(LedgerError):
                render_cli.build_cards(tmp, TODAY)

    def test_the_machine_name_is_checked(self):
        for bad in ("../x", "a b", "", "A/B"):
            with self.assertRaises(ValueError):
                export.check_machine(bad)
        self.assertEqual(export.check_machine("phoenix-pc"), "phoenix-pc")


class FakeGh:
    """Stands in for the `gh` call: a small branch store."""

    def __init__(self, files=None, branch=True):
        self.files, self.branch, self.calls = dict(files or {}), branch, []

    def __call__(self, args, body=None):
        self.calls.append((tuple(args), body))
        kind = args[0]
        if kind == "get-file":
            if not self.branch or args[1] not in self.files:
                return None
            data, sha = self.files[args[1]]
            return {"sha": sha, "content": base64.b64encode(data).decode()}
        if kind == "has-branch":
            return self.branch
        if kind == "create-branch":
            self.branch = True
            self.files[args[1]] = (base64.b64decode(body["content"]), "sha-new")
            return True
        if kind == "put-file":
            self.files[args[1]] = (base64.b64decode(body["content"]), "sha-next")
            return True
        raise AssertionError(kind)


class PushTests(unittest.TestCase):
    def test_unchanged_bytes_push_nothing(self):
        gh = FakeGh({"machines/mac.json": (b"same\n", "s1")})
        self.assertFalse(export.push_file(gh, "machines/mac.json", b"same\n"))
        self.assertEqual([c for c in gh.calls if c[0][0] in ("put-file", "create-branch")], [])

    def test_changed_bytes_are_put_with_the_old_sha(self):
        gh = FakeGh({"machines/mac.json": (b"old\n", "s1")})
        self.assertTrue(export.push_file(gh, "machines/mac.json", b"new\n"))
        put = [c for c in gh.calls if c[0][0] == "put-file"][0]
        self.assertEqual(put[1]["sha"], "s1")
        self.assertEqual(put[1]["branch"], export.BRANCH)

    def test_a_missing_branch_is_created_as_an_orphan_with_the_file(self):
        gh = FakeGh(branch=False)
        self.assertTrue(export.push_file(gh, "machines/mac.json", b"first\n"))
        self.assertTrue(gh.branch)
        self.assertEqual(gh.files["machines/mac.json"][0], b"first\n")


if __name__ == "__main__":
    unittest.main()
