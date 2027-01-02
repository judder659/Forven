from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import preflight
from scripts import prepare_v12_update as helper


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    prefix = tmp_path / ".venv"
    prefix.mkdir()
    (prefix / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(preflight, "__file__", str(tmp_path / "forven" / "preflight.py"))
    monkeypatch.setattr(preflight, "check_dependencies", lambda: [])
    return tmp_path


@pytest.mark.parametrize("problem", ["global", "shared", "foreign", "dirty", "manifest", "broken"])
def test_unsuitable_environment_never_runs_pip(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, problem: str,
) -> None:
    if problem == "global":
        monkeypatch.setattr(sys, "base_prefix", sys.prefix)
    if problem == "shared":
        (checkout / ".venv/pyvenv.cfg").write_text("include-system-site-packages = true\n", encoding="utf-8")
    if problem == "foreign":
        monkeypatch.setattr(preflight, "__file__", str(checkout / "other/forven/preflight.py"))
    if problem == "broken":
        monkeypatch.setattr(preflight, "check_dependencies", lambda: ["incompatible package"])
    git = Mock()
    if problem == "dirty":
        git.side_effect = [None, subprocess.CalledProcessError(1, "git diff")]
    if problem == "manifest":
        git.side_effect = [None, None, subprocess.CalledProcessError(1, "git diff")]
    monkeypatch.setattr(subprocess, "run", git)
    prepare = Mock()
    monkeypatch.setattr(helper, "_prepare_reader", prepare)
    assert helper.main() == 1
    prepare.assert_not_called()
    assert all(call.args[0][0] == "git" for call in git.call_args_list)


def test_only_the_frozen_wheel_is_added_once(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = f"apsw=={helper.APSW_VERSION}"
    manifest = Path(__file__).resolve().parents[1] / "packaging/requirements-frozen.txt"
    assert pin in manifest.read_text(encoding="utf-8").splitlines()
    calls: list[list[str]] = []
    installed = {}
    monkeypatch.setattr(preflight, "_installed_version", installed.get)
    monkeypatch.setattr(helper, "find_spec", lambda name: None)

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["check"] is True
        calls.append(args)
        if "pip" in args:
            installed["apsw"] = helper.APSW_VERSION
        return subprocess.CompletedProcess(args, 0, stdout=b"1\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert helper.main() == 0
    assert helper.main() == 0
    installs = [args for args in calls if "pip" in args]
    assert len(installs) == 1
    assert installs[0][:4] == [sys.executable, "-I", "-m", "pip"]
    assert installs[0][-5:] == ["install", "--only-binary=:all:", "--no-deps", "--no-user", pin]
    assert sum(":memory:" in args for args in calls) == 2


@pytest.mark.parametrize("version", [None, "3.54.0.0"])
def test_never_overwrites_an_existing_module(monkeypatch: pytest.MonkeyPatch, version: str | None) -> None:
    monkeypatch.setattr(preflight, "_installed_version", lambda name: version)
    monkeypatch.setattr(helper, "find_spec", lambda name: object())
    command = Mock()
    monkeypatch.setattr(subprocess, "run", command)
    with pytest.raises(RuntimeError, match="wheel"):
        helper._prepare_reader()
    command.assert_not_called()


def test_failed_wheel_install_or_unusable_reader_stops_the_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(helper, "_check_installation", lambda: None)
    monkeypatch.setattr(helper, "find_spec", lambda name: None)
    monkeypatch.setattr(preflight, "_installed_version", lambda name: None)
    command = Mock(side_effect=subprocess.CalledProcessError(1, "pip"))
    monkeypatch.setattr(subprocess, "run", command)
    assert helper.main() == 1
    assert command.call_count == 1
    monkeypatch.setattr(preflight, "_installed_version", lambda name: helper.APSW_VERSION)
    command.side_effect = None
    command.return_value.stdout = b"0\n"
    assert helper.main() == 1
    assert ":memory:" in command.call_args.args[0]
