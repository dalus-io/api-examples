# Check your Dalus model in CI

Your engineers keep the numbers that decide whether a design closes in the Dalus system model: battery limits,
loads, masses, data volumes. This example turns a short list of engineering checks into a CI job. Each run reads
the current values from Dalus, evaluates every check, and shows PASS, FAIL or ERROR for each one in the log, on
the run's summary page and as a test report. When someone changes a value in Dalus, the next run checks the new
value. There is no copy of the numbers in the repository.

The job never reports PASS on a value it cannot trust. A changed unit, a formula Dalus could not recalculate, a
name that matches two variables or a model that changed while it was read are all errors, not passes.

It is Node 20.6 or later with no dependencies: [`lib/dalus.mjs`](lib/dalus.mjs) reads the model,
[`verify.mjs`](verify.mjs) runs the checks in [`checks.json`](checks.json). It uses the Dalus public API (v1,
alpha) and only reads.

![A real run: every check passes with the values in Dalus, an engineer raises the payload mass in Dalus, and the next CI run fails the mass check with no change to the code](docs/demo.gif)

A real run against a local Dalus ([MP4](docs/demo.mp4)): the checks pass, the payload mass goes up in Dalus, the next
run fails `MASS-01` and exits 1, and the same run's job summary shows the table on the CI page.

## 1. Before you start

- Your Dalus team needs the public API turned on. During the alpha, ask Dalus to enable it.
- Create a key in Dalus: **Account settings > API keys > Create API key** with the **Viewer** preset (Read model
  data), limited to the models it needs. The key is shown once; keep it in your CI secrets.
  A key acts as you and never has more access than you do.
- Set the environment:

```sh
export DALUS_API_URL=https://eu.app.dalus.io   # your Dalus origin: app., eu.app. or au.app.dalus.io
export DALUS_API_KEY=...                       # read it from your secret store
export DALUS_MODEL=<modelId>                   # npm run models
export DALUS_BRANCH=main                       # optional: a branch slug or id, main by default
```

## 2. Find the names

```console
$ npm run list -- --search power
# branch main, revision 6f1c…
Avionics / power = 9 watt
Payload / power = 18 watt
Power subsystem / eclipse_depth_of_discharge = 13.1 percentage
Power subsystem / max_depth_of_discharge = 30 percentage
Power subsystem / solar_array_power = 36 watt
```

Each line is `part / variable = value prefix unit`; `--search` matches part labels and names. `npm run models`
lists the models the key can read.

## 3. Write the checks

[`checks.json`](checks.json) holds the checks for a small cubesat. One of them:

```json
{ "checks": [
  { "id": "MASS-01", "title": "Total mass under the launch allowance",
    "value": { "sum": [
      { "part": "Structure", "name": "mass", "unit": "gram", "prefix": "kilo" },
      { "part": "Power subsystem", "name": "mass", "unit": "gram", "prefix": "kilo" },
      { "part": "Payload", "name": "mass", "unit": "gram", "prefix": "kilo" },
      { "part": "Avionics", "name": "mass", "unit": "gram", "prefix": "kilo" }
    ] },
    "op": "<=",
    "limit": { "part": "Launch", "name": "max_mass", "unit": "gram", "prefix": "kilo" } }
] }
```

- **`value`** is one parameter, or `{"sum": [...]}` of several.
- **`limit`** is a parameter, or a number with its unit: `{"number": 4, "unit": "gram", "prefix": "kilo"}`.
- **`op`** is one of `<=` `<` `>=` `>` `==`. With `==` you can add `"tolerance": 0.5`, in the same unit, shown as
  `== ±0.5`; without one the values must be equal.
- **A parameter** is `{"part": ..., "name": ..., "unit": ...}`, with `"prefix"` when the value carries an SI prefix.
  The part is a label or a part id, and can be left out when the name is unique in the model. `"id"` in place of
  `"name"` names the variable by id, which stays the same when it is renamed.
- **Units.** Every parameter states its unit and prefix as `npm run list` shows them, and `"unit": null` for none.
  Both sides of a check must be in the same unit and prefix: there is no conversion. If someone changes a unit
  or prefix in Dalus, the check is an error instead of comparing 0.12 kWh with 120 Wh.
- **Derived figures.** A check compares values; it does not compute them. When you need a figure such as the depth
  of discharge over an eclipse, add a variable with a formula in Dalus. The API returns the formula's result, and
  if Dalus could not recalculate it the check is an error. `PWR-01` reads `eclipse_depth_of_discharge` this way.

The file is checked before anything is read. A check with a mistake, such as an unknown field or two units, is an
error for that check alone; the others still run. A file that is not valid JSON, that has no checks, or that gives
one key twice in an object (JSON would keep only the last) stops the run.

## 4. Run it

```console
$ npm run -s verify
Dalus checks: model 307edbd9-…, branch main, revision cc4cfce5…
4 checks from checks.json

CHECK    TITLE                                                      VALUE            OP  LIMIT           VERDICT  MARGIN
PWR-01   Eclipse depth of discharge stays within the battery limit  13.1 percentage  <=  30 percentage   PASS     16.9 percentage
PWR-02   Sunlit load within the solar array output                  27 watt          <=  36 watt         PASS     9 watt
MASS-01  Total mass under the launch allowance                      4.2 kilo gram    <=  4 kilo gram     FAIL     -0.2 kilo gram
DATA-01  Daily downlink carries a day of payload data               1200 mega byte   >=  850 mega byte   PASS     350 mega byte

  PWR-01  Power subsystem / eclipse_depth_of_discharge = 13.1 percentage
  …
FAIL MASS-01: 4.2 kilo gram is not <= 4 kilo gram (margin -0.2 kilo gram)
  MASS-01  Structure / mass = 0.9 kilo gram
  MASS-01  Power subsystem / mass = 1.1 kilo gram
  MASS-01  Payload / mass = 1.8 kilo gram
  MASS-01  Avionics / mass = 0.4 kilo gram
  MASS-01  Launch / max_mass = 4 kilo gram
  …

4 checks: 3 passed, 1 failed, 0 errors
wrote report report.md, JUnit test-results/dalus-checks.xml
```

- All values come from one read of the branch at one revision, printed at the top. Log it, and you know what a run
  checked.
- The margin is how far the value is inside the limit; negative is over it. A difference within one part in 10¹²
  of the numbers that produced it (the limit, each term of a sum, the tolerance) counts as zero, so
  0.9 + 1.2 + 0.4 + 1.1 kg is 3.6 kg and 0.1 + 0.2 − 0.3 is 0, not more than 0.
- The exit code is 0 when every check passes, 1 when any fails, and 2 when any is an error or Dalus could not be
  read. An error wins over a failure.
- It writes `report.md` (the same table in Markdown, with the model, branch, revision and time) and
  `test-results/dalus-checks.xml` (JUnit XML, one test per check). Change the paths with `--checks`, `--report` and
  `--junit` after npm's `--` (`npm run verify -- --checks release.json`; without the `--`, npm takes the flag
  for itself and the run either stops with a usage error or checks `checks.json`), or with `DALUS_CHECKS`, `DALUS_REPORT` and `DALUS_JUNIT`.

## 5. Before you push

Run the same checks on your machine first, so a CI run that fails is news, not a typo. Keep the settings in a
`.env` file instead of exports: copy [`.env.example`](.env.example) to `.env` (it is git-ignored) and fill it in, then

```sh
npm run check     # the same as npm run verify, with the settings read from .env
npm test          # only if you changed verify.mjs or lib/dalus.mjs
```

Variables already set in your shell win over `.env`. `npm run check` writes `report.md` and the JUnit file locally;
both are git-ignored. To run it on every push, add a git hook (`.git/hooks/pre-push`, made executable):

```sh
#!/bin/sh
cd live-checks && npm run -s check
```

A failing check then stops the push; `git push --no-verify` skips the hook when you mean to push anyway.
Coding agents get the same instructions in [`AGENTS.md`](AGENTS.md): see the next section.

## 6. With a coding agent

[`AGENTS.md`](AGENTS.md) tells coding agents how to work in this folder. Codex, Cursor and other agents that
follow the AGENTS.md convention read it on their own when they work here; Claude Code reads
[`CLAUDE.md`](CLAUDE.md), which imports it. Copy the folder into your repository and both come along. Give the agent
a `.env` (or the environment) so it can run the checks itself. For example:

| You ask | The agent should |
|---|---|
| "Add a check that the payload's daily data volume stays under 1000 MB." | find `Payload / daily_data_volume` and its unit with `npm run list -- --search data`, add the check to `checks.json` with `mega` `byte` on both sides, run `npm run check` and tell you the result |
| "CI failed on MASS-01. What happened?" | run `npm run check` or read `report.md`, and tell you the value, the limit, the margin and which masses it added. It does not raise the limit or drop a term unless you ask for that |
| "PWR-02 says unit mismatch." | tell you which unit Dalus has now and which the check expects, and ask which one is right. It does not convert the number |

## 7. In CI

Store the key as a secret and the origin and model as variables.

**GitHub Actions.** When `GITHUB_STEP_SUMMARY` is set, as it is in every Actions job, the Markdown report is added
to the run's summary page.

```yaml
jobs:
  dalus-checks:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 22
      - run: npm run verify
        working-directory: live-checks
        env:
          DALUS_API_URL: ${{ vars.DALUS_API_URL }}
          DALUS_MODEL: ${{ vars.DALUS_MODEL }}
          DALUS_API_KEY: ${{ secrets.DALUS_API_KEY }}
```

**Bitbucket Pipelines.** Pipelines picks up JUnit XML files from a `test-results/` folder and shows the results with
the step, failures included. Set the variables in **Repository settings > Repository variables**, with the key
secured.

```yaml
pipelines:
  default:
    - step:
        name: Dalus checks
        image: node:22
        script:
          - cd live-checks
          - npm run verify
        artifacts:
          - live-checks/report.md
```

GitLab CI shows the same file as a test report with `artifacts: reports: junit: live-checks/test-results/dalus-checks.xml`
and `when: always`.

To run the checks every night as well as on every push, add a schedule to the workflow or pipeline; a change in
Dalus does not start a run by itself.

## Tests

```sh
npm test
```

The tests run against [`test/fake-dalus.mjs`](test/fake-dalus.mjs), a small stand-in for the API, and cover the
lookups, units, stale and non-finite values, paging and a model that changes during a read, each verdict and exit
code, and the escaping of the outputs.

## Safety notes

- It only sends GET requests. A Viewer key is all it needs.
- The key goes only to `https://` origins (plain `http://` only for `localhost`), and redirects are refused, so
  the key never reaches another host. It is masked as `***` in the log, the report, the JUnit file and the job
  summary.
- Names, labels, values and messages from the model, and the ids and titles from `checks.json`, have their control
  characters escaped everywhere. In the report each one is a Markdown code span (a backtick in it becomes `'`), which a CommonMark or GitHub Flavored Markdown renderer never turns
  into a link, emphasis or HTML, so a part label such as `www.example.com` stays text. In a table cell a `|` is
  shown as `∣`, so no text can break the table.
  In the JUnit file they are XML-escaped.
- 429 and 503 answers are retried up to three times after `Retry-After` (at most 60 seconds), unless the wait
  would pass the read's deadline, which then stops it at once. One response that
  takes longer than five minutes in total is abandoned, and so is one read of the model (the branch listing and
  every page and retry of the parts and the variables) that takes longer than ten minutes, so a server that
  trickles bytes or names a next page forever cannot hold the job.
- The read is strict. Responses must be valid UTF-8 JSON, pages must follow each other exactly and hold no more than
  the 500 elements asked for, an empty later page or a repeated id is an error, and a model that keeps changing
  after four reads is an error rather than a half-read result. The checks file must be valid UTF-8 too.
