import pytest

from avaloqdoc.config import ConfigError, load_config


def test_repo_config_loads(cfg, tmp_path):
    assert cfg.site.base_url == "https://docs.avaloq.com"
    assert cfg.paths.raw_dir == (tmp_path / "data/raw").resolve()
    assert cfg.auth.username_selector == "#username"
    assert cfg.site.allow and cfg.site.deny


def test_missing_required_key(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("site:\n  name: x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="base_url"):
        load_config(p, root=tmp_path)


def test_bad_wait_until(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(
        "site:\n  name: x\n  base_url: https://a\n  seeds: [https://a/]\n  wait_until: nope\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="wait_until"):
        load_config(p, root=tmp_path)
