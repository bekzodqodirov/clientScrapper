"""``scripts/set_keys.py``: the owner's hidden prompts write only the lines
they were asked for, keep what is left blank, and never print a value."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "set_keys", ROOT / "scripts" / "set_keys.py"
)
assert SPEC is not None and SPEC.loader is not None
set_keys = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(set_keys)

CLAUDE = "sk-ant-" + "a" * 30
BOT = "123456789:" + "b" * 35


@pytest.fixture
def app(tmp_path, monkeypatch):
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    (tmp_path / ".env").write_text(example, encoding="utf-8")
    monkeypatch.setattr(set_keys, "APP", str(tmp_path))
    monkeypatch.setattr(set_keys, "ENV", str(tmp_path / ".env"))
    monkeypatch.setattr(
        set_keys, "BACKUP_KEY", str(tmp_path / "secrets" / "backup-key.txt")
    )
    monkeypatch.setattr(set_keys, "owner", lambda token: "4242")
    return tmp_path


def answers(monkeypatch, *given: str) -> None:
    left = list(given)
    monkeypatch.setattr(set_keys.getpass, "getpass", lambda prompt: left.pop(0))


def test_the_keys_land_and_nothing_else_moves(app, monkeypatch, capsys):
    before = (app / ".env").read_text(encoding="utf-8").split("\n")
    answers(monkeypatch, "wrong", CLAUDE, BOT, "12345", "0" * 32, "", "")
    set_keys.main()
    after = (app / ".env").read_text(encoding="utf-8").split("\n")
    changed = {new for old, new in zip(before, after, strict=True) if old != new}
    assert changed == {
        f"ANTHROPIC_API_KEY={CLAUDE}",
        f"ASSISTANT_BOT_TOKEN={BOT}",
        "TELETHON_API_ID=12345",
        "TELETHON_API_HASH=" + "0" * 32,
        "OWNER_TELEGRAM_ID=4242",
    }
    assert (app / ".env").stat().st_mode & 0o777 == 0o600
    assert not (app / "secrets").exists()
    said = capsys.readouterr().out
    assert CLAUDE not in said and BOT not in said


def test_a_blank_answer_keeps_the_key_and_a_backup_key_is_written_once(app, monkeypatch):
    answers(monkeypatch, CLAUDE, BOT, "12345", "0" * 32, "", "")
    set_keys.main()
    old = "AGE-SECRET-KEY-1" + "Q" * 58
    answers(monkeypatch, "", "", "", "", "", f"# created: x\n{old}")
    set_keys.main()
    assert f"ANTHROPIC_API_KEY={CLAUDE}\n" in (app / ".env").read_text(encoding="utf-8")
    key = app / "secrets" / "backup-key.txt"
    assert key.read_text(encoding="utf-8") == old + "\n"
    assert key.stat().st_mode & 0o777 == 0o600
    answers(monkeypatch, "", "", "", "", "")  # not asked again
    set_keys.main()
