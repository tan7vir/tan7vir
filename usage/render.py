"""Draw the four AI usage cards from the machine files and the lines-added file.

    python3 usage/render.py --data <folder> --out <folder>

`<folder>` holds `machines/*.json` (one history file for each machine, see `export.py`) and, if present, `loc.json`.
The days of all machines are added, a day counted once for each tool and model. Every day in the files is final,
so the summary takes each day from them. The machine names never reach a card. A bad file stops the run.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_usage_card import history, summarise as summary_module  # noqa: E402
from ai_usage_card.history import Ledger, LedgerError, Row  # noqa: E402
from ai_usage_card.privacy import check_privacy  # noqa: E402
from ai_usage_card.render import DARK, LIGHT, fmt_cost, fmt_tokens, period_label, render, render_phone  # noqa: E402
from ai_usage_card.summarise import TIMEZONE, Summary, summarise  # noqa: E402

WINDOW_DAYS = 1100  # tan7vir: about 3 years: the card shows every day that the machine files hold

log = logging.getLogger("tan7vir-usage")


def merge(ledgers: List[Ledger]) -> Ledger:
    """One history: for each day, the rows of all machines, with the same tool and model added up."""
    table = {}  # type: Dict[date, Dict[tuple, List[float]]]
    for ledger in ledgers:
        for day, rows in ledger.days.items():
            cells = table.setdefault(day, {})
            for item in rows:
                cell = cells.setdefault((item.tool, item.model), [0, 0.0])
                cell[0] += item.tokens
                cell[1] += item.cost_usd
    days = {day: [Row(tool, model, int(v[0]), v[1]) for (tool, model), v in sorted(cells.items())]
            for day, cells in table.items()}
    starts = [ledger.start for ledger in ledgers if ledger.start is not None]
    return Ledger(days, min(starts) if starts else None)


def load_machines(data: Path) -> List[Ledger]:
    files = sorted((data / "machines").glob("*.json"))
    if not files:
        raise LedgerError("no machine file in %s" % (data / "machines"))
    return [history.load(path) for path in files]  # a bad file raises here


def load_loc(path: Path) -> Optional[Dict[str, Any]]:
    """The lines-added file, or None when there is none. A file in another layout stops the run."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise LedgerError("loc.json cannot be read (%s)" % type(error).__name__)
    days = document.get("days") if isinstance(document, dict) and document.get("version") == 1 else None
    if not isinstance(days, dict):
        raise LedgerError("loc.json is not {version: 1, days}")
    for key, item in days.items():
        try:
            date.fromisoformat(key)
        except ValueError:
            raise LedgerError("loc.json day %r is not a date" % key)
        if not (isinstance(item, dict) and all(isinstance(item.get(n), int) and not isinstance(item.get(n), bool)
                                                and item[n] >= 0 for n in ("prs", "added", "deleted"))):
            raise LedgerError("loc.json day %s is not {prs, added, deleted}" % key)
    return document


def lines_in_window(loc: Dict[str, Any], first: date, last: date) -> int:
    return sum(item["added"] for key, item in loc["days"].items() if first <= date.fromisoformat(key) <= last)


def with_lines(summary: Summary, lines: Optional[int]) -> Summary:
    return replace(summary, lines_added=lines)


def build_cards(data: Path, today: date) -> Dict[str, str]:
    machines = load_machines(data)
    ledger = merge(machines)
    old_window, summary_module.WINDOW_DAYS = summary_module.WINDOW_DAYS, WINDOW_DAYS  # tan7vir: all time, not 6 months
    try:
        summary = summarise([], {}, today, None, ledger, final=True)
    finally:
        summary_module.WINDOW_DAYS = old_window
    loc = load_loc(data / "loc.json")
    if loc is not None:
        summary = with_lines(summary, lines_in_window(loc, summary.first_day, summary.last_day))
    cards = {"ai-usage-light.svg": render(summary, LIGHT), "ai-usage-dark.svg": render(summary, DARK),
             "ai-usage-phone-light.svg": render_phone(summary, LIGHT), "ai-usage-phone-dark.svg": render_phone(summary, DARK)}
    for svg in cards.values():
        check_privacy(svg)
    log.info("%s: %s tokens, %s API-equivalent, %s lines added, %d days from %d files",
             period_label(summary).lower(), fmt_tokens(summary.total_tokens), fmt_cost(summary.total_cost_usd),
             "no" if summary.lines_added is None else summary.lines_added, len(ledger.days), len(machines))
    return cards


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cards = build_cards(args.data, datetime.now(TIMEZONE).date())
    except Exception as error:  # a refusal fails the job: nothing half-drawn is written
        log.error("refused: %s: %s", type(error).__name__, error)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for name, svg in cards.items():
        (args.out / name).write_text(svg, encoding="utf-8")
    log.info("wrote %d files to %s", len(cards), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
