#!/usr/bin/env python3
"""Check that randoSense's developer field was recorded in a FIT file.

Usage:
    python garmin/tools/verify_fit.py path/to/ride.fit [--field NAME]

Download the *original* FIT file from Garmin Connect (activity -> gear icon ->
Export Original), unzip it, and point this script at the .fit file.
"""
import argparse
import sys

import fitdecode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fit_file")
    parser.add_argument("--field", help="Developer field name to look for (default: list all)")
    args = parser.parse_args()

    dev_fields = {}  # name -> (units, sample count, first value, last value)
    with fitdecode.FitReader(args.fit_file) as fit:
        for frame in fit:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            for f in frame.fields:
                if getattr(f, "field_type", None) != "devfield":
                    continue
                name = f.name or f"dev_{f.def_num}"
                units, count, first, _ = dev_fields.get(name, (f.units, 0, f.value, None))
                dev_fields[name] = (units, count + 1, first, f.value)

    if not dev_fields:
        print("No developer fields found. Is the data field on a data screen, and did it record?")
        return 1

    print(f"Developer fields in {args.fit_file}:")
    for name, (units, count, first, last) in sorted(dev_fields.items()):
        print(f"  {name:<24} units={units!s:<8} samples={count:<6} first={first} last={last}")

    if args.field and args.field not in dev_fields:
        print(f"\nField '{args.field}' NOT found.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
