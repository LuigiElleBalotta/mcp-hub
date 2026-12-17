"""FreefallSettings: defaults, validation, config.json round trip (freefall-tab R3, R4)."""
import json

import pytest

from mcp_hub.config import (
    FREEFALL_DEFAULT_BASE_URL, FreefallSettings, freefall_settings_from_dict, load_config, save_config,
)


def test_defaults_are_the_standard_preset():
    s = freefall_settings_from_dict({})
    assert s.baseUrl == FREEFALL_DEFAULT_BASE_URL
    assert s.planner == "cc/claude-sonnet-5-5"
    assert s.decider == "cc/claude-haiku-5-5"
    assert s.mode == "dry-run"
    assert s.disclosureAccepted is False and s.mcpRegistered is False


@pytest.mark.parametrize("bad", [
    {"baseUrl": "http://gateway.example/v1"},   # cleartext off-box
    {"baseUrl": "ftp://gateway.example/v1"},
    {"baseUrl": "https://"},
    {"mode": "drive"},                          # Freefall on Windows refuses it
    {"planner": "two words"},
    {"decider": ""},
    {"maxSeconds": 5},
    {"maxSeconds": True},
    {"disclosureAccepted": "yes"},
    {"unknownField": 1},
])
def test_invalid_settings_are_rejected(bad):
    with pytest.raises(ValueError):
        freefall_settings_from_dict(bad)


def test_loopback_http_is_allowed_and_url_is_normalised():
    s = freefall_settings_from_dict({"baseUrl": " http://127.0.0.1:20128/v1/ "})
    assert s.baseUrl == "http://127.0.0.1:20128/v1"


def test_config_roundtrip_and_default_is_not_written(tmp_path):
    path = tmp_path / "config.json"
    cfg = load_config(path)
    save_config(cfg, path)
    assert "freefall" not in json.loads(path.read_text(encoding="utf-8"))

    cfg.freefall = freefall_settings_from_dict({"planner": "cc/claude-opus-5-5", "mode": "background", "app": "Notepad"})
    save_config(cfg, path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["freefall"]["planner"] == "cc/claude-opus-5-5"
    assert load_config(path).freefall == cfg.freefall


def test_api_key_is_never_a_field():
    assert not any("key" in f.lower() for f in FreefallSettings.__dataclass_fields__)


def test_older_config_without_freefall_key_loads(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"hub": {}, "servers": {}}), encoding="utf-8")
    assert load_config(path).freefall == FreefallSettings()
