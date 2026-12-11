import tomllib

from optiday import config


OLD = """# my settings
[recording]
interval_seconds = 9

[projects]
Mine = ["mine"]
"""


def test_missing_sections_are_appended_without_touching_existing(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(OLD)
    cfg = config.load_config(p)
    text = p.read_text()
    assert text.startswith(OLD.rstrip("\n"))
    data = tomllib.loads(text)
    assert data["recording"] == {"interval_seconds": 9}
    assert data["youtube"]["ask_if_productive"] is True
    assert "Is this productive?" in text            # comments come along
    assert data["agents"]["claude"]["type"] == "command"   # sub-tables too
    assert "categories" not in data                 # user maps are not filled with examples
    assert data["projects"] == {"Mine": ["mine"]}
    assert cfg.rec["interval_seconds"] == 9


def test_backfill_is_idempotent_and_respects_user_values(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(OLD + "\n[youtube]\nask_if_productive = false\n")
    config.load_config(p)
    once = p.read_text()
    config.load_config(p)
    assert p.read_text() == once
    assert once.count("[youtube]") == 1
    assert config.load_config(p)["youtube"]["ask_if_productive"] is False


def test_full_default_config_needs_nothing(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(config.DEFAULT_CONFIG_TOML)
    assert config.add_missing_sections(p) == []


def test_broken_config_is_left_alone(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[recording\nbroken")
    config.load_config(p)
    assert p.read_text() == "[recording\nbroken"
