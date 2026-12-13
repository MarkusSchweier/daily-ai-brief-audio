"""The deliver Lambda's one third-party dependency is pinned (ADR-0019 D7 #2, PRD
suspend-resume.md FR-10).

`markdown` was `>=3.7,<4.0`, so any future `cdk deploy` — including one made during a
hibernation or a resume — would rebuild the asset against whatever 3.x PyPI serves that
day. That matters more here than for a typical dependency: `delivery_core.derive_html()`
is a deterministic, byte-for-byte-regression-tested converter, and the regression
fixtures were produced by one specific markdown release.
"""

from __future__ import annotations

import re
from pathlib import Path

_REQUIREMENTS = Path(__file__).resolve().parent.parent / "functions" / "deliver" / "requirements.txt"

# Read from the DEPLOYED `brief-delivery-deliver` zip's `markdown-3.10.2.dist-info` on
# 2026-12-13, not from a fresh resolve.
_DEPLOYED = {"markdown": "3.10.2"}

_PIN_RE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)==(?P<version>[A-Za-z0-9._+!-]+)$")


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in _REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN_RE.match(line)
        assert match, f"requirement is not an exact pin: {line!r}"
        pins[match["name"].lower()] = match["version"]
    return pins


def test_markdown_is_pinned_to_the_deployed_version():
    assert _pins() == _DEPLOYED
