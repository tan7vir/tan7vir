# AI usage card

This folder draws the "AI usage" card on the profile. The card adds the AI usage of two machines: the Mac and phoenix-pc. It also shows the lines of code that Tanvir added in merged pull requests.

## How it works

1. Each machine runs `export.py --machine <name>` every day. The script reads its usage and keeps a local history of old days.
2. The script writes `machines/<name>.json` to the branch `usage-data`. It pushes nothing when the file did not change.
3. The Mac also runs with `--loc`. This writes `loc.json`: the lines added by day. The file has no repository names, no titles and no pull request numbers.
4. The workflow `.github/workflows/profile.yml` runs `render.py`. It adds the days of all machines and draws four SVG files. It publishes them with the banner.

The card shows no machine name.

## Run it

- Trial run on the Mac: `python3 usage/export.py --machine mac --loc --out <folder>`. This pushes nothing.
- Draw the cards: `python3 usage/render.py --data <folder> --out <folder>`.
- Tests: `cd usage && python3 -m unittest discover -s tests -t .`.
- Mac schedule: `usage/mac/install.sh`. Add `--kickstart` to run it once.
- Windows schedule: `usage\windows\install-task.ps1`.

Both schedules run at 05:30 Asia/Dhaka. The Windows task also runs at log-on.

## Lines added

The count uses `author:tan7vir is:pr is:merged`. GitHub search returns 1000 results at most for one query. The script splits the window into date ranges that each hold fewer than 1000 results. It refuses to write the file when the rows it read do not equal the counts that GitHub reports.

The count leaves out release and sync pull requests, and pull requests into a feature branch (`counts_pr`). Their lines are already in the pull requests that they carry. The rule is the function `is_release_pr` in `export.py`. It matches:

- a head branch `main`, `master`, `development`, `develop`, `dev` or `release/*`
- a head branch with `sync` and `main` in its name
- a title that starts with `Release`, `promote` or `merge` (any case)

## Upstream

The files in `ai_usage_card/` come from the MIT tool <https://github.com/iamshadmantaqi/ai-usage-card> at commit `b84ca3c`. Its license is in `LICENSE-ai-usage-card`.

We did not copy `cli.py`, `refresh.py`, `repair.py`, `publish.py`, `launchd/` and `install.sh`. We copied the tests that still apply to `usage/tests/`. We removed the tests of the files that we did not copy.

Each local change in the copied files has a comment that starts with `# tan7vir:`. The changes are:

- `summarise.py`: the field `Summary.lines_added` (last field, default `None`).
- `summarise.py`: the argument `final` for `summarise`, `history_start` and `_frozen`. With `final`, the summary takes every day from the history, not only the days that are 30 days old or more. `render.py` uses it, because a merged machine file holds only finished days.
- `render.py` (the tool's file): the colours of `DARK` and `LIGHT` match `hero/stack.mjs`. The light cost text is darker than the accent colour, because the accent has less than 4.5:1 contrast on the light background.
- `render.py` (the tool's file): when a caller sets `lines_added`, both layouts show a third number with the label `lines added`. The phone layout uses a smaller size for the three numbers.

`export.py` sets `summarise.CLEANUP_DAYS` to 400 for its run. The first run then keeps the older days that the transcripts still hold.

Note: `usage/render.py` (the script) and `usage/ai_usage_card/render.py` (the tool's drawing code) are two different files.
