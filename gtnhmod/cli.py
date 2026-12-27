"""CLI 交互菜单壳。

用法：
  py -m gtnhmod cli           交互菜单
  py -m gtnhmod cli --check   非交互：检查更新（供计划任务）
  py -m gtnhmod cli --update-all  非交互：更新全部可更新的mod
  py -m gtnhmod cli --packs-check    非交互：检查资源包/光影更新
  py -m gtnhmod cli --packs-update   非交互：安装/更新已安装的资源包与光影
  py -m gtnhmod cli --status         非交互：查看受管内容状态与本地改动
  py -m gtnhmod cli --history        非交互：查看操作历史与版本清单
"""
import contextlib
import os
import math
import re
import sys
import webbrowser
from pathlib import Path

from . import SIDES, SIDE_LABELS, display_version, updater, utils
from . import packs as packmod
from . import packs_wiki as packwiki
from . import wiki as wikimod
from .config import Config
from .db import ModsDB
from .installed import InstalledDB
from . import history as historymod
from .packs import PacksDB
from .targets import source_confirmation_state
from .ui import ConsoleUI
from . import cookies


def _configure_redirected_output():
    for stream in (sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def pad(s, width: int) -> str:
    """按显示宽度补齐（中文按2列宽）。"""
    w = sum(2 if ord(c) > 0x2E80 else 1 for c in str(s))
    return str(s) + " " * max(0, width - w)


class CliApp:
    def __init__(self, data_dir: Path):
        self.cfg = Config(data_dir)
        self.db = ModsDB(data_dir / "mods_db.json")
        self.installed = InstalledDB(data_dir / "installed.json")
        self.packs = PacksDB(data_dir / "packs_db.json")
        # 启动维护：校正已安装记录、清理积压备份、清扫孤儿临时文件
        updater.startup_maintenance(self.cfg, self.db, self.installed)
        self.history = historymod.attach(self.cfg, self.db, self.installed, self.packs)
        self.ui = ConsoleUI()

    # ---------- 菜单入口 ----------
    def first_run_setup(self):
        """首次运行：引导设置 mods 目录。"""
        if self.cfg.client_mods_dir or self.cfg.server_mods_dir:
            return
        self.ui.info("欢迎使用 GTNH 额外MOD管理工具（首次运行）")
        self.ui.info("请先设置客户端与服务端的 mods 文件夹（可只设置一个，以后可在菜单 10 修改）")
        for side in SIDES:
            p = self.ui.input_text(f"{SIDE_LABELS[side]} mods 文件夹路径", "")
            if p:
                self.cfg.set_mods_dir(side, p)
        if not self.db.mods:
            self.ui.info("尚未有 wiki 数据，进入后请先执行「刷新Wiki数据」")

    def main_menu(self):
        self.first_run_setup()
        menu = [
            "刷新Wiki数据", "可添加MOD列表", "已安装MOD", "检查更新", "更新MOD",
            "启用/禁用MOD", "未受管MOD", "自定义源管理", "备份管理", "设置",
            "资源包与光影", "版本历史与本地改动", "退出",
        ]
        while True:
            print()
            print(f"===== GTNH 额外MOD管理工具 {utils.vlabel(display_version())} =====")
            if self.cfg.client_mods_dir:
                print(f"客户端: {self.cfg.client_mods_dir}")
            if self.cfg.server_mods_dir:
                print(f"服务端: {self.cfg.server_mods_dir}")
            idx = self.ui.choose("请选择功能:", menu, allow_cancel=False)
            if idx is None:
                return  # EOF/中断 → 退出
            if idx == 12:
                return
            try:
                (self.do_refresh_wiki, self.do_list_addable, self.do_installed,
                 self.do_check, self.do_update_menu, self.do_toggle_menu,
                 self.do_unmanaged, self.do_custom_sources, self.do_backups,
                 self.do_settings, self.do_packs, self.do_history)[idx]()
            except KeyboardInterrupt:
                print()
                continue
            except Exception as e:
                self.ui.error(f"操作失败: {e}")

    def do_history(self, *, interactive: bool = True) -> int:
        try:
            snapshot = self.history.status()
        except historymod.HistoryError as e:
            self.ui.error(str(e))
            return 1
        print(historymod.format_history_report(self.history, snapshot))
        current, delta = snapshot["current"], snapshot["delta"]
        if (interactive and historymod.has_changes(delta)
                and not current["issues"] and current["roots"]):
            if self.ui.confirm("将上述当前状态记录为新基准？（仅更新记录，不修改文件）"):
                try:
                    if self.history.accept_current(expected=historymod._hash(current)):
                        self.ui.ok("已记录新基准。")
                except historymod.HistoryError as e:
                    self.ui.error(str(e))
                    return 1
        return 0

    # ---------- 1 刷新wiki ----------
    def do_refresh_wiki(self):
        self.ui.info("正在抓取 wiki 数据（gtnh.huijiwiki.com）...")
        try:
            result = wikimod.sync_wiki(
                self.cfg,
                self.db,
                interactive=True,
                progress_cb=lambda msg: self.ui.info(msg),
                apply_merge=True,
            )
        except Exception as e:
            self.ui.error(f"抓取失败: {e}")
            return
        for w in result.warnings:
            self.ui.warn(w)
        self.ui.info(
            f"Wiki 读取证据：发起 {result.request_count} 个网络请求；"
            f"通道={result.channel}；响应={result.response_bytes} 字节；"
            f"内容指纹={result.text_hash[:12]}")
        if result.source != "online":
            self.ui.info("Wiki 未在线同步：已保留本地目录和上次在线成功时间；"
                         "本次读取的是最近缓存，没有写回目录")
            return
        changes = result.changes or []
        wiki_count = len(self.db.wiki_mods())
        custom_count = len(self.db.custom_mods())
        delta = f"{len(changes)} 处变化" if changes else "内容没有变化"
        self.ui.info(f"Wiki 在线完成：目录 {wiki_count} 个条目，{delta}；"
                     f"自定义源 {custom_count} 个")
        for c in changes:
            self.ui.info(f"  - {c}")

    # ---------- 2 可添加列表 ----------
    def do_list_addable(self):
        entries = self.db.wiki_mods()
        if not entries:
            self.ui.warn("wiki 数据为空，请先执行「刷新Wiki数据」")
            return
        groups = self.db.by_group_category()
        keys = sorted(groups, key=lambda k: (k[0] != "星门规则", k))
        options = [f"{g}/{c}（{len(groups[k])}个）" for k in keys for g, c in [k]]
        self.ui.info("按网站分类浏览（星门规则/非星门规则）：")
        idx = self.ui.choose("选择分类:", options)
        if idx is None:
            return
        g, c = keys[idx]
        entries = sorted(groups[(g, c)], key=lambda e: e["id"])
        self._pick_mod(entries, f"{g}/{c}")

    def _pick_mod(self, entries, title):
        while True:
            print(f"--- {title} ---")
            marks = self._installed_marks()
            lines = []
            for e in entries:
                side_txt = SIDE_LABELS.get(e["side"], e["side"]) + ("?" if e["side_uncertain"] else "")
                name = e["name_en"] or e["name_cn"] or e["id"]
                cn = f"（{e['name_cn']}）" if e["name_cn"] else ""
                mark = f"[已装:{marks.get(e['id'])}] " if e["id"] in marks else ""
                lines.append(f"{mark}{pad(name, 34)} {pad(side_txt, 5)} {e['desc'][:36]}")
            idx = self.ui.choose("选择mod查看/操作（[已装]标记=已安装）:", lines)
            if idx is None:
                return
            self._mod_detail(entries[idx])

    def _installed_marks(self) -> dict:
        """{mod_id: 安装端别中文}，用于标记已安装。"""
        marks = {}
        for m in updater.build_merged_registry(self.cfg, self.db, self.installed):
            marks[m["mod_id"]] = {"both": "双端", "client": "客户端", "server": "服务端"}[m["install_side"]]
        return marks

    def _mod_detail(self, entry):
        while True:
            print(f"\n=== {entry['name_en']} {entry['name_cn']} ===")
            print(f"分组/分类: {entry['group']} / {entry['category']}")
            print(f"端别: {SIDE_LABELS.get(entry['side'], entry['side'])}"
                  + ("（wiki标注不确定）" if entry["side_uncertain"] else ""))
            mark = self._installed_marks().get(entry["id"])
            print(f"已安装: {mark if mark else '未安装'}")
            if entry["desc"]:
                print(f"简介: {entry['desc']}")
            if entry["detail"]:
                print("详细信息:")
                for line in entry["detail"].split("\n"):
                    print(f"  {line}")
            links = []
            for key, label in (("github", "GitHub"), ("curseforge", "CurseForge"),
                               ("mcmod", "mcmod"), ("bilibili", "bilibili")):
                if entry["urls"].get(key):
                    links.append((label, entry["urls"][key]))
            actions = ["安装（自动选择端别）", "打开下载页面", "绑定下载源", "编辑中文名"]
            if source_confirmation_state(entry) in ("required", "confirmed"):
                actions.append("确认/撤销 GTNH 下载源")
            idx = self.ui.choose("操作:", actions)
            if idx is None:
                return
            if idx == 0:
                self._install_to(entry)
            elif idx == 1:
                if not links:
                    self.ui.warn("该mod没有可用下载链接")
                for label, url in links:
                    self.ui.info(f"  打开 {label}: {url}")
                    webbrowser.open(url)
                    break
            elif idx == 2:
                self._bind_source_flow(entry)
            elif idx == 3:
                cur = entry.get("name_cn") or "（无）"
                v = self.ui.input_text(f"中文名（当前: {cur}，留空=恢复wiki原名）", "")
                r = updater.set_name_cn(self.db, entry["id"], v)
                if r["action"] == "saved":
                    self.ui.ok(f"中文名已更新为: {r['name_cn'] or '（恢复wiki原名）'}")
                else:
                    self.ui.error(r.get("error") or "保存失败")

            elif idx == 4 and source_confirmation_state(entry) in ("required", "confirmed"):
                self._confirm_gtnh_source(entry)

    def _confirm_gtnh_source(self, entry):
        confirmed = (entry.get("source") or {}).get("target_profile") == "gtnh"
        source = updater.current_source_url(entry) or (entry.get("source") or {}).get("path", "")
        prompt = ("撤销此源的 GTNH 确认？" if confirmed else
                  f"已核实此源用于 GTNH？{source}（将接受无平台标识的文件；明确冲突仍排除）")
        if self.ui.confirm(prompt):
            result = updater.confirm_gtnh_source(self.db, entry["id"], not confirmed)
            if result["action"] == "confirmed":
                self.ui.ok("源确认已保存，请重新检查更新")
            else:
                self.ui.error(result.get("error") or "确认失败")

    def _bind_source_flow(self, entry):
        """列出该mod的全部下载链接，选择其一绑定为下载源（检查更新/下载用它）。"""
        cand = updater.bindable_links(entry)
        if not cand:
            self.ui.warn("该mod的下载链接列表不完整（可能是旧版工具保存的数据），"
                         "请先执行菜单1「刷新Wiki数据」")
            return
        cur = updater.current_source_url(entry)
        lines = []
        for l in cand:
            mark = " ← 当前绑定" if l["url"] == cur else ""
            lines.append(f"{l['label']} - {l['url']}{mark}")
        sel = self.ui.choose("选择要绑定的下载源（检查更新/自动下载将使用它）:", lines)
        if sel is None:
            return
        r = updater.bind_source(self.db, entry["id"], cand[sel]["url"])
        if r["action"] == "bound":
            self.ui.ok(f"已绑定下载源: {cand[sel]['label']} - {cand[sel]['url']}")
        else:
            self.ui.error(r.get("error") or "绑定失败")

    def _pick_version_from(self, options, current=None, title="选择版本"):
        """版本选择器（[默认]标记最新 GTNH 发布，兼容描述仅供参考）。返回版本字符串或 None。"""
        gtnh = self.cfg.data.get("gtnh_version") or ""
        lines = []
        for o in options:
            marks = []
            if o["recommended"]:
                marks.append("默认")
            if o["latest"]:
                marks.append("最新")
            if o.get("prerelease"):
                marks.append("测试版")
            if o.get("target_status", "eligible") != "eligible":
                marks.append("游戏平台需确认")
            if o["compat"] == "incompatible":
                marks.append("兼容说明警告·仅供参考")
            if current and o["version"] == current:
                marks.append("已安装")
            tag = f"  [{'/'.join(marks)}]" if marks else ""
            lines.append(f"{o['version']}{tag}")
        head = title + (f"（你的整合包版本: {gtnh}）" if gtnh
                        else "（未设置整合包版本，不影响选版）")
        idx = self.ui.choose(head, lines)
        if idx is None:
            return None
        if options[idx].get("target_status", "eligible") != "eligible":
            self.ui.warn(options[idx].get("target_reason") or "请先核实并确认 GTNH 下载源")
            return None
        selected = options[idx]
        if selected.get('asset_ambiguous'):
            candidates = selected.get('candidates') or []
            asset_index = self.ui.choose('选择要下载的 jar', [c.file_name for c in candidates])
            if asset_index is None:
                return None
            selected['candidates'] = [candidates[asset_index]]
            selected['asset_ambiguous'] = False
        return options[idx]["version"]

    def _install_to(self, entry):
        """安装：按mod端别声明自动选择端别。"""
        sides, note = updater.auto_install_sides(entry, self.cfg)
        if not sides:
            self.ui.error(note or "两端mods目录均未设置，请先在菜单10设置")
            return
        if note:
            self.ui.warn(note)
        side_txt = "、".join(SIDE_LABELS[s] for s in sides)
        # 版本选择（有版本列表时；manual/curseforge 源无列表走原流程）
        self.ui.info("正在获取可用版本列表...")
        options, verr = updater.list_install_options(entry, self.cfg, self.db, force=True)
        if verr:
            self.ui.error(f"获取版本列表失败: {verr}")
            return
        version = None
        if options:
            version = self._pick_version_from(options, None,
                                              f"选择要安装的版本（{entry['name_en'] or entry['id']}）")
            if version is None:
                return
        if not self.ui.confirm(f"安装 {entry['name_en'] or entry['id']}"
                               + (f" {utils.vlabel(version)}" if version else "（最新）")
                               + f" 到 {side_txt}（按端别标注自动判断）?"):
            return
        self.ui.info("正在下载...")
        service = getattr(self, "history", None)
        ctx = service.operation("安装 MOD") if service is not None else contextlib.nullcontext()
        with ctx:
            for side in sides:
                r = updater.install_mod(self.cfg, self.db, self.installed, entry["id"], side,
                                        version=version, prefetched=(options, verr))
                self._print_install_result(r, side)
                if r["action"] in ("installed",):
                    if r.get("body"):
                        self.ui.info(f"更新日志:\n{r['body'][:600]}")

    def _print_install_result(self, r, side):
        if r.get("warning"):
            self.ui.warn(r["warning"])
        if r["action"] == "installed":
            self.ui.ok(f"已安装到{SIDE_LABELS[side]}: {r['file']} (版本 {r['version']})")
        elif r["action"] == "manual":
            self.ui.warn(f"{SIDE_LABELS[side]}: " + (r.get("note") or "该mod无自动下载渠道"))
            entry = r.get("entry") or {}
            url = (entry.get("urls") or {}).get("curseforge") or (entry.get("urls") or {}).get("github")
            if url and self.ui.confirm("打开浏览器手动下载?"):
                webbrowser.open(url)
        elif r["action"] == "skipped_incompatible":
            self.ui.warn(f"{SIDE_LABELS[side]}: " + (r.get("note") or "版本与当前GTNH不兼容"))
        else:
            self.ui.error(f"{SIDE_LABELS[side]}: " + (r.get("error") or "安装失败"))

    # ---------- 3 已安装 ----------
    def do_installed(self):
        while True:
            merged = updater.build_merged_registry(self.cfg, self.db, self.installed)
            if not merged:
                self.ui.info("（无已受管mod）")
                return
            print(f"\n--- 已安装MOD（共 {len(merged)} 个，一个mod一行） ---")
            lines = []
            for m in merged:
                lock = "🔒" if m["locked"] else ""
                dup = "⚠重复" if m.get("duplicates") else ""
                cs = self._side_state_text(m["sides"].get("client"))
                ss = self._side_state_text(m["sides"].get("server"))
                side_l = {"both": "双端", "client": "仅客户端", "server": "仅服务端"}[m["install_side"]]
                upd = (f" →最新{m['latest_version']}"
                       if m["status"] == "update_avail" and m["latest_version"] else "")
                lines.append(f"{pad(m['name_en'] + lock + dup, 34)} {pad(side_l, 6)} "
                             f"客户端:{cs}  服务端:{ss}{upd}")
            idx = self.ui.choose("选择编号进行操作:", lines)
            if idx is None:
                return
            self._installed_actions(merged[idx])

    def _side_state_text(self, st) -> str:
        if st is None:
            return "—"
        if not st["enabled"]:
            return f"{utils.vlabel(st['version'])}✗禁用"
        if st["status"] == "update_avail":
            return f"{utils.vlabel(st['version'])}↑可更新"
        return f"{utils.vlabel(st['version'])}✓"

    def _installed_actions(self, m):
        actions = ["更新（所有已装端别）", "启用/禁用（选端别）", "锁定/解锁",
                   "从列表剔除", "删除mod", "打开下载页面"]
        has_dup = bool(m.get("duplicates"))
        if has_dup:
            actions.append("清理重复jar（保留最近一次安装/回滚的版本）")
        a = self.ui.choose(f"操作 {m['name_en']}（{m['name_cn']}）:", actions)
        if a is None:
            return
        if a == 0:
            entry = self.db.get(m["mod_id"]) or {}
            self.ui.info("正在获取可用版本列表...")
            options, verr = updater.list_install_options(entry, self.cfg, self.db, force=True)
            if verr:
                self.ui.error(f"获取版本列表失败: {verr}")
                return
            version = None
            if options:
                cur = next(iter(m["sides"].values()))
                version = self._pick_version_from(options, cur["version"],
                                                  f"选择要更新到的版本（{m['name_en']}）")
                if version is None:
                    return
            service = getattr(self, "history", None)
            ctx = service.operation("更新 MOD") if service is not None else contextlib.nullcontext()
            with ctx:
                for side in m["sides"]:
                    self.ui.info(f"更新 {SIDE_LABELS[side]} {m['name_en']} 到 "
                                 + (f"{utils.vlabel(version)}" if version else "最新") + "...")
                    r = updater.update_mod(self.cfg, self.db, self.installed, m["mod_id"], side,
                                           version=version, prefetched=(options, verr))
                    self._print_update_result(r, side, m["name_en"])
        elif a == 1:
            side_opts = [s for s in SIDES if s in m["sides"]]
            if not side_opts:
                return
            s = self.ui.choose("选择端别:", [SIDE_LABELS[x] for x in side_opts])
            if s is None:
                return
            side = side_opts[s]
            st = m["sides"][side]
            want = not st["enabled"]
            if not want and self.cfg.data.get("core_mod_confirm") \
                    and not self.ui.confirm(f"确认禁用 {SIDE_LABELS[side]} {m['name_en']}?"):
                return
            r = updater.set_enabled(self.cfg, self.db, self.installed, m["mod_id"], side, want)
            if r["action"] in ("enabled", "disabled"):
                self.ui.ok(f"已{'启用' if want else '禁用'}: {r['file']}")
            elif r["action"] == "unchanged":
                self.ui.info("状态未变化")
            else:
                self.ui.error(r.get("error") or "操作失败")
        elif a == 2:
            new = not m["locked"]
            service = getattr(self, "history", None)
            ctx = service.operation("切换更新锁定") if service is not None else contextlib.nullcontext()
            with ctx:
                for side in m["sides"]:
                    updater.set_lock(self.installed, m["mod_id"], side, new)
            self.ui.ok(f"{m['name_en']}: 已{'锁定' if new else '解锁'}（所有已装端别）")
        elif a == 3:
            if self.ui.confirm(f"把 {m['name_en']} 从受管列表剔除？\n"
                               "（不会删除文件；可在菜单10「恢复已排除文件」中恢复显示）"):
                names = updater.exclude_installed(self.cfg, self.db, self.installed, m["mod_id"])
                self.ui.ok(f"已剔除: {', '.join(names) or '无文件'}")
        elif a == 4:
            if self.ui.confirm(f"删除 {m['name_en']}？\n"
                               "（jar 会移入 data/backup 备份目录并加 .deleted 后缀，可手动恢复；"
                               "不影响其他mod）"):
                r = updater.delete_mod(self.cfg, self.db, self.installed, m["mod_id"])
                if r["action"] == "deleted":
                    self.ui.ok("已删除: " + "；".join(r["deleted"]))
                else:
                    self.ui.error(r.get("error") or "删除失败")
        elif a == 5:
            entry = self.db.get(m["mod_id"]) or {}
            url = (entry.get("urls") or {}).get("github") or (entry.get("urls") or {}).get("curseforge")
            if url:
                webbrowser.open(url)
                self.ui.info(f"已打开 {m['name_en']} 下载页")
        elif a == 6 and has_dup:
            if self.ui.confirm(f"清理 {m['name_en']} 的重复jar？"
                               "（保留最近一次安装/回滚的版本，其余备份到 data/backup 后移除）"):
                r = updater.cleanup_duplicates(self.cfg, self.db, self.installed, m["mod_id"])
                if r["action"] == "cleaned":
                    for c in r["cleaned"]:
                        self.ui.ok(f"已清理重复jar {c}")
                else:
                    self.ui.info("没有需要清理的重复jar")

    # ---------- 4 检查更新 ----------
    def do_check(self, sides=SIDES):
        if not self._check_dirs():
            return
        self.ui.info("正在检查更新（仅检查已安装且未锁定的mod）...")
        results = updater.check_updates(self.cfg, self.db, self.installed, sides=sides,
                                        force=True,
                                        progress_cb=lambda s, m: print(
                                            f"  已检查 {SIDE_LABELS[s]}: {m}", end="\r"))
        print()
        self._print_check_results(results)

    def _print_check_results(self, results):
        reg = updater.build_registry(self.cfg, self.db, self.installed)
        counts = updater.summarize_check(results, reg)
        for side, mod_id, info, err in sorted(results, key=lambda r: r[1]):
            entry = self.db.get(mod_id) or {}
            name = entry.get("name_en") or mod_id
            if err:
                self.ui.error(f"  {SIDE_LABELS[side]} {name}: {err}")
                continue
            if not info or not info.latest_version:
                self.ui.info(f"  {SIDE_LABELS[side]} {name}: {info.note if info else '无信息'}")
                continue
            st = reg[side].get(mod_id) or {}
            cur = st.get("version")
            status = updater.installed_status(st, info)
            if status == 'local_newer':
                self.ui.warn(f"  {SIDE_LABELS[side]} {name}: 本地 {utils.vlabel(cur)} 高于上游 {utils.vlabel(info.latest_version)}，不会自动降级")
            elif status == 'update' and not info.candidates:
                self.ui.warn(f"  {SIDE_LABELS[side]} {name}: 有新版 {utils.vlabel(info.latest_version)}，需手动选择资产或下载")
            elif status == "update":
                self.ui.ok(f"  {SIDE_LABELS[side]} {name}: {utils.vlabel(cur)} → {utils.vlabel(info.latest_version)} 可更新")
            elif status == "uptodate":
                self.ui.info(f"  {SIDE_LABELS[side]} {name}: {utils.vlabel(cur)} 已是最新")
            else:
                self.ui.warn(f"  {SIDE_LABELS[side]} {name}: 当前{utils.vlabel(cur)}，最新{utils.vlabel(info.latest_version)}（版本格式无法比较，请手动判断）")
            if info.candidates is None and info.latest_version:
                self.ui.warn(f"      （无自动下载资产，需手动下载）")
        print()
        self.ui.info(f"可更新 {counts['update']} 个 / 已最新 {counts['uptodate']} 个 "
                     f"/ 需手动 {counts['manual']} 个 / 无法比较 {counts['unknown']} 个 / 出错 {counts['error']} 个")

    # ---------- 5 更新 ----------
    def do_update_menu(self):
        if not self._check_dirs():
            return
        reg = updater.build_registry(self.cfg, self.db, self.installed)
        targets = []
        for side in SIDES:
            for mod_id, st in reg[side].items():
                if st["enabled"] and not st["locked"]:
                    targets.append((side, st))
        if not targets:
            self.ui.info("没有可更新的mod（或全部已禁用/锁定）")
            return
        options = [f"{SIDE_LABELS[s]} {st['name_en']} {utils.vlabel(st['version'])}"
                   + (f" → {st['latest_version']}" if st["status"] == "update_avail" else "")
                   for s, st in targets]
        options.append("== 全部更新 ==")
        idx = self.ui.choose("选择要更新的mod（可更新的会高亮在菜单4查看）:", options)
        if idx is None:
            return
        if idx == len(targets):
            if not self.ui.confirm(f"确认更新全部 {len(targets)} 个mod?"):
                return
            results = updater.update_all(self.cfg, self.db, self.installed)
            n_ok = 0
            for r in results:
                if r["action"] == "updated":
                    n_ok += 1
                    self.ui.ok(f"  已更新 {SIDE_LABELS[r['side']]} {r['name']}: {r['from']} → {r['to']}")
                elif r["action"] in ("uptodate",):
                    self.ui.info(f"  {SIDE_LABELS[r['side']]} {r['name']}: 已是最新")
                elif r["action"] == "manual":
                    self.ui.warn(f"  {SIDE_LABELS[r['side']]} {r['name']}: {r.get('note')}")
                elif r["action"] == "skipped_incompatible":
                    self.ui.warn(f"  {SIDE_LABELS[r['side']]} {r['name']}: {r.get('note')}")
                else:
                    self.ui.error(f"  {SIDE_LABELS[r['side']]} {r['name']}: {r.get('error')}")
            self.ui.info(f"完成：成功更新 {n_ok} 个")
            return
        side, st = targets[idx]
        entry = self.db.get(st["mod_id"]) or {}
        self.ui.info("正在获取可用版本列表...")
        options, verr = updater.list_install_options(entry, self.cfg, self.db, force=True)
        if verr:
            self.ui.error(f"获取版本列表失败: {verr}")
            return
        version = None
        if options:
            version = self._pick_version_from(options, st["version"],
                                              f"选择要更新到的版本（{st['name_en']}）")
            if version is None:
                return
        self.ui.info(f"更新 {SIDE_LABELS[side]} {st['name_en']} 到 "
                     + (f"{utils.vlabel(version)}" if version else "最新") + "...")
        r = updater.update_mod(self.cfg, self.db, self.installed, st["mod_id"], side,
                               version=version, prefetched=(options, verr))
        self._print_update_result(r, side, st["name_en"])

    def _print_update_result(self, r, side, name):
        if r.get("warning"):
            self.ui.warn(r["warning"])
        if r["action"] == "updated":
            self.ui.ok(f"已更新 {SIDE_LABELS[side]} {name}: {utils.vlabel(r['from'])} → {utils.vlabel(r['to'])}（{r['file']}）")
            if r.get("body"):
                self.ui.info(f"更新日志:\n{r['body'][:600]}")
        elif r["action"] == "uptodate":
            self.ui.info(f"{name} 已是最新版本")
        elif r["action"] == "manual":
            self.ui.warn(r.get("note") or "该mod无自动下载渠道，请手动下载后放入mods目录")
            entry = r.get("entry") or {}
            urls = entry.get("urls") or {}
            if urls.get("curseforge") or urls.get("github"):
                if self.ui.confirm("打开下载页面?"):
                    webbrowser.open(urls["curseforge"] or urls["github"])
        elif r["action"] == "skipped_incompatible":
            self.ui.warn(r.get("note") or "版本与当前GTNH不兼容，未更新")
        else:
            self.ui.error(r.get("error") or "更新失败")

    # ---------- 6 启用/禁用 ----------
    def do_toggle_menu(self):
        if not self._check_dirs():
            return
        reg = updater.build_registry(self.cfg, self.db, self.installed)
        targets = []
        for side in SIDES:
            for mod_id, st in reg[side].items():
                targets.append((side, st))
        if not targets:
            self.ui.info("没有已受管的mod")
            return
        options = [f"{SIDE_LABELS[s]} {st['name_en']} {utils.vlabel(st['version'])}"
                   + ("  [已禁用]" if not st["enabled"] else "")
                   for s, st in targets]
        idx = self.ui.choose("选择要切换启用状态的mod:", options)
        if idx is None:
            return
        side, st = targets[idx]
        want = not st["enabled"]
        if not want and self.cfg.data.get("core_mod_confirm") \
                and not self.ui.confirm(f"确认禁用 {SIDE_LABELS[side]} {st['name_en']}?（游戏/服务端需重启生效）"):
            return
        r = updater.set_enabled(self.cfg, self.db, self.installed, st["mod_id"], side, want)
        if r["action"] in ("enabled", "disabled"):
            self.ui.ok(f"已{'启用' if want else '禁用'}: {r['file']}")
        elif r["action"] == "unchanged":
            self.ui.info("状态未变化")
        else:
            self.ui.error(r.get("error") or "操作失败")

    # ---------- 7 未受管 ----------
    def do_unmanaged(self):
        um = updater.unmatched_files(self.cfg, self.db)
        total = sum(len(v) for v in um.values())
        if not total:
            self.ui.info("没有未受管的jar（GTNH核心mod等不在可添加列表中的jar会出现在这里）")
            return
        for side in SIDES:
            for f in um[side]:
                print(f"\n{SIDE_LABELS[side]}: {f.file_name}"
                      + (f"（识别版本 {f.version}）" if f.version else ""))
                actions = ["关联到已有条目（记入别名）", "注册为新自定义mod（无上游）",
                           "忽略此文件", "跳过"]
                idx = self.ui.choose("如何处理?", actions)
                if idx == 0:
                    entries = sorted(self.db.all(), key=lambda e: e["id"])
                    names = [f"{e['name_en'] or e['id']}（{e['name_cn']}）" for e in entries]
                    e_idx = self.ui.choose("选择要关联的mod:", names)
                    if e_idx is not None:
                        updater.associate_unmanaged(self.db, entries[e_idx]["id"],
                                                    f.name_part or f.file_name)
                        self.ui.ok(f"已关联到 {entries[e_idx]['name_en'] or entries[e_idx]['id']}，"
                                   "下次扫描生效")
                elif idx == 1:
                    if self.ui.confirm(f"把 {f.file_name} 注册为自定义mod（端别可稍后修改）?"):
                        eid = updater.register_unmanaged(self.cfg, self.db, side, f.file_name)
                        self.ui.ok(f"已注册: {eid}（在菜单8可编辑端别/源）")
                elif idx == 2:
                    updater.ignore_unmanaged(self.cfg, f.file_name)
                    self.ui.info(f"已忽略 {f.file_name}（可在菜单10取消忽略）")

    # ---------- 8 自定义源 ----------
    def do_custom_sources(self):
        while True:
            customs = self.db.custom_mods()
            options = [f"{e['name_en'] or e['id']}（{e['name_cn']}）"
                       f" 端别:{SIDE_LABELS.get(e['side'], e['side'])} 源:{e['source_type']}"
                       for e in customs]
            options.append("+ 添加自定义源")
            idx = self.ui.choose(f"自定义源（共{len(customs)}个）:", options)
            if idx is None:
                return
            if idx == len(customs):
                self._add_custom_source()
                continue
            e = customs[idx]
            actions = ["编辑端别", "编辑GitHub源", "删除"]
            a = self.ui.choose(f"操作 {e['name_en'] or e['id']}:", actions)
            if a == 0:
                s = self.ui.choose("选择端别:", ["客户端", "服务端", "双端"])
                if s is not None:
                    self.db.update_custom(e["id"], {"side": ("client", "server", "both")[s]})
                    self.ui.ok("已更新端别")
            elif a == 1:
                owner = self.ui.input_text("GitHub owner", (e.get("source") or {}).get("owner", ""))
                repo = self.ui.input_text("GitHub repo", (e.get("source") or {}).get("repo", ""))
                if owner and repo:
                    self.db.update_custom(e["id"], {
                        "source_type": "github",
                        "urls": {"github": f"https://github.com/{owner}/{repo}",
                                 "curseforge": None, "mcmod": None,
                                 "bilibili": None, "other": []},
                        "source": {"owner": owner, "repo": repo, "asset_regex": "",
                                   "exclude_regex": wikimod.DEFAULT_EXCLUDE_REGEX}})
                    self.ui.ok("已更新GitHub源")
            elif a == 2:
                if self.ui.confirm(f"确认删除自定义源 {e['name_en'] or e['id']}?（不影响已装文件）"):
                    self.db.remove_custom(e["id"])
                    self.ui.ok("已删除")

    def _add_custom_source(self):
        kind = self.ui.choose("自定义源类型:", [
            "GitHub仓库（自动检查Release更新）",
            "本地文件夹目录（目录内jar作为版本来源，适合朋友分享的mod）",
            "手动维护（仅登记名字，替换文件后重扫识别版本）"])
        if kind is None:
            return
        name_en = self.ui.input_text("英文名（用于匹配jar文件名）", "")
        if not name_en:
            self.ui.error("英文名不能为空")
            return
        name_cn = self.ui.input_text("中文名（可选）", "")
        s = self.ui.choose("端别:", ["客户端", "服务端", "双端"])
        side = ("client", "server", "both")[s] if s is not None else "both"
        if kind == 0:
            owner = self.ui.input_text("GitHub owner", "")
            repo = self.ui.input_text("GitHub repo", "")
            if not owner or not repo:
                self.ui.error("owner/repo 不能为空")
                return
            entry = {"name_en": name_en, "name_cn": name_cn, "side": side,
                     "source_type": "github",
                     "github_url": f"https://github.com/{owner}/{repo}",
                     "source": {"owner": owner, "repo": repo, "asset_regex": "",
                                "exclude_regex": wikimod.DEFAULT_EXCLUDE_REGEX}}
        elif kind == 1:
            path = self.ui.input_text("本地目录路径", "")
            regex = self.ui.input_text("文件名匹配正则（可选，如 ^MyMod）", "")
            if not path:
                self.ui.error("目录不能为空")
                return
            entry = {"name_en": name_en, "name_cn": name_cn, "side": side,
                     "source_type": "local_folder",
                     "source": {"path": path, "name_regex": regex}}
        else:
            entry = {"name_en": name_en, "name_cn": name_cn, "side": side,
                     "source_type": "manual"}
        eid = self.db.add_custom(entry)
        self.ui.ok(f"已添加: {eid}")

    # ---------- 9 备份 ----------
    def do_backups(self):
        backups = updater.list_backups(self.cfg)
        if not backups:
            self.ui.info("暂无备份（更新mod时自动生成旧版本备份）")
            return
        options = []
        flat = []
        for side in SIDES:
            for mod_id, files in backups.get(side, {}).items():
                for f in files:
                    options.append(f"{SIDE_LABELS[side]} {mod_id}: {f.name}")
                    flat.append((side, mod_id, f))
        idx = self.ui.choose("选择备份（恢复该版本）:", options)
        if idx is None:
            return
        side, mod_id, f = flat[idx]
        if not self.ui.confirm(f"恢复 {SIDE_LABELS[side]} {mod_id} 到 {f.name}?（当前版本会另存备份）"):
            return
        r = updater.restore_backup(self.cfg, self.db, self.installed, side, f)
        if r["action"] == "restored":
            self.ui.ok(f"已恢复: {r['file']}")
        else:
            self.ui.error(r.get("error") or "恢复失败")

    # ---------- 11 资源包与光影 ----------
    def do_packs(self):
        while True:
            kind_options = [
                f"{packwiki.KIND_LABELS[packwiki.KIND_RESOURCE]}"
                f"（{len(self.packs.by_kind(packwiki.KIND_RESOURCE))} 个）",
                f"{packwiki.KIND_LABELS[packwiki.KIND_SHADER]}"
                f"（{len(self.packs.by_kind(packwiki.KIND_SHADER))} 个）",
            ]
            top = [
                "刷新资源包与光影Wiki数据",
                "浏览/安装条目",
                "检查更新",
                "安装/更新全部已安装条目",
                "手动下载落盘目录提示",
            ]
            idx = self.ui.choose("资源包与光影:", top)
            if idx is None:
                return
            if idx == 0:
                self._packs_refresh_wiki()
            elif idx == 1:
                k = self.ui.choose("选择类型:", kind_options)
                if k is None:
                    continue
                kind = (packwiki.KIND_RESOURCE, packwiki.KIND_SHADER)[k]
                self._packs_browse(kind)
            elif idx == 2:
                self._packs_check()
            elif idx == 3:
                self._packs_update_all()
            else:
                for kind in packmod.DIR_NAMES:
                    self.ui.info(f"{packwiki.KIND_LABELS[kind]} → "
                                 f"{packmod.folder_hint(self.cfg, kind)}")

    def _packs_refresh_wiki(self):
        self.ui.info("正在抓取「资源包与光影」页面（gtnh.huijiwiki.com）...")
        try:
            fetched = packwiki.fetch_packs(
                self.cfg, interactive=True,
                progress_cb=lambda m: self.ui.info(m))
        except Exception as e:
            self.ui.error(f"抓取失败: {e}")
            return
        if fetched.source != 'online':
            self.ui.warn('本次未在线同步，已保留资源包与光影目录及上次在线成功时间')
            return
        self.ui.info(f"Wiki 读取证据：发起 {fetched.request_count} 个网络请求；"
                     f"通道={fetched.channel}；响应={fetched.response_bytes} 字节；"
                     f"内容指纹={fetched.text_hash[:12]}")
        try:
            entries, warnings, changes = packmod.apply_wiki_result(self.packs, fetched)
        except Exception as e:
            self.ui.error(f"合并失败: {e}")
            return
        for w in warnings:
            self.ui.warn(w)
        delta = f"{len(changes)} 处变化" if changes else "内容没有变化"
        self.ui.info(f"在线完成：{len(entries)} 个条目，{delta}")
        for c in changes:
            self.ui.info(f"  - {c}")

    def _packs_browse(self, kind):
        groups = self.packs.by_category(kind)
        if not groups:
            self.ui.warn("尚无数据，请先执行「刷新资源包与光影Wiki数据」")
            return
        cats = self.packs.categories(kind)
        options = [f"{c}（{len(groups.get(c) or [])} 个）" for c in cats]
        idx = self.ui.choose("选择分类:", options)
        if idx is None:
            return
        entries = sorted(groups.get(cats[idx]) or [],
                         key=lambda e: (e.get("name_en") or "").lower())
        while True:
            inst = packmod.installed_index(self.packs)
            lines = []
            for e in entries:
                rec = inst.get((kind, e["id"])) or {}
                mark = "[已装] " if rec else ("[自带] " if e.get("local") else "")
                src = ("整合包自带" if e.get("local")
                       else "自动下载" if packmod.entry_auto_url(e) else "手动下载")
                lines.append(f"{mark}{pad(e.get('name_en') or e['id'], 34)} "
                             f"{pad(e.get('author') or '—', 16)} {pad(src, 8)} "
                             f"{(e.get('desc') or '').replace(chr(10), ' ')[:40]}")
            pick = self.ui.choose(f"{packwiki.KIND_LABELS[kind]} / {cats[idx]}", lines)
            if pick is None:
                return
            self._pack_detail(entries[pick])

    def _pack_detail(self, entry):
        kind = entry.get("kind")
        print(f"--- {entry.get('name_en') or entry['id']} ---")
        print(f"类型: {packwiki.KIND_LABELS.get(kind, kind)}")
        print(f"分类: {entry.get('category') or '—'}    作者: {entry.get('author') or '—'}")
        if entry.get("loader"):
            print(f"加载器: {entry['loader'].replace(chr(10), '/')}")
        if entry.get("scope"):
            print(f"范围: {entry['scope']}")
        if entry.get("desc"):
            print(f"说明: {entry['desc']}")
        inst = packmod.installed_index(self.packs).get((kind, entry["id"])) or {}
        if inst:
            print(f"本地已装: {inst.get('file_name')}（版本 {inst.get('version') or '未识别'}）")
        print(f"安装目录: {packmod.folder_hint(self.cfg, kind)}")
        links = (entry.get("urls") or {}).get("links") or []
        for i, x in enumerate(links, 1):
            print(f"  [{i}] {x['label']}: {x['url']}")
        if entry.get("local"):
            self.ui.info("整合包自带资源包，无需下载，游戏内直接启用。")
            return
        actions = ["安装/更新", "检查此项更新", "选择下载资产（多候选时用）",
                   "设置下载源（wiki 链接过时时用）"]
        if links:
            actions.append("打开下载页面")
        act = self.ui.choose("操作:", actions)
        if act is None:
            return
        if act == 0:
            self._packs_install([entry])
        elif act == 1:
            self._packs_check(entries=[entry])
        elif act == 2:
            self._pack_bind_asset(entry)
        elif act == 3:
            self._pack_set_source(entry)
        else:
            url = (entry.get("urls") or {}).get("primary")
            if url:
                webbrowser.open(url)
                note = packmod.host_note(url)
                if note:
                    self.ui.info(f"{note}；下载后放入 {packmod.folder_hint(self.cfg, kind)}")

    def _pack_set_source(self, entry):
        """手动指定下载源（wiki 链接过时时，如指向组织页或旧仓库）。"""
        cur = entry.get("bound_source") or ""
        wiki_url = ((entry.get("urls") or {}).get("github")
                    or (entry.get("urls") or {}).get("modrinth")
                    or (entry.get("urls") or {}).get("primary") or "（无）")
        self.ui.info(f"wiki 当前链接: {wiki_url}")
        self.ui.info("可填 https://github.com/作者/仓库（或 owner/repo）、"
                     "https://modrinth.com/shader/项目名；留空＝恢复用 wiki 链接")
        url = self.ui.input_text("下载源", cur)
        try:
            res = packmod.set_download_source(self.packs, entry["id"], url)
        except Exception as e:
            self.ui.error(f"设置失败: {e}")
            return
        if res["kind"] == "cleared":
            self.ui.ok("已恢复使用 wiki 链接")
        else:
            self.ui.ok(f"已绑定下载源（{res['kind']}）")
            if res.get("note"):
                self.ui.info(res["note"])

    def _pack_bind_asset(self, entry):
        """查询上游候选资产并绑定（多资产仓库必须由用户确定，工具不猜）。"""
        self.ui.info(f"正在查询 {entry.get('name_en') or entry['id']} 的下载资产...")
        try:
            res = packmod.list_assets(self.cfg, entry, force=True)
        except Exception as e:
            self.ui.error(f"查询失败: {e}")
            return
        if not res.ok:
            self.ui.warn(res.note or "上游没有可下载文件")
            return
        options = [f"{a.file_name}（版本 {a.version or '—'}）" for a in res.assets]
        idx = self.ui.choose(f"选择要绑定的文件（来源：{res.note}）:", options)
        if idx is None:
            return
        asset = res.assets[idx]
        self.packs.update_entry(entry["id"], {
            "bound_source": res.url,
            "source_override": True,
            "asset_regex": re.escape(asset.file_name),
        })
        self.ui.ok(f"已绑定下载资产: {asset.file_name}")

    def _packs_check(self, entries=None):
        rc = 0
        for kind in packmod.DIR_NAMES:
            if entries is None:
                packmod.reconcile_installed(self.cfg, self.packs, kinds=[kind])
                inst = self.packs.installed(kind)
                todo = [e for e in self.packs.by_kind(kind)
                        if e["id"] in inst and not e.get("local")]
            else:
                todo = [e for e in entries if e.get("kind") == kind]
            if not todo:
                continue
            label = packwiki.KIND_LABELS.get(kind, kind)
            try:
                plans = packmod.plan_install(self.cfg, self.packs, todo)
            except Exception as e:
                self.ui.error(f"[{label}] 检查失败: {e}")
                rc = 1
                continue
            for p in plans:
                if p.action == "update":
                    self.ui.info(f"[{label}] 可更新 {p.name}: {p.detail}")
                elif p.action == "error":
                    self.ui.error(f"[{label}] 查询失败 {p.name}: {p.detail}")
                    rc = 1
                elif p.action == "manual":
                    self.ui.warn(f"[{label}] 需手动下载 {p.name}: {p.detail}")
                else:
                    self.ui.info(f"[{label}] {p.name}: {p.detail}")
        if rc == 0 and entries is None:
            self.ui.ok("检查完成")
        return rc

    def _packs_update_all(self):
        """更新全部已安装条目（与 --update-all 的 mod 语义一致）。

        首次安装请在「浏览/安装条目」里逐项选择；这里绝不能拿 wiki 全量
        ``installable()`` 当安装清单——那会把上游所有可自动下载的包全部拉下来。
        """
        all_entries = []
        for kind in packmod.DIR_NAMES:
            label = packwiki.KIND_LABELS.get(kind, kind)
            folder = packmod.resolve_pack_dir(self.cfg, kind)
            if folder is None:
                self.ui.warn(f"[{label}] 未确定 {packmod.DIR_NAMES[kind]} 目录，已跳过")
                continue
            packmod.reconcile_installed(self.cfg, self.packs, kinds=[kind])
            inst = self.packs.installed(kind)
            all_entries.extend(e for e in self.packs.installable(kind) if e["id"] in inst)
        if not all_entries:
            self.ui.info("没有已安装的资源包或光影条目")
            return
        self._packs_install(all_entries, label="批量更新资源包与光影")

    def _packs_install(self, entries, kind=None, *, label=None):
        kinds = [kind] if kind else list(dict.fromkeys(
            e.get("kind") for e in entries if e.get("kind") in packmod.DIR_NAMES))
        for k in kinds:
            if packmod.resolve_pack_dir(self.cfg, k) is None:
                self.ui.error(f"未确定 {packmod.DIR_NAMES[k]} 目录。"
                              "请在设置中填写客户端实例目录，或在设置里直接指定该文件夹")
                return
        try:
            plans = packmod.plan_install(
                self.cfg, self.packs, entries,
                progress_cb=lambda m: self.ui.info(m))
        except Exception as e:
            self.ui.error(f"查询下载源失败: {e}")
            return
        todo = [p for p in plans if p.action in ("install", "update")]
        for p in plans:
            if p.action == "manual":
                self.ui.warn(f"需手动下载 {p.name}: {p.detail}")
            elif p.action == "error":
                self.ui.error(f"查询失败 {p.name}: {p.detail}")
            elif p.action == "skip":
                self.ui.info(f"跳过 {p.name}: {p.detail}")
        if not todo:
            self.ui.info("没有需要安装/更新的条目")
            return
        print("即将执行：")
        for p in todo:
            print(f"  {'更新' if p.action == 'update' else '安装'} {p.name}"
                  f" → {p.version or '未知版本'}（{p.file_name or ''}）")
        if not self.ui.confirm(f"确认执行以上 {len(todo)} 项？（旧文件自动备份）"):
            return
        batch_label = label or ("批量安装资源包与光影" if len(todo) > 1 else "安装资源包与光影")
        service = getattr(self, "history", None)
        ctx = service.operation(batch_label) if service is not None else contextlib.nullcontext()
        ok_n = fail_n = 0
        with ctx as op:
            for p in plans:
                if service is not None and p.action == "manual":
                    service.event("更新资源包与光影", {"action": "manual"},
                                  item_id=p.pack_id, side="client")
                elif service is not None and p.action == "error":
                    service.event("查询资源包与光影", {"action": "error"},
                                  item_id=p.pack_id, side="client")
            for p in todo:
                entry = self.packs.get(p.pack_id)
                if not entry:
                    continue
                asset = p.asset or packmod.pick_asset(
                    packmod.list_assets(self.cfg, entry), entry)
                if asset is None:
                    fail_n += 1
                    self.ui.error(f"失败 {p.name}: 无法确定下载资产（可用「选择下载源」绑定）")
                    if service is not None:
                        service.event("安装资源包与光影", {"action": "error"},
                                      item_id=p.pack_id, side="client")
                    continue
                before_events = len(op["events"]) if op is not None else 0
                try:
                    good, msg = packmod.apply_install(self.cfg, self.packs, entry, asset)
                except Exception as e:
                    good, msg = False, f"安装失败: {e}"
                if service is not None and op is not None and len(op["events"]) == before_events:
                    service.event("安装资源包与光影", (good, msg),
                                  item_id=p.pack_id, side="client")
                if good:
                    ok_n += 1
                    self.ui.ok(f"{p.name}: {msg}")
                else:
                    fail_n += 1
                    self.ui.error(f"{p.name}: {msg}")
        self.ui.info(f"完成：成功 {ok_n} 个，失败 {fail_n} 个")

    # ---------- 10 设置 ----------
    def do_settings(self):
        while True:
            proxy = self.cfg.proxy
            proxy_display = ('跟随系统' if proxy is None else
                             f"{proxy['host']}:{proxy.get('port', 8080)}" if proxy.get('host') else '直接连接')
            options = [
                f"客户端mods目录: {self.cfg.client_mods_dir or '（未设置）'}",
                f"服务端mods目录: {self.cfg.server_mods_dir or '（未设置）'}",
                f"GitHub Token: {'已配置' if self.cfg.github_token else '（未配置，匿名限额60次/时）'}",
                f"代理: {proxy_display}",
                f"检查结果缓存时长: {self.cfg.check_interval_hours} 小时",
                f"每mod保留备份数: {self.cfg.backup_keep}",
                f"GTNH整合包版本（仅供说明提示）: {self.cfg.data.get('gtnh_version') or '（未设置）'}",
                f"Wiki反爬Cookie: {'已配置' if self.cfg.wiki_cookie else '（未配置，站点开启Cloudflare验证时需要）'}",
                f"资源包目录: {self.cfg.pack_folders.get('resourcepack') or '（自动推断）'}",
                f"光影包目录: {self.cfg.pack_folders.get('shader') or '（自动推断）'}",
                "恢复已排除/忽略的文件（重新显示）",
                "打开操作日志文件",
            ]
            idx = self.ui.choose("设置项:", options)
            if idx is None:
                return
            if idx == 0:
                p = self.ui.input_text("客户端mods目录（留空=不管理）",
                                       str(self.cfg.client_mods_dir or ""))
                self.cfg.set_mods_dir("client", p)
                self.ui.ok("已保存")
            elif idx == 1:
                p = self.ui.input_text("服务端mods目录（留空=不管理）",
                                       str(self.cfg.server_mods_dir or ""))
                self.cfg.set_mods_dir("server", p)
                self.ui.ok("已保存")
            elif idx == 2:
                read_secret = getattr(self.ui, 'input_secret', self.ui.input_text)
                t = read_secret("GitHub Token（留空保持当前设置，输入 - 清除）")
                self.cfg.data["github_token"] = '' if t == '-' else (t.strip() or self.cfg.github_token)
                self.cfg.save()
                self.ui.ok("已保存")
            elif idx == 3:
                host = self.ui.input_text("代理地址（如 127.0.0.1，留空=跟随系统）",
                                          (self.cfg.proxy or {}).get("host", ""))
                if host:
                    port = self.ui.input_text("端口", "7890")
                    try:
                        port_number = int(port)
                        if not 1 <= port_number <= 65535:
                            raise ValueError('端口超出范围')
                        self.cfg.data["proxy"] = {"host": host, "port": port_number}
                    except ValueError:
                        self.ui.error("端口必须是 1 到 65535 的整数，代理未保存")
                        continue
                else:
                    self.cfg.data["proxy"] = None
                self.cfg.save()
                self.ui.ok("已保存")
            elif idx == 4:
                h = self.ui.input_text("缓存时长（小时）", str(self.cfg.check_interval_hours))
                try:
                    value = float(h)
                    if not math.isfinite(value) or value < 0:
                        raise ValueError('无效缓存时长')
                    self.cfg.data["check_interval_hours"] = value
                    self.cfg.save()
                    self.ui.ok("已保存")
                except ValueError:
                    self.ui.error("无效数字")
            elif idx == 5:
                k = self.ui.input_text("备份保留数", str(self.cfg.backup_keep))
                try:
                    keep = int(k)
                    if keep < 1:
                        raise ValueError('至少保留一份备份')
                    self.cfg.data["backup_keep"] = keep
                    self.cfg.save()
                    self.ui.ok("已保存")
                except ValueError:
                    self.ui.error("无效数字")
            elif idx == 6:
                v = self.ui.input_text("GTNH整合包版本（如 2.9.0）",
                                       self.cfg.data.get("gtnh_version", ""))
                self.cfg.data["gtnh_version"] = v
                self.cfg.save()
                self.ui.ok("已保存")
            elif idx == 7:
                self.do_wiki_cookie()
            elif idx in (8, 9):
                kind = "resourcepack" if idx == 8 else "shader"
                dirname = packmod.DIR_NAMES[kind]
                self.ui.info(f"留空则按客户端 mods 目录自动推断（{dirname}）")
                p = self.ui.input_text(
                    f"{dirname} 目录",
                    self.cfg.pack_folders.get(kind) or "")
                self.cfg.set_pack_dir(kind, p)
                resolved = packmod.resolve_pack_dir(self.cfg, kind)
                self.ui.ok(f"已保存；当前使用: {resolved if resolved else '（未确定）'}")
            elif idx == 10:
                ignored = self.cfg.data.get("ignored_files") or []
                if not ignored:
                    self.ui.info("没有被剔除/忽略的文件")
                    continue
                sel = self.ui.choose("选择要恢复显示的文件:", ignored)
                if sel is not None:
                    updater.unignore(self.cfg, ignored[sel])
                    self.ui.ok("已取消忽略")
            elif idx == 11:
                log_path = utils.log_file_path(self.cfg.data_dir)
                if log_path.exists():
                    os.startfile(log_path)  # 用默认编辑器打开
                    self.ui.ok(f"已打开日志: {log_path}")
                else:
                    self.ui.info("暂无操作日志（执行过安装/更新/开关等操作后生成）")

    def do_wiki_cookie(self):
        """wiki 站点开启 Cloudflare 人机验证时，导入浏览器验证后的 Cookie。"""
        while True:
            cur = self.cfg.wiki_cookie
            options = [
                f"设置/更新 Cookie（当前: {'已配置' if cur else '未配置'}）",
                "测试抓取",
                "清除",
                "返回",
            ]
            idx = self.ui.choose("Wiki反爬Cookie（cf_clearance 与浏览器 UA/出口IP 绑定）:", options)
            if idx in (None, 3):
                return
            if idx == 0:
                self.ui.info("获取：浏览器打开 wiki 通过验证 → F12 → Network → 刷新 → 第一个文档请求 →"
                             " Request Headers")
                cookie = self.ui.input_text("粘贴 Cookie 整行（留空取消）", "")
                if not cookie:
                    continue
                ua = self.ui.input_text("粘贴同一请求的 User-Agent 整行", "")
                parsed_cookie, parsed_ua = cookies.parse_paste(cookie)
                if parsed_cookie:
                    cookie = parsed_cookie  # 连头名/整段 cURL 粘贴时自动提取
                if parsed_ua and not ua:
                    ua = parsed_ua
                self.cfg.set_wiki_cookie(cookie, ua)
                self.ui.ok(f"已保存（解析出 {len(cookie.split(';'))} 个 cookie"
                           f"{'，UA 已自动提取' if parsed_ua and not ua else ''}）")
            elif idx == 1:
                self.ui.info("正在测试 wiki 抓取...")
                try:
                    result = wikimod.sync_wiki(
                        self.cfg,
                        self.db,
                        interactive=True,
                        progress_cb=lambda msg: self.ui.info(msg),
                        apply_merge=False,
                    )
                except Exception as e:
                    self.ui.error(f"抓取失败: {e}")
                    continue
                for w in result.warnings:
                    self.ui.warn(w)
                self.ui.info(
                    f"读取证据：发起 {result.request_count} 个网络请求，"
                    f"通道={result.channel}，响应 {result.response_bytes} 字节，"
                    f"内容指纹={result.text_hash[:12]}")
                if result.source != "online":
                    self.ui.warn("只读取到缓存，没有完成在线同步")
                elif result.mods:
                    self.ui.ok(f"在线成功：解析到 {len(result.mods)} 个mod")
                else:
                    self.ui.warn("在线抓取到内容但解析不到mod（页面结构可能已变更）")
            elif idx == 2:
                self.cfg.set_wiki_cookie("", "")
                self.ui.ok("已清除")

    def _check_dirs(self) -> bool:
        if not self.cfg.client_mods_dir and not self.cfg.server_mods_dir:
            self.ui.error("客户端/服务端 mods 目录均未设置，请先到菜单10设置")
            return False
        return True


def run(argv=None):
    _configure_redirected_output()
    argv = list(argv or sys.argv[1:])
    data_dir = utils.resolve_data_dir()
    app = CliApp(data_dir)
    if "--history" in argv or "--status" in argv:
        return run_history(app)
    if "--check" in argv:
        return run_check(app)
    if "--update-all" in argv:
        return run_update_all(app)
    if "--packs-check" in argv:
        return run_packs_check(app)
    if "--packs-update" in argv:
        return run_packs_update(app)
    app.main_menu()


def run_packs_check(app) -> int:
    """非交互：检查资源包/光影更新（只已安装项，出错返回非0）。"""
    print("GTNH 资源包与光影更新检查...")
    rc = 0
    for kind in packmod.DIR_NAMES:
        packmod.reconcile_installed(app.cfg, app.packs, kinds=[kind])
        inst = app.packs.installed(kind)
        entries = [e for e in app.packs.by_kind(kind)
                   if e["id"] in inst and not e.get("local")]
        label = packwiki.KIND_LABELS.get(kind, kind)
        if not entries:
            print(f"[{label}] 未记录已安装条目")
            continue
        try:
            plans = packmod.plan_install(app.cfg, app.packs, entries)
        except Exception as e:
            print(f"[{label}] 检查失败: {e}")
            rc = 1
            continue
        for p in plans:
            if p.action == "update":
                print(f"[{label}] 可更新 {p.name}: {p.detail}")
            elif p.action == "error":
                print(f"[{label}] 查询失败 {p.name}: {p.detail}")
                rc = 1
            elif p.action == "manual":
                print(f"[{label}] 需手动 {p.name}: {p.detail}")
            else:
                print(f"[{label}] {p.name}: {p.detail}")
    return rc


def run_history(app) -> int:
    """非交互：输出受管内容状态、本地改动与操作历史。"""
    return app.do_history(interactive=False)


def run_packs_update(app) -> int:
    """非交互：安装/更新全部**已安装**且可自动下载的资源包与光影（有失败项返回非0）。

    与 ``--update-all`` 的 mod 语义一致：只动已安装的条目，绝不把 wiki 全量
    条目当作安装清单（否则刷新一次 wiki 就会把上游所有包全部下载）。
    """
    print("GTNH 资源包与光影安装/更新...")
    n_ok = n_fail = n_manual = 0
    service = getattr(app, "history", None)
    ctx = service.operation("批量更新资源包与光影") if service is not None else contextlib.nullcontext()
    try:
        with ctx as op:
            for kind in packmod.DIR_NAMES:
                label = packwiki.KIND_LABELS.get(kind, kind)
                packmod.reconcile_installed(app.cfg, app.packs, kinds=[kind])
                if packmod.resolve_pack_dir(app.cfg, kind) is None:
                    print(f"[{label}] 未设置 {packmod.DIR_NAMES[kind]} 目录，已跳过"
                          "（请在设置中填写客户端实例目录）")
                    continue
                inst = app.packs.installed(kind)
                entries = [e for e in app.packs.installable(kind) if e["id"] in inst]
                if not entries:
                    print(f"[{label}] 没有已安装条目（首次安装请在交互菜单/GUI 里逐项选择）")
                    continue
                try:
                    plans = packmod.plan_install(app.cfg, app.packs, entries)
                except Exception as e:
                    print(f"[{label}] 查询失败: {e}")
                    n_fail += 1
                    if service is not None:
                        service.event("查询资源包与光影", {"action": "error"},
                                      item_id=kind, side="client")
                    continue
                for p in plans:
                    if p.action in ("install", "update"):
                        entry = app.packs.get(p.pack_id)
                        asset = p.asset or (packmod.pick_asset(
                            packmod.list_assets(app.cfg, entry), entry) if entry else None)
                        if asset is None:
                            n_fail += 1
                            print(f"[{label}] 失败 {p.name}: 无法确定下载资产")
                            if service is not None:
                                service.event("安装资源包与光影", {"action": "error"},
                                              item_id=p.pack_id, side="client")
                            continue
                        before_events = len(op["events"]) if op is not None else 0
                        try:
                            ok, msg = packmod.apply_install(app.cfg, app.packs, entry, asset)
                        except Exception as e:
                            ok, msg = False, f"安装失败: {e}"
                        if service is not None and op is not None and len(op["events"]) == before_events:
                            service.event("安装资源包与光影", (ok, msg),
                                          item_id=p.pack_id, side="client")
                        if ok:
                            n_ok += 1
                            print(f"[{label}] 已安装 {p.name}: {p.detail}")
                        else:
                            n_fail += 1
                            print(f"[{label}] 失败 {p.name}: {msg}")
                    elif p.action == "manual":
                        n_manual += 1
                        print(f"[{label}] 需手动下载 {p.name}: {p.detail}\n"
                              f"          放入：{packmod.folder_hint(app.cfg, kind)}")
                        if service is not None:
                            service.event("更新资源包与光影", {"action": "manual"},
                                          item_id=p.pack_id, side="client")
                    elif p.action == "error":
                        n_fail += 1
                        print(f"[{label}] 查询失败 {p.name}: {p.detail}")
                        if service is not None:
                            service.event("查询资源包与光影", {"action": "error"},
                                          item_id=p.pack_id, side="client")
    except Exception as e:
        print(f"更新失败: {e}")
        return 1
    print(f"完成：安装/更新 {n_ok} 个，需手动 {n_manual} 个，失败 {n_fail} 个")
    return 1 if n_fail else 0


def run_check(app) -> int:
    """非交互：检查更新（供计划任务）。出错时返回非0，任务计划才能感知失败。"""
    print("GTNH mod 检查更新...")
    try:
        results = updater.check_updates(app.cfg, app.db, app.installed, force=True)
    except Exception as e:
        print(f"检查失败: {e}")
        return 1
    app._print_check_results(results)
    n_err = sum(1 for r in results if r[3])
    return 1 if n_err else 0


def run_update_all(app) -> int:
    """非交互：更新全部。有失败项时返回非0。"""
    print("GTNH mod 全部更新...")
    service = getattr(app, "history", None)
    try:
        if service is not None:
            with service.operation("批量更新 MOD") as op:
                before_events = len(op["events"])
                results = updater.update_all(app.cfg, app.db, app.installed)
                if len(op["events"]) == before_events and results:
                    service.event("批量更新 MOD", results)
        else:
            results = updater.update_all(app.cfg, app.db, app.installed)
    except Exception as e:
        print(f"更新失败: {e}")
        return 1
    n_ok = n_fail = 0
    for r in results:
        if r["action"] == "updated":
            n_ok += 1
            print(f"已更新 {SIDE_LABELS[r['side']]} {r['name']}: {r['from']} -> {r['to']}")
        elif r["action"] == "manual":
            print(f"需手动 {SIDE_LABELS[r['side']]} {r['name']}: {r.get('note')}")
        elif r["action"] == "skipped_incompatible":
            print(f"跳过 {SIDE_LABELS[r['side']]} {r['name']}: {r.get('note')}")
        elif r["action"] != "uptodate":
            n_fail += 1
            print(f"失败 {SIDE_LABELS[r['side']]} {r['name']}: {r.get('error')}")
    print(f"完成：成功更新 {n_ok} 个")
    return 1 if n_fail else 0


if __name__ == "__main__":
    run()
