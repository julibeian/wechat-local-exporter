from __future__ import annotations

from pathlib import Path
import runpy


ROOT = Path(__file__).resolve().parents[1]
render_release_notes = runpy.run_path(str(ROOT / "scripts/render_release_notes.py"))["render_release_notes"]


def test_release_notes_render_only_single_installer_download_link():
    installer = "WeChat-TXT-PDF-Exporter-Installer-v1.7.0.exe"
    legacy_cli = "wechatexporterCLI_v1.7.0.zip"
    body = render_release_notes(
        "# v1.7.0\n\nMerged single installer.\n",
        "v1.7.0",
        [installer, legacy_cli],
        installed_exe_sha256="a" * 64,
    )
    assert body.count("/releases/download/") == 1
    assert f"/releases/download/v1.7.0/{installer}" in body
    assert legacy_cli not in body
    assert "v1.3 及更早版本升级时，请手动安装一次 v1.7.0。" in body


def test_gui_updater_does_not_treat_cli_download_as_a_gui_update():
    from wechat_exporter.update import Asset, Release

    cli = Asset("wechatexporterCLI_v1.6.1.zip", "https://example.invalid/cli", 1)
    release = Release("1.6.1", "", "", (cli,))
    assert release.asset("installer") is None
    assert release.asset("portable") is None
    assert release.asset("update") is None
