"""The saved daily history and the six-month window. Every expected value is written out by hand."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from ai_usage_card import history
from ai_usage_card.history import Ledger, LedgerError, Row
from ai_usage_card.load import CacheError, Tokens, UsageRecord
from ai_usage_card.render import DARK, LIGHT, render, render_phone
from ai_usage_card.summarise import TIMEZONE, freeze, summarise
from tests import fixtures as fx

TODAY = date(2026, 10, 28)  # a Wednesday; today - 30 days is Mon 28 Sep, today - 29 days is Tue 29 Sep
OPUS = "claude-opus-5-5"


def at(month, day, hour, minute=0):
    """Epoch ms for a wall-clock time in Dhaka on 2026-month-day."""
    return int(datetime(2026, month, day, hour, minute, tzinfo=TIMEZONE).timestamp() * 1000)


def rec(when, tokens, cost, provider="claude", model=OPUS):
    """A live record: `when` is epoch ms, `tokens` all uncached input, `cost` the provider-reported dollars (no rate table needed)."""
    return UsageRecord(provider, when, model, None, "s", Tokens(tokens, 0, 0, 0, 0), cost, "standard", None)


def row(tool, model, tokens, cost):
    return Row(tool, model, tokens, cost)


def ledger_of(**days):
    """ledger_of(d0928=[row(...)]) keyed 'dMMDD' for brevity."""
    return Ledger({date(2026, int(k[1:3]), int(k[3:5])): rows for k, rows in days.items()})


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


class FreezeTests(Base):
    def records(self):
        return [
            rec(at(8, 31, 1, 0), 10, 0.1),                  # first record 01:00: a full first day
            rec(at(9, 10, 10), 100, 1.5),
            rec(at(9, 10, 14), 50, 0.5),                     # same day, same tool and model: one row
            rec(at(9, 10, 15), 7, 0.25, "codex", "gpt-6-luna"),
            rec(at(9, 28, 9), 40, 0.4),                      # exactly 30 days old: frozen
            rec(at(9, 29, 9), 30, 0.3),                      # 29 days old: stays live
            rec(at(10, 28, 1), 5, 0.05),
        ]

    def test_days_at_least_30_old_are_frozen_with_one_row_per_tool_and_model(self):
        frozen = freeze(self.records(), {}, TODAY, Ledger.empty(), through=date(2026, 10, 27))
        self.assertEqual(sorted(frozen.days), [date(2026, 8, 31), date(2026, 9, 10), date(2026, 9, 28)])
        self.assertEqual(frozen.days[date(2026, 9, 10)], [row("claude", OPUS, 150, 2.0), row("codex", "gpt-6-luna", 7, 0.25)])
        self.assertEqual(frozen.days[date(2026, 9, 28)], [row("claude", OPUS, 40, 0.4)])

    def test_a_saved_day_is_never_changed_and_freezing_twice_gives_the_same_ledger(self):
        saved = ledger_of(d0910=[row("claude", OPUS, 1, 0.01)])
        once = freeze(self.records(), {}, TODAY, saved, through=date(2026, 10, 27))
        self.assertEqual(once.days[date(2026, 9, 10)], [row("claude", OPUS, 1, 0.01)])  # live says 150, the saved 1 stays
        self.assertEqual(sorted(once.days), [date(2026, 8, 31), date(2026, 9, 10), date(2026, 9, 28)])
        self.assertEqual(freeze(self.records(), {}, TODAY, once, through=date(2026, 10, 27)), once)
        self.assertIs(freeze(self.records(), {}, TODAY, once, through=date(2026, 10, 27)), once)

    def test_nothing_is_frozen_past_the_day_t3_codes_cache_reaches_or_without_it(self):
        records = self.records()
        self.assertEqual(sorted(freeze(records, {}, TODAY, Ledger.empty(), through=date(2026, 9, 10)).days),
                         [date(2026, 8, 31), date(2026, 9, 10)])
        # Without T3 Code's caches, only days 50 or more days old (on or before 8 Sep) are frozen: Claude Code's
        # cleanup at 60 days would take them otherwise.
        self.assertEqual(freeze(records, {}, TODAY, Ledger.empty(), through=None), Ledger(
            {date(2026, 8, 31): [row("claude", OPUS, 10, 0.1)]}, date(2026, 8, 31)))
        self.assertEqual(sorted(freeze(records, {}, TODAY, Ledger.empty(), through=date(2026, 8, 1)).days), [date(2026, 8, 31)])

    def test_names_that_are_not_plain_are_frozen_as_other(self):
        records = [rec(at(8, 31, 1), 1, 0.0), rec(at(9, 1, 9), 3, 0.0, "/Users/x/tool", "stealth/ox-alpha"),
                   rec(at(9, 1, 9), 4, 0.0, "claude", "<synthetic>")]
        frozen = freeze(records, {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual(frozen.days[date(2026, 9, 1)], [row("other", "other", 3, 0.0)])
        self.assertNotIn("Users", history.dump(frozen))

    def test_a_negative_or_infinite_sum_is_frozen_as_zero_so_the_file_still_reads(self):
        records = [rec(at(9, 1, 9), 5, -0.25, "cursor", "cursor-auto"), rec(at(9, 1, 1), 3, float("inf"))]
        frozen = freeze(records, {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual(frozen.days[date(2026, 9, 1)], [row("claude", OPUS, 3, 0.0), row("cursor", "cursor-auto", 5, 0.0)])
        history.save(self.tmp / "history.json", frozen)
        self.assertEqual(history.load(self.tmp / "history.json"), frozen)

    def test_a_ledger_the_reader_would_refuse_is_never_written(self):
        path = self.tmp / "history.json"
        for bad in (Row("claude", OPUS, -1, 0.0), Row("claude", OPUS, 1, float("nan")), Row("claude", OPUS, 1, float("inf"))):
            with self.subTest(bad):
                with self.assertRaises(LedgerError):
                    history.save(path, Ledger({date(2026, 9, 1): [bad]}))
                self.assertEqual(list(self.tmp.iterdir()), [])

    def test_cursors_default_model_is_frozen_under_its_display_name(self):
        frozen = freeze([rec(at(8, 31, 1), 1, 0.0), rec(at(9, 1, 9), 3, 0.5, "cursor", "default")], {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual(frozen.days[date(2026, 9, 1)], [row("cursor", "cursor-auto", 3, 0.5)])


class FirstDayTests(Base):
    # The cleanup point for TODAY is 30 Aug (today - 59 days): these first days all fall after it.
    def test_a_first_day_after_the_cleanup_point_is_kept_whatever_hour_it_starts(self):
        # No file with a record on 1 Sep can have been deleted yet, so 1 Sep's afternoon is real use, not a cut-off day.
        records = [rec(at(9, 1, 15), 999, 9.0), rec(at(9, 2, 9), 20, 0.2), rec(at(9, 5, 9), 30, 0.3)]
        frozen = freeze(records, {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual((sorted(frozen.days), frozen.start), ([date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 5)], date(2026, 9, 1)))
        s = summarise(records, {}, TODAY, ledger=frozen)
        self.assertEqual((s.first_day, s.total_tokens), (date(2026, 9, 1), 1049))

    def test_the_first_full_day_is_saved_so_it_holds_once_its_transcript_is_deleted(self):
        records = [rec(at(9, 1, 15), 999, 9.0), rec(at(9, 5, 9), 30, 0.3)]
        frozen = freeze(records, {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual(frozen.start, date(2026, 9, 1))
        later = date(2026, 11, 2)  # 1 Sep's transcript is gone: the live data now starts on 5 Sep
        self.assertEqual(summarise(records[1:], {}, later, ledger=history.parse(history.dump(frozen))).first_day, date(2026, 9, 1))
        self.assertEqual(summarise(records[1:], {}, later).first_day, date(2026, 9, 5))  # without the saved start it moves

    def test_a_young_first_day_is_a_real_start(self):
        self.assertEqual(summarise([rec(at(10, 20, 15), 5, 0.1)], {}, TODAY).first_day, date(2026, 10, 20))

    def test_records_before_the_cleanup_point_do_not_start_the_history(self):
        # A resumed transcript keeps a lone 1 Aug message; the files of 2 Aug to 29 Aug may be gone, so 30 Aug starts.
        records = [rec(at(8, 1, 9), 7, 0.07), rec(at(8, 29, 9), 3, 0.03), rec(at(9, 4, 9), 30, 0.3),
                   rec(at(6, 1, 1), 50, 0.5, "codex", "gpt-6-luna")]  # Codex keeps its files: it cannot pull the start back either
        frozen = freeze(records, {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual((sorted(frozen.days), frozen.start), ([date(2026, 9, 4)], date(2026, 8, 30)))
        s = summarise(records, {}, TODAY, ledger=frozen)
        self.assertEqual((s.first_day, s.total_tokens), (date(2026, 8, 30), 30))


class LongHistoryToolTests(Base):
    def test_cursor_days_before_the_file_based_tools_start_do_not_move_the_start(self):
        records = [rec(at(8, 31, 10), 999, 9.0, "cursor", "cursor-auto"),   # Cursor's server keeps more than the 60-day files
                   rec(at(9, 1, 15), 888, 8.0),                              # Claude Code's oldest day
                   rec(at(9, 2, 9), 20, 0.2), rec(at(9, 2, 10), 5, 0.05, "cursor", "cursor-auto")]
        frozen = freeze(records, {}, TODAY, Ledger.empty(), through=TODAY)
        self.assertEqual(sorted(frozen.days), [date(2026, 9, 1), date(2026, 9, 2)])
        s = summarise(records, {}, TODAY, ledger=frozen)
        self.assertEqual((s.first_day, s.total_tokens, [(t.label, t.tokens) for t in s.tools]),
                         (date(2026, 9, 1), 913, [("Claude Code", 908), ("Cursor", 5)]))

    def test_with_only_cursor_data_it_sets_the_start_itself_but_not_before_the_cleanup_point(self):
        self.assertEqual(summarise([rec(at(9, 3, 1), 7, 0.1, "cursor", "cursor-auto")], {}, TODAY).first_day, date(2026, 9, 3))
        self.assertEqual(summarise([rec(at(8, 17, 1), 7, 0.1, "cursor", "cursor-auto")], {}, TODAY).first_day, date(2026, 8, 30))


class WindowTests(Base):
    def test_a_day_is_counted_from_exactly_one_source_at_the_30_day_boundary(self):
        saved = ledger_of(
            d0920=[row("claude", OPUS, 11, 0.11)],
            d0928=[row("claude", OPUS, 5, 0.05)],    # 30 days old: the saved 5, not the live 100
            d0929=[row("claude", OPUS, 7, 0.07)],    # 29 days old: a stray entry, ignored; the live 30 counts
        )
        records = [rec(at(9, 28, 9), 100, 1.0), rec(at(9, 29, 9), 30, 0.3)]
        s = summarise(records, {}, TODAY, ledger=saved)
        self.assertEqual({d.day: d.tokens for d in s.daily if d.tokens}, {date(2026, 9, 20): 11, date(2026, 9, 28): 5, date(2026, 9, 29): 30})
        self.assertEqual(s.total_tokens, 46)
        self.assertAlmostEqual(s.total_cost_usd, 0.11 + 0.05 + 0.3, places=9)
        self.assertEqual(s.models[0].tokens, 46)

    def test_freezing_a_day_does_not_change_the_totals(self):
        records = [rec(at(8, 31, 1), 10, 0.1), rec(at(9, 28, 9), 100, 1.0), rec(at(9, 29, 9), 30, 0.3)]
        live = summarise(records, {}, TODAY)
        frozen = summarise(records, {}, TODAY, ledger=freeze(records, {}, TODAY, Ledger.empty(), through=TODAY))
        self.assertEqual((live.total_tokens, frozen.total_tokens), (140, 140))
        self.assertEqual([w.tokens for w in live.weekly], [w.tokens for w in frozen.weekly])

    def test_totals_tools_and_models_cover_ledger_and_live_days_together(self):
        saved = ledger_of(d0601=[row("claude", OPUS, 1000, 10.0), row("codex", "gpt-6-luna", 500, 1.0)])
        records = [rec(at(10, 27, 9), 200, 2.0), rec(at(10, 27, 10), 300, 3.0, "cursor", "cursor-auto")]
        s = summarise(records, {}, TODAY, ledger=saved)
        self.assertEqual(s.total_tokens, 2000)
        self.assertAlmostEqual(s.total_cost_usd, 16.0)
        self.assertEqual([(t.label, t.tokens) for t in s.tools], [("Claude Code", 1200), ("Codex", 500), ("Cursor", 300)])
        self.assertEqual([(m.label, m.tokens) for m in s.models], [(OPUS, 1200), ("gpt-6-luna", 500), ("cursor-auto", 300)])

    def test_the_label_is_since_the_first_day_until_the_history_reaches_back_six_months(self):
        saved = ledger_of(d0828=[row("claude", OPUS, 1000, 10.0)])
        s = summarise([], {}, TODAY, ledger=saved)
        self.assertEqual((s.full_window, s.first_day), (False, date(2026, 8, 28)))
        for draw in (render, render_phone):
            for theme in (LIGHT, DARK):
                svg = draw(s, theme)
                ET.fromstring(svg)
                self.assertIn(">AI USAGE · SINCE 28 AUG 2026<", svg)
                self.assertNotIn("LAST 6 MONTHS", svg)
                self.assertIn('aria-label="AI usage since 28 Aug 2026: 1.0K tokens, $10.00 API-equivalent"', svg)

    def test_the_label_switches_to_last_six_months_on_the_day_the_history_covers_182_days(self):
        # the 182-day window ending 28 Oct 2026 starts 30 Apr 2026
        just_short = summarise([], {}, TODAY, ledger=ledger_of(d0501=[row("claude", OPUS, 1, 0.0)]))
        self.assertEqual((just_short.full_window, just_short.first_day), (False, date(2026, 5, 1)))
        full = summarise([], {}, TODAY, ledger=ledger_of(d0430=[row("claude", OPUS, 1, 0.0)], d0429=[row("claude", OPUS, 90, 0.0)]))
        self.assertEqual((full.full_window, full.first_day, len(full.daily), full.total_tokens), (True, date(2026, 4, 30), 182, 1))  # 29 Apr is out
        for draw in (render, render_phone):
            for theme in (LIGHT, DARK):
                svg = draw(full, theme)
                self.assertIn(">AI USAGE · LAST 6 MONTHS<", svg)
                self.assertNotIn("SINCE", svg)
                self.assertIn('aria-label="AI usage over the last 6 months: 1 tokens, $0 API-equivalent"', svg)

    def test_a_history_older_than_the_window_rolls_off_its_oldest_days(self):
        s = summarise([], {}, date(2026, 11, 1), ledger=ledger_of(d0430=[row("claude", OPUS, 8, 0.0)], d0501=[row("claude", OPUS, 9, 0.0)]))
        self.assertEqual((s.first_day, s.total_tokens, s.full_window), (date(2026, 5, 4), 0, True))


class WeeklyChartTests(Base):
    def summary(self):
        records = [
            rec(at(10, 11, 12), 10, 0.1),       # Sun 11 Oct
            rec(at(10, 12, 0, 30), 20, 0.2),    # Mon 12 Oct, half past midnight in Dhaka (still Sunday in UTC): this week
            rec(at(10, 18, 23, 30), 30, 0.3),   # Sun 18 Oct, 11:30 pm Dhaka: still the week of 12 Oct
            rec(at(10, 19, 0, 30), 40, 0.4),    # Mon 19 Oct 00:30 Dhaka (Sunday 18:30 UTC): the next week
            rec(at(10, 27, 9), 60, 0.6),
            rec(at(10, 28, 9), 70, 0.7),
        ]
        return summarise(records, {}, TODAY)

    def test_weeks_start_on_monday_in_dhaka_and_the_partial_ends_are_clipped_to_the_window(self):
        weeks = [(w.first, w.last, w.tokens, round(w.cost_usd, 9), w.current) for w in self.summary().weekly]
        self.assertEqual(weeks, [
            (date(2026, 10, 11), date(2026, 10, 11), 10, 0.1, False),   # the window starts on a Sunday: a one-day week
            (date(2026, 10, 12), date(2026, 10, 18), 50, 0.5, False),
            (date(2026, 10, 19), date(2026, 10, 25), 40, 0.4, False),
            (date(2026, 10, 26), date(2026, 10, 28), 130, 1.3, True),   # this week, Mon to today (Wed)
        ])

    def test_the_weeks_add_up_to_the_days_and_the_total(self):
        s = self.summary()
        self.assertEqual((sum(w.tokens for w in s.weekly), sum(d.tokens for d in s.daily), s.total_tokens), (230, 230, 230))

    def test_a_full_window_has_27_bars_and_an_empty_week_is_a_stub(self):
        s = summarise([rec(at(10, 28, 9), 5, 0.0)], {}, TODAY, ledger=ledger_of(d0430=[row("claude", OPUS, 9, 0.0)]))
        self.assertEqual((len(s.weekly), s.weekly[0].first, s.weekly[-1].last), (27, date(2026, 4, 30), TODAY))  # Thu 30 Apr to Wed 28 Oct
        svg = render(s, DARK)
        self.assertEqual(svg.count('height="1.5"'), 25)  # 27 weeks, two with usage

    def test_only_the_current_week_is_drawn_muted_with_a_title_that_says_so_far(self):
        for draw in (render, render_phone):
            svg = draw(self.summary(), DARK)
            self.assertEqual(len(re.findall(r'fill-opacity="0.4"', svg)), 1)
            self.assertIn("<title>26 Oct to 28 Oct (so far): 130, $1.30</title>", svg)
            self.assertIn("<title>12 Oct to 18 Oct: 50, $0.50</title>", svg)
            self.assertIn("<title>11 Oct: 10, $0.10</title>", svg)
            self.assertIn("TOKENS PER WEEK", svg)
            self.assertNotIn("TOKENS PER DAY", svg)
            self.assertIn("peak 130", svg)

    def test_both_layouts_keep_their_size(self):
        s = self.summary()
        self.assertEqual((ET.fromstring(render(s, DARK)).get("width"), ET.fromstring(render(s, DARK)).get("height")), ("840", "392"))
        self.assertEqual(ET.fromstring(render_phone(s, LIGHT)).get("width"), "400")


class LedgerFileTests(Base):
    def test_a_ledger_round_trips_and_is_written_by_rename(self):
        path = self.tmp / "sub" / "history.json"
        saved = ledger_of(d0910=[row("codex", "gpt-6-luna", 7, 0.25), row("claude", OPUS, 150, 2.0)])
        history.save(path, saved)
        self.assertEqual(json.loads(path.read_text()), {"version": 1, "days": {"2026-09-10": [
            {"tool": "claude", "model": OPUS, "tokens": 150, "cost_usd": 2.0},
            {"tool": "codex", "model": "gpt-6-luna", "tokens": 7, "cost_usd": 0.25}]}})
        self.assertEqual(history.load(path).days, {date(2026, 9, 10): [row("claude", OPUS, 150, 2.0), row("codex", "gpt-6-luna", 7, 0.25)]})
        self.assertEqual([p.name for p in path.parent.iterdir()], ["history.json"])  # no temporary file left

    def test_a_failed_write_leaves_the_old_file_whole_and_no_temporary_file(self):
        path = self.tmp / "history.json"
        history.save(path, ledger_of(d0910=[row("claude", OPUS, 1, 0.0)]))
        before = path.read_bytes()
        with mock.patch.object(history.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                history.save(path, ledger_of(d0910=[row("claude", OPUS, 2, 0.0)]))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["history.json"])

    def test_a_missing_file_is_an_empty_ledger(self):
        self.assertEqual(history.load(self.tmp / "nope.json"), Ledger.empty())

    def test_every_kind_of_damage_is_refused(self):
        row_ok = {"tool": "claude", "model": OPUS, "tokens": 1, "cost_usd": 0.5}
        bad = {
            "not json": "{nope",
            "empty file": "",
            "a list": "[]",
            "wrong version": json.dumps({"version": 2, "days": {}}),
            "no days": json.dumps({"version": 1}),
            "extra key": json.dumps({"version": 1, "days": {}, "note": "x"}),
            "bad date": json.dumps({"version": 1, "days": {"28/08/2026": [row_ok]}}),
            "compact date": json.dumps({"version": 1, "days": {"20260828": [row_ok]}}),
            "rows not a list": json.dumps({"version": 1, "days": {"2026-08-28": row_ok}}),
            "missing field": json.dumps({"version": 1, "days": {"2026-08-28": [{"tool": "claude", "model": OPUS, "tokens": 1}]}}),
            "extra field": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, path="/x")]}}),
            "negative tokens": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, tokens=-1)]}}),
            "fractional tokens": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, tokens=1.5)]}}),
            "boolean tokens": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, tokens=True)]}}),
            "string cost": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, cost_usd="1")]}}),
            "a path as the model": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, model="/Users/x/secret")]}}),
            "an id as the tool": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, tool="msg_abc")]}}),
            "a name ending in a newline": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, model="gpt-6\n")]}}),
            "a huge integer cost": '{"version": 1, "days": {"2026-08-28": [{"tool": "claude", "model": "m", "tokens": 1, "cost_usd": 1%s}]}}' % ("0" * 400),
            "huge tokens": json.dumps({"version": 1, "days": {"2026-08-28": [dict(row_ok, tokens=2 ** 60)]}}),
            "infinite cost": '{"version": 1, "days": {"2026-08-28": [{"tool": "claude", "model": "m", "tokens": 1, "cost_usd": Infinity}]}}',
            "bad start": json.dumps({"version": 1, "start": "soon", "days": {}}),
            "a day before the start": json.dumps({"version": 1, "start": "2026-08-29", "days": {"2026-08-28": [row_ok]}}),
        }
        for name, text in bad.items():
            with self.subTest(name):
                path = self.tmp / "history.json"
                path.write_text(text)
                with self.assertRaises(LedgerError):
                    history.load(path)
        (self.tmp / "history.json").write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(LedgerError):
            history.load(self.tmp / "history.json")
        with self.assertRaises(LedgerError):
            history.load(self.tmp)  # a folder where the file should be
