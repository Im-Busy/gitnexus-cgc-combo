import json
from pathlib import Path
import sys

import pytest

from src.git_snapshot import ImpactError
from src.host_setup import registration


def test_registration_preserves_legacy_entries_and_rolls_back(tmp_path):
    config = tmp_path / "opencode.json"
    original = {"model": "example/model", "mcp": {"servers": {
        "gitnexus": {"type": "local", "command": ["gitnexus", "mcp"]},
        "other": {"type": "local", "command": ["other"]},
    }}}
    config.write_text(json.dumps(original), encoding="utf-8")
    inputs = (config, tmp_path / "repo with spaces", Path(sys.executable), tmp_path / "state")
    old_bytes = config.read_bytes()
    assert registration(*inputs, remove=False, apply=False)["status"] == "preview"
    assert config.read_bytes() == old_bytes
    added = registration(*inputs, remove=False, apply=True)
    assert added["status"] == "applied"
    assert added["entry"]["command"][2] == str(inputs[1])
    assert added["entry"]["protocol"] == "2026-07-28"
    assert registration(*inputs, remove=False, apply=True)["status"] == "unchanged"
    assert registration(*inputs, remove=True, apply=False)["status"] == "preview"
    assert registration(*inputs, remove=True, apply=True)["status"] == "applied"
    assert json.loads(config.read_text(encoding="utf-8")) == original
    assert registration(*inputs, remove=True, apply=True)["status"] == "unchanged"


def test_registration_retains_conflicting_server(tmp_path):
    config = tmp_path / "opencode.json"
    config.write_text('{"mcp":{"servers":{"combo_impact":{"type":"local","command":["other"]}}}}',
                      encoding="utf-8")
    original = config.read_bytes()
    for remove in (True, False):
        with pytest.raises(ImpactError, match="different setup"):
            registration(config, tmp_path, Path(sys.executable), tmp_path / "state",
                         remove=remove, apply=True)
    assert config.read_bytes() == original


@pytest.mark.parametrize("original", [
    {"model": "example/model"},
    {"mcp": {"gitnexus": {"type": "local", "command": ["gitnexus", "mcp"]}}},
])
def test_registration_rolls_back_new_wrappers(tmp_path, original):
    config = tmp_path / "opencode.json"
    config.write_text(json.dumps(original), encoding="utf-8")
    inputs = (config, tmp_path, Path(sys.executable), tmp_path / "state")

    added = registration(*inputs, remove=False, apply=True)
    registered = json.loads(config.read_text(encoding="utf-8"))
    assert registered["mcp"]["servers"] == {"combo_impact": added["entry"]}
    for name, entry in original.get("mcp", {}).items():
        assert registered["mcp"][name] == entry

    assert registration(*inputs, remove=True, apply=True)["status"] == "applied"
    assert json.loads(config.read_text(encoding="utf-8")) == original


def test_registration_refuses_conflicting_flat_server(tmp_path):
    config = tmp_path / "opencode.json"
    original = b'{"mcp":{"combo_impact":{"type":"local","command":["other"]}}}'
    config.write_bytes(original)
    for remove in (True, False):
        with pytest.raises(ImpactError, match="different setup"):
            registration(config, tmp_path, Path(sys.executable), tmp_path / "state",
                         remove=remove, apply=True)
    assert config.read_bytes() == original


@pytest.mark.parametrize("source", [
    b'{\r\n  // agent defaults\r\n  "model": "example/model",\r\n}\r\n',
    b'{"mcp": { /* legacy servers */ "gitnexus": {"type": "local", "command": ["gitnexus"]}, }}\n',
    b'{"mcp": {"servers": { /* keep other */ "other": {"type": "local", "command": ["other"]}, }}}\n',
])
def test_jsonc_registration_preserves_comments_and_rolls_back(tmp_path, source):
    config = tmp_path / "opencode.jsonc"
    config.write_bytes(source)
    inputs = (config, tmp_path, Path(sys.executable), tmp_path / "state")
    assert registration(*inputs, remove=False, apply=False)["status"] == "preview"
    assert config.read_bytes() == source
    assert registration(*inputs, remove=False, apply=True)["status"] == "applied"
    assert b'"combo_impact"' in config.read_bytes()
    assert registration(*inputs, remove=False, apply=True)["status"] == "unchanged"
    assert registration(*inputs, remove=True, apply=True)["status"] == "applied"
    assert config.read_bytes() == source


def test_jsonc_rollback_refuses_to_delete_user_comment(tmp_path):
    config = tmp_path / "opencode.jsonc"
    inputs = (config, tmp_path, Path(sys.executable), tmp_path / "state")
    registration(*inputs, remove=False, apply=True)
    text = config.read_text(encoding="utf-8").replace('"type":', '/* keep reason */ "type":')
    config.write_text(text, encoding="utf-8")
    original = config.read_bytes()
    with pytest.raises(ImpactError, match="remove JSONC comments"):
        registration(*inputs, remove=True, apply=True)
    assert config.read_bytes() == original


@pytest.mark.parametrize("suffix", ["json", "jsonc"])
def test_register_upgrades_matching_entry_without_protocol(tmp_path, suffix):
    config = tmp_path / f"opencode.{suffix}"
    inputs = (config, tmp_path, Path(sys.executable), tmp_path / "state")
    preview = registration(*inputs, remove=False, apply=False)
    previous = {key: value for key, value in preview["entry"].items() if key != "protocol"}
    config.write_text(json.dumps({"mcp": {"servers": {"combo_impact": previous}}}), encoding="utf-8")
    assert registration(*inputs, remove=False, apply=True)["status"] == "applied"
    assert registration(*inputs, remove=False, apply=True)["status"] == "unchanged"
    assert registration(*inputs, remove=True, apply=True)["status"] == "applied"
    assert json.loads(config.read_text(encoding="utf-8")) == {}
