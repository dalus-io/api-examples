#!/usr/bin/env python3
"""Check the eclipse power budget against the live values in Dalus.

During eclipse the battery alone powers the payload and the avionics. This script reads the battery
capacity, the depth-of-discharge limit, both loads and the eclipse duration from the Dalus model,
and fails when the battery would discharge deeper than the limit. Run it in CI or before a test
campaign: when an engineer changes a value in Dalus, the next run uses it, with no copy to update.

Environment: DALUS_API_URL, DALUS_API_KEY, DALUS_MODEL, optional DALUS_BRANCH.
Exit 0 within the limit, 1 over it, 2 on an error.
"""

import math
import os
import sys

from dalus_live import Dalus, DalusError, _clean, _Redacting

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
SECONDS_PER_HOUR = 3600
TOLERANCE_POINTS = 1e-9  # 30% computed as 30.000000000000004 is still 30%


def _points(difference):
    """One decimal, or two significant digits when that would round a real difference to 0.0."""
    if difference == 0:
        return "0.0"
    return "%.1f" % difference if abs(difference) >= 0.05 else "%.2g" % difference


def _side_by_side(dod, limit, margin):
    """The depth of discharge and the limit with the same number of decimals: one, or as many as it
    takes for the printed pair to show the verdict (below the limit on PASS, equal at it, above on
    FAIL), so rounding never shows 30.1% against a 30.08% limit the budget is within."""
    want = 0 if margin == 0 else (-1 if margin > 0 else 1)  # sign of shown dod - shown limit
    written = "%g" % limit  # the limit as an engineer typed it: 30, 30.08
    first = len(written.split(".")[1]) if "." in written and "e" not in written else 1
    for digits in range(max(1, first), 13):
        shown = ["%.*f" % (digits, x) for x in (dod, limit)]
        a, b = (float(x) for x in shown)
        if (a > b) - (a < b) == want:
            return shown
    return [repr(dod), repr(limit)]


def _number(parameter):
    value = parameter.value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DalusError("%s in %s is %r in Dalus, not a finite number." % (parameter.name, parameter.part, value))
    return value


def main(environ=None, out=None):
    environ = os.environ if environ is None else environ
    out = _Redacting(out or sys.stdout, environ.get("DALUS_API_KEY"))  # never print the key
    try:
        dalus = Dalus.from_env(environ=environ)
        used = [
            dalus.parameter("battery_capacity", part="Power subsystem", unit="watt hour"),
            dalus.parameter("max_depth_of_discharge", part="Power subsystem", unit="percentage"),
            dalus.parameter("power", part="Payload", unit="watt"),
            dalus.parameter("power", part="Avionics", unit="watt"),
            dalus.parameter("eclipse_duration", part="Orbit", unit="second"),
        ]
        capacity, max_dod, payload, avionics, eclipse = (_number(p) for p in used)
        if capacity <= 0:
            raise DalusError("battery_capacity must be above 0 Wh; Dalus has %s." % capacity)
        if min(payload, avionics, eclipse) < 0:
            raise DalusError("Loads and eclipse_duration cannot be negative; Dalus has %s W, %s W, %s s." % (payload, avionics, eclipse))
        if not 0 < max_dod <= 100:
            raise DalusError("max_depth_of_discharge must be above 0 and at most 100%%; Dalus has %s." % max_dod)
    except DalusError as error:
        out.write("error: %s\n" % _clean(error))
        return EXIT_ERROR

    out.write("Live from Dalus, branch %s\nrevision %s\n" % (_clean(dalus.branch), _clean(used[0].revision)))
    for p in used:
        out.write("  %-42s %s\n" % (_clean("%s / %s" % (p.part, p.name)), _clean(p.quantity)))
    load = payload + avionics
    energy = load * eclipse / SECONDS_PER_HOUR
    dod = 100 * energy / capacity
    out.write("\nEclipse: %g W for %.1f min = %.2f Wh\n" % (load, eclipse / 60, energy))
    margin = max_dod - dod
    if abs(margin) <= TOLERANCE_POINTS:
        margin = 0.0  # float error on a budget exactly at the limit: the verdict and the text both say 0
    shown_dod, shown_limit = _side_by_side(dod, max_dod, margin)
    out.write("Depth of discharge: %s%% of %g Wh (limit %s%%)\n" % (shown_dod, capacity, shown_limit))
    if margin >= 0:
        out.write("PASS  margin %s points\n" % _points(margin))
        return EXIT_PASS
    out.write("FAIL  %s points over the limit\n" % _points(-margin))
    return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
