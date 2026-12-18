# Keep software parameters in step with a Dalus model

Your code reads constants such as battery capacity or dry mass from a file in its repository. The same quantities
live as variables in your Dalus system model. This example compares the two in CI and fails the build when they
differ. When the repository should win, it can also write the repository's values into Dalus.

It uses the Dalus public API (v1, alpha). It is one Python file with no dependencies other than PyYAML. Copy it into
your repository and adapt it.

![A real run: discover finds the ids, check passes, an engineer changes the value in Dalus, check fails, push writes the repository's value back, and Dalus shows it](docs/demo.gif)

A real run against a local Dalus, 72 seconds ([MP4](docs/demo.mp4)): find the ids with `discover`, `check` passes,
someone changes `battery_capacity` to 110 in Dalus and `check` fails, the repository sets 150, and `push --apply`
writes it back. The key is masked on screen.

| Command | What it does | Key permission |
|---|---|---|
| `discover` | Lists models, branches, parts and variables so you can find the ids | Read model data |
| `check` | Compares every mapped parameter with Dalus. Exit 0 when all match, 1 on any difference, 2 on an error | Read model data |
| `push` | Shows the writes that would make Dalus match the repository. Add `--apply` to make them | Read model data and Apply model changes |

## 1. Before you start

- Your Dalus team needs the public API turned on. During the alpha, ask Dalus to enable it.
- Create a key in Dalus: **Account settings > API keys > Create API key**. Use the **Viewer** preset (Read model data)
  for `check`. Use **Editor** (adds Apply model changes) only for a key that will run `push`. Limit it to the models it
  needs. The key is shown once; store it as a CI secret, never in the repository. A key acts as you and never has more
  access than you do.
- Set two environment variables:

```sh
export DALUS_API_URL=https://eu.app.dalus.io   # your Dalus origin: app., eu.app. or au.app.dalus.io
export DALUS_API_KEY=...                       # read it from your secret store
pip install -r requirements.txt
```

## 2. Find the ids

```sh
python dalus_params.py discover models
python dalus_params.py discover branches --model <modelId>
python dalus_params.py discover parts --model <modelId> --branch main
python dalus_params.py discover variables --model <modelId> --branch main --part <partId>
```

`discover variables` prints entries ready to paste into `dalus-params.yaml`. You can also search instead of naming a
part: `--search battery,mass`. Ids stay the same when a variable or part is renamed, so the mapping keeps working.

## 3. Map repository values to Dalus variables

[`dalus-params.yaml`](dalus-params.yaml) names the model and branch, then one entry per parameter:

```yaml
model: <modelId>
branch: main
parameters:
  - file: config/flight.yaml      # relative to dalus-params.yaml; .yaml, .yml or .json
    key: power.battery_capacity   # dotted path inside the file
    variableId: <variableId>
    unitName: watt hour           # what the Dalus variable must carry; null for none
    prefix: null                  # SI prefix such as kilo; null for none
```

The repository file holds plain numbers, so the mapping states the unit they are in. Use the unit names `discover`
prints, such as `watt hour` or `gram`.

YAML files are read with the YAML 1.2 core schema, the one JSON follows: `1e-6`, `-.5` and `0x10` are numbers,
`2024-01-01` is text. Spellings that older YAML 1.1 tools read differently, such as `010` (octal 8 there), `1:30`,
`1_000`, `0b10` or `yes`/`no`/`on`/`off`, stop the run with an error asking you to quote the text or write the number
plainly. So does a number Dalus could not store exactly (`1e400`, `1e-400`, or an integer beyond 2^53 written as
`9007199254740993.0`), and a key given twice. Arrays of numbers, strings or booleans are supported. Dalus keeps the value, the unit
and the SI prefix apart: `4.2` with prefix `kilo` and unit `gram` is 4.2 kg. The check compares all three, so a
variable changed from kg to g fails even if its number still looks right.

## 4. Check

```console
$ python dalus_params.py check
DIFF  power.battery_capacity: value: repo 120, Dalus 110
OK    structure.dry_mass
1 of 2 parameters match.
```

A parameter also fails when its variable is missing, or when Dalus reports its value as `stale` (a formula that could
not be recalculated) or `nonFinite`. Numbers must match exactly unless the entry sets `tolerance`. Values computed by a
Dalus formula carry rounding at about 1e-10, so give those a small tolerance.

## 5. Write the repository's values into Dalus

```console
$ python dalus_params.py push
plan power.battery_capacity: 110 -> 150
Dry run: nothing was written. Run again with --apply.
$ python dalus_params.py push --apply
plan power.battery_capacity: 110 -> 150
Dalus applied 1 of 1 changes.
Verifying:
OK    power.battery_capacity
OK    structure.dry_mass
2 of 2 parameters match.
```

How the write stays safe:

- **It never writes over a state of the branch it has not read.** Every write carries the `revision` from the read it
  was planned on. If anyone changed the branch since that read, Dalus refuses the whole write with
  `409 revision_conflict` and changes nothing. The script then reads the branch again, plans again and retries. It
  allows 5 such retries in all; batches Dalus confirms don't count, so a large mapping is never cut short. A value
  Dalus does not keep after two confirmed writes is reported and left alone. An edit someone made in Dalus before that read is overwritten: in
  `push`, the repository is the source of truth, so run `check` first if you want to see what would be replaced.
- **It only writes plain values.** Writing a value replaces the variable's value, expression and value mode (its name,
  unit and description stay), so the script writes only where Dalus holds exactly the plain value it would write
  itself. It skips a parameter whose unit or
  prefix differs, one whose value would change kind (a number into a string, or a list of numbers into a list of
  strings), and one Dalus computes from an expression, such as a reference to another variable, arithmetic or an
  array element formula. It also skips values Dalus cannot hold exactly: integers beyond 2^53, arrays over 1,000
  elements, strings over 4,096 characters, nested arrays or empty entries. Those need a person.
- **A write can partly succeed.** Writes are not all-or-nothing: Dalus applies the valid changes and lists the failed
  ones. The script reports each failure and ends with a fresh check, so the exit code reflects the final state.
- **A lost response is not resent blindly.** After a `503`, a timeout or a dropped connection the script reads the
  branch again first, because the write may already have landed.
- It waits and retries on `429` using the `Retry-After` header.

Writes go to the branch named in `dalus-params.yaml`. A frozen or read-only branch returns `409 branch_read_only`.
If a branch slug looks like a number, quote it (`branch: "2024"`); the script refuses unquoted ones.

## 6. Run it in GitHub Actions

[`.github/workflows/parameter-sync.yml`](../.github/workflows/parameter-sync.yml) runs `check` on every pull request
and every night, so an edit made in Dalus between pull requests is caught too. The write job runs only when someone
starts the workflow by hand with **push** ticked, in a `dalus-write` environment you can protect with required
reviewers. Set the repository variable `DALUS_API_URL` and the repository secret `DALUS_API_KEY` (Viewer). Store
`DALUS_WRITE_API_KEY` (Editor) only as a secret of the `dalus-write` environment, so nothing can use it without that
approval. Pull requests from forks and from Dependabot get no secrets, so the check skips them. A pull request from a
branch of your own repository runs its own version of the script with the Viewer key, so anyone who can push a branch
can read the models that key reaches: limit the key to those models. The script never prints the key, even when a
server or proxy quotes it back.

## Limits to know

- The API is in alpha. Within v1, changes are additive only, and clients should ignore fields they do not know. The
  full reference is at `<your Dalus origin>/api/v1/docs`.
- A read by id takes up to 100 ids, and a response is capped at about 80,000 characters. The script splits larger
  mappings and oversized reads, and makes sure every part of the read comes from the same state of the branch.
- Calls are rate-limited per key and per model. Large models take longer to read, so check from CI, not in a tight loop.

## Tests

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

The tests run against [`tests/fake_dalus.py`](tests/fake_dalus.py), a small in-memory stand-in for the API.
