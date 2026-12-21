# Read parameters from Dalus live

Your code needs numbers that engineers own in the Dalus system model: battery capacity, loads, durations,
limits. Instead of copying them into the repository, read them from Dalus when the code runs. When someone
changes a value in Dalus, the next run uses it. There is no copy to update and nothing to keep in step.

This example is one Python module, [`dalus_live.py`](dalus_live.py), standard library only, and a small program
that uses it, [`power_budget.py`](power_budget.py). It uses the Dalus public API (v1, alpha) and only reads.
Copy the module into your code and adapt it.

![A real run: the power budget passes with the values in Dalus, an engineer raises the payload power in Dalus, and the next run fails with no change to the code](docs/demo.gif)

A real run against a local Dalus ([MP4](docs/demo.mp4)): `power_budget.py` passes with the values in the model.
An engineer raises the payload power from 18 W to 60 W in Dalus, and the next run fails without any change to
the code. The key is masked on screen.

## 1. Before you start

- Your Dalus team needs the public API turned on. During the alpha, ask Dalus to enable it.
- Create a key in Dalus: **Account settings > API keys > Create API key** with the **Viewer** preset (Read model
  data), limited to the models it needs. The key is shown once; keep it in your secret store or CI secrets.
  A key acts as you and never has more access than you do.
- Set the environment:

```sh
export DALUS_API_URL=https://eu.app.dalus.io   # your Dalus origin: app., eu.app. or au.app.dalus.io
export DALUS_API_KEY=...                       # read it from your secret store
export DALUS_MODEL=<modelId>                   # python dalus_live.py models
export DALUS_BRANCH=main                       # optional: a branch slug or id, main by default
```

## 2. Find the names

```console
$ python dalus_live.py models
$ python dalus_live.py list --search power
# branch main, revision 6f1c…
Avionics / power = 9 watt
Payload / power = 18 watt
Power subsystem / battery_capacity = 120 watt hour
Power subsystem / max_depth_of_discharge = 30 percentage
```

Each line is `part / variable = value prefix unit`; `--search` matches part labels and names. `python dalus_live.py get power --part Payload` reads one.

## 3. Use them in your code

```python
from dalus_live import Dalus

dalus = Dalus.from_env()
capacity = dalus.parameter("battery_capacity", part="Power subsystem", unit="watt hour").value
payload = dalus.parameter("power", part="Payload", unit="watt").value
print("values from Dalus revision", dalus.revision)
```

- **Name and part.** A name that is unique in the model needs no `part`. When two parts own a variable of the same
  name, such as `power` above, pass the part's label (or its id), or the lookup stops and lists them. A name that
  is not found stops the run with the names closest to it. `parameter(id=...)` reads by variable id, which stays the
  same when a variable is renamed. A parameter's `.part` is the part it was found through, and `.parts` lists
  every part that owns it.
- **Units.** Pass `unit`, and `prefix` when the value carries an SI prefix (`unit="gram", prefix="kilo"`). If
  someone changes the unit or the prefix in Dalus, the lookup raises `UnitMismatch` instead of handing your code
  0.12 kWh as if it were 0.12 Wh. Use the unit names `list` prints. Without `unit`, nothing is checked.
- **Formulas.** A variable computed by a formula reads as its current result. If Dalus could not recalculate it,
  the lookup raises `StaleValue`; pass `allow_stale=True` to take the value Dalus holds anyway (its last
  result, or one computed from other stale values). `Infinity`, `-Infinity`
  and `NaN` arrive as Python floats. JSON cannot carry them, so the API sends them as text and marks the variable;
  a text value spelled exactly `NaN` in such a variable cannot be told apart from the number.
- **One read per run.** The first lookup reads every part and variable of the branch at one revision, and later
  lookups are answered from memory, so all values come from the same state of the model. `dalus.revision` and each
  parameter's `.revision` name that state: log it, and you know which values a run used. A long-running service can call `dalus.refresh()`, or
  pass `max_age=300` to re-read when the values are older than five minutes. A re-read can fall between two
  lookups, so read the values a calculation needs together right after a `refresh()`, or check that their
  `.revision` is the same. A failed refresh keeps the values it
  had and raises.
- **Errors.** Everything the module raises about Dalus or its answers is a `DalusError`: `NotFound`,
  `AmbiguousName`, `UnitMismatch`, `StaleValue`, `ApiError` (with `.status` and `.code`) and `ConfigError`. A call
  that cannot be right, such as passing both a name and an id, raises `ValueError`. Decide what your program does
  when Dalus cannot be reached; the module never falls back to a value it did not read.

Reading a large model takes a moment, about a second per request for a model of tens of megabytes. A read takes
a request per page of the branch listing (100 branches each) to find the branch, then one per page of parts and of
variables (up to 500 each, fewer when they are large). Read once at start-up rather than per call, as the module does.

## 4. The example program

[`power_budget.py`](power_budget.py) checks that the battery covers the eclipse. It reads five parameters, prints
them with the revision they came from, and exits 0 when the depth of discharge is within the limit, 1 when it is
over, and 2 on an error such as a changed unit.

```console
$ python power_budget.py
Live from Dalus, branch main
revision 6f1c…
  Power subsystem / battery_capacity         120 watt hour
  Power subsystem / max_depth_of_discharge   30 percentage
  Payload / power                            18 watt
  Avionics / power                           9 watt
  Orbit / eclipse_duration                   2100 second

Eclipse: 27 W for 35.0 min = 15.75 Wh
Depth of discharge: 13.1% of 120 Wh (limit 30.0%)
PASS  margin 16.9 points
```

The same check fits a CI job. Store the key as a secret and the origin and model as variables, then run it:

```yaml
- run: python live-parameters/power_budget.py
  env:
    DALUS_API_URL: ${{ vars.DALUS_API_URL }}
    DALUS_MODEL: ${{ vars.DALUS_MODEL }}
    DALUS_API_KEY: ${{ secrets.DALUS_API_KEY }}
```

To try it on your own model, give it parts labelled `Power subsystem` (with `battery_capacity` in watt hour and
`max_depth_of_discharge` in percentage), `Payload` and `Avionics` (each with `power` in watt) and `Orbit` (with
`eclipse_duration` in second), or change the names in `power_budget.py`.

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests run against [`tests/fake_live_dalus.py`](tests/fake_live_dalus.py), a small stand-in for the API. The flow was also
run against a real Dalus: that run is the demo above.

## Safety notes

- The module only sends GET requests. A Viewer key is all it needs.
- The key goes only to `https://` origins (plain `http://` only for `localhost`), and redirects are refused, so
  the key never reaches another host. Error messages and the command line output never print it.
- Names, parts and values are printed with control characters escaped.
- A response whose body takes longer than five minutes in total, error bodies included, is abandoned, so a server that trickles bytes cannot
  hold your program.
- A value nested more than 32 lists deep is refused when you look it up, and `list` shows it as
  `(value nested too deep to read)`; the other parameters stay readable. On Python 3.9 and 3.10, a value nested
  about 1,000 levels deep is past what Python's JSON reader can decode, so the whole read fails with an error.
