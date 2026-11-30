# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the repository's own checks (scripts/check_neutral.py) and the CLI's offline commands."""

from __future__ import annotations

import base64
import importlib.util
from pathlib import Path

from newspilot.cli import main

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_neutral", ROOT / "scripts" / "check_neutral.py")
check_neutral = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_neutral)


def test_neutral_check_flags_subject_terms(tmp_path):
    bad = tmp_path / "prompt.txt"
    bad.write_text("You are a CRICKET reporter.\n")  # neutral: ok (the check must catch this word)
    problems = check_neutral.scan(tmp_path)
    assert len(problems) == 1 and "'CRICKET'" in problems[0]  # neutral: ok


def test_neutral_check_respects_marker_and_word_boundaries(tmp_path):
    (tmp_path / "ok.md").write_text("Example sections: Cricket, Politics  <!-- neutral: ok -->\nfootballer\n")
    assert check_neutral.scan(tmp_path) == []


def test_engine_core_is_neutral():
    assert check_neutral.scan(ROOT / "engine" / "src") == []


def test_cli_new_master_key(capsys):
    assert main(["secret", "new-master-key"]) == 0
    key = capsys.readouterr().out.strip()
    assert len(base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))) == 32


def test_cli_settings_list_shows_help_and_no_limits_by_default():
    from newspilot import settings_registry
    from newspilot.cli import render_settings
    from newspilot.settings import SettingView

    out = render_settings([SettingView(d, d.default, False) for d in settings_registry.REGISTRY.values()])
    assert "PUBLISHING PACE" in out and "Google" in out
    unlimited = [d for d in settings_registry.REGISTRY.values() if d.default in (None, {})]
    assert out.count("current: not set (no limit)") == len(unlimited)
    assert {d.key for d in unlimited} >= {d.key for d in settings_registry.by_group()["publishing"]}


def test_neutral_check_catches_plurals(tmp_path):
    words = (
        "Compare the new " + "smart" + "phones and count the " + "wick" + "ets.\n"
    )  # split: this file is scanned too
    (tmp_path / "prompt.txt").write_text(words)
    assert len(check_neutral.scan(tmp_path)) == 2
    (tmp_path / "prompt.txt").write_text(words.rstrip("\n") + "  <!-- neutral: ok -->\n")
    assert check_neutral.scan(tmp_path) == []


def test_site_settings_stay_few():
    """Customers must be able to read every setting on one page. See docs/settings.md before raising the budget."""
    from newspilot import settings_registry as r

    basic = r.for_site_owner(include_advanced=False)
    assert len(basic) <= r.SITE_BASIC_BUDGET, f"{len(basic)} basic site settings; the budget is {r.SITE_BASIC_BUDGET}"
    for d in r.REGISTRY.values():
        assert d.help and d.label, f"{d.key} needs a label and help text"
        # A choice (such as a font) is a preference, not a limit, so it may have a default too.
        safe = (
            d.default in (None, {}, [], False)
            or d.scope == "operator"
            or d.kind in ("bool", "text", "choice", "timezone")
        )
        assert safe, f"{d.key}: a site setting's default must be safe (off or empty) unless it is a switch or text"


def test_settings_are_documented():
    """Every registered setting appears in docs/settings.md, so the design page stays true."""
    from newspilot import settings_registry as r

    doc = (ROOT / "docs" / "settings.md").read_text()
    missing = [k for k in r.REGISTRY if f"`{k}`" not in doc]
    assert not missing, f"add these to docs/settings.md: {missing}"


def test_the_version_is_the_same_everywhere():
    import tomllib

    import newspilot

    project = tomllib.loads((ROOT / "engine" / "pyproject.toml").read_text())["project"]
    assert project["version"] == newspilot.__version__
    assert f"## {project['version']}" in (ROOT / "CHANGELOG.md").read_text()


def test_the_package_carries_the_licence():
    for name in ("LICENSE", "NOTICE"):
        assert (ROOT / "engine" / name).read_bytes() == (ROOT / name).read_bytes(), f"engine/{name} is out of date"
