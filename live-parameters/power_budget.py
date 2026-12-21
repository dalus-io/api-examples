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
import sys

from dalus_live import Dalus, DalusError

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
SECONDS_PER_HOUR = 3600


def _number(parameter):
    value = parameter.value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DalusError("%s in %s is %r in Dalus, not a finite number." % (parameter.name, parameter.part, value))
    return value


def main(environ=None, out=None):
    out = out or sys.stdout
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
    except DalusError as error:
        out.write("error: %s\n" % error)
        return EXIT_ERROR

    out.write("Live from Dalus, branch %s, revision %s\n" % (dalus.branch, dalus.revision))
    for p in used:
        out.write("  %-42s %s\n" % ("%s / %s" % (p.part, p.name), p.quantity))
    load = payload + avionics
    energy = load * eclipse / SECONDS_PER_HOUR
    dod = 100 * energy / capacity
    out.write("\nEclipse: %g W for %.1f min = %.2f Wh\n" % (load, eclipse / 60, energy))
    out.write("Depth of discharge: %.1f%% of %g Wh (limit %g%%)\n" % (dod, capacity, max_dod))
    if dod <= max_dod:
        out.write("PASS  margin %.1f points\n" % (max_dod - dod))
        return EXIT_PASS
    out.write("FAIL  %.1f points over the limit\n" % (dod - max_dod))
    return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
