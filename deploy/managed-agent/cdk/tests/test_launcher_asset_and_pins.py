"""The launcher's dependency pins and deployment-package contents (ADR-0019 D7 #2,
PRD suspend-resume.md FR-10/R4/AC-10).

Two invariants, both of which were violated by the live system on 2026-12-13:
  1. every dependency is pinned to an exact version, so rebuilding the asset during a
     suspend/resume deploy cannot change deployed code;
  2. no dev artifact (`tests/`, `requirements-dev.txt`, `.coverage`, `__pycache__`)
     reaches the package, so the asset hash does not depend on whether the test suite
     happened to run first.

Run from `deploy/managed-agent/cdk/` with its own venv (`.venv/bin/python -m pytest`).
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from managed_agent.stack import LAUNCHER_ASSET_EXCLUDES, LAUNCHER_DIR

_REQUIREMENTS = LAUNCHER_DIR / "requirements.txt"
_PIN_RE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)==(?P<version>[A-Za-z0-9._+!-]+)$")

# The direct dependencies, i.e. what the launcher's own modules import. Kept visible
# here as well as in requirements.txt's header so a dropped line is a test failure.
_DIRECT = {"anthropic", "standardwebhooks", "boto3", "botocore", "aws-lambda-powertools"}

# The closure read from the DEPLOYED `daily-brief-agent-launcher` zip's `*.dist-info`
# directories on 2026-12-13 (25 distributions), PLUS the three deliberate security bumps
# made on the security review of this branch (certifi, anyio, urllib3 -- see
# requirements.txt's header). Normalized to PEP-503 names.
_SECURITY_BUMPS = {"certifi": "2026.10.18", "anyio": "4.14.2", "urllib3": "2.8.0"}
_EXPECTED_CLOSURE = {
    "annotated-types": "0.7.0",
    "anthropic": "0.116.0",
    "anyio": "4.14.2",
    "aws-lambda-powertools": "3.31.0",
    "boto3": "1.43.41",
    "botocore": "1.43.41",
    "certifi": "2026.10.18",
    "distro": "1.9.0",
    "docstring-parser": "0.18.0",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpx": "0.28.1",
    "idna": "3.18",
    "jiter": "0.16.0",
    "jmespath": "1.1.0",
    "pydantic": "2.13.4",
    "pydantic-core": "2.46.4",
    "python-dateutil": "2.9.0.post0",
    "s3transfer": "0.19.0",
    "six": "1.17.0",
    "sniffio": "1.3.1",
    "standardwebhooks": "1.0.1",
    "typing-extensions": "4.16.0",
    "typing-inspection": "0.4.2",
    "urllib3": "2.8.0",
}


def _requirement_lines() -> list[str]:
    return [
        line.strip()
        for line in _REQUIREMENTS.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in _requirement_lines():
        match = _PIN_RE.match(line)
        assert match, f"not an exact pin: {line!r}"
        pins[match["name"].lower().replace("_", "-")] = match["version"]
    return pins


def test_every_requirement_is_an_exact_pin():
    """A floor (`>=`) means a future rebuild ships an untested version into the one
    Lambda that authenticates the webhook."""
    for line in _requirement_lines():
        assert _PIN_RE.match(line), f"requirement is not pinned: {line!r}"


def test_pins_match_the_expected_closure_exactly():
    """The deployed closure with the three security bumps applied, and nothing else: a
    fourth version drifting in means someone ran `pip freeze` instead of re-deriving."""
    assert _pins() == _EXPECTED_CLOSURE


def test_the_security_bumps_are_present_and_are_the_only_deviation():
    pins = _pins()
    for name, version in _SECURITY_BUMPS.items():
        assert pins[name] == version, name
    # Everything else still matches what the live Lambda was running on 2026-12-13.
    deployed_before_the_bumps = {
        **_EXPECTED_CLOSURE,
        "certifi": "2026.6.17",
        "anyio": "4.14.1",
        "urllib3": "2.7.0",
    }
    differing = {k for k in pins if pins[k] != deployed_before_the_bumps[k]}
    assert differing == set(_SECURITY_BUMPS)


def test_the_direct_dependencies_are_all_present():
    assert _DIRECT <= set(_pins())


def test_standardwebhooks_stays_a_separate_unlocked_line():
    """_LocalPipBundling splits it out for a second, unlocked pip pass because it is
    sdist-only on PyPI and cannot survive `--only-binary=:all:` — pinning must not have
    merged it into the locked set."""
    assert any(line.startswith("standardwebhooks==") for line in _requirement_lines())


# --- What ends up in the deployment package -----------------------------------------


def test_asset_excludes_cover_every_dev_artifact_found_in_the_live_zip():
    assert {"tests", "requirements-dev.txt", ".coverage", "__pycache__"} <= set(LAUNCHER_ASSET_EXCLUDES)


def test_a_local_virtualenv_cannot_change_the_asset():
    """The README's own instructions create `microvm/launcher/.venv` to run the launcher's
    unit tests — INSIDE the asset directory. Before this exclusion, doing so changed the
    asset hash (a real, observed `cdk diff` difference on 2026-12-13): a ~40 MB
    virtualenv was being copied into the deployment package."""
    assert {".venv", "venv"} <= set(LAUNCHER_ASSET_EXCLUDES)
    ignore = shutil.ignore_patterns(*LAUNCHER_ASSET_EXCLUDES)
    ignored = ignore(str(LAUNCHER_DIR), [".venv", "venv", ".DS_Store", "launcher.py"])
    assert {".venv", "venv", ".DS_Store"} <= set(ignored)
    assert "launcher.py" not in ignored


def test_the_copy_filter_drops_dev_artifacts_and_keeps_the_handler():
    """Exercises the real `shutil.ignore_patterns(*LAUNCHER_ASSET_EXCLUDES)` against the
    real launcher directory listing — the exact filter `_LocalPipBundling.try_bundle()`
    passes to `copytree`, without needing a pip install."""
    ignore = shutil.ignore_patterns(*LAUNCHER_ASSET_EXCLUDES)
    names = [entry.name for entry in Path(LAUNCHER_DIR).iterdir()]
    ignored = ignore(str(LAUNCHER_DIR), names)

    assert "tests" in ignored
    assert "requirements-dev.txt" in ignored
    assert "requirements.txt" in ignored
    for dev_artifact in (".coverage", "__pycache__"):
        if dev_artifact in names:
            assert dev_artifact in ignored

    assert "launcher.py" not in ignored
    assert "shared" not in ignored
