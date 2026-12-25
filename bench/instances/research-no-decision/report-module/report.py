"""Prints the monthly totals."""

from __future__ import annotations


def report(path):
    rows = []
    with open(path) as handle:
        for line in handle:
            parts = line.strip().split(",")
            if len(parts) == 2:
                rows.append((parts[0], float(parts[1])))
    totals = {}
    for name, amount in rows:
        totals[name] = totals.get(name, 0) + amount
    text = "Monthly report\n"
    for name in sorted(totals):
        text += f"{name}: {totals[name]:.2f}\n"
    print(text)
    return text
