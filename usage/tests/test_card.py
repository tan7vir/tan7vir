from __future__ import annotations

import errno
import json
import os
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ai_usage_card import history
from ai_usage_card.claude import _timestamp_ms, load_claude_records, transcript_files
from ai_usage_card.load import CacheError, claude_reply_key, load_records, load_t3
from ai_usage_card.pricing import load_rates, parse_rate_table, price
from ai_usage_card.privacy import PrivacyError, check_privacy
from ai_usage_card.render import DARK, LIGHT, fmt_cost, fmt_tokens, render, render_phone
from ai_usage_card.summarise import summarise
from tests import fixtures as fx

TODAY = date(2026, 10, 18)


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.userdata = fx.write_userdata(self.tmp / "userdata")
        self.projects = fx.write_projects(self.tmp / "projects")

    def summary(self):
        return summarise(load_records(self.userdata), load_rates(self.userdata), TODAY)


class LoadTests(Case):
    def test_duplicates_across_files_count_once(self):
        records = load_records(self.userdata)
        keys = [r.dedupe_key for r in records if r.dedupe_key]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sum(1 for r in records if r.provider == "codex"), 1)  # same rollout in two files

    def test_wrong_version_is_refused(self):
        scan = fx.scan_cache()
        scan["version"] = 4
        fx.write_userdata(self.userdata, scan=scan)
        with self.assertRaises(CacheError):
            load_records(self.userdata)

    def test_missing_and_unparsable_files_are_refused(self):
        (self.userdata / "usage-scan-cache-v5.json").write_text("{not json")
        with self.assertRaises(CacheError):
            load_records(self.userdata)
        (self.userdata / "usage-scan-cache-v5.json").unlink()
        with self.assertRaises(CacheError):
            load_records(self.userdata)

    def test_cursor_usage_counts_without_any_settings_file(self):
        self.assertFalse((self.userdata / "settings.json").exists())
        self.assertEqual([r.tokens.total for r in load_records(self.userdata) if r.provider == "cursor"], [3500])

    def test_every_cursor_key_counts_and_a_repeated_dedupe_key_counts_once(self):
        def entry(account, fetched, rows):
            return {"accountKey": account, "sinceMs": 0, "untilMs": fx.MTIME, "fetchedAtMs": fetched, "records": rows}
        t = fx.ms(10, 18, 3)
        cursor = {"version": 2, "strings": ["cursor-grok-4.6-high-fast", "s"], "accounts": {
            "api-key:aaa": entry("one", 5, [[t, 0, 1, 1000, 0, 0, 0, None, "cursor-account:one:1"],
                                           [t, 0, 1, 20, 0, 0, 0, None, "cursor-account:shared:1"]]),
            "api-key:bbb": entry("two", 6, [[t, 0, 1, 300, 0, 0, 0, None, "cursor-account:two:1"],
                                           [t, 0, 1, 20, 0, 0, 0, None, "cursor-account:shared:1"]]),
            "api-key:ccc": entry("two", 2, [[t, 0, 1, 9999, 0, 0, 0, None, "cursor-account:stale:1"]])}}
        fx.write_userdata(self.userdata, cursor=cursor)
        # one: 1000 + 20; two: 300 (its second copy of "shared" is dropped); the older entry of "two" is ignored
        self.assertEqual(sorted(r.tokens.total for r in load_records(self.userdata) if r.provider == "cursor"), [20, 300, 1000])

    def test_the_earliest_cursor_cache_end_holds_back_freezing(self):
        cursor = fx.cursor_cache()
        cursor["accounts"]["other"] = dict(cursor["accounts"]["keychain"], accountKey="o", untilMs=fx.ms(9, 1, 0), records=[])
        fx.write_userdata(self.userdata, cursor=cursor)
        self.assertEqual(load_t3(self.userdata)[2], fx.ms(9, 1, 0))

    def test_a_version_1_cursor_cache_is_still_read_when_there_is_no_version_2(self):
        fx.write_userdata(self.tmp / "userdata1", cursor_version=1)
        records = load_records(self.tmp / "userdata1")
        self.assertEqual([r.tokens.total for r in records if r.provider == "cursor"], [3500])

    def test_the_version_2_cursor_cache_wins_over_a_version_1_file_left_behind(self):
        old = fx.cursor_cache()
        old["accounts"]["keychain"]["records"] = [[fx.ms(10, 17, 3), 0, 1, 7, 0, 0, 0, None, "cursor-account:k:old"]]
        (self.userdata / "usage-cursor-account-cache-v1.json").write_text(json.dumps(dict(old, version=1)))
        self.assertEqual([r.tokens.total for r in load_records(self.userdata) if r.provider == "cursor"], [3500])

    def test_reads_a_version_9_cache_the_way_it_reads_version_5(self):
        v5 = sorted((r.provider, r.model, r.tokens.total) for r in load_records(self.userdata))
        v9 = fx.write_userdata(self.tmp / "userdata9", scan=fx.scan_cache_v9(), scan_version=9)
        self.assertEqual(sorted((r.provider, r.model, r.tokens.total) for r in load_records(v9)), v5)
        self.assertIn(("codex", "gpt-6-luna", 350), v5)

    def test_the_newest_supported_cache_file_is_the_one_read(self):
        # v5 still holds A1's 10000 tokens; the v9 file, written later by T3, has none of the Claude files.
        scan = fx.scan_cache_v9()
        scan["files"] = {k: v for k, v in scan["files"].items() if v["p"] != "claude"}
        fx.write_userdata(self.userdata, scan=scan, scan_version=9)
        self.assertEqual({r.provider for r in load_records(self.userdata)}, {"codex", "grok", "cursor"})

    def test_a_newer_cursor_cache_version_is_refused(self):
        (self.userdata / "usage-cursor-account-cache-v3.json").write_text("{}")
        with self.assertRaises(CacheError) as caught:
            load_records(self.userdata)
        self.assertIn("T3 Code now writes usage-cursor-account-cache-v3.json", str(caught.exception))
        (self.userdata / "usage-cursor-account-cache-v3.json").unlink()
        (self.userdata / "usage-scan-cache-v4.json").write_text("{}")  # an older scan cache left behind is fine
        load_records(self.userdata)

    def test_reads_a_version_17_cache_with_literal_totals(self):
        u17 = fx.write_userdata(self.tmp / "u17", scan=fx.scan_cache_v17(), scan_version=17)
        records = load_records(u17)  # a checked version logs no warning (the unknown-version test asserts the opposite)
        by_key = {r.dedupe_key: r for r in records if r.dedupe_key}
        self.assertEqual(by_key["msg_a:req_a"].tokens.total, 10000)
        self.assertEqual(by_key["msg_a:req_a"].tokens.cache_creation_1h, 600)  # the fourteenth row field
        self.assertEqual(by_key["msg_b:req_b"].tokens.total, 300)
        self.assertEqual(by_key["msg_b:req_b"].speed, "fast")
        self.assertEqual(by_key["msg_d:req_d"].reported_cost_usd, 0.5)
        self.assertEqual(sorted(r.tokens.total for r in records if r.provider == "codex"), [350])
        self.assertEqual(sorted(r.tokens.total for r in records if r.provider == "grok"), [1, 2, 3, 2000])
        v5 = sorted((r.provider, r.model, r.tokens.total) for r in load_records(self.userdata) if r.provider != "cursor")
        self.assertEqual(sorted((r.provider, r.model, r.tokens.total) for r in records if r.provider != "cursor"), v5)

    def test_an_unknown_newer_version_with_a_matching_structure_is_read_with_a_warning(self):
        u18 = fx.write_userdata(self.tmp / "u18", scan=fx.scan_cache_v17(version=18), scan_version=18)
        with self.assertLogs("ai-usage-card", level="WARNING") as logged:
            records = load_records(u18)
        self.assertIn("usage-scan-cache-v18.json", logged.output[0])
        self.assertIn("newer than the version 17", logged.output[0])
        self.assertEqual(sorted(r.tokens.total for r in records if r.provider == "codex"), [350])
        self.assertEqual({r.dedupe_key: r.tokens.total for r in records}["msg_a:req_a"], 10000)

    def test_an_unknown_newer_version_with_a_broken_structure_is_refused(self):
        bad_row = fx.scan_cache_v17(version=18)
        bad_row["files"]["/f/a.jsonl"]["r"][0][3] = "lots"  # a usage field that is not a number
        short_row = fx.scan_cache_v17(version=18)
        short_row["files"]["/f/a.jsonl"]["r"][0] = short_row["files"]["/f/a.jsonl"]["r"][0][:8]
        bad_entry = fx.scan_cache_v17(version=18)
        del bad_entry["files"]["/f/c.jsonl"]["o"]
        no_models = fx.scan_cache_v17(version=18)
        no_models["models"] = {"0": "x"}
        wide_row = fx.scan_cache_v17(version=18)
        wide_row["files"]["/f/b.jsonl"]["r"][1].append(7)  # a fifteenth field nobody has checked
        cases = (("bad_row", bad_row, "version 18 has rows"), ("short_row", short_row, "version 18 has rows"),
                 ("wide_row", wide_row, "version 18 has rows"), ("bad_entry", bad_entry, "version 18 has a file entry"),
                 ("no_models", no_models, "unexpected shape"))
        for name, scan, message in cases:
            folder = fx.write_userdata(self.tmp / name, scan=scan, scan_version=18)
            with self.assertRaisesRegex(CacheError, message, msg=name):
                load_records(folder)

    def test_rows_t3_would_reject_drop_their_file_in_a_checked_version(self):
        for name, field, value in (("null_one_hour", 13, None), ("number_turn_id", 12, 5)):
            scan = fx.scan_cache_v17()
            scan["files"]["/f/b.jsonl"]["r"][1][field] = value
            folder = fx.write_userdata(self.tmp / name, scan=scan, scan_version=17)
            keys = {r.dedupe_key: r.tokens.total for r in load_records(folder)}
            self.assertNotIn("msg_d:req_d", keys, msg=name)  # b.jsonl dropped
            self.assertEqual(keys["msg_a:req_a"], 10000, msg=name)

    def test_a_wider_row_in_a_checked_version_is_read_as_t3_reads_it(self):
        scan = fx.scan_cache_v17()
        scan["files"]["/f/b.jsonl"]["r"][1].append(7)
        folder = fx.write_userdata(self.tmp / "u17wide", scan=scan, scan_version=17)
        self.assertEqual({r.dedupe_key: r.tokens.total for r in load_records(folder)}["msg_d:req_d"], 20)

    def test_the_cache_saved_last_is_read_when_an_older_t3_left_two(self):
        folder = fx.write_userdata(self.tmp / "two", scan=fx.scan_cache_v17(), scan_version=17)
        older = fx.scan_cache_v9()
        older["version"] = 16
        older["files"] = {"/f/c.jsonl": older["files"]["/f/c.jsonl"]}
        (folder / "usage-scan-cache-v16.json").write_text(json.dumps(older))
        os.utime(folder / "usage-scan-cache-v17.json", (1_000_000, 1_000_000))  # frozen long ago
        self.assertEqual([r.provider for r in load_records(folder) if r.provider != "cursor"], ["codex"])  # v16 only
        os.utime(folder / "usage-scan-cache-v16.json", (500_000, 500_000))  # a leftover from before the upgrade
        self.assertEqual(len([r for r in load_records(folder) if r.provider == "grok"]), 4)  # v17 again

    def test_grok_keys_from_before_version_17_get_the_time_added(self):
        def grok_keys(version):
            scan = fx.scan_cache_v17(version=version)
            e1 = list(fx.E1)
            e1[8] = "grok-turn:mystery-model"  # T3 16 wrote Grok keys without the time
            twin = list(e1)
            twin[0] += 1000  # a second reply with the same old key
            scan["files"]["/f/e.jsonl"]["r"] = [e1, twin]
            folder = fx.write_userdata(self.tmp / ("grok%d" % version), scan=scan, scan_version=version)
            return sorted(r.dedupe_key for r in load_records(folder) if r.provider == "grok")
        e1_time = fx.E1[0]
        self.assertEqual(grok_keys(16), ["grok-turn:%d:mystery-model" % e1_time, "grok-turn:%d:mystery-model" % (e1_time + 1000)])
        self.assertEqual(grok_keys(17), ["grok-turn:mystery-model"])  # version 17 keys are taken as written, so the twin is a copy

    def test_a_checked_version_with_one_bad_file_still_only_drops_that_file(self):
        scan = fx.scan_cache_v17()
        scan["files"]["/f/b.jsonl"]["r"][1][3] = "lots"
        folder = fx.write_userdata(self.tmp / "u17bad", scan=scan, scan_version=17)
        keys = {r.dedupe_key: r.tokens.total for r in load_records(folder)}
        self.assertNotIn("msg_d:req_d", keys)  # only b.jsonl has it
        self.assertEqual(keys["msg_a:req_a"], 10000)  # a.jsonl still has it

    def test_a_file_whose_version_field_is_not_the_one_in_its_name_is_refused(self):
        scan = fx.scan_cache_v9()
        scan["version"] = 18
        fx.write_userdata(self.tmp / "u18", scan=scan, scan_version=9)
        with self.assertRaises(CacheError):
            load_records(self.tmp / "u18")

    def test_a_file_whose_version_field_differs_from_its_name_is_refused(self):
        fx.write_userdata(self.tmp / "u9", scan=fx.scan_cache(version=5), scan_version=9)
        with self.assertRaisesRegex(CacheError, "unsupported scan cache version: 5"):
            load_records(self.tmp / "u9")

    def test_odd_cache_file_names_are_ignored_not_a_crash(self):
        for name in ("usage-scan-cache-v\u00b2.json", "usage-scan-cache-v010.json", "usage-scan-cache-vx.json"):
            (self.userdata / name).write_text("{}")
        self.assertTrue(load_records(self.userdata))

    def test_only_an_older_cache_file_says_the_current_one_is_missing(self):
        (self.userdata / "usage-scan-cache-v5.json").rename(self.userdata / "usage-scan-cache-v4.json")
        with self.assertRaises(CacheError) as caught:
            load_records(self.userdata)
        self.assertIn("cache file is missing: usage-scan-cache-v17.json", str(caught.exception))
        self.assertNotIn("now writes", str(caught.exception))

    def test_files_with_a_read_position_t3_rejects_are_skipped(self):
        scan = fx.scan_cache()
        scan["files"]["/f/e.jsonl"]["gl"] = 2000  # longer than the offset `o`
        fx.write_userdata(self.userdata, scan=scan)
        self.assertEqual([r for r in load_records(self.userdata) if r.provider == "grok"], [])

    def test_missing_cursor_file_means_no_cursor_records(self):
        (self.userdata / "usage-cursor-account-cache-v2.json").unlink()
        self.assertEqual([r for r in load_records(self.userdata) if r.provider == "cursor"], [])

    def test_cursor_default_model_is_shown_as_cursor_auto_at_the_same_cost(self):
        strings = ["default", "agent-session"]
        rows = [[fx.ms(10, 18, 3), 0, 1, 1000, 2000, 0, 500, None, "cursor-account:k:1:auto"]]
        cursor = {"version": 2, "strings": strings, "accounts": {"keychain": {
            "accountKey": "k", "sinceMs": 0, "untilMs": 1, "fetchedAtMs": 1, "records": rows}}}
        table = fx.rates()
        table["document"]["default"] = {"input_cost_per_token": 3e-6, "output_cost_per_token": 1e-5}
        fx.write_userdata(self.userdata, cursor=cursor, rate_table=table)
        rates = load_rates(self.userdata)
        record = next(r for r in load_records(self.userdata) if r.dedupe_key == "cursor-account:k:1:auto")
        self.assertEqual((record.model, record.rate_model), ("default", "default"))  # the record keeps the source name
        # priced through the original name: 3000 * 3e-6 + 500 * 1e-5
        self.assertAlmostEqual(price(rates, record), 0.014, places=9)
        labels = [m.label for m in self.summary().models]
        self.assertIn("cursor-auto", labels)
        self.assertNotIn("default", labels)


class ClaudeTranscriptTests(Case):
    def claude(self, min_file_mtime_ms=fx.ms(9, 1, 0)):
        return load_claude_records([self.projects], min_file_mtime_ms)

    def test_a_reply_written_three_times_counts_once_with_its_final_output(self):
        x = [r for r in self.claude() if r.tokens.output == 3000]
        self.assertEqual(len(x), 1)
        self.assertEqual(len([r for r in self.claude() if r.model == "claude-opus-5-5" and r.speed == "standard"]), 1)
        self.assertEqual(x[0].tokens.total, 5100)  # not 1110 (first copy) or 1200 (second)

    def test_subagent_files_count_and_a_symlinked_project_folder_does_not_double_count(self):
        records = self.claude()
        self.assertEqual(sorted(r.tokens.total for r in records), [170, 300, 5100])  # X, Y (subagent), F; synthetic, user and broken lines out

    def test_each_transcript_is_read_once_through_a_symlinked_folder_or_root(self):
        names = lambda *roots: sorted(os.path.relpath(p, os.path.realpath(str(self.projects))) for p in transcript_files(roots))
        expected = ["-proj-a/chat1.jsonl", "-proj-a/chat1/subagents/agent-1.jsonl", "-proj-a/chat2.jsonl", "-proj-old/old.jsonl"]
        self.assertEqual(names(self.projects), expected)
        os.symlink(str(self.projects), str(self.tmp / "alt"))  # like ~/.claude-alt/projects
        self.assertEqual(names(self.tmp / "alt"), expected)
        self.assertEqual(names(self.projects, self.tmp / "alt", self.tmp / "missing"), expected)  # T3 lists both

    def test_a_symlinked_transcript_file_and_a_symlink_cycle_are_read_once(self):
        os.symlink(str(self.projects / "-proj-a" / "chat2.jsonl"), str(self.projects / "-proj-old" / "linked.jsonl"))
        os.symlink(str(self.projects), str(self.projects / "-proj-a" / "loop"))
        os.symlink(str(self.tmp / "gone.jsonl"), str(self.projects / "-proj-old" / "broken.jsonl"))
        paths = list(transcript_files([self.projects]))
        self.assertEqual(len(paths), 4)
        self.assertEqual(len(set(paths)), 4)

    def test_a_missing_or_unreadable_transcripts_folder_or_file_is_refused(self):
        with self.assertRaisesRegex(CacheError, "no Claude Code transcripts folder"):
            load_claude_records([self.tmp / "missing"])
        for target in (self.projects / "-proj-a" / "chat1" / "subagents", self.projects / "-proj-a" / "chat2.jsonl"):
            os.chmod(str(target), 0)
            self.addCleanup(os.chmod, str(target), 0o755)
            with self.assertRaisesRegex(CacheError, "cannot be read \\(PermissionError\\)$"):
                self.claude()  # EACCES is file permissions, so no Full Disk Access hint
            os.chmod(str(target), 0o755)

    def test_only_a_macos_privacy_block_gets_the_full_disk_access_hint(self):
        def blocked_walk(top, onerror=None, followlinks=False):
            onerror(PermissionError(errno.EPERM, "Operation not permitted"))  # what macOS privacy gives
            return iter(())
        with mock.patch("ai_usage_card.claude.os.walk", side_effect=blocked_walk):
            with self.assertRaisesRegex(CacheError, "Full Disk Access"):
                self.claude()

    def test_a_copy_without_a_request_id_is_still_the_same_reply(self):
        fx.write_lines(self.projects / "-proj-b" / "fork.jsonl", [
            fx.reply("claude-opus-5-5", (10, 17, 6), fx.usage(100, 3000, read=1000, five=400, hour=600), req=None)])
        self.assertEqual(sorted(r.tokens.total for r in self.claude()), [170, 300, 5100])

    def test_empty_ids_do_not_merge_different_replies(self):
        fx.write_lines(self.projects / "-proj-b" / "odd.jsonl", [
            fx.reply("claude-opus-5-5", (10, 17, 8), fx.usage(1, 1), msg="", req="req_p"),
            fx.reply("claude-opus-5-5", (10, 17, 8), fx.usage(2, 2), msg="", req="req_q"),
            fx.reply("claude-opus-5-5", (10, 17, 8), fx.usage(3, 3), msg="", req="")])
        self.assertEqual(sorted(r.tokens.total for r in self.claude()), [2, 4, 6, 170, 300, 5100])

    def test_claude_code_timestamps_are_read_with_any_fraction_length(self):
        self.assertEqual(_timestamp_ms("2026-10-17T06:00:00.123Z"), 1792216800123)
        self.assertEqual(_timestamp_ms("2026-10-17T06:00:00.123456Z"), 1792216800123)
        self.assertEqual(_timestamp_ms("2026-10-17T06:00:00.1234567Z"), 1792216800123)
        self.assertEqual(_timestamp_ms("2026-10-17T06:00:00.1Z"), 1792216800100)
        self.assertEqual(_timestamp_ms("2026-10-17T12:00:00+06:00"), 1792216800000)
        self.assertEqual(_timestamp_ms("2026-10-17T06:00:00"), 1792216800000)  # no zone is UTC
        for bad in ("2026-13-17T06:00:00Z", "yesterday", 1792216800123, None):
            self.assertIsNone(_timestamp_ms(bad))

    def test_files_last_written_before_the_window_are_skipped(self):
        self.assertEqual(len(self.claude()), 3)
        (self.projects / "-proj-old" / "old.jsonl").write_text(
            fx.reply("claude-opus-5-5", (8, 1, 5), fx.usage(1, 1), msg="msg_o", req="req_o") + "\n")
        self.assertEqual(len(self.claude(fx.ms(7, 1, 0))), 4)  # a fresh mtime brings it back

    def test_one_hour_writes_cost_more_than_five_minute_writes(self):
        rates = load_rates(self.userdata)
        by_total = {r.tokens.total: r for r in self.claude()}
        self.assertEqual(by_total[5100].tokens.cache_creation_1h, 600)
        self.assertAlmostEqual(price(rates, by_total[5100]), 0.0169, places=9)  # 600 at 2e-6; at 1.25e-6 it would be 0.01645
        self.assertAlmostEqual(price(rates, by_total[170]), 0.00055, places=9)  # unsplit writes are 5-minute
        self.assertAlmostEqual(price(rates, by_total[300]), 0.0022, places=9)  # fast mode doubles it

    def test_a_model_without_a_one_hour_rate_prices_those_writes_at_the_five_minute_rate(self):
        table = fx.rates()
        del table["document"]["claude-opus-5-5"]["cache_creation_input_token_cost_above_1hr"]
        fx.write_userdata(self.userdata, rate_table=table)
        record = next(r for r in self.claude() if r.tokens.total == 5100)
        self.assertAlmostEqual(price(load_rates(self.userdata), record), 0.01645, places=9)

    def test_nothing_from_a_transcript_but_numbers_a_model_and_a_time_reaches_the_records(self):
        for record in self.claude():
            self.assertEqual((record.provider, record.session_id, record.dedupe_key, record.reported_cost_usd), ("claude", "", None, None))
            self.assertNotIn("private", repr(record))
            self.assertNotIn("secret", repr(record))

class PricingTests(Case):
    def test_a_priority_tier_without_a_one_hour_rate_keeps_the_standard_ratio(self):
        table = parse_rate_table({"m": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
                                        "cache_creation_input_token_cost": 1.25e-6, "cache_creation_input_token_cost_above_1hr": 2e-6,
                                        "input_cost_per_token_priority": 2e-6, "output_cost_per_token_priority": 1e-5}})
        self.assertAlmostEqual(table["m"].fast.cache_creation, 2.5e-6, places=15)
        self.assertAlmostEqual(table["m"].fast.cache_creation_1h, 4e-6, places=15)  # not 2.5e-6, the 5-minute rate
        self.assertAlmostEqual(table["m"].standard.cache_creation_1h, 2e-6, places=15)


    def price_of(self, model):
        rates = load_rates(self.userdata)
        record = next(r for r in load_records(self.userdata) if r.model == model)
        return price(rates, record)

    def test_list_price_uses_all_four_token_kinds(self):
        self.assertAlmostEqual(self.price_of("claude-sonnet-5-5"), 0.007, places=9)

    def test_unpriced_model_costs_zero(self):
        self.assertEqual(self.price_of("mystery-model"), 0.0)

    def test_bare_alias_and_cache_fallback_to_input_rate(self):
        self.assertAlmostEqual(self.price_of("gpt-6-luna"), 0.000055, places=9)

    def test_variant_suffix_is_stripped_and_case_ignored(self):
        rates = load_rates(self.userdata)
        record = next(r for r in load_records(self.userdata) if r.model == "claude-sonnet-5-5")
        for name in ("Claude-Sonnet-5-5[1m]", "CLAUDE-SONNET-5-5"):
            self.assertAlmostEqual(price(rates, record.__class__(**dict(record.__dict__, model=name))), 0.007, places=9)

    def test_an_empty_rate_model_is_unpriced_not_priced_by_model(self):
        rates = load_rates(self.userdata)
        record = next(r for r in load_records(self.userdata) if r.model == "claude-sonnet-5-5")
        self.assertEqual(price(rates, record.__class__(**dict(record.__dict__, rate_model=""))), 0.0)

    def test_bare_family_names_are_never_priced(self):
        rates = load_rates(self.userdata)
        record = next(r for r in load_records(self.userdata) if r.model == "claude-sonnet-5-5")
        self.assertEqual(price(rates, record.__class__(**dict(record.__dict__, model="sonnet", rate_model=None))), 0.0)


class SummaryTests(Case):
    def test_window_totals(self):
        s = self.summary()
        # 10000 + 300 + 11000 + 20 (claude) + 350 (codex) + 2006 (grok) + 3500 (cursor); the synthetic row is out, and so is
        # the 19 Aug record: before the cleanup point (20 Aug), so only what a resumed transcript kept (see test_history)
        self.assertEqual(s.total_tokens, 27176)
        # 0.02495 + 0.0022 + 0.007 + 0.5 (reported) + 0.000055 + 0 + 0.0123 (reported)
        self.assertAlmostEqual(s.total_cost_usd, 0.546505, places=6)
        self.assertEqual((s.first_day, s.last_day, s.updated), (date(2026, 8, 20), TODAY, TODAY))

    def test_daily_buckets_use_dhaka_days(self):
        by_day = {d.day: d.tokens for d in self.summary().daily}
        self.assertEqual(len(by_day), 60)  # 20 Aug to 18 Oct
        self.assertEqual(by_day[date(2026, 10, 18)], 3870)  # 20 + 350 + 3500; 01:00 Dhaka is still 17 Oct in UTC
        self.assertEqual(by_day[date(2026, 10, 17)], 10300)
        self.assertEqual(by_day[date(2026, 10, 16)], 11000)
        self.assertEqual(by_day[date(2026, 10, 15)], 2006)
        self.assertEqual(by_day[date(2026, 8, 20)], 0)

    def test_split_by_tool(self):
        tools = [(t.label, t.tokens) for t in self.summary().tools]
        self.assertEqual(tools, [("Claude Code", 21320), ("Cursor", 3500), ("Grok", 2006), ("Codex", 350)])

    def test_top_six_models_and_the_rest_as_other(self):
        models = [(m.label, m.tokens) for m in self.summary().models]
        self.assertEqual(models, [("claude-sonnet-5-5", 11000), ("claude-opus-5-5", 10320),
                                  ("cursor-grok-4.6-high-fast", 3500), ("mystery-model", 2000),
                                  ("gpt-6-luna", 350), ("tiny-3", 3), ("other", 3)])
        opus = next(m for m in self.summary().models if m.label == "claude-opus-5-5")
        self.assertAlmostEqual(opus.cost_usd, 0.02495 + 0.0022 + 0.5, places=6)

    def test_unsafe_names_and_the_tail_share_one_other_row(self):
        scan = fx.scan_cache()
        scan["models"] = scan["models"][:]
        scan["models"][4] = "stealth/ox-alpha"  # mystery-model, 2000 tokens, now unsafe
        fx.write_userdata(self.userdata, scan=scan)
        models = [(m.label, m.tokens) for m in self.summary().models]
        self.assertEqual(models, [("claude-sonnet-5-5", 11000), ("claude-opus-5-5", 10320),
                                  ("cursor-grok-4.6-high-fast", 3500), ("gpt-6-luna", 350),
                                  ("tiny-3", 3), ("tiny-2", 2), ("other", 2001)])

    def test_odd_model_names_are_shown_as_other(self):
        scan = fx.scan_cache()
        scan["models"] = scan["models"][:]
        scan["models"][4] = "/Users/someone/secret"
        fx.write_userdata(self.userdata, scan=scan)
        labels = [m.label for m in self.summary().models]
        self.assertNotIn("/Users/someone/secret", labels)
        self.assertNotIn("mystery-model", labels)
        self.assertIn("other", labels)


class RenderTests(Case):
    def test_both_themes_are_valid_svg_with_the_required_text(self):
        for theme in (LIGHT, DARK):
            svg = render(self.summary(), theme)
            ET.fromstring(svg)
            for text in ("API-equivalent", "updated 18 Oct 2026", "27.2K", "$0.55", "claude-opus-5-5", "Claude Code"):
                self.assertIn(text, svg)
        self.assertNotEqual(render(self.summary(), LIGHT), render(self.summary(), DARK))

    def test_the_phone_card_is_valid_svg_400_wide_with_the_same_numbers(self):
        for theme in (LIGHT, DARK):
            svg = render_phone(self.summary(), theme)
            root = ET.fromstring(svg)
            self.assertEqual(root.get("width"), "400")
            self.assertEqual(root.get("viewBox").split()[:3], ["0", "0", "400"])
            for text in ("API-equivalent", "updated 18 Oct 2026", "27.2K", "$0.55", "claude-opus-5-5", "Claude Code", "TOP MODELS", "BY TOOL"):
                self.assertIn(text, svg)
        self.assertNotEqual(render_phone(self.summary(), LIGHT), render_phone(self.summary(), DARK))

    def test_phone_text_is_never_smaller_than_15_so_it_stays_about_11px_at_294_wide(self):
        for theme in (LIGHT, DARK):
            sizes = [int(size) for size in re.findall(r'font-size="(\d+)"', render_phone(self.summary(), theme))]
            self.assertGreaterEqual(min(sizes), 15)

    def test_the_phone_card_grows_with_its_rows_and_keeps_them_inside(self):
        full = ET.fromstring(render_phone(self.summary(), DARK))
        empty = ET.fromstring(render_phone(summarise([], load_rates(self.userdata), TODAY), DARK))
        height = lambda root: float(root.get("viewBox").split()[3])
        self.assertGreater(height(full), height(empty))
        for root in (full, empty):
            ys = [float(node.get("y")) for node in root.iter("{http://www.w3.org/2000/svg}text")]
            self.assertLess(max(ys) + 8, height(root))  # descenders too
            bars = [node for node in root.iter("{http://www.w3.org/2000/svg}rect") if node.get("height") == "3"]
            if bars:  # the model share bars, the lowest thing on the card
                bottom = max(float(node.get("y")) + 3 for node in bars)
                self.assertLessEqual(bottom + 12, height(root))

    def test_a_seven_figure_phone_cost_is_drawn_smaller_so_it_stays_inside(self):
        from dataclasses import replace
        sizes = {}
        for cost in (19123.4, 123456.0, 1234567.0):
            svg = render_phone(replace(self.summary(), total_cost_usd=cost), DARK)
            sizes[fmt_cost(cost)] = re.search(r'font-size="(\d+)"[^>]*>%s<' % re.escape(fmt_cost(cost)), svg).group(1)
        self.assertEqual(sizes, {"$19,123": "40", "$123,456": "40", "$1,234,567": "32"})

    def test_a_real_zero_is_drawn_as_zero(self):
        empty = summarise([], load_rates(self.userdata), TODAY)
        for draw in (render, render_phone):
            svg = draw(empty, DARK)
            ET.fromstring(svg)
            self.assertIn(">0<", svg)
            self.assertIn(">$0<", svg)
            self.assertIn("No usage in this period", svg)

    def test_number_formats(self):
        self.assertEqual([fmt_tokens(n) for n in (0, 999, 1234, 12345678, 123456789, 999960, 1_234_567_890)],
                         ["0", "999", "1.2K", "12.3M", "123M", "1.0M", "1.2B"])
        self.assertEqual([fmt_cost(c) for c in (0, 0.0123, 99.99, 99.996, 1234.5)], ["$0", "$0.01", "$99.99", "$100", "$1,234"])

    def test_privacy_guard_refuses_paths_and_ids(self):
        for bad in ("/Users/me/x", "msg_01ABC", "req_01ABC", "123e4567-e89b-12d3-a456-426614174000", "~/notes",
                    "/Volumes/Work/x", "/private/var/x", "/home/me/x", "3f2a9c41d07e4b8a9f1e6c2d5b7a0e93"):
            with self.assertRaises(PrivacyError, msg=bad):
                check_privacy("<svg>%s</svg>" % bad)
        check_privacy(render(self.summary(), DARK))
        check_privacy(render_phone(self.summary(), DARK))

    def test_a_model_named_like_an_id_is_shown_as_other(self):
        scan = fx.scan_cache()
        scan["models"] = scan["models"][:]
        scan["models"][4] = "123e4567-e89b-12d3-a456-426614174000"
        fx.write_userdata(self.userdata, scan=scan)
        for theme in (LIGHT, DARK):
            check_privacy(render(self.summary(), theme))
            check_privacy(render_phone(self.summary(), theme))
        self.assertNotIn("123e4567", render(self.summary(), DARK))
        self.assertNotIn("123e4567", render_phone(self.summary(), DARK))
