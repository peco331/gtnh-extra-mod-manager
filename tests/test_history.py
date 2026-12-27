"""真实临时文件验证完整清单、基准边界、失败留痕、CLI 批量分组与历史页 GUI。"""
import gc
import io
import json
import os
import re
import shutil
import tempfile
import tkinter as tk
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gtnhmod import cli, downloader, gui, history, history_view, packs, packs_wiki, theme, updater
from gtnhmod.config import Config
from gtnhmod.db import ModsDB
from gtnhmod.installed import InstalledDB
from gtnhmod.sources import DownloadCandidate


def _make_jar(path: Path, text: str = "fixture") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("test.txt", text)
    return path


def _make_pack_zip(path: Path, kind: str = packs_wiki.KIND_RESOURCE, text: str = "fixture") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        if kind == packs_wiki.KIND_SHADER:
            archive.writestr("shaders/main.fsh", text)
        else:
            archive.writestr("pack.mcmeta", json.dumps({"pack": {"pack_format": 1, "description": text}}))
            archive.writestr("assets/demo.txt", text)
    return path


def _fake_pack_entry(pack_id: str, name: str, url: str, kind: str = packs_wiki.KIND_RESOURCE) -> dict:
    return {
        "id": pack_id, "kind": kind, "name_en": name, "name_cn": "", "category": "测试",
        "author": "", "scope": "", "loader": "", "desc": "", "detail": "",
        "version_requirements": [], "icon": None,
        "urls": {"links": [{"url": url, "label": "下载"}], "github": url if "github.com" in url else None,
                 "modrinth": url if "modrinth.com" in url else None,
                 "curseforge": None, "primary": url, "direct": [url]},
        "aliases": [], "local": False, "wiki_removed": False,
    }


def _pack_source_ok(file_name: str, version: str, url: str = "https://example.invalid/dl.zip"):
    asset = packs.PackAsset(url=url, file_name=file_name, version=version, tag=version, source="github")
    return packs.PackSourceResult(source="github", status="ok", assets=[asset],
                                  latest_version=version, url="https://github.com/owner/pack")


class TestHistory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gtnh_history_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = Config(self.root / "data")
        self.db = ModsDB(self.cfg.data_dir / "mods_db.json")
        self.inst = InstalledDB(self.cfg.data_dir / "installed.json")
        self.packs = packs.PacksDB(self.cfg.data_dir / "packs_db.json")
        self.mid = self.db.add_custom({"name_en": "HistoryMod", "side": "both", "source_type": "manual"})
        for side in ("client", "server"):
            folder = self.root / side / "mods"
            folder.mkdir(parents=True)
            self.cfg.data["mods_folders"][side] = str(folder)
            self.jar(folder / "HistoryMod-1.0.jar", "before")
        self.service = history.attach(self.cfg, self.db, self.inst, self.packs)

    @staticmethod
    def jar(path, text="fixture"):
        return _make_jar(path, text)

    def state(self):
        return self.service.status()["state"]

    def test_first_baseline_only_uses_current_managed_files(self):
        self.jar(self.cfg.mods_dir("client") / "UnknownCore-1.0.jar")
        self.cfg.data["github_token"] = "DO_NOT_COPY_TOKEN"
        self.cfg.data["wiki_cookie"] = "DO_NOT_COPY_COOKIE"
        self.cfg.data["proxy"] = {"pass": "DO_NOT_COPY_PROXY"}
        self.cfg.backup_dir.mkdir(parents=True)
        self.jar(self.cfg.backup_dir / "HistoryMod-0.5.jar")
        status = self.service.status()
        self.assertEqual(len(status["current"]["items"]), 2)
        self.assertEqual(len(status["state"]["operations"]), 1)
        self.assertFalse(history.has_changes(status["delta"]))
        text = "\n".join(p.read_text(encoding="utf-8") for p in self.service.root.rglob("*.json"))
        for secret in ("DO_NOT_COPY_TOKEN", "DO_NOT_COPY_COOKIE", "DO_NOT_COPY_PROXY", str(self.root)):
            self.assertNotIn(secret, text)
        self.assertNotIn("UnknownCore", text)
        self.assertNotIn("0.5.jar", text)

    def test_legacy_data_dir_onboarding_preserves_existing_json_and_ignores_backups(self):
        self.cfg.save()
        self.db.save()
        self.inst.set("client", self.mid, file_name="HistoryMod-1.0.jar", parsed_version="1.0", enabled=True)
        pid = self.packs.add_custom({"name_en": "LegacyPack", "kind": packs_wiki.KIND_RESOURCE})
        rp_dir = self.root / "client" / "resourcepacks"
        _make_pack_zip(rp_dir / "LegacyPack-1.0.zip")
        packs.reconcile_installed(self.cfg, self.packs)
        self.assertIn(pid, self.packs.installed(packs_wiki.KIND_RESOURCE))
        # 制造旧 backup/ 文件
        old_mod_bak = self.cfg.backup_dir / "client" / self.mid / "20260101_000000_HistoryMod-0.1.jar"
        self.jar(old_mod_bak, "old-bak")
        old_pack_bak = self.cfg.backup_dir / "resourcepacks" / pid / "LegacyPack-0.1.zip"
        _make_pack_zip(old_pack_bak, text="old-pack-bak")

        tracked = [
            self.cfg.data_dir / name
            for name in ("config.json", "installed.json", "mods_db.json", "packs_db.json")
        ]
        before_bytes = {p.name: p.read_bytes() for p in tracked}

        fresh_cfg = Config(self.cfg.data_dir)
        fresh_db = ModsDB(self.cfg.data_dir / "mods_db.json")
        fresh_inst = InstalledDB(self.cfg.data_dir / "installed.json")
        fresh_packs = packs.PacksDB(self.cfg.data_dir / "packs_db.json")
        fresh_service = history.attach(fresh_cfg, fresh_db, fresh_inst, fresh_packs)
        status = fresh_service.status()

        after_bytes = {p.name: p.read_bytes() for p in tracked}
        self.assertEqual(before_bytes, after_bytes)
        self.assertEqual(len(status["state"]["operations"]), 1)
        self.assertEqual(status["state"]["operations"][0]["status"], "baseline")
        self.assertEqual(len(status["current"]["items"]), 3)  # client mod + server mod + client pack
        hist_text = "\n".join(p.read_text(encoding="utf-8") for p in fresh_service.root.rglob("*.json"))
        self.assertNotIn("0.1.jar", hist_text)
        self.assertNotIn("0.1.zip", hist_text)

    def test_cross_version_ignored_builtin_mod_stays_excluded_from_manifest(self):
        builtin_id = self.db.add_custom({"name_en": "BuiltinMod", "side": "client", "source_type": "manual"})
        self.cfg.data["ignored_files"] = ["BuiltinMod-1.0.jar"]
        self.jar(self.cfg.mods_dir("client") / "BuiltinMod-2.0.jar", "v2")
        status = self.service.status()
        ids = {row["id"] for row in status["current"]["items"]}
        self.assertNotIn(builtin_id, ids)
        self.assertIn(self.mid, ids)

    def test_dual_side_batch_has_one_operation_and_complete_new_baseline(self):
        first = self.state()["baseline"]
        with self.service.operation("双端禁用"):
            for side in ("client", "server"):
                self.assertEqual(updater.set_enabled(self.cfg, self.db, self.inst, self.mid, side, False)["action"], "disabled")
        state = self.state()
        self.assertEqual(len(state["operations"]), 2)
        self.assertEqual(state["operations"][-1]["status"], "applied")
        self.assertNotEqual(state["baseline"], first)
        self.assertEqual({e["side"] for e in state["operations"][-1]["events"]}, {"client", "server"})
        self.assertTrue(all(not r["files"][0]["enabled"] for r in self.service.manifest(state["baseline"])["items"]))
        self.assertEqual(history.History(self.cfg, self.db, self.inst, self.packs).status()["state"]["baseline"], state["baseline"])

    def test_partial_failure_keeps_baseline_and_actual_after_state(self):
        first = self.state()["baseline"]
        with self.service.operation("第二端失败"):
            updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
            self.service.event("服务器更新", {"action": "error", "error": "sensitive error token"}, side="server")
        state = self.state()
        op = state["operations"][-1]
        self.assertEqual(op["status"], "partial")
        self.assertIsNone(op["version"])
        self.assertEqual(state["baseline"], first)
        self.assertEqual(len(history.diff(self.service.manifest(op["before"]), self.service.manifest(op["after"]))["changes"]), 1)
        self.assertNotIn("sensitive", json.dumps(op))

    def test_file_busy_failure_and_partial_delete_do_not_advance_baseline(self):
        first = self.state()["baseline"]
        # 单项文件占用失败：无实际改动，记 failed，基准不变
        with patch("gtnhmod.updater.os.rename", side_effect=PermissionError("locked by game")):
            r = updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        self.assertEqual(r["action"], "error")
        state = self.state()
        self.assertEqual(state["operations"][-1]["status"], "failed")
        self.assertIsNone(state["operations"][-1]["version"])
        self.assertEqual(state["baseline"], first)

        # 双端删除时服务端文件被占用：客户端已删、服务端失败 -> partial，基准仍不变
        real_move = updater.shutil.move
        def fail_server(src, dst):
            if "server" in str(src):
                raise PermissionError("server busy")
            return real_move(src, dst)
        with patch.object(updater.shutil, "move", side_effect=fail_server):
            res = updater.delete_mod(self.cfg, self.db, self.inst, self.mid)
        self.assertEqual(res["action"], "deleted")
        self.assertTrue(res["error"])
        state = self.state()
        op = state["operations"][-1]
        self.assertEqual(op["status"], "partial")
        self.assertIsNone(op["version"])
        self.assertEqual(state["baseline"], first)

    def test_pack_install_leftover_marks_partial_and_keeps_baseline(self):
        pid = self.packs.add_custom({"name_en": "BusyPack", "kind": packs_wiki.KIND_RESOURCE})
        rp_dir = self.root / "client" / "resourcepacks"
        _make_pack_zip(rp_dir / "BusyPack-1.0.zip", text="v1")
        packs.reconcile_installed(self.cfg, self.packs)
        first = self.state()["baseline"]
        new_zip = _make_pack_zip(self.root / "dl" / "BusyPack-2.0.zip", text="v2")
        asset = packs.PackAsset(url="https://example.invalid/BusyPack-2.0.zip",
                                file_name="BusyPack-2.0.zip", version="2.0", source="github")
        def fake_download(_url, dest, **_kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(new_zip, dest)
        real_unlink = Path.unlink
        def fail_old_unlink(path_self, *args, **kwargs):
            if path_self.name == "BusyPack-1.0.zip":
                raise PermissionError("busy")
            return real_unlink(path_self, *args, **kwargs)
        with patch.object(packs.net, "download", side_effect=fake_download), \
             patch.object(Path, "unlink", autospec=True, side_effect=fail_old_unlink):
            ok, msg = packs.apply_install(self.cfg, self.packs, self.packs.get(pid), asset)
        self.assertTrue(ok)
        self.assertIn("被占用", msg)
        state = self.state()
        op = state["operations"][-1]
        self.assertEqual(op["status"], "partial")
        self.assertIsNone(op["version"])
        self.assertEqual(state["baseline"], first)

    def test_caught_child_exception_still_marks_batch_partial(self):
        self.state()
        @history.record("异常子项")
        def child(cfg):
            raise OSError("private path token")
        with self.service.operation("继续批量任务"):
            updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
            try:
                child(self.cfg)
            except OSError:
                pass
        self.assertEqual(self.state()["operations"][-1]["status"], "partial")

    def test_external_same_size_and_mtime_change_is_detected(self):
        before = self.service.status()
        path = self.cfg.mods_dir("client") / "HistoryMod-1.0.jar"
        st = path.stat()
        payload = bytearray(path.read_bytes())
        payload[-1] ^= 1
        path.write_bytes(payload)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        after = self.service.status()
        self.assertEqual(len(after["delta"]["changes"]), 1)
        self.assertEqual(after["state"]["baseline"], before["state"]["baseline"])

    def test_local_drift_is_not_accepted_by_unrelated_successful_operation(self):
        first = self.state()["baseline"]
        self.jar(self.cfg.mods_dir("client") / "HistoryMod-1.0.jar", "external edit")
        updater.set_lock(self.inst, self.mid, "server", True)
        state = self.state()
        self.assertEqual(state["operations"][-1]["status"], "local_changes")
        self.assertEqual(state["baseline"], first)

    def test_accept_requires_exact_preview_then_preserves_old_history(self):
        first = self.state()["baseline"]
        path = self.cfg.mods_dir("client") / "HistoryMod-1.0.jar"
        self.jar(path, "edit 1")
        preview = self.service.status()["current"]
        self.jar(path, "edit 2")
        with self.assertRaisesRegex(history.HistoryError, "预览后发生变化"):
            self.service.accept_current(expected=history._hash(preview))
        preview = self.service.status()["current"]
        self.assertTrue(self.service.accept_current(expected=history._hash(preview)))
        self.assertEqual(self.state()["operations"][-1]["before"], first)
        self.assertFalse(history.has_changes(self.service.status()["delta"]))
        self.assertFalse(self.service.accept_current(expected=history._hash(preview)))

    def test_unavailable_directory_does_not_report_deletion_or_wipe_records(self):
        self.inst.set("server", self.mid, file_name="HistoryMod-1.0.jar", parsed_version="1.0", enabled=True)
        first = self.state()["baseline"]
        # 模拟服务端目录暂时不可用（如移动硬盘脱机/目录暂不可访问）
        server_dir = self.cfg.mods_dir("server")
        shutil.rmtree(server_dir)
        status = self.service.status()
        self.assertEqual(status["state"]["baseline"], first)
        self.assertEqual(status["delta"]["changes"], [])
        self.assertTrue(status["delta"]["incomplete"])
        self.assertIn("mod:server", status["delta"]["unavailable_scopes"])
        text = history.describe_delta(status["delta"])
        self.assertNotIn("移除 · HistoryMod", text)
        self.assertIn("不视为本地删除", text)
        # 启动校正与安装记录不受影响
        updater.reconcile_installed(self.cfg, self.db, self.inst)
        self.assertIsNotNone(self.inst.get("server", self.mid))

    def test_offline_directory_does_not_advance_baseline(self):
        first = self.state()["baseline"]
        self.cfg.data["mods_folders"]["server"] = str(self.root / "offline")
        updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        state = self.state()
        self.assertEqual(state["baseline"], first)
        self.assertEqual(state["operations"][-1]["status"], "unverified")
        preview = self.service.status()["current"]
        with self.assertRaisesRegex(history.HistoryError, "完整读取"):
            self.service.accept_current(expected=history._hash(preview))

    def test_offline_directory_failed_op_stays_failed_not_partial(self):
        first = self.state()["baseline"]
        self.cfg.data["mods_folders"]["server"] = str(self.root / "offline")
        with patch("gtnhmod.updater.os.rename", side_effect=PermissionError("busy")):
            updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        state = self.state()
        self.assertEqual(state["baseline"], first)
        self.assertEqual(state["operations"][-1]["status"], "failed")

    def test_changed_directory_requires_explicit_acceptance(self):
        first = self.state()["baseline"]
        folder = self.root / "another" / "mods"
        folder.mkdir(parents=True)
        self.jar(folder / "HistoryMod-1.0.jar")
        self.cfg.data["mods_folders"]["client"] = str(folder)
        updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        self.assertEqual(self.state()["baseline"], first)
        self.assertEqual(self.state()["operations"][-1]["status"], "local_changes")

    def test_unchanged_operation_has_no_new_version(self):
        first = self.state()["baseline"]
        updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", True)
        op = self.state()["operations"][-1]
        self.assertEqual(op["status"], "no_changes")
        self.assertIsNone(op["version"])
        self.assertEqual(self.state()["baseline"], first)

    def test_corrupt_index_blocks_mutation_without_replacing_data(self):
        self.state()
        self.service.path.write_text("{corrupt", encoding="utf-8")
        with self.assertRaises(history.HistoryError):
            updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        self.assertEqual(self.service.path.read_text(), "{corrupt")
        self.assertTrue((self.cfg.mods_dir("client") / "HistoryMod-1.0.jar").is_file())

    def test_missing_manifest_blocks_mutation_without_forging_baseline(self):
        first = self.state()["baseline"]
        (self.service.root / "manifests" / f"{first}.json").unlink()
        with self.assertRaises(history.HistoryError):
            updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        self.assertTrue((self.cfg.mods_dir("client") / "HistoryMod-1.0.jar").is_file())

    def test_final_history_write_failure_preserves_running_record_for_recovery(self):
        first = self.state()["baseline"]
        save = self.service._save
        writes = []
        def fail_final(state):
            writes.append(1)
            if len(writes) == 2:
                raise OSError("disk full")
            save(state)
        with patch.object(self.service, "_save", side_effect=fail_final):
            with self.assertRaisesRegex(history.HistoryError, "文件操作已执行"):
                updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        persisted = json.loads(self.service.path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["operations"][-1]["status"], "running")
        state = self.state()
        self.assertEqual(state["operations"][-1]["status"], "interrupted")
        self.assertEqual(state["baseline"], first)
        self.assertTrue((self.cfg.mods_dir("client") / "HistoryMod-1.0.jar.disabled").is_file())

    def test_pre_operation_write_failure_prevents_file_change(self):
        self.state()
        with patch.object(self.service, "_save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                updater.set_enabled(self.cfg, self.db, self.inst, self.mid, "client", False)
        self.assertTrue((self.cfg.mods_dir("client") / "HistoryMod-1.0.jar").is_file())

    def test_linked_content_is_unverified_without_reading_target(self):
        self.state()
        with patch.object(history, "_is_link", return_value=True), \
             patch.object(history, "_file_hash", side_effect=AssertionError("must not follow link")):
            preview = self.service.status()
        self.assertTrue(preview["current"]["issues"])
        self.assertTrue(preview["delta"]["incomplete"])
        self.assertEqual(preview["delta"]["changes"], [])

    def test_nested_directory_pack_has_exact_deterministic_tree_manifest(self):
        pid = self.packs.add_custom({"name_en": "HistoryPack", "kind": "resourcepack"})
        folder = packs.resolve_pack_dir(self.cfg, "resourcepack") / "HistoryPack-1.0"
        folder.mkdir(parents=True)
        (folder / "pack.mcmeta").write_text('{"pack": {"pack_format": 1}}', encoding="utf-8")
        (folder / "assets").mkdir()
        (folder / "assets" / "test.txt").write_text("one", encoding="utf-8")
        before = self.service.status()
        row = next(r for r in before["current"]["items"] if r["id"] == pid)
        self.assertEqual(row["files"][0]["format"], "directory")
        self.assertEqual(len(row["files"][0]["members"]), 3)
        (folder / "assets" / "test.txt").write_text("two", encoding="utf-8")
        after = self.service.status()
        self.assertEqual(len(after["delta"]["changes"]), 1)

    def test_pack_lifecycle_operations_and_lock_tracked_without_leaking_urls(self):
        pid = self.packs.add_custom({"name_en": "PackOps", "kind": packs_wiki.KIND_RESOURCE})
        rp_dir = self.root / "client" / "resourcepacks"
        _make_pack_zip(rp_dir / "PackOps-1.0.zip", text="v1")
        packs.reconcile_installed(self.cfg, self.packs)
        first = self.state()["baseline"]

        packs.set_locked(self.packs, packs_wiki.KIND_RESOURCE, pid, True)
        b_lock = self.state()["baseline"]
        self.assertNotEqual(b_lock, first)
        row = next(r for r in self.service.manifest(b_lock)["items"] if r["id"] == pid)
        self.assertTrue(row["locked"])

        packs.set_download_source(self.packs, pid, "https://github.com/public/pack-repo?token=secret_q")
        b_src = self.state()["baseline"]
        self.assertNotEqual(b_src, b_lock)
        row = next(r for r in self.service.manifest(b_src)["items"] if r["id"] == pid)
        self.assertEqual(row["source"], {"type": "github", "owner": "public", "repo": "pack-repo"})

        packs.set_enabled(self.cfg, self.packs, packs_wiki.KIND_RESOURCE, pid, False)
        b_dis = self.state()["baseline"]
        self.assertNotEqual(b_dis, b_src)

        packs.uninstall_pack(self.cfg, self.packs, packs_wiki.KIND_RESOURCE, pid)
        b_un = self.state()["baseline"]
        self.assertNotEqual(b_un, b_dis)
        self.assertFalse(any(r["id"] == pid for r in self.service.manifest(b_un)["items"]))

        backups = packs.list_backups(self.cfg, packs_wiki.KIND_RESOURCE)
        self.assertTrue(backups)
        packs.restore_installed_backup(self.cfg, self.packs, backups[0])
        b_res = self.state()["baseline"]
        self.assertNotEqual(b_res, b_un)
        self.assertTrue(any(r["id"] == pid for r in self.service.manifest(b_res)["items"]))

        text = "\n".join(p.read_text(encoding="utf-8") for p in self.service.root.rglob("*.json"))
        self.assertNotIn("secret_q", text)
        self.assertNotIn("https://", text)

    def test_composite_operations_do_not_duplicate_child_events(self):
        self.state()
        new_jar = self.jar(self.root / "dl" / "HistoryMod-2.0.jar", "v2")
        opt = [{
            "version": "2.0", "tag": "2.0", "body": "",
            "candidates": [DownloadCandidate(str(new_jar), "HistoryMod-2.0.jar")],
            "compat": "compatible", "recommended": True, "latest": True,
            "target_status": "eligible", "target_reason": "", "prerelease": False,
            "published_at": "2026-10-01T00:00:00Z", "asset_ambiguous": False,
        }]
        with patch.object(updater, "list_install_options", return_value=(opt, None)):
            results = updater.update_all(self.cfg, self.db, self.inst)
        self.assertEqual(len(results), 2)
        op = self.state()["operations"][-1]
        self.assertEqual(op["status"], "applied")
        self.assertEqual(len(op["events"]), 2)
        self.assertEqual({(e["id"], e["side"]) for e in op["events"]},
                         {(self.mid, "client"), (self.mid, "server")})

        # 回滚也只产生每端 1 条事件
        rb = updater.rollback_mod(self.cfg, self.db, self.inst, self.mid)
        self.assertEqual(len(rb), 2)
        op_rb = self.state()["operations"][-1]
        self.assertEqual(op_rb["status"], "applied")
        self.assertEqual(len(op_rb["events"]), 2)

    def test_source_urls_and_error_details_never_enter_history(self):
        entry = self.db.get(self.mid)
        entry["source"] = {"owner": "public", "repo": "project", "token": "secret_source"}
        entry["source_type"] = "github"
        entry["urls"] = {"github": "https://secret@example.invalid/?token=secret_query"}
        self.state()
        with self.service.operation("查询失败"):
            self.service.event("更新", {"action": "error", "error": "secret_error"})
        text = "\n".join(p.read_text(encoding="utf-8") for p in self.service.root.rglob("*.json"))
        for value in ("secret_source", "secret_query", "secret_error", "example.invalid"):
            self.assertNotIn(value, text)
        self.assertIn("public", text)


class TestHistoryCli(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gtnh_hist_cli_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data_dir = self.root / "data"
        self.client_mods = self.root / "client" / "mods"
        self.server_mods = self.root / "server" / "mods"
        self.rp_dir = self.root / "client" / "resourcepacks"
        self.sp_dir = self.root / "client" / "shaderpacks"
        for d in (self.client_mods, self.server_mods, self.rp_dir, self.sp_dir):
            d.mkdir(parents=True)
        cfg = Config(self.data_dir)
        cfg.set_mods_dir("client", self.client_mods)
        cfg.set_mods_dir("server", self.server_mods)
        cfg.set_pack_dir(packs_wiki.KIND_RESOURCE, self.rp_dir)
        cfg.set_pack_dir(packs_wiki.KIND_SHADER, self.sp_dir)

        self.app = cli.CliApp(self.data_dir)
        self.mid = self.app.db.add_custom({
            "name_en": "BatchMod", "side": "both", "source_type": "github",
            "source": {"owner": "owner", "repo": "BatchMod", "target_profile": "gtnh"},
        })
        _make_jar(self.client_mods / "BatchMod-1.0.jar", "v1")
        _make_jar(self.server_mods / "BatchMod-1.0.jar", "v1")

        self.entry_rp = _fake_pack_entry("pack-alpha", "Alpha Pack", "https://github.com/a/alpha",
                                         kind=packs_wiki.KIND_RESOURCE)
        self.entry_sp = _fake_pack_entry("shader-beta", "Beta Shader", "https://github.com/a/beta",
                                         kind=packs_wiki.KIND_SHADER)
        self.app.packs.merge_wiki([self.entry_rp, self.entry_sp])
        _make_pack_zip(self.rp_dir / "Alpha.Pack.v1.0.zip", packs_wiki.KIND_RESOURCE, "rp1")
        _make_pack_zip(self.sp_dir / "Beta.Shader.v1.0.zip", packs_wiki.KIND_SHADER, "sp1")
        packs.reconcile_installed(self.app.cfg, self.app.packs)

    def _mod_options(self, jar_path: Path, version: str):
        return [{
            "version": version, "tag": version, "body": "",
            "candidates": [DownloadCandidate(str(jar_path), jar_path.name)],
            "compat": "compatible", "recommended": True, "latest": True,
            "target_status": "eligible", "target_reason": "", "prerelease": False,
            "published_at": "2026-10-01T00:00:00Z", "asset_ambiguous": False,
        }]

    def test_cli_update_all_groups_client_and_server_in_one_operation(self):
        first = self.app.history.status()["state"]["baseline"]
        v2 = _make_jar(self.root / "dl" / "BatchMod-2.0.jar", "v2")
        with patch.object(updater, "list_install_options", return_value=(self._mod_options(v2, "2.0"), None)), \
             redirect_stdout(io.StringIO()):
            rc = cli.run_update_all(self.app)
        self.assertEqual(rc, 0)
        state = self.app.history.status()["state"]
        self.assertEqual(len(state["operations"]), 2)
        op = state["operations"][-1]
        self.assertEqual(op["label"], "批量更新 MOD")
        self.assertEqual(op["status"], "applied")
        self.assertNotEqual(state["baseline"], first)
        self.assertEqual({e["side"] for e in op["events"]}, {"client", "server"})

    def test_cli_update_all_partial_failure_keeps_baseline(self):
        first = self.app.history.status()["state"]["baseline"]
        v2 = _make_jar(self.root / "dl" / "BatchMod-2.0.jar", "v2")
        real_update_with_backup = downloader.update_with_backup
        def fail_server(cand, dest_dir, *args, **kwargs):
            if Path(dest_dir).resolve() == self.server_mods.resolve():
                raise downloader.FileBusyError("server jar locked")
            return real_update_with_backup(cand, dest_dir, *args, **kwargs)
        with patch.object(updater, "list_install_options", return_value=(self._mod_options(v2, "2.0"), None)), \
             patch.object(downloader, "update_with_backup", side_effect=fail_server), \
             redirect_stdout(io.StringIO()):
            rc = cli.run_update_all(self.app)
        self.assertEqual(rc, 1)
        state = self.app.history.status()["state"]
        self.assertEqual(len(state["operations"]), 2)
        op = state["operations"][-1]
        self.assertEqual(op["status"], "partial")
        self.assertIsNone(op["version"])
        self.assertEqual(state["baseline"], first)
        self.assertEqual({(e["side"], e["outcome"]) for e in op["events"]},
                         {("client", "ok"), ("server", "failed")})

    def test_cli_packs_update_groups_resourcepack_and_shader_in_one_operation(self):
        first = self.app.history.status()["state"]["baseline"]
        rp_v2 = _make_pack_zip(self.root / "dl" / "Alpha.Pack.v2.0.zip", packs_wiki.KIND_RESOURCE, "rp2")
        sp_v2 = _make_pack_zip(self.root / "dl" / "Beta.Shader.v2.0.zip", packs_wiki.KIND_SHADER, "sp2")
        dl_map = {
            "https://example.invalid/rp2.zip": rp_v2,
            "https://example.invalid/sp2.zip": sp_v2,
        }
        results = {
            "pack-alpha": _pack_source_ok("Alpha.Pack.v2.0.zip", "2.0", "https://example.invalid/rp2.zip"),
            "shader-beta": _pack_source_ok("Beta.Shader.v2.0.zip", "2.0", "https://example.invalid/sp2.zip"),
        }
        def fake_dl(url, dest, **_kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dl_map[url], dest)
        with patch.object(packs, "list_assets", side_effect=lambda cfg, e, **kw: results[e["id"]]), \
             patch.object(packs.net, "download", side_effect=fake_dl), \
             redirect_stdout(io.StringIO()):
            rc = cli.run_packs_update(self.app)
        self.assertEqual(rc, 0)
        state = self.app.history.status()["state"]
        self.assertEqual(len(state["operations"]), 2)
        op = state["operations"][-1]
        self.assertEqual(op["label"], "批量更新资源包与光影")
        self.assertEqual(op["status"], "applied")
        self.assertNotEqual(state["baseline"], first)
        self.assertEqual({e["id"] for e in op["events"]}, {"pack-alpha", "shader-beta"})

    def test_cli_packs_update_partial_failure_and_no_changes_boundaries(self):
        first = self.app.history.status()["state"]["baseline"]
        # 1) 无变化：全部已是最新 -> no_changes，不推进基准
        same = {
            "pack-alpha": _pack_source_ok("Alpha.Pack.v1.0.zip", "1.0"),
            "shader-beta": _pack_source_ok("Beta.Shader.v1.0.zip", "1.0"),
        }
        with patch.object(packs, "list_assets", side_effect=lambda cfg, e, **kw: same[e["id"]]), \
             redirect_stdout(io.StringIO()):
            rc = cli.run_packs_update(self.app)
        self.assertEqual(rc, 0)
        state = self.app.history.status()["state"]
        self.assertEqual(state["operations"][-1]["status"], "no_changes")
        self.assertEqual(state["baseline"], first)

        # 2) 部分失败：资源包更新成功、光影查询失败 -> partial，不推进基准，返回码 1
        rp_v2 = _make_pack_zip(self.root / "dl" / "Alpha.Pack.v2.0.zip", packs_wiki.KIND_RESOURCE, "rp2")
        mixed = {
            "pack-alpha": _pack_source_ok("Alpha.Pack.v2.0.zip", "2.0", "https://example.invalid/rp2.zip"),
            "shader-beta": packs.PackSourceResult(source="github", status="error", note="timeout"),
        }
        def fake_dl(_url, dest, **_kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rp_v2, dest)
        with patch.object(packs, "list_assets", side_effect=lambda cfg, e, **kw: mixed[e["id"]]), \
             patch.object(packs.net, "download", side_effect=fake_dl), \
             redirect_stdout(io.StringIO()):
            rc = cli.run_packs_update(self.app)
        self.assertEqual(rc, 1)
        state = self.app.history.status()["state"]
        op = state["operations"][-1]
        self.assertEqual(op["status"], "partial")
        self.assertIsNone(op["version"])
        self.assertEqual(state["baseline"], first)
        self.assertEqual({(e["id"], e["outcome"]) for e in op["events"]},
                         {("pack-alpha", "ok"), ("shader-beta", "failed")})

    def test_cli_interactive_batches_group_dual_side_and_mixed_packs(self):
        first = self.app.history.status()["state"]["baseline"]
        # 交互式锁定双端 MOD -> 1 条操作
        merged = updater.build_merged_registry(self.app.cfg, self.app.db, self.app.installed)
        mod_row = next(m for m in merged if m["mod_id"] == self.mid)
        with patch.object(self.app.ui, "choose", return_value=2), redirect_stdout(io.StringIO()):
            self.app._installed_actions(mod_row)
        state = self.app.history.status()["state"]
        self.assertEqual(len(state["operations"]), 2)
        op_lock = state["operations"][-1]
        self.assertEqual(op_lock["label"], "切换更新锁定")
        self.assertEqual(op_lock["status"], "applied")
        self.assertEqual({e["side"] for e in op_lock["events"]}, {"client", "server"})
        self.assertNotEqual(state["baseline"], first)

        # 交互式更新全部资源包与光影 -> 合并为 1 次确认与 1 条操作
        rp_v2 = _make_pack_zip(self.root / "dl" / "Alpha.Pack.v2.0.zip", packs_wiki.KIND_RESOURCE, "rp2")
        sp_v2 = _make_pack_zip(self.root / "dl" / "Beta.Shader.v2.0.zip", packs_wiki.KIND_SHADER, "sp2")
        dl_map = {"https://example.invalid/rp2.zip": rp_v2, "https://example.invalid/sp2.zip": sp_v2}
        results = {
            "pack-alpha": _pack_source_ok("Alpha.Pack.v2.0.zip", "2.0", "https://example.invalid/rp2.zip"),
            "shader-beta": _pack_source_ok("Beta.Shader.v2.0.zip", "2.0", "https://example.invalid/sp2.zip"),
        }
        def fake_dl(url, dest, **_kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dl_map[url], dest)
        confirm = Mock(return_value=True)
        with patch.object(self.app.ui, "confirm", confirm), \
             patch.object(packs, "list_assets", side_effect=lambda cfg, e, **kw: results[e["id"]]), \
             patch.object(packs.net, "download", side_effect=fake_dl), \
             redirect_stdout(io.StringIO()):
            self.app._packs_update_all()
        confirm.assert_called_once()
        state = self.app.history.status()["state"]
        self.assertEqual(len(state["operations"]), 3)
        op_packs = state["operations"][-1]
        self.assertEqual(op_packs["label"], "批量更新资源包与光影")
        self.assertEqual(op_packs["status"], "applied")
        self.assertEqual({e["id"] for e in op_packs["events"]}, {"pack-alpha", "shader-beta"})

    def test_cli_status_and_history_outputs_are_consistent_and_handle_corruption(self):
        updater.set_enabled(self.app.cfg, self.app.db, self.app.installed, self.mid, "client", False)
        outputs = {}
        for flag in ("--status", "--history"):
            buf = io.StringIO()
            with patch.object(cli.utils, "resolve_data_dir", return_value=self.data_dir), \
                 redirect_stdout(buf):
                rc = cli.run([flag])
            self.assertEqual(rc, 0)
            outputs[flag] = buf.getvalue()
        self.assertEqual(outputs["--status"], outputs["--history"])
        self.assertIn("当前受管文件", outputs["--history"])
        self.assertIn("切换启用状态", outputs["--history"])
        self.assertIn("客户端", outputs["--history"])

        # 损坏历史索引时 --history 返回非 0 且不覆盖原文件
        self.app.history.path.write_text("{corrupt", encoding="utf-8")
        buf = io.StringIO()
        with patch.object(cli.utils, "resolve_data_dir", return_value=self.data_dir), \
             redirect_stdout(buf):
            rc = cli.run(["--history"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.app.history.path.read_text(encoding="utf-8"), "{corrupt")


_gui_root = None


def setUpModule():
    global _gui_root
    _gui_root = tk.Tk()


def tearDownModule():
    global _gui_root
    if _gui_root is not None:
        _gui_root.destroy()
        _gui_root = None
    gc.collect()


def _pump(root, predicate, timeout=2.0):
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        _time.sleep(0.01)
    return predicate()


class TestHistoryViewGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="gtnh_hist_gui_"))
        cls.client_mods = cls.tmp / "client" / "mods"
        cls.server_mods = cls.tmp / "server" / "mods"
        cls.client_mods.mkdir(parents=True)
        cls.server_mods.mkdir(parents=True)
        cfg = Config(cls.tmp / "data")
        cfg.set_mods_dir("client", cls.client_mods)
        cfg.set_mods_dir("server", cls.server_mods)
        db = ModsDB(cls.tmp / "data" / "mods_db.json")
        cls.mid = db.add_custom({"name_en": "GuiHistoryMod", "side": "both", "source_type": "manual"})
        _make_jar(cls.client_mods / "GuiHistoryMod-1.0.jar", "v1")
        _make_jar(cls.server_mods / "GuiHistoryMod-1.0.jar", "v1")

        with patch.object(gui.tk, "Tk", return_value=_gui_root):
            cls.app = gui.GuiApp(cls.tmp / "data")
        cls.app.add_view_mode.set("offline")
        cls.app._show_addable_view()
        cls.app.pack_nb.select(1)
        cls.app.pack_view_mode.set("offline")
        cls.app._show_pack_view()
        cls.app.root.update_idletasks()

    @classmethod
    def tearDownClass(cls):
        cls.app._close_pack_view()
        cls.app._close_wiki_view()
        cls.app.mod_icons.close()
        for callback in cls.app.root.tk.call("after", "info"):
            cls.app.root.after_cancel(callback)
        for child in cls.app.root.winfo_children():
            child.destroy()
        cls.app.root.update_idletasks()
        cls.app = None
        shutil.rmtree(cls.tmp, ignore_errors=True)
        gc.collect()

    def _refresh_and_wait(self):
        hv = self.app.history_view
        hv.snapshot = None
        hv.refresh()
        self.assertTrue(_pump(self.app.root, lambda: hv.snapshot is not None and not self.app.busy))

    def test_no_hardcoded_colors_and_theme_switching_updates_history_view(self):
        source = Path(history_view.__file__).read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", source))

        hv = self.app.history_view
        for mode in ("light", "dark"):
            self.app.change_theme(mode)
            self.app.root.update_idletasks()
            pal = theme.PALETTES[mode]
            self.assertEqual(str(hv.tree.tag_configure("applied", "foreground")), pal["ok"])
            self.assertEqual(str(hv.tree.tag_configure("failed", "foreground")), pal["error"])
            self.assertEqual(str(hv.tree.tag_configure("partial", "foreground")), pal["warn"])
            self.assertEqual(str(hv.tree.tag_configure("odd", "background")), pal["odd"])
            self.assertEqual(str(hv.detail.cget("background")).lower(), pal["surface"].lower())
            self.assertEqual(str(hv.detail.cget("foreground")).lower(), pal["fg"].lower())
            self.assertEqual(str(hv.detail.tag_cget("ok", "foreground")).lower(), pal["ok"].lower())
            self.assertEqual(str(hv.detail.tag_cget("error", "foreground")).lower(), pal["error"].lower())

    def test_history_tree_uses_explorer_columns_and_persists_manual_widths(self):
        hv = self.app.history_view
        tree = hv.tree
        self.assertEqual(tree._view_key, "history")
        self.assertFalse(any(tree.column(c, "stretch") for c in tree["columns"]))

        self.app.nb.select(6)
        self._refresh_and_wait()
        bars = [w for w in tree.master.pack_slaves() if isinstance(w, ttk.Scrollbar)]
        self.assertEqual({str(b.cget("orient")) for b in bars}, {"vertical", "horizontal"})

        # 模拟用户拖动分隔线调宽并验证 tree_views["history"]["manual"] 持久化
        hit = SimpleNamespace(widget=tree, x=tree.column("label", "width"), y=5, x_root=0, y_root=0)
        with patch.object(tree, "identify_region", return_value="separator"):
            self.app._on_column_press(hit)
        tree.column("label", width=240)
        self.app._on_column_release(hit)
        self.assertIn("label", tree._manual_cols)
        saved = self.app._view_cfg().get("history") or {}
        self.assertIn("label", saved.get("manual") or ())
        self.assertEqual((saved.get("widths") or {}).get("label"), 240)

        # 重建恢复后保持用户拖过的列宽
        tree.column("label", width=80)
        self.app._restore_view(tree)
        self.assertEqual(tree.column("label", "width"), 240)
        self.app._fit_all_columns(tree)
        self.assertEqual(tree._manual_cols, set())

    def test_history_tab_usable_in_narrow_640_window(self):
        root = self.app.root
        hv = self.app.history_view
        old = root.geometry()
        try:
            self.app.nb.select(6)
            self._refresh_and_wait()
            root.geometry("640x480")
            for _ in range(4):
                root.update()
            right_edge = root.winfo_rootx() + root.winfo_width()
            for btn in (hv.refresh_button, hv.local_button, hv.accept_button, hv.compare_button):
                self.assertTrue(btn.winfo_ismapped())
                self.assertLessEqual(btn.winfo_rootx() + btn.winfo_width(), right_edge + 2)
            # 说明文字与状态文字走 _auto_wraplength，不超过窗口宽度
            self.assertLessEqual(int(hv.summary_label.cget("wraplength")), 640)
            self.assertLessEqual(int(hv.footer_label.cget("wraplength")), 640)
            # 列表双滚动条与详情区均可见
            bars = [w for w in hv.tree.master.pack_slaves() if isinstance(w, ttk.Scrollbar)]
            for b in bars:
                self.assertTrue(b.winfo_ismapped())
                self.assertGreater(b.winfo_width() * b.winfo_height(), 0)
            self.assertTrue(hv.detail.winfo_ismapped())
            self.assertGreater(hv.detail.winfo_width(), 100)
        finally:
            root.geometry(old)
            root.update()

    def test_history_view_refresh_select_compare_and_accept_flow(self):
        hv = self.app.history_view
        self.app.nb.select(6)
        self._refresh_and_wait()
        self.assertGreaterEqual(len(hv.tree.get_children()), 1)
        self.assertEqual(str(hv.accept_button.cget("state")), "disabled")

        # 外部改动文件 -> 刷新后启用「记录当前改动」
        _make_jar(self.client_mods / "GuiHistoryMod-1.0.jar", "v1-external")
        self._refresh_and_wait()
        self.assertEqual(str(hv.accept_button.cget("state")), "normal")
        self.assertIn("变更", hv.detail.get("1.0", "end"))

        # 选中首条记录并点击「与当前比较」，再点「查看本地改动」
        first_iid = hv.tree.get_children()[0]
        hv.tree.selection_set(first_iid)
        hv.show_selected()
        self.assertIn("方案版本：", hv.detail.get("1.0", "end"))
        hv.compare_button.invoke()
        self.assertIn("所选历史与当前状态差异", hv.detail.get("1.0", "end"))
        hv.local_button.invoke()
        self.assertIn("当前状态与最近成功基准的差异", hv.detail.get("1.0", "end"))
        hv.tree.selection_set(first_iid)

        # 点击「记录当前改动」确认新基准
        with patch.object(history_view.messagebox, "askyesno", return_value=True):
            hv.accept()
            self.assertTrue(_pump(self.app.root, lambda: not self.app.busy and str(hv.accept_button.cget("state")) == "disabled"))
        self.assertIn("受管内容与基准一致", hv.detail.get("1.0", "end"))
        self.assertEqual(hv.tree.item(hv.tree.get_children()[0], "values")[1], "确认本地改动")

        # 目录不可用时不能启用「记录当前改动」
        old_server = self.app.cfg.data["mods_folders"]["server"]
        try:
            self.app.cfg.data["mods_folders"]["server"] = str(self.tmp / "offline-server")
            self._refresh_and_wait()
            self.assertEqual(str(hv.accept_button.cget("state")), "disabled")
            self.assertIn("不视为本地删除", hv.detail.get("1.0", "end"))
        finally:
            self.app.cfg.data["mods_folders"]["server"] = old_server


if __name__ == "__main__":
    unittest.main()
