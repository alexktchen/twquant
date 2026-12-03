"""A-023（Python 版）的安裝程式：2026-12-03 起不建捷徑，以前建的會拿掉。

使用者：「把舊的黑色視窗捷徑拿掉」「安裝檔也改掉，不要再建舊捷徑」。
"""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "packaging" / "installer.py"


def load_installer() -> ModuleType:
    """packaging/ 不是套件，照路徑把安裝程式讀進來。"""
    spec = importlib.util.spec_from_file_location("twquant_agent_installer", INSTALLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, Path, list[Path]]:
    """假的使用者資料夾＋假的安裝內容；回傳安裝程式、安裝目標、三個舊捷徑的位置。"""
    home = tmp_path / "home"
    roaming = home / "AppData" / "Roaming"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(roaming))
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "VERSION").write_text("9.9.9", encoding="utf-8")
    with zipfile.ZipFile(payload / "app.zip", "w") as archive:
        archive.writestr("twquant-agent.exe", "x")
        archive.writestr("launch.toml", "dir = 'x'")
    installer = load_installer()
    monkeypatch.setattr(installer, "bundled", lambda name: payload / name)
    monkeypatch.setattr(installer, "unregister", lambda: None)
    old = installer.old_shortcut_paths()
    return installer, tmp_path / "target", old


def all_links(root: Path) -> list[Path]:
    """這底下所有的捷徑檔。"""
    return sorted(root.rglob("*.lnk"))


def test_old_shortcuts_cover_start_menu_and_both_desktops(
    setup: tuple[ModuleType, Path, list[Path]],
) -> None:
    _, _, old = setup
    folders = [link.parent.as_posix() for link in old]
    assert len(old) == 3
    assert any(folder.endswith("Start Menu/Programs") for folder in folders)
    assert any(folder.endswith("home/Desktop") for folder in folders)
    assert any(folder.endswith("OneDrive/Desktop") for folder in folders)
    assert {link.name for link in old} == {"twquant 交易 agent.lnk"}


def test_install_creates_no_shortcut(
    setup: tuple[ModuleType, Path, list[Path]], tmp_path: Path
) -> None:
    installer, target, _ = setup
    assert installer.install(target, silent=True, registry=False) == 0
    assert (target / "twquant-agent.exe").exists()
    assert all_links(tmp_path) == []


def test_install_removes_shortcuts_left_by_older_versions(
    setup: tuple[ModuleType, Path, list[Path]], tmp_path: Path
) -> None:
    installer, target, old = setup
    for link in old:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_bytes(b"old")
    other = old[0].with_name("twquant 交易程式.lnk")  # 桌面程式自己的捷徑，不能碰
    other.write_bytes(b"keep")
    assert installer.install(target, silent=True, registry=False) == 0
    assert all_links(tmp_path) == [other]


def test_install_message_points_at_the_desktop_app(
    setup: tuple[ModuleType, Path, list[Path]], capsys: pytest.CaptureFixture[str]
) -> None:
    installer, target, _ = setup
    assert installer.install(target, silent=True, registry=False) == 0
    said = capsys.readouterr().out
    assert "twquant 交易程式" in said
    assert "開始功能表或桌面" not in said


def test_installer_has_no_shortcut_option_any_more() -> None:
    source = INSTALLER.read_text(encoding="utf-8")
    assert "--no-shortcuts" not in source
    assert "CreateShortcut" not in source
