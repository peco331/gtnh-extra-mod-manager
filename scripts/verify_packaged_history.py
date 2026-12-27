"""Verify packaged CLI --status / --history end-to-end in an isolated temp directory.

Usage: py scripts/verify_packaged_history.py dist/gtnh-cli.exe
No existing configuration or game directory is used.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


def main():
    executable = Path(sys.argv[1]).resolve()
    command = ([sys.executable, str(executable)] if executable.suffix == ".py"
               else [str(executable)])
    with tempfile.TemporaryDirectory(prefix="gtnh_packaged_history_") as tmp:
        root = Path(tmp)
        data_dir = root / "data"
        cmods = root / "client" / "mods"
        smods = root / "server" / "mods"
        cmods.mkdir(parents=True)
        smods.mkdir(parents=True)
        for folder in (cmods, smods):
            with zipfile.ZipFile(folder / "PkgHistoryMod-1.0.jar", "w") as zf:
                zf.writestr("demo.txt", "v1")
        data_dir.mkdir()
        (data_dir / "config.json").write_text(json.dumps({
            "mods_folders": {"client": str(cmods), "server": str(smods)},
        }), encoding="utf-8")
        (data_dir / "mods_db.json").write_text(json.dumps({
            "version": 1, "meta": {}, "mods": [{
                "id": "pkghistorymod", "name_en": "PkgHistoryMod", "name_cn": "",
                "group": "自定义", "category": "自定义", "side": "both",
                "side_uncertain": False, "source_type": "manual", "source": {},
                "desc": "", "detail": "", "compat": [], "urls": {}, "aliases": [],
                "wiki_removed": False,
            }],
        }), encoding="utf-8")
        env = dict(os.environ, GTNHMOD_DATA_DIR=str(data_dir), PYTHONIOENCODING="utf-8")

        p_status = subprocess.run([*command, "--status"], env=env, capture_output=True, timeout=60)
        assert p_status.returncode == 0, p_status.stderr.decode(errors="replace")
        p_hist = subprocess.run([*command, "--history"], env=env, capture_output=True, timeout=60)
        assert p_hist.returncode == 0, p_hist.stderr.decode(errors="replace")
        status_out = p_status.stdout.decode("utf-8")
        hist_out = p_hist.stdout.decode("utf-8")
        assert status_out == hist_out, "status and history outputs differ"
        assert "当前受管文件 2 个" in status_out, status_out
        assert "首次记录当前状态" in status_out, status_out
        assert "受管内容与基准一致" in status_out, status_out

        # Simulate external edit and verify drift detection
        with zipfile.ZipFile(cmods / "PkgHistoryMod-1.0.jar", "w") as zf:
            zf.writestr("demo.txt", "v1-edited")
        p_drift = subprocess.run([*command, "--status"], env=env, capture_output=True, timeout=60)
        assert p_drift.returncode == 0, p_drift.stderr.decode(errors="replace")
        drift_out = p_drift.stdout.decode("utf-8")
        assert "本地改动 1 项" in drift_out and "变更 · PkgHistoryMod" in drift_out, drift_out
        print("History CLI --status / --history PASS; production data untouched")


if __name__ == "__main__":
    main()
