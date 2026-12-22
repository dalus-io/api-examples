# Instructions for coding agents

This folder runs engineering checks against the live values of a Dalus model. `checks.json` says what is checked;
the values come from Dalus at run time and are never copied into the repository. Read [README.md](README.md) for
the details; these are the rules for working here.

## Commands

Run them from this folder. The settings come from `.env` (copy `.env.example`; it is git-ignored) or the shell.

| Command | What it does |
|---|---|
| `npm run models` | the models the key can read, to find `DALUS_MODEL` |
| `npm run list -- --search <text>` | every parameter as `part / name = value prefix unit` |
| `npm run check` | run every check with the settings from `.env`; exit 0 pass, 1 a check failed, 2 an error |
| `npm run verify` | the same with the settings from the environment (what CI runs) |
| `npm test` | the tests; no Dalus needed |

Before you hand back a change to `checks.json`, run `npm run check` and report its result. Before you hand back a
change to `verify.mjs` or `lib/`, run `npm test` too. If you cannot run them (no `.env`, no network), say so instead
of guessing the result.

## Writing checks

- Take every `part`, `name`, `unit` and `prefix` from `npm run list` output, spelled exactly as it prints them.
  Never guess a name or a unit.
- Both sides of a check use the same unit and prefix. There is no unit conversion: do not convert numbers to make
  them match, ask which unit is meant.
- A figure that needs arithmetic (a depth of discharge, a ratio) belongs in Dalus as a formula variable. Ask the
  user to add it; do not compute it in JavaScript.
- Give each check a unique `id` and a `title` a systems engineer would recognise.

## When a check fails or errors

- **FAIL** means the design as it is in Dalus does not meet the check. Report the check, the value, the limit and
  the margin. Never loosen a limit, change an operator, drop a term from a sum, or delete a check to make the run
  pass, unless the user asks for exactly that.
- **ERROR** means the value could not be trusted. Report the message; do not work around it:
  - a unit mismatch: the unit changed in Dalus; ask whether the check or the model is wrong;
  - a stale value: Dalus could not recalculate a formula; it is fixed in Dalus, not here;
  - an ambiguous name: add `part` (or use the variable's `id`) from `npm run list`;
  - not found: check the spelling against `npm run list`.

## Never

- Commit `.env`, put an API key in any file, or print it. The key belongs in `.env` locally and in CI secrets.
- Write to Dalus. These scripts only read; a Viewer key is enough.
- Edit `report.md` or `test-results/` by hand; they are outputs.
