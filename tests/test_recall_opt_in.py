"""Upgrade opt-in must be explicit, default-off, and preserve owner settings."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import _settings


@pytest.fixture
def opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv("KENNISBANK_VAULT", str(tmp_path))
    spec = importlib.util.spec_from_file_location(
        "recall_opt_in", ROOT / "scripts" / "configure-recall.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, tmp_path / "kennisbank-settings.json"


@pytest.mark.parametrize("answer", ["", "n", "no", "nee", "maybe"])
def test_default_and_nonaffirmative_answers_do_not_enable(opt_in, answer):
    module, path = opt_in
    original = '{"source_explicit_recall": false, "other": "preserve"}\n'
    path.write_text(original, encoding="utf-8")
    prompts = []
    module.configure("ask", ask=lambda text: prompts.append(text) or answer)
    assert len(prompts) == 1
    assert "[y/N]" in prompts[0]
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("answer", ["y", "Y", "yes", "j", "ja"])
def test_yes_enables_only_explicit_read_routes(opt_in, answer):
    module, path = opt_in
    initial = dict(_settings.DEFAULTS, custom={"keep": [1, 2]})
    path.write_text(json.dumps(initial), encoding="utf-8")
    module.configure("ask", ask=lambda _: answer)
    actual = json.loads(path.read_text(encoding="utf-8"))
    assert actual == dict(initial, source_explicit_recall=True,
                          experience_explicit_recall=True)


@pytest.mark.parametrize("choice", ["ask", "preserve", "enable"])
def test_existing_choices_and_unrelated_data_survive(opt_in, choice):
    module, path = opt_in
    initial = {"source_explicit_recall": True,
               "experience_explicit_recall": False, "custom": "kept"}
    path.write_text(json.dumps(initial), encoding="utf-8")
    module.configure(choice, ask=lambda _: "")
    expected = dict(initial)
    if choice == "enable":
        expected["experience_explicit_recall"] = True
    assert json.loads(path.read_text(encoding="utf-8")) == expected


def test_already_enabled_does_not_prompt(opt_in):
    module, path = opt_in
    path.write_text(json.dumps({key: True for key in module.ROUTES}), encoding="utf-8")
    module.configure("ask", ask=lambda _: pytest.fail("unexpected prompt"))


def test_eof_is_no_and_missing_settings_are_not_created(opt_in):
    module, path = opt_in
    def eof(_):
        raise EOFError
    module.configure("ask", ask=eof)
    assert not path.exists()
    module.configure("preserve", ask=lambda _: pytest.fail("unattended prompt"))
    assert not path.exists()


@pytest.mark.parametrize("raw", ["{broken", "[]", "null", "",
                                    '{"custom": 1, "custom": 2}'])
@pytest.mark.parametrize("choice", ["ask", "enable", "preserve"])
def test_malformed_settings_are_never_replaced(opt_in, raw, choice):
    module, path = opt_in
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        module.configure(choice, ask=lambda _: "y")
    assert path.read_text(encoding="utf-8") == raw


def test_failed_atomic_write_does_not_partially_enable(opt_in, monkeypatch):
    module, path = opt_in
    original = '{"custom": 7}\n'
    path.write_text(original, encoding="utf-8")
    def fail(*_):
        raise OSError("injected replace failure")
    monkeypatch.setattr(_settings.os, "replace", fail)
    with pytest.raises(OSError):
        module.configure("enable")
    assert path.read_text(encoding="utf-8") == original
    assert not list(path.parent.glob(".kbset-*.tmp"))


def test_cli_default_is_noninteractive_preservation(opt_in):
    _, path = opt_in
    result = subprocess.run([sys.executable, str(ROOT / "scripts/configure-recall.py")],
                            input="y\n", text=True, capture_output=True,
                            env=dict(os.environ), timeout=10)
    assert result.returncode == 0, result.stderr
    assert not path.exists()


@pytest.mark.parametrize("answer,enabled", [("\n", False), ("yes\n", True)])
def test_cli_interactive_answer(opt_in, answer, enabled):
    _, path = opt_in
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/configure-recall.py"), "--choice", "ask"],
        input=answer, text=True, capture_output=True, env=dict(os.environ), timeout=10)
    assert result.returncode == 0, result.stderr
    assert "[y/N]" in result.stdout
    assert path.exists() is enabled
    if enabled:
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "source_explicit_recall": True, "experience_explicit_recall": True}


def test_cli_refuses_corrupt_settings(opt_in):
    _, path = opt_in
    path.write_text("[]", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/configure-recall.py"), "--choice", "enable"],
        text=True, capture_output=True, env=dict(os.environ), timeout=10)
    assert result.returncode == 1
    assert "refused" in result.stderr
    assert path.read_text(encoding="utf-8") == "[]"


def test_string_false_is_not_preexisting_consent(opt_in):
    module, path = opt_in
    path.write_text(json.dumps({key: "false" for key in module.ROUTES}), encoding="utf-8")
    prompts = []
    module.configure("ask", ask=lambda text: prompts.append(text) or "")
    assert len(prompts) == 1
    assert all(value == "false" for value in json.loads(path.read_text()).values())


def test_upgrade_skill_carries_explicit_choice_to_unattended_setup():
    text = (ROOT / "skills/kennisbank-upgrade/SKILL.md").read_text(encoding="utf-8")
    assert "--recall-routes" in text
    assert "Default: No" in text
    assert "even when both keys already exist" in text


def test_setup_separates_yes_from_recall_consent():
    text = (ROOT / "setup.sh").read_text(encoding="utf-8")
    assert "--recall-routes" in text
    assert 'RECALL_ROUTES="preserve"' in text
    assert 'RECALL_ROUTES="ask"' in text
    assert 'configure-recall.py" --choice "$RECALL_ROUTES"' in text
