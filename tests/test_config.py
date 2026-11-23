"""Lesson 12: no unmeasured limits. Every number in the config is a limit with a source."""

import tomllib

import pytest

from conftest import EXAMPLE
from steward.config import NOT_LIMITS, ConfigError, load


def numbers(node, path=()):
    if isinstance(node, bool):
        return
    if isinstance(node, (int, float)):
        yield path
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from numbers(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from numbers(v, path + (str(i),))


def test_every_limit_in_the_example_config_has_a_source():
    raw = tomllib.loads((EXAMPLE / "steward.toml").read_text())
    assert raw.get("limits", {}) == {}
    for path in numbers(raw):
        assert path[0] == "limits" or path[:2] in NOT_LIMITS
    assert load(EXAMPLE / "steward.toml").limits == {}


def write(tmp_path, text):
    path = tmp_path / "steward.toml"
    path.write_text(text)
    return path


def test_a_number_outside_limits_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="numbers outside"):
        load(write(tmp_path, "[model]\ntimeout = 30\n"))


def test_a_limit_without_a_source_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="no source"):
        load(write(tmp_path, '[limits.x]\nvalue = 3\nkind = "measured"\nsource = " "\n'))


def test_a_limit_with_an_unknown_kind_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="kind"):
        load(write(tmp_path, '[limits.x]\nvalue = 3\nkind = "cautious default"\nsource = "felt right"\n'))


def test_legacy_wake_rules_are_refused(tmp_path):
    with pytest.raises(ConfigError, match="replace"):
        load(write(tmp_path, '[[wake]]\naction = "wake"\n'))


@pytest.mark.parametrize("value", ["inf", "-3", "nan", "true"])
def test_a_limit_needs_a_finite_nonnegative_number(tmp_path, value):
    with pytest.raises(ConfigError):
        load(write(tmp_path, f'[limits.x]\nvalue = {value}\nkind = "system"\nsource = "API"\n'))


def test_a_config_with_a_sourced_limit_loads(tmp_path):
    config = load(write(tmp_path, '[limits.x]\nvalue = 3\nkind = "system"\nsource = "the API documents 3"\n'))
    assert config.limit("x") == 3


def test_legacy_live_tracker_configuration_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="Disable"):
        load(write(tmp_path, "[github]\nenabled = true\n"))
