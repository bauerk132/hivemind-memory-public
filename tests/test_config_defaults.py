import importlib.resources

from hivemind.config import load_config


def test_fresh_defaults_and_explicit_upgrade_settings(tmp_path):
    config = tmp_path / 'hivemind.toml'
    config.write_bytes(importlib.resources.files('hivemind').joinpath('templates/hivemind.toml').read_bytes())
    fresh = load_config(tmp_path)
    assert not fresh.backup['enabled'] and not fresh.email['enabled']
    assert not fresh.notion['handoff_log'] and not fresh.projects
    assert not fresh.email['from'] and not fresh.email['to'] and fresh.email['writer'] == 'none'
    config.write_text('[backup]\nenabled=true\n[email]\nenabled=true\nfrom="sender@example.test"\n', encoding='utf-8')
    existing = load_config(tmp_path)
    assert existing.backup['enabled'] and existing.email['enabled']
    assert existing.email['from'] == 'sender@example.test'
