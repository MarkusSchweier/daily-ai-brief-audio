"""`Plan` -- the one place that decides whether a mutation actually happens
(ADR-0019 D5: "dry run unless `--execute`; every mutation is printed as the exact API
call it will make").

Every mutating code path in this package calls `Plan.act(description, fn)`. In dry-run
mode `fn` is never invoked, so a dry run makes literally zero mutating API calls -- the
tests assert that against recording fake clients, rather than trusting a flag that is
threaded through by hand.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Callable, TextIO


@dataclass
class PlannedAction:
    description: str
    executed: bool


@dataclass
class Plan:
    execute: bool = False
    out: TextIO = field(default_factory=lambda: sys.stdout)
    actions: list[PlannedAction] = field(default_factory=list)

    # -- output helpers ------------------------------------------------------------
    def say(self, message: str = "") -> None:
        print(message, file=self.out)

    def note(self, message: str) -> None:
        """Something true about the live state that needed no action."""
        self.say(f"  - {message}")

    def step(self, title: str) -> None:
        self.say(f"\n{title}")

    # -- the gate ------------------------------------------------------------------
    def act(self, description: str, fn: Callable[[], None]) -> None:
        """Perform `fn`, or describe it. The description must name the real API call."""
        self.actions.append(PlannedAction(description=description, executed=self.execute))
        if not self.execute:
            self.say(f"  - WOULD: {description}")
            return
        self.say(f"  - DOING: {description}")
        fn()
        self.say("    done")

    @property
    def changed(self) -> bool:
        return bool(self.actions)

    def summary(self) -> str:
        if not self.actions:
            return "Nothing to do — already in the requested state."
        verb = "Performed" if self.execute else "Would perform"
        lines = [f"{verb} {len(self.actions)} action(s):"]
        lines += [f"  {index}. {action.description}" for index, action in enumerate(self.actions, start=1)]
        if not self.execute:
            lines.append("\nNothing was changed. Re-run with --execute to apply.")
        return "\n".join(lines)
