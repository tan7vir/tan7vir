# Profile repository

The GitHub profile repository. `README.md` is the public profile page. `hero/` draws the banner and the stack picture, and `usage/` draws the AI usage cards. `.github/workflows/profile.yml` redraws the banner and the cards each day and on a push to any branch except `usage-data`; it draws the cards and publishes only on `main`. It does not redraw the stack picture: run `node hero/stack.mjs` and commit the two SVG files.

This repository is public. Put nothing private in any file of it.

## Commands

```bash
cd usage && python3 -m unittest discover -s tests -t .     # tests of the usage cards
node hero/stack.mjs                                        # redraws hero/stack-dark.svg and hero/stack-light.svg
node hero/render.mjs --out <dir> --data <calendar.json>    # banner; without --data it needs GITHUB_TOKEN
python3 usage/render.py --data <folder> --out <folder>     # AI usage cards
```

## Coding rules

- Think first: write down what you assume. Small words ("just", "simple", "a small fix") mean the smallest change. An open goal means the full solution.
- Simple first: the least code that solves the task. No option, layer or error case nobody asked for.
- Surgical: every changed line traces to the task. Match the style around it. Remove only what your change made unused.
- Goal first: turn the task into a check that fails now and passes at the end, then loop until it passes.

## Limits

- `Profile.pdf`, `.claude/` and `.remember/` are ignored on purpose. Never add them.
- The workflow force-pushes the `profile-assets` branch. Never edit that branch by hand.

## Read when needed

- `usage/README.md` - before you change the usage cards or their schedules.
