"""Tests for the all-time window and the backfill from Claude Code's stats file (`stats-cache.json`)."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import export
import render as render_cli
from ai_usage_card import history, summarise as summary_module
from ai_usage_card.history import Ledger, Row
from ai_usage_card.load import Tokens, UsageRecord
from ai_usage_card.pricing import parse_rate_table
from ai_usage_card.render import DARK, render, render_phone
from ai_usage_card.summarise import TIMEZONE, summarise

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
TODAY = date(2026, 12, 8)
LAST = date(2026, 10, 14)  # lastComputedDate of the stats files below
# Opus: 1000 input at 1e-6, 1000 output at 1e-5, 8000 cache read at 1e-7 = $0.0118 for 10000 tokens, so $1.18e-6 a token.
RATES = parse_rate_table({OPUS: {"input_cost_per_token": 1e-6, "output_cost_per_token": 1e-5,
                                 "cache_read_input_token_cost": 1e-7, "cache_creation_input_token_cost": 2e-6}})
BLEND = 0.0118 / 10000


def stats(days, last=LAST, version=5, models=None):
    """A stats file. `days` maps an ISO date to {model: tokens}."""
    usage = models if models is not None else {OPUS: {"inputTokens": 1000, "outputTokens": 1000, "cacheReadInputTokens": 8000,
                                                      "cacheCreationInputTokens": 0, "costUSD": 99}}
    return {"version": version, "lastComputedDate": last.isoformat(),
            "dailyModelTokens": [{"date": key, "tokensByModel": value} for key, value in days.items()],
            "modelUsage": usage, "longestSession": {"sessionId": "must-never-be-read"}}


def ledger(days, start=None):
    return Ledger({date.fromisoformat(k): v for k, v in days.items()}, date.fromisoformat(start) if start else None)


def claude_total(result, day):
    return sum(r.tokens for r in result.ledger.days[date.fromisoformat(day)] if r.tool == "claude")


class BackfillRuleTests(unittest.TestCase):
    def fill(self, base, documents, newest=TODAY):
        return export.backfill_from_stats(base, documents, RATES, newest)

    def test_a_day_with_a_larger_stats_total_is_replaced_and_priced_at_the_blended_rate(self):
        base = ledger({"2026-09-01": [Row("claude", OPUS, 100, 0.5)]}, "2026-09-01")
        result = self.fill(base, [stats({"2026-09-01": {OPUS: 5000000, SONNET: 1000}})])
        rows = {r.model: r for r in result.ledger.days[date(2026, 9, 1)]}
        self.assertEqual(rows[OPUS].tokens, 5000000)
        self.assertAlmostEqual(rows[OPUS].cost_usd, 5000000 * BLEND, places=6)
        self.assertEqual(rows[SONNET].tokens, 1000)
        self.assertEqual(rows[SONNET].cost_usd, 0.0)  # no rate: $0, as in the tool
        self.assertEqual((result.replaced, result.before, result.after), (1, 100, 5001000))

    def test_a_day_with_a_smaller_stats_total_is_kept(self):
        base = ledger({"2026-09-01": [Row("claude", OPUS, 9000, 0.5)]}, "2026-09-01")
        result = self.fill(base, [stats({"2026-09-01": {OPUS: 8999}})])
        self.assertEqual(result.ledger, base)
        self.assertEqual(result.replaced, 0)

    def test_an_equal_stats_total_is_kept(self):
        base = ledger({"2026-09-01": [Row("claude", OPUS, 9000, 0.5)]}, "2026-09-01")
        self.assertEqual(self.fill(base, [stats({"2026-09-01": {OPUS: 9000}})]).ledger, base)

    def test_a_day_after_the_last_computed_date_is_never_touched(self):
        base = ledger({"2026-10-15": [Row("claude", OPUS, 10, 0.1)]}, "2026-10-15")
        result = self.fill(base, [stats({"2026-10-15": {OPUS: 5000}, "2026-10-16": {OPUS: 7000}})])
        self.assertEqual(result.ledger, base)

    def test_a_day_after_the_newest_day_allowed_is_never_touched(self):
        base = ledger({"2026-09-01": [Row("claude", OPUS, 10, 0.1)]}, "2026-09-01")
        result = self.fill(base, [stats({"2026-09-01": {OPUS: 5000}, "2026-09-02": {OPUS: 5000}})], newest=date(2026, 9, 1))
        self.assertEqual(claude_total(result, "2026-09-01"), 5000)
        self.assertNotIn(date(2026, 9, 2), result.ledger.days)

    def test_the_rows_of_other_tools_stay(self):
        base = ledger({"2026-09-01": [Row("claude", OPUS, 100, 0.5), Row("codex", "gpt-6-luna", 777, 1.5)]}, "2026-09-01")
        result = self.fill(base, [stats({"2026-09-01": {OPUS: 5000}})])
        rows = result.ledger.days[date(2026, 9, 1)]
        self.assertIn(Row("codex", "gpt-6-luna", 777, 1.5), rows)
        self.assertEqual([r.tokens for r in rows if r.tool == "claude"], [5000])
        self.assertEqual(result.before, 877)

    def test_two_stats_files_add_up(self):
        result = self.fill(ledger({}, "2026-09-05"), [stats({"2026-09-01": {OPUS: 3000}}), stats({"2026-09-01": {OPUS: 4000}})])
        self.assertEqual(claude_total(result, "2026-09-01"), 7000)
        self.assertAlmostEqual(result.ledger.days[date(2026, 9, 1)][0].cost_usd, 7000 * BLEND, places=6)

    def test_a_file_that_ends_earlier_adds_nothing_after_its_own_last_day(self):
        early = stats({"2026-09-01": {OPUS: 3000}, "2026-09-10": {OPUS: 9}}, last=date(2026, 9, 5))
        result = self.fill(ledger({}, "2026-09-05"), [early, stats({"2026-09-10": {OPUS: 4000}})])
        self.assertEqual(claude_total(result, "2026-09-10"), 4000)

    def test_a_day_that_only_the_stats_file_holds_is_added_and_the_start_moves_back(self):
        result = self.fill(ledger({"2026-09-23": [Row("claude", OPUS, 10, 0.1)]}, "2026-09-23"),
                           [stats({"2026-09-20": {OPUS: 600}, "2026-09-23": {OPUS: 5}})])
        self.assertEqual(claude_total(result, "2026-09-20"), 600)
        self.assertEqual(result.ledger.start, date(2026, 9, 20))
        self.assertEqual(claude_total(result, "2026-09-23"), 10)

    def test_the_start_stays_when_nothing_is_replaced(self):
        base = ledger({"2026-09-23": [Row("claude", OPUS, 10, 0.1)]}, "2026-09-23")
        self.assertEqual(self.fill(base, [stats({})]).ledger.start, date(2026, 9, 23))

    def test_a_second_run_changes_nothing(self):
        once = self.fill(ledger({}, "2026-09-05"), [stats({"2026-09-01": {OPUS: 3000}})])
        again = self.fill(once.ledger, [stats({"2026-09-01": {OPUS: 3000}})])
        self.assertEqual((again.ledger, again.replaced), (once.ledger, 0))

    def test_a_model_with_no_modelusage_costs_nothing(self):
        result = self.fill(ledger({}, "2026-09-05"), [stats({"2026-09-01": {"mystery-9": 500}})])
        self.assertEqual(result.ledger.days[date(2026, 9, 1)], [Row("claude", "mystery-9", 500, 0.0)])

    def test_the_synthetic_model_is_dropped_as_in_the_tool(self):
        result = self.fill(ledger({}, "2026-09-05"), [stats({"2026-09-01": {"<synthetic>": 99, OPUS: 5}})])
        self.assertEqual([r.model for r in result.ledger.days[date(2026, 9, 1)]], [OPUS])


class BadFileTests(unittest.TestCase):
    GOOD = {"2026-09-01": {OPUS: 5000}}

    def run_bad(self, bad):
        with self.assertLogs("tan7vir-usage", "WARNING") as logs:
            result = export.backfill_from_stats(ledger({}, "2026-09-05"), [bad, stats(self.GOOD)], RATES, TODAY)
        self.assertEqual(claude_total(result, "2026-09-01"), 5000)  # the good file still counts
        self.assertEqual(len(logs.records), 1)
        text = logs.output[0]
        for secret in ("/Users", "must-never-be-read", "evil"):
            self.assertNotIn(secret, text)
        return text

    def test_an_unknown_version_is_skipped(self):
        self.run_bad(stats(self.GOOD, version=6))

    def test_a_bad_date_is_skipped(self):
        self.run_bad(stats({"2026-13-01": {OPUS: 5}}))
        self.run_bad(stats({"2026-9-1": {OPUS: 5}}))

    def test_a_bad_last_computed_date_is_skipped(self):
        bad = stats(self.GOOD)
        bad["lastComputedDate"] = "yesterday"
        self.run_bad(bad)

    def test_a_negative_number_is_skipped(self):
        self.run_bad(stats({"2026-09-01": {OPUS: -1}}))
        self.run_bad(stats(self.GOOD, models={OPUS: {"inputTokens": -5, "outputTokens": 0, "cacheReadInputTokens": 0,
                                                     "cacheCreationInputTokens": 0}}))

    def test_a_number_that_is_not_a_whole_count_is_skipped(self):
        self.run_bad(stats({"2026-09-01": {OPUS: 1.5}}))
        self.run_bad(stats({"2026-09-01": {OPUS: True}}))

    def test_a_model_name_the_privacy_filter_refuses_is_skipped_and_never_printed(self):
        self.run_bad(stats({"2026-09-01": {"/Users/evil/path": 5}}))

    def test_a_file_that_is_not_an_object_or_lacks_a_field_is_skipped(self):
        self.run_bad([1, 2])
        self.run_bad({"version": 5})
        self.run_bad(dict(stats(self.GOOD), dailyModelTokens="x"))
        self.run_bad(dict(stats(self.GOOD), modelUsage=[]))

    def test_the_same_day_twice_in_one_file_is_skipped(self):
        bad = stats(self.GOOD)
        bad["dailyModelTokens"].append({"date": "2026-09-01", "tokensByModel": {OPUS: 1}})
        self.run_bad(bad)


class StatsDocumentTests(unittest.TestCase):
    def test_a_stats_file_beside_projects_is_read_once_even_when_listed_twice(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "claude"
            (home / "projects").mkdir(parents=True)
            (home / "stats-cache.json").write_text(json.dumps(stats({"2026-09-01": {OPUS: 5}})), encoding="utf-8")
            (Path(folder) / "none" / "projects").mkdir(parents=True)
            documents = export.stats_documents([home / "projects", home / "projects" / ".." / "projects", Path(folder) / "none" / "projects"])
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]["version"], 5)

    def test_a_file_that_cannot_be_parsed_gives_one_warning_without_the_path(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "claude"
            (home / "projects").mkdir(parents=True)
            (home / "stats-cache.json").write_text("{not json", encoding="utf-8")
            with self.assertLogs("tan7vir-usage", "WARNING") as logs:
                documents = export.stats_documents([home / "projects"])
        self.assertEqual(documents, [])
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn(folder, logs.output[0])


def record(day, tokens=1000):
    stamp = int(datetime(day.year, day.month, day.day, 12, tzinfo=TIMEZONE).timestamp() * 1000)
    return UsageRecord("claude", stamp, OPUS, None, "s", Tokens(tokens, 0, 0, 0, 0), None, "standard", None)


class RunTests(unittest.TestCase):
    """`export.main` with the machine's reads replaced: the window, the lines-added start and the backfill together."""
    NOW = datetime(2026, 12, 8, 4, 0, tzinfo=TIMEZONE)

    def run_main(self, folder, records, roots, extra=()):
        out, hist = Path(folder) / "out", Path(folder) / "history.json"
        names = ("WINDOW_DAYS", "CLEANUP_DAYS", "FREEZE_AFTER_DAYS", "FORCE_FREEZE_DAYS")
        saved_settings = {n: getattr(summary_module, n) for n in names}  # export.main sets them for its run
        try:
            with mock.patch.object(export, "gather", return_value=(records, None, roots)), \
                 mock.patch.object(export, "load_rates", return_value=RATES), \
                 mock.patch.object(export, "fetch_loc", return_value={}) as fetch:
                code = export.main(["--machine", "mac", "--loc", "--out", str(out), "--history", str(hist),
                                    "--userdata", str(Path(folder) / "u")] + list(extra), now=self.NOW)
        finally:
            for n, value in saved_settings.items():
                setattr(summary_module, n, value)
        return code, history.load(out / "mac.json"), hist, fetch

    def test_the_window_shows_a_day_older_than_182_days_and_loc_starts_at_loc_since(self):
        old = TODAY - timedelta(days=300)
        with tempfile.TemporaryDirectory() as folder:
            code, machine, _, fetch = self.run_main(folder, [record(old), record(TODAY - timedelta(days=2))], [])
        self.assertEqual(code, 0)
        self.assertIn(old, machine.days)
        self.assertEqual(fetch.call_args[0][1:], (export.LOC_SINCE, TODAY))
        self.assertEqual(export.LOC_SINCE, date(2025, 1, 1))

    def test_the_run_fills_the_machine_file_and_the_history_and_backs_up_the_old_history(self):
        day = date(2026, 9, 21)
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "claude"
            (home / "projects").mkdir(parents=True)
            (home / "stats-cache.json").write_text(json.dumps(stats({day.isoformat(): {OPUS: 5000},
                                                                      "2026-09-22": {OPUS: 7}})), encoding="utf-8")
            hist = Path(folder) / "history.json"
            history.save(hist, Ledger({date(2026, 9, 22): [Row("claude", OPUS, 70, 0.1)]}, date(2026, 9, 22)))
            before = hist.read_text(encoding="utf-8")
            with self.assertLogs("tan7vir-usage", "INFO") as logs:
                code, machine, _, _ = self.run_main(folder, [record(TODAY - timedelta(days=1))], [home / "projects"])
            self.assertEqual(code, 0)
            saved = history.load(hist)
            backups = list(Path(folder).glob("history.json.*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), before)
        for result in (machine, saved):
            self.assertEqual(sum(r.tokens for r in result.days[day]), 5000)
            self.assertEqual(result.start, day)
        self.assertEqual(sum(r.tokens for r in saved.days[date(2026, 9, 22)]), 70)  # the larger machine day stays
        line = [text for text in logs.output if "stats" in text and "replaced" in text]
        self.assertEqual(len(line), 1)
        self.assertRegex(line[0], r"1 days? replaced")
        self.assertNotIn(folder, line[0])

    def test_a_bad_stats_file_never_fails_the_run(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "claude"
            (home / "projects").mkdir(parents=True)
            (home / "stats-cache.json").write_text("[]", encoding="utf-8")
            code, machine, hist, _ = self.run_main(folder, [record(TODAY - timedelta(days=1))], [home / "projects"])
            self.assertEqual(code, 0)
            self.assertEqual(list(Path(folder).glob("*.bak")), [])


def long_summary(weeks):
    """A summary of `weeks` full weeks that end today, drawn with the window of this tool (1100 days)."""
    first = week_monday(TODAY) - timedelta(weeks=weeks - 1)
    days = {first + timedelta(days=i): [Row("claude", OPUS, 1000000 * (1 + i % 9), 1.0 + i % 5)]
            for i in range((TODAY - first).days + 1)}
    with mock.patch.object(summary_module, "WINDOW_DAYS", 1100):
        return summarise([], {}, TODAY, None, Ledger(days, first), final=True)


def week_monday(day):
    return day - timedelta(days=day.weekday())


def bar_widths(svg):
    return [float(m.group(1)) for m in re.finditer(r'<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="[\d.]+" rx="2"', svg)]


class WindowTests(unittest.TestCase):
    def test_the_card_reads_since_the_first_day_when_it_is_older_than_182_days(self):
        old = TODAY - timedelta(days=300)
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder) / "data"
            (data / "machines").mkdir(parents=True)
            history.save(data / "machines" / "mac.json", Ledger({old: [Row("claude", OPUS, 5, 0.1)],
                                                                 TODAY: [Row("claude", OPUS, 5, 0.1)]}, old))
            old_window = summary_module.WINDOW_DAYS
            try:
                cards = render_cli.build_cards(data, TODAY)
            finally:
                summary_module.WINDOW_DAYS = old_window
        months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
        self.assertIn("SINCE %d %s %d" % (old.day, months[old.month - 1], old.year), cards["ai-usage-dark.svg"])
        self.assertNotIn("LAST 6 MONTHS", cards["ai-usage-dark.svg"])


class ChartTests(unittest.TestCase):
    def test_80_weeks_stay_readable_in_both_layouts_and_are_drawn_by_week(self):
        summary = long_summary(80)
        self.assertEqual(len(summary.weekly), 80)
        for svg in (render(summary, DARK), render_phone(summary, DARK)):
            widths = bar_widths(svg)
            self.assertEqual(len(widths), 80)
            self.assertGreaterEqual(min(widths), 2.0)
            self.assertIn("TOKENS PER WEEK", svg)

    def test_a_chart_with_bars_under_2_px_is_grouped_by_month(self):
        summary = long_summary(157)
        for svg in (render(summary, DARK), render_phone(summary, DARK)):
            widths = bar_widths(svg)
            self.assertGreaterEqual(min(widths), 2.0)
            self.assertLess(len(widths), 157)
            self.assertIn("TOKENS PER MONTH", svg)
            self.assertNotIn("TOKENS PER WEEK", svg)

    def test_the_month_bars_are_one_for_each_month_and_the_last_one_is_marked_so_far(self):
        summary = long_summary(157)
        svg = render(summary, DARK)
        self.assertEqual(len(re.findall(r"<title>[^<]*\(so far\)", svg)), 1)
        self.assertEqual(len(bar_widths(svg)), len({(d.day.year, d.day.month) for d in summary.daily}))


if __name__ == "__main__":
    unittest.main()
