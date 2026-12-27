"""Tkinter GUI 壳。

线程模型：所有网络/文件操作在后台线程执行，经 queue.Queue 把日志与
"刷新"事件推回主线程（root.after 轮询），避免 UI 冻结。Tk 控件只在主线程操作。

已安装页：一个 mod 一行，安装端别分三类（双端/仅客户端/仅服务端）。
"""
import contextlib
import ctypes
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from copy import deepcopy
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

from . import SIDES, SIDE_LABELS, display_version, net, updater, utils, cookies
from . import packs as packmod
from . import packs_wiki as packwiki
from . import wiki as wikimod
from . import theme, wiki_browser
from .mod_icons import ModIconCache, allowed_icon_url
from .packs_gui import PacksGuiMixin
from .config import Config
from .db import ModsDB
from .installed import InstalledDB
from . import history as historymod
from .history_view import HistoryView
from .packs import PacksDB
from .targets import source_confirmation_state

STATUS_CN = {"installed": "已安装", "update_avail": "可更新",
             "update_incompat": "有新版（可能不兼容）",
             "query_failed": "查询失败", "manual": "需手动处理",
             "unknown_version": "无法比较版本", "local_newer": "本地版本较新",
             "no_source": "未绑定下载源", "disabled": "已禁用"}
INSTALL_SIDE_CN = {"both": "双端", "client": "仅客户端", "server": "仅服务端"}
FONT = ("Microsoft YaHei UI", 9)


def _has_grab(root):
    """Tcl 创建的下拉框弹层没有 Python 控件对象，但仍持有输入抓取。"""
    try:
        return root.grab_current() is not None
    except (KeyError, tk.TclError):
        return True


def side_state_text(st) -> str:
    """某端别的安装状态简述：v1.0.0 ✓ / v1.0.0 ✗禁用 / v1.0.0 ↑可更新 / —。"""
    if st is None:
        return "—"
    if not st["enabled"]:
        return f"{utils.vlabel(st['version'])} ✗禁用"
    if st["status"] == "update_avail":
        return f"{utils.vlabel(st['version'])} ↑可更新"
    return f"{utils.vlabel(st['version'])} ✓"


class GuiApp(PacksGuiMixin):
    def __init__(self, data_dir: Path):
        self.cfg = Config(data_dir)
        self.db = ModsDB(data_dir / "mods_db.json")
        self.installed = InstalledDB(data_dir / "installed.json")
        self.packs = PacksDB(data_dir / "packs_db.json")
        # 启动维护：校正已安装记录、清理积压备份、清扫孤儿临时文件
        updater.startup_maintenance(self.cfg, self.db, self.installed)
        self.history = historymod.attach(self.cfg, self.db, self.installed, self.packs)
        self.queue: queue.Queue = queue.Queue()
        self.busy = False
        self._active_jobs = 0
        self._closing = False
        self._release_dates_cancel = threading.Event()

        if os.name == "nt":
            # 源码运行时任务栏不再归到 python.exe 的图标下
            try:
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GTNH.ExtraModManager")
            except (AttributeError, OSError):
                pass
        self.root = tk.Tk()
        self.root.title(f"GTNH 额外MOD管理工具 {utils.vlabel(display_version())}")
        self._set_app_icon()
        self.theme = theme.ThemeManager(self.root, FONT, self.cfg.data.get("theme", "system"))
        self.theme.on_change(self._on_theme_changed)
        self.root.geometry(self._clamp_geometry(
            self.cfg.data.get("window_geometry") or "1120x720"))
        self.root.minsize(640, 480)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.report_callback_exception = self._report_cb_exc
        self.mod_icons = ModIconCache(self.root, self.cfg,
                                      lambda key, data: self.queue.put(('mod_icon', key, data)))
        self._icon_targets = {}
        self._merged_cache = None      # build_merged_registry 结果缓存（一次刷新内复用）
        self._checked_updates = None   # 本次检查的资产与安装状态；更新按钮只消费它
        self._new_ids: set = set()     # 本次刷新wiki新增的mod（查看详情后清除高亮）
        self._pack_updates: dict = {}  # (kind, pack_id) → 可更新到的版本（检查更新后填充）
        self._wiki_view = None
        self._wiki_auto_sync = False
        self._build_ui()
        self.root.bind('<Destroy>', lambda e: (self._close_wiki_view(), self._close_pack_view(), self.mod_icons.close())
                       if e.widget is self.root else None, add='+')
        self._sync_update_button()
        self.root.after(100, self._poll_queue)
        # 启动时刷新全部页签（否则自定义源/未受管页首次是空的）
        self.refresh_installed()
        self.refresh_addable()
        self.refresh_unmanaged()
        self.refresh_custom()
        self.refresh_packs()
        # 切换页签时自动刷新对应页
        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        # 全局快捷键：Ctrl+F 聚焦搜索、F5 刷新当前页
        self.root.bind_all("<Control-f>", lambda e: self._focus_search())
        self.root.bind_all("<Control-F>", lambda e: self._focus_search())
        self.root.bind_all("<F5>", lambda e: self._refresh_current_tab())
        # 树全选（Ctrl+A）
        for t in (self.inst_tree, self.add_tree, self.um_tree, self.cust_tree, self.pack_tree,
                  self.pack_inst_tree, self.pack_um_tree, self.pack_custom_tree):
            t.bind("<Control-a>", lambda _e, tree=t: tree.selection_set(tree.get_children("")))
        # 键盘导航：回车=详情，Delete=删除（有确认框兜底）
        self.inst_tree.bind("<Return>", lambda _e: self._open_inst_detail_selection())
        self.inst_tree.bind("<KP_Enter>", lambda _e: self._open_inst_detail_selection())
        self.add_tree.bind("<Return>", lambda _e: self.show_addable_detail())
        self.add_tree.bind("<KP_Enter>", lambda _e: self.show_addable_detail())
        self.inst_tree.bind("<Delete>", lambda _e: self.delete_selected())

    def _on_theme_changed(self, name):
        """主题切换后同步内嵌 Wiki 网页的配色偏好。"""
        for view in (self._wiki_view, getattr(self, "_pack_view", None)):
            if view:
                view.set_color_scheme(name == "dark")

    def change_theme(self, mode):
        self.cfg.data["theme"] = mode
        self.cfg.save()
        self.theme.set_mode(mode)

    def _set_app_icon(self):
        """窗口与任务栏图标；文件缺失时保留 Tk 默认图标，不影响启动。"""
        try:
            self._app_icon = tk.PhotoImage(file=str(Path(__file__).resolve().parent / "assets" / "icon.png"))
            self.root.iconphoto(True, self._app_icon)  # True：之后的对话框一并使用
        except tk.TclError:
            pass

    def _clamp_geometry(self, geo):
        """恢复记忆的窗口位置时 clamp 到当前屏幕内（换小屏后窗口跑到屏外）。"""
        import re
        m = re.match(r"(\d+)x(\d+)(?:([+-]\d+)([+-]\d+))?", geo or "")
        if not m:
            return geo
        w, h = int(m.group(1)), int(m.group(2))
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = min(w, sw), min(h, sh)
        x = y = None
        if m.group(3) is not None:
            x = min(max(int(m.group(3)), 0), max(0, sw - 200))
            y = min(max(int(m.group(4)), 0), max(0, sh - 200))
        return f"{w}x{h}" + (f"{x:+d}{y:+d}" if x is not None else "")

    def _on_close(self):
        """退出前取消挂起的防抖定时器（避免对已销毁控件的回调）并记忆窗口状态。"""
        if self.busy or getattr(self, '_active_jobs', 0):
            messagebox.showinfo("任务尚未完成", "后台任务仍在执行，请等任务完成或关闭当前操作对话框后退出。")
            return
        self._closing = True
        self._release_dates_cancel.set()
        for attr in ("_inst_search_after", "_add_search_after", "_um_search_after",
                     "_pack_search_after"):
            if getattr(self, attr, None):
                self.root.after_cancel(getattr(self, attr))
        try:
            trees = [self.inst_tree, self.add_tree, self.um_tree, self.cust_tree, self.pack_tree,
                     self.pack_inst_tree, self.pack_um_tree, self.pack_custom_tree]
            if getattr(self, "history_view", None) is not None:
                trees.append(self.history_view.tree)
            for t in trees:
                self._persist_view(t)
            self.cfg.data["window_geometry"] = self.root.geometry()
            self.cfg.save()
        except OSError:
            pass
        view = self._wiki_view
        pack_view = self._pack_view
        self._close_wiki_view()
        self._close_pack_view()
        if view:
            view.wait_closed(timeout=5)
        if pack_view:
            pack_view.wait_closed(timeout=5)
        self.mod_icons.close()
        self.root.destroy()

    def _report_cb_exc(self, exc, val, tb):
        """Tk 回调异常落盘（pyw 无控制台，否则无声丢失）+ 写日志区。"""
        import traceback
        try:
            err_file = self.cfg.data_dir / "logs" / "gui_error.log"
            err_file.parent.mkdir(parents=True, exist_ok=True)
            with open(err_file, "a", encoding="utf-8") as f:
                f.write(f"[{utils.now_str()}] Tk回调异常\n{traceback.format_exc()}\n")
        except OSError:
            pass
        self._log(f"[错误] 界面回调异常: {val}")

    def _focus_search(self):
        """Ctrl+F：聚焦当前页的搜索框。"""
        for attr in ("inst_search_entry", "add_search_entry", "um_search_entry",
                     "pack_search_entry"):
            e = getattr(self, attr, None)
            if e is not None and e.winfo_ismapped():
                e.focus_set()
                return
        self.nb.select(0)
        self.inst_search_entry.focus_set()

    def _refresh_current_tab(self):
        if self.busy:
            return  # 后台任务进行中，避免并发扫描/重绘
        self._merged_cache = None
        (self.refresh_installed, self.refresh_addable,
         self.refresh_unmanaged, self.refresh_custom,
         self.refresh_packs, lambda: None, self.history_view.refresh)[self.nb.index("current")]()

    # ---------- UI 构建 ----------
    def _build_ui(self):
        # 先设好主题与选项数据库，之后新建的经典控件直接取当前配色
        self.theme.apply(force=True)

        # 上下可拖拽分栏：主界面 + 底部日志区（经典 PanedWindow，分割条明显可抓）
        main_pane = tk.PanedWindow(self.root, orient="vertical",
                                   sashwidth=8, showhandle=True)
        main_pane.pack(fill="both", expand=True)
        self.nb = ttk.Notebook(main_pane)
        main_pane.add(self.nb, stretch="always", minsize=300)

        tab1 = ttk.Frame(self.nb)
        self.nb.add(tab1, text="已安装MOD")
        self._build_installed_tab(tab1)
        tab2 = ttk.Frame(self.nb)
        self.nb.add(tab2, text="可添加MOD")
        self._build_addable_tab(tab2)
        tab3 = ttk.Frame(self.nb)
        self.nb.add(tab3, text="未受管MOD")
        self._build_unmanaged_tab(tab3)
        tab4 = ttk.Frame(self.nb)
        self.nb.add(tab4, text="自定义源")
        self._build_custom_tab(tab4)
        tab5 = ttk.Frame(self.nb)
        self.nb.add(tab5, text="资源包与光影")
        self._build_packs_tab(tab5)
        tab6 = ttk.Frame(self.nb)
        self.nb.add(tab6, text="设置")
        self._build_settings_tab(tab6)
        tab7 = ttk.Frame(self.nb)
        self.nb.add(tab7, text="版本历史")
        self.history_view = HistoryView(self, tab7)

        bottom = ttk.Frame(main_pane)
        main_pane.add(bottom, stretch="never", minsize=56)
        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(fill="x", side="top", padx=6, pady=(4, 0))
        log_bar = ttk.Frame(bottom)
        log_bar.pack(fill="x", padx=6)
        ttk.Label(log_bar, text="操作日志:").pack(side="left")
        ttk.Button(log_bar, text="清空", command=self.clear_log).pack(side="left", padx=4)
        ttk.Button(log_bar, text="打开日志文件", command=self._open_log_file).pack(side="left", padx=2)
        # 日志区可折叠：浏览列表时收起省空间，状态存入配置
        self.log_expanded = bool(self.cfg.data.get("log_expanded", True))
        self.log_toggle_btn = ttk.Button(log_bar, text="收起日志 ▴",
                                         command=self._toggle_log)
        self.log_toggle_btn.pack(side="right")
        log_frame = ttk.Frame(bottom)
        self.log = tk.Text(log_frame, height=8, font=("Consolas", 9),
                           state="disabled", wrap="word")
        self.log.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(self.log, log_frame)
        self.log_frame = log_frame
        self.status_var = tk.StringVar(value="就绪")
        self.status_label = ttk.Label(bottom, textvariable=self.status_var, font=FONT,
                                      anchor="w")
        self.status_label.pack(fill="x", padx=8, pady=(2, 4))  # 先占位
        self._apply_log_layout()  # log_frame 用 before=status_label 插到状态栏之前
        if not self.cfg.client_mods_dir and not self.cfg.server_mods_dir:
            self._log("就绪。首次使用请先到「设置」配置两端 mods 目录；"
                      "mod 数据请点「可添加MOD」页的刷新按钮获取。")
        else:
            self._log("就绪。")

    def _toggle_log(self):
        self.log_expanded = not self.log_expanded
        self.cfg.data["log_expanded"] = self.log_expanded
        self.cfg.save()
        self._apply_log_layout()

    def _apply_log_layout(self):
        # 展开时固定在状态栏之前（pack_forget 后重新 pack 会追加到队尾，
        # 不指定位置状态栏会被顶到日志上方）
        if self.log_expanded:
            self.log_frame.pack(fill="both", expand=True, padx=6,
                                before=self.status_label)
            self.log_toggle_btn.configure(text="收起日志 ▴")
        else:
            self.log_frame.pack_forget()
            self.log_toggle_btn.configure(text="展开日志 ▾")

    def _set_status(self, msg):
        """写状态栏；后台任务进行时让位给进度文案。"""
        if not self.busy:
            self.status_var.set(msg)

    def _attach_scrollbar(self, widget, parent):
        """给已 pack 的列表加滚动条。滚动条先占位再放列表：pack 空间不足时
        最后放入的控件会被挤掉，窄窗口下滚动条就消失了。树表另加横向滚动条，
        并按资源管理器的方式管理列宽（见 _init_columns）。"""
        info = widget.pack_info()
        widget.pack_forget()
        sb = ttk.Scrollbar(parent, orient="vertical", command=widget.yview)
        sb.pack(side="right", fill="y")
        widget.configure(yscrollcommand=sb.set)
        if isinstance(widget, ttk.Treeview):
            hsb = ttk.Scrollbar(parent, orient="horizontal", command=widget.xview)
            hsb.pack(side="bottom", fill="x")
            widget.configure(xscrollcommand=hsb.set)
            self._init_columns(widget)
            # 对话框里的列表随后同步填好行，回到事件循环时按内容定一次宽
            self.root.after_idle(lambda: widget.winfo_exists() and self._fit_columns(widget))
        info.pop("in", None)
        widget.pack(**info)
        return sb

    def _wrap_bar(self, bar):
        """工具栏放不下时换行：按 pack 顺序把控件排成多行，左侧控件靠左、右侧控件靠右。"""
        items = []
        for w in bar.pack_slaves():
            info = w.pack_info()
            items.append((w, info.get("side", "top"), info))
        if not items:
            return
        left = [it for it in items if it[1] != "right"]
        right = [it for it in items if it[1] == "right"][::-1]  # 右侧控件按显示顺序
        visual = left + right
        rows, state = [], {"layout": None}

        def needed(item):
            w, _side, info = item
            pad = info.get("padx", 0)
            pad = sum(int(p) for p in pad) if isinstance(pad, (tuple, list)) else int(pad) * 2
            return w.winfo_reqwidth() + pad

        def layout(width):
            groups, current, used = [], [], 0
            for item in visual:
                need = needed(item)
                if current and used + need > width:
                    groups.append(current)
                    current, used = [], 0
                current.append(item)
                used += need
            groups.append(current)
            key = tuple(tuple(id(it[0]) for it in g) for g in groups)
            if key == state["layout"]:
                return
            state["layout"] = key
            while len(rows) < len(groups):
                row = ttk.Frame(bar)
                rows.append(row)
            for item in visual:
                item[0].pack_forget()
            for row in rows:
                row.pack_forget()
            for row, group in zip(rows, groups):
                row.pack(fill="x")
                for w, side, info in [it for it in group if it[1] != "right"] + \
                        [it for it in group if it[1] == "right"][::-1]:
                    opts = {k: v for k, v in info.items() if k not in ("in", "side")}
                    w.pack(in_=row, side="right" if side == "right" else "left", **opts)
                    w.lift(row)

        bar.bind("<Configure>", lambda e: layout(max(e.width, 1)), add="+")
        layout(max(bar.winfo_width(), 1) if bar.winfo_ismapped() else 10 ** 6)

    @staticmethod
    def _auto_wraplength(label, margin=16):
        """说明文字随窗口宽度换行，而不是按固定像素截在窗外。"""
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(e.width - margin, 200)),
                   add="+")

    def _enable_mod_icons(self, tree):
        tree.configure(show='tree headings', style='ModIcon.Treeview')
        tree.column('#0', width=28, minwidth=28, stretch=False, anchor='center')
        tree.heading('#0', text='')

    def _clear_mod_icon_targets(self, tree):
        self._icon_targets = {target: key for target, key in self._icon_targets.items()
                              if target[0] is not tree}

    def _mod_icon_jars(self, entry):
        if not entry:
            return ()
        installed = next((m for m in self._merged_registry() if m['mod_id'] == entry['id']), {})
        return [folder / state['file_name'] for side, state in installed.get('sides', {}).items()
                if (folder := self.cfg.mods_dir(side)) and state.get('file_name')]

    def _set_mod_icon(self, tree, iid, entry, jars=None):
        key, image = self.mod_icons.request(entry, self._mod_icon_jars(entry) if jars is None else jars)
        self._icon_targets[tree, iid] = key
        tree.item(iid, image=image)

    def _on_mod_icon(self, key, data):
        self.mod_icons.receive(key, data)
        image = self.mod_icons.images.get(key, self.mod_icons.fallback)
        for (tree, iid), current in list(self._icon_targets.items()):
            if current == key:
                try:
                    if tree.winfo_exists() and tree.exists(iid):
                        tree.item(iid, image=image)
                except tk.TclError:
                    pass

    def _refresh_mod_icons(self):
        for tree, rows in ((self.inst_tree, self.inst_rows), (self.add_tree, self.add_rows)):
            for iid in rows:
                self._set_mod_icon(tree, iid, self.db.get(iid))
        for entry in self.cust_rows:
            self._set_mod_icon(self.cust_tree, entry['id'], entry)
        self._refresh_pack_icons()

    def _apply_wiki_icons(self, icons):
        if self.busy:
            self._pending_wiki_icons = icons
            return
        changed = False
        entries = {e['id']: e for e in self.db.wiki_mods()}
        for icon in icons:
            entry, url = entries.get(icon.get('id')), icon.get('url', '')
            if entry is not None and allowed_icon_url(url, self.cfg.wiki_url) and entry.get('icon_url') != url:
                entry['icon_url'] = url
                changed = True
        if changed:
            self.db.save()
            self._refresh_mod_icons()

    # ---- 视图持久化（排序/列宽，存 config.tree_views） ----
    def _view_cfg(self):
        return self.cfg.data.setdefault("tree_views", {})

    def _persist_view(self, tree):
        key = getattr(tree, "_view_key", None)
        if not key:
            return
        try:
            # 只记住用户亲手拖过的列；其余列每次按内容自动定宽
            widths = {c: tree.column(c, "width") for c in getattr(tree, "_manual_cols", ())
                      if c in tree["columns"]}
        except tk.TclError:
            return
        self._view_cfg()[key] = {
            "sort_col": getattr(tree, "_sort_col", "") or "",
            "sort_rev": bool(getattr(tree, "_sort_rev", False)),
            "widths": widths,
            "manual": sorted(widths),
        }

    def _restore_view(self, tree):
        key = getattr(tree, "_view_key", None)
        if not key:
            return
        vs = self._view_cfg().get(key) or {}
        if vs.get("sort_col"):
            tree._sort_col = vs["sort_col"]
            tree._sort_rev = bool(vs.get("sort_rev"))
        self._init_columns(tree)
        # 旧版本保存的是伸缩后的宽度（没有 manual 字段），不是用户的选择，不再沿用
        manual = set(vs.get("manual") or ())
        for c, w in (vs.get("widths") or {}).items():
            if c in manual and c in tree["columns"]:
                try:
                    tree.column(c, width=int(w))
                    tree._manual_cols.add(c)
                except (tk.TclError, ValueError):
                    pass

    # ---- 列宽：参照资源管理器「详细信息」视图 ----
    # 所有列都不伸缩：列宽之和小于窗口时右侧留空，超出时横向滚动，任何一列（含最后一列）
    # 都能自由拖宽拖窄。列宽按内容自动定，拖过的列固定并记住；双击分隔线或右键表头适配内容，
    # 被截断的单元格悬停显示全文。
    AUTO_COL_MAX = 560   # 自动定宽的上限，更长的内容悬停看全文，或双击分隔线展开
    FIT_COL_MAX = 2000   # 手动适配（双击分隔线、右键表头）的上限
    COL_PAD = 18         # 单元格左右内边距与排序余量
    TIP_DELAY = 500      # 悬停多久后显示全文（毫秒）

    def _init_columns(self, tree):
        tree._manual_cols = set()
        tree._auto_widths = {}
        for col in tree["columns"]:
            tree.column(col, stretch=False, minwidth=30)
        tag = "ColumnFit"
        if tag not in tree.bindtags():
            tree.bindtags((tag,) + tree.bindtags())
            tree.bind_class(tag, "<ButtonPress-1>", self._on_column_press)
            tree.bind_class(tag, "<ButtonRelease-1>", self._on_column_release)
            tree.bind_class(tag, "<Double-Button-1>", self._on_separator_double)
            tree.bind_class(tag, "<Button-3>", self._on_heading_menu)
            tree.bind_class(tag, "<Motion>", self._on_tree_motion)
            for seq in ("<Leave>", "<MouseWheel>", "<Shift-MouseWheel>", "<KeyPress>"):
                tree.bind_class(tag, seq, lambda e: self._hide_tree_tip(e.widget))

    def _tree_fonts(self, tree):
        style = ttk.Style(tree)
        name = tree.cget("style") or "Treeview"

        def resolve(spec, fallback):
            spec = spec or fallback
            try:
                return tkfont.Font(root=tree, name=spec, exists=True)
            except tk.TclError:  # 样式给的是字体描述而不是命名字体
                return tkfont.Font(root=tree, font=spec)

        cell = resolve(style.lookup(name, "font") or style.lookup("Treeview", "font"), "TkDefaultFont")
        head = resolve(style.lookup("Treeview.Heading", "font"), "TkHeadingFont")
        return cell, head

    def _content_width(self, tree, col, cell_font, head_font):
        """标题与该列各行文字中最宽者的像素宽度（含内边距）。"""
        values = {str(tree.set(iid, col)) for iid in tree.get_children("")}

        def rough(text):  # 先按字符粗估，只精确测量最长的几十个
            return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)
        longest = sorted(values, key=rough, reverse=True)[:40]
        cells = max((cell_font.measure(v[:300]) for v in longest), default=0)
        return max(cells, head_font.measure(tree.heading(col, "text"))) + self.COL_PAD

    def _fit_columns(self, tree):
        """列表重新填充后按内容调整没拖过的列。只增不减：搜索过滤时列宽不来回跳。"""
        if not hasattr(tree, "_manual_cols"):
            return
        try:
            cell_font, head_font = self._tree_fonts(tree)
            for col in tree["columns"]:
                if col in tree._manual_cols:
                    continue
                need = self._content_width(tree, col, cell_font, head_font)
                width = max(min(need, self.AUTO_COL_MAX), tree._auto_widths.get(col, 0))
                tree._auto_widths[col] = width
                tree.column(col, width=width)
        except tk.TclError:
            pass

    def _fit_column(self, tree, col):
        """把一列调到正好放下全部内容，并记为用户选定的宽度。"""
        cell_font, head_font = self._tree_fonts(tree)
        tree.column(col, width=min(self._content_width(tree, col, cell_font, head_font),
                                   self.FIT_COL_MAX))
        tree._manual_cols.add(col)
        self._persist_view(tree)

    def _fit_all_columns(self, tree):
        """「调整所有列宽以适合」：放弃拖过的宽度，各列按当前内容重新定宽（可以变窄）。"""
        tree._manual_cols.clear()
        tree._auto_widths.clear()
        self._fit_columns(tree)
        self._persist_view(tree)

    def _separator_column(self, tree, x):
        """x 处分隔线左侧的列（像素坐标含横向滚动偏移）；不在分隔线上返回 None。"""
        order = list(tree["displaycolumns"])
        if not order or order[0] == "#all":
            order = list(tree["columns"])
        if "tree" in str(tree.cget("show")):
            order = ["#0"] + order
        widths = [int(tree.column(c, "width")) for c in order]
        total = sum(widths)
        offset = (tree.xview()[0] if total else 0) * total
        edge, best = 0, (None, 7)
        for col, width in zip(order, widths):
            edge += width
            gap = abs(edge - offset - x)
            if gap < best[1]:
                best = (col, gap)
        return None if best[0] in (None, "#0") else best[0]

    def _on_column_press(self, event):
        tree = event.widget
        self._hide_tree_tip(tree)
        tree._col_drag = None
        if tree.identify_region(event.x, event.y) == "separator":
            tree._col_drag = {c: tree.column(c, "width") for c in tree["columns"]}

    def _on_column_release(self, event):
        tree = event.widget
        before = getattr(tree, "_col_drag", None)
        tree._col_drag = None
        if not before:
            return
        changed = [c for c, width in before.items() if tree.column(c, "width") != width]
        if changed:
            tree._manual_cols.update(changed)  # 用户拖过的列不再自动改宽
            self._persist_view(tree)

    def _on_separator_double(self, event):
        tree = event.widget
        if tree.identify_region(event.x, event.y) != "separator":
            return None
        col = self._separator_column(tree, event.x)
        if col:
            self._fit_column(tree, col)
        return "break"  # 不触发行双击（打开详情等）与 Tk 自带的拖动

    def _on_heading_menu(self, event):
        """右键表头：调整该列 / 所有列宽以适合。右键行仍走各列表自己的菜单。"""
        tree = event.widget
        self._hide_tree_tip(tree)
        region = tree.identify_region(event.x, event.y)
        if region not in ("heading", "separator"):
            return None
        if region == "separator":
            col = self._separator_column(tree, event.x)
        else:
            col = tree.identify_column(event.x)
            col = None if col in ("", "#0") else tree.column(col, "id")
        menu = tk.Menu(self.root, tearoff=0)
        if col:
            menu.add_command(label=f"调整「{tree.heading(col, 'text')}」列宽以适合",
                             command=lambda: self._fit_column(tree, col))
        menu.add_command(label="调整所有列宽以适合", command=lambda: self._fit_all_columns(tree))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    # ---- 悬停显示被截断的单元格全文 ----
    def _on_tree_motion(self, event):
        tree = event.widget
        key = None
        if tree.identify_region(event.x, event.y) == "cell":
            iid, col = tree.identify_row(event.y), tree.identify_column(event.x)
            if iid and col not in ("", "#0"):
                key = (iid, tree.column(col, "id"))
        if key == getattr(tree, "_tip_key", None):
            return
        self._hide_tree_tip(tree)
        tree._tip_key = key
        if key:
            tree._tip_job = tree.after(self.TIP_DELAY, lambda: self._show_tree_tip(tree, key))

    def _hide_tree_tip(self, tree):
        job, tip = getattr(tree, "_tip_job", None), getattr(tree, "_tip", None)
        tree._tip_job = tree._tip = tree._tip_key = None
        try:
            if job:
                tree.after_cancel(job)
            if tip is not None:
                tip.destroy()
        except tk.TclError:
            pass

    def _clipped_cell_text(self, tree, iid, col):
        """单元格文字超出可见宽度（列太窄，或被横向滚动挡住一部分）时返回全文，否则 None。"""
        text = str(tree.set(iid, col))
        box = tree.bbox(iid, col)
        if not text or not box:
            return None
        x, _y, width, _h = box
        visible = min(x + width, tree.winfo_width()) - max(x, 0)
        cell_font, _head = self._tree_fonts(tree)
        return text if cell_font.measure(text) + 8 > visible else None

    def _show_tree_tip(self, tree, key):
        tree._tip_job = None
        try:
            if not tree.winfo_exists() or not tree.exists(key[0]):
                return
            text = self._clipped_cell_text(tree, *key)
            if not text:
                return
            tip = tk.Toplevel(tree, background=self.theme.color("border"))
            tip.wm_overrideredirect(True)
            tip.wm_attributes("-topmost", True)
            tk.Label(tip, text=text, justify="left", wraplength=640, font=self._tree_fonts(tree)[0],
                     background=self.theme.color("surface"), foreground=self.theme.color("fg"),
                     padx=6, pady=3).pack(padx=1, pady=1)
            tip.update_idletasks()
            px, py = tree.winfo_pointerxy()
            x = max(0, min(px + 12, tip.winfo_screenwidth() - tip.winfo_reqwidth()))
            y = py + 20
            if y + tip.winfo_reqheight() > tip.winfo_screenheight():
                y = py - 8 - tip.winfo_reqheight()
            tip.wm_geometry(f"+{x}+{y}")
            tree._tip = tip
        except tk.TclError:
            pass

    # ---- 表头点击排序（通用，所有列表） ----
    def _make_sortable(self, tree, desc_first_cols=()):
        # 排序选择持久化
        key = getattr(tree, "_view_key", None)
        if key:
            self._view_cfg().setdefault(key, {})
        """表头点击按该列排序；再次点击反向。desc_first_cols 里的列首次点击为降序。"""

        def handler(col):
            if getattr(tree, "_sort_col", None) == col:
                reverse = not getattr(tree, "_sort_rev", False)
            else:
                reverse = col in desc_first_cols
            tree._sort_col, tree._sort_rev = col, reverse
            self._sort_tree(tree, col, reverse)
            self._persist_view(tree)

        for col in tree["columns"]:
            tree.heading(col, command=lambda c=col: handler(c))

    def _sort_tree(self, tree, col, reverse):
        """按列排序。无值（—/空）的行无论升降序都排在最后。"""
        def key(iid):
            v = tree.set(iid, col)
            try:
                return (0, float(v))
            except ValueError:
                if v in ("", "—", "?"):
                    return (2, "")
                return (1, v.lower())
        iids = list(tree.get_children(""))
        has = [i for i in iids if key(i)[0] != 2]
        empty = [i for i in iids if key(i)[0] == 2]
        has.sort(key=key, reverse=reverse)
        for i, iid in enumerate(has + empty):
            tree.move(iid, "", i)

    def _after_tree_fill(self, tree):
        """列表重新填充后：恢复排序，按新内容调整列宽。"""
        if hasattr(tree, "_sort_col"):
            self._sort_tree(tree, tree._sort_col, tree._sort_rev)
        self._fit_columns(tree)

    def _popup(self, tree, build, event):
        """右键菜单：自动选中目标行后弹出；busy 期间不弹（防并发操作）。"""
        if self.busy:
            return
        iid = tree.identify_row(event.y)
        if iid and iid not in tree.selection():
            tree.selection_set(iid)
        menu = tk.Menu(self.root, tearoff=0)
        build(menu, iid)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _dialog(self, title, size="600x400", *, modal=True):
        """统一对话框：Esc 关闭、跟随主窗；modal=False 时不抢占主窗口输入。"""
        top = tk.Toplevel(self.root)
        try:
            previous_grab = self.root.grab_current()
        except (KeyError, tk.TclError):
            previous_grab = None  # Tcl 内部的下拉框弹层不参与父对话框恢复。
        def restore_grab(event):
            if event.widget is top and previous_grab is not None:
                try:
                    if previous_grab.winfo_exists():
                        previous_grab.grab_set()
                        previous_grab.focus_set()
                except tk.TclError:
                    pass
        top.bind('<Destroy>', restore_grab, add='+')
        top.bind("<Escape>", lambda _e: top.destroy())
        top.title(title)
        top.geometry(size)
        top.transient(self.root)
        top.protocol("WM_DELETE_WINDOW", top.destroy)
        try:
            # 不用 wait_visibility：主窗最小化时它会无限等（表现为"卡住"）
            top.deiconify()
            top.lift()
            top.focus_force()
            if modal:
                top.grab_set()
        except tk.TclError:
            pass
        return top

    def _reveal(self, path):
        """在资源管理器中定位文件。"""
        path = Path(path).resolve()
        if not path.exists():
            messagebox.showinfo("文件不存在", f"文件已被移动或清理，请刷新备份列表。\n{path.name}")
            return
        try:
            if path.is_dir():
                os.startfile(str(path))
            else:
                subprocess.Popen(["explorer.exe", f"/select,{path}"])
        except OSError as e:
            messagebox.showerror("错误", f"打开资源管理器失败: {e}")

    def reveal_mod(self, m, side):
        """在资源管理器中定位某 mod 在指定端别的文件。"""
        f = updater.find_installed_file(self.cfg, self.db, side, m["mod_id"])
        if f:
            self._reveal(f.path)
        else:
            messagebox.showinfo("提示", f"{SIDE_LABELS[side]}未找到该mod的文件")

    def _build_installed_tab(self, tab):
        bar = ttk.Frame(tab)
        bar.pack(fill="x", padx=6, pady=4)
        self.side_filter = tk.StringVar(value="all")
        for val, label in (("all", "全部"), ("client", "仅客户端"),
                           ("server", "仅服务端"), ("both", "双端")):
            ttk.Radiobutton(bar, text=label, value=val, variable=self.side_filter,
                            command=self.refresh_installed).pack(side="left")
        ttk.Label(bar, text="搜索:").pack(side="left", padx=(12, 2))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *a: self._debounce_inst_search())
        self.inst_search_entry = ttk.Entry(bar, textvariable=self.search_var, width=18)
        self.inst_search_entry.pack(side="left")
        self.only_update = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="仅可更新", variable=self.only_update,
                        command=self.refresh_installed).pack(side="left", padx=(6, 0))
        # 全局操作按钮放顶部（与过滤器同一行，列表下方不再重复）
        self.btn_dirs = ttk.Menubutton(bar, text="打开mods目录 ▾")
        dir_menu = tk.Menu(self.btn_dirs, tearoff=0)
        has_dir = False
        for s in SIDES:
            d = self.cfg.mods_dir(s)
            if d and d.is_dir():
                dir_menu.add_command(label=SIDE_LABELS[s],
                                     command=lambda d=d: subprocess.Popen(["explorer", str(d)]))
                has_dir = True
        if not has_dir:
            dir_menu.add_command(label="（未设置目录）", state="disabled")
        dir_menu.add_separator()
        dir_menu.add_command(label="备份管理（全部）…", command=self._backup_overview_dialog)
        self.btn_dirs["menu"] = dir_menu
        self.btn_dirs.pack(side="right", padx=(4, 0))
        self.btn_update_all = ttk.Button(bar, text="全部更新", command=self.update_all)
        self.btn_update_all.pack(side="right", padx=4)
        self.btn_update = ttk.Button(bar, text="更新选中", command=self.update_selected)
        self.btn_update.pack(side="right", padx=4)
        self.btn_check = ttk.Button(bar, text="检查更新", command=self.check_updates)
        self.btn_check.pack(side="right", padx=4)
        ttk.Button(bar, text="刷新", command=self.refresh_installed).pack(side="right", padx=4)
        self._wrap_bar(bar)

        # 新手引导（两端目录都未配置时显示，完成后自动隐藏）
        self.guide = ttk.LabelFrame(tab, text="三步上手")
        gf = ttk.Frame(self.guide)
        gf.pack(fill="x", padx=8, pady=4)
        ttk.Label(gf, text="① 到「设置」页配置客户端/服务端 mods 目录   →   "
                           "② 回到「可添加MOD」页点「刷新Wiki数据」获取可安装列表   →   "
                           "③ 勾选想装的 mod 批量安装",
                  font=FONT).pack(side="left")
        ttk.Button(gf, text="去设置页", command=lambda: self.nb.select(5)).pack(side="right")
        self.guide.pack(fill="x", padx=6, pady=(0, 4))
        self.guide.pack_forget()  # 默认隐藏，两端目录均未配置时显示

        cols = ("name", "side", "version", "inst_time", "latest", "status")
        heads = ("名称", "安装端别", "已装版本（✗=该端已禁用）", "本地更新时间", "最新版本", "状态")
        widths = (300, 80, 190, 105, 120, 90)
        tree_frame = ttk.Frame(tab)
        tree_frame.pack(fill="both", expand=True, padx=6)
        self.inst_tree_frame = tree_frame  # guide 卡片 pack(before=) 用
        self.inst_tree = ttk.Treeview(tree_frame, columns=cols, show="headings",
                                      selectmode="extended")
        self._enable_mod_icons(self.inst_tree)
        for c, h, w in zip(cols, heads, widths):
            self.inst_tree.heading(c, text=h)
            self.inst_tree.column(c, width=w, anchor="w")
        self.theme.register_tree(self.inst_tree, {
            "upd": {"background": "ok_bg", "foreground": "ok_fg"},
            "incompat": {"background": "warn_bg"},
            "locked": {"background": "locked_bg", "foreground": "locked_fg"},
            "dis": {"foreground": "disabled"},
            "odd": {"background": "odd"},
        })
        self.inst_tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(self.inst_tree, tree_frame)
        self.inst_tree._view_key = "installed"
        self._make_sortable(self.inst_tree, desc_first_cols=("latest", "inst_time"))
        self._restore_view(self.inst_tree)
        self.inst_tree.bind("<Double-1>", self._on_inst_double)
        self.inst_tree.bind("<Button-3>", lambda e: self._popup(self.inst_tree, self._inst_menu, e))
        self.busy_buttons = (self.btn_check, self.btn_update, self.btn_update_all,
                             self.btn_dirs)

    def _build_addable_tab(self, tab):
        navigation = ttk.Frame(tab)
        navigation.pack(fill='x', padx=6, pady=4)
        self.add_view_mode = tk.StringVar(value='wiki')
        for value, text in (('wiki', 'Wiki 原网页'), ('offline', '离线目录')):
            ttk.Radiobutton(navigation, text=text, value=value, variable=self.add_view_mode,
                            command=self._show_addable_view).pack(side='left', padx=(0, 8))
        for text, action in (('后退', 'back'), ('返回可添加MOD', 'home'), ('刷新网页', 'reload')):
            ttk.Button(navigation, text=text,
                       command=lambda a=action: self._navigate_wiki(a)).pack(side='left', padx=2)
        ttk.Button(navigation, text='在浏览器打开',
                   command=lambda: webbrowser.open(wikimod._referer(self.cfg))).pack(side='left', padx=2)
        self.btn_refresh_wiki = ttk.Button(navigation, text='同步管理目录', command=self.refresh_wiki)
        self.btn_refresh_wiki.pack(side='right')
        self._wrap_bar(navigation)
        self.wiki_view_status = tk.StringVar(value='直接浏览 Wiki 原网页；安装、更新和备份由管理工具处理。')
        status = ttk.Label(tab, textvariable=self.wiki_view_status, wraplength=920,
                           style='Muted.TLabel')
        status.pack(fill='x', padx=8, pady=(0, 4))
        self._auto_wraplength(status)
        self.add_content = ttk.Frame(tab)
        self.add_content.pack(fill='both', expand=True)
        self.wiki_frame = ttk.Frame(self.add_content)
        self.wiki_frame.pack(fill='both', expand=True)
        ttk.Label(self.wiki_frame, text='正在加载 Wiki 网页…\n网络不可用时可切换上方的「离线目录」。',
                  anchor='center', justify='center').pack(fill='both', expand=True)
        self.wiki_frame.bind('<Map>', lambda _e: self._ensure_wiki_view())
        self.wiki_frame.bind('<Configure>', self._resize_wiki_view)
        self.add_offline_frame = ttk.Frame(self.add_content)
        tab = self.add_offline_frame
        bar = ttk.Frame(tab)
        bar.pack(fill="x", padx=6, pady=4)
        ttk.Label(bar, text="分类:").pack(side="left")
        self.cat_var = tk.StringVar()
        self.cat_combo = ttk.Combobox(bar, textvariable=self.cat_var, state="readonly", width=28)
        self.cat_combo.pack(side="left", padx=(0, 12))
        self.cat_combo.bind("<<ComboboxSelected>>", lambda e: self.refresh_addable())
        ttk.Label(bar, text="搜索:").pack(side="left")
        self.add_search = tk.StringVar()
        self.add_search.trace_add("write", lambda *a: self._debounce_add_search())
        self.add_search_entry = ttk.Entry(bar, textvariable=self.add_search, width=22)
        self.add_search_entry.pack(side="left", padx=(2, 8))

        cols = ("name", "cn", "side", "cat", "installed", "updated", "desc")
        heads = ("名称", "中文名", "端别", "分类", "已安装", "更新时间", "简介")
        tree_frame = ttk.Frame(tab)
        tree_frame.pack(fill="both", expand=True, padx=6)
        self.add_tree = ttk.Treeview(tree_frame, columns=cols, show="headings",
                                     selectmode="extended")
        self._enable_mod_icons(self.add_tree)
        for c, h, w in zip(cols, heads, (250, 110, 70, 90, 80, 115, 265)):
            self.add_tree.heading(c, text=h)
            self.add_tree.column(c, width=w, anchor="w")
        self.theme.register_tree(self.add_tree, {
            "inst": {"foreground": "ok"},
            "new": {"background": "new_bg"},
            "odd": {"background": "odd"},
        })
        self.add_tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(self.add_tree, tree_frame)
        self.add_tree._view_key = "addable"
        self._make_sortable(self.add_tree, desc_first_cols=("updated",))
        # 默认按更新时间降序（有日期的在前，无日期的最后）；有保存的排序则恢复
        if not (self._view_cfg().get("addable") or {}).get("sort_col"):
            self.add_tree._sort_col, self.add_tree._sort_rev = "updated", True
        self._restore_view(self.add_tree)
        self.add_tree.bind("<Double-1>", lambda e: self.show_addable_detail())
        self.add_tree.bind("<Button-3>", lambda e: self._popup(self.add_tree, self._add_menu, e))
        self.only_uninstalled = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="仅未安装", variable=self.only_uninstalled,
                        command=self.refresh_addable).pack(side="right", padx=(4, 4))
        self._wrap_bar(bar)

        btns = ttk.Frame(tab)
        btns.pack(fill="x", padx=6, pady=4)
        ttk.Button(btns, text="查看详情", command=self.show_addable_detail).pack(side="left", padx=2)
        ttk.Button(btns, text="安装（自动选择端别）", command=self.install_addable).pack(side="left", padx=2)
        ttk.Button(btns, text="打开下载页面", command=self.open_link_addable).pack(side="left", padx=2)
        self._wrap_bar(btns)

    def _show_addable_view(self):
        online = self.add_view_mode.get() == 'wiki'
        self.add_offline_frame.pack_forget()
        self.wiki_frame.pack_forget()
        (self.wiki_frame if online else self.add_offline_frame).pack(fill='both', expand=True)
        if online:
            self._ensure_wiki_view()
        else:
            self.refresh_addable()

    def _ensure_wiki_view(self):
        if self.add_view_mode.get() != 'wiki' or not self.wiki_frame.winfo_ismapped():
            return
        if self._wiki_view is not None:
            if self._wiki_view.proxy == self.cfg.proxy:
                return
            self._close_wiki_view()  # 保存代理后再次进入页面，使用新的网络模式。
        view = wiki_browser.EmbeddedWikiBrowser(
            self.cfg, lambda kind, value: self.queue.put(('wiki_view', view, kind, value)))
        self._wiki_view = view
        self._wiki_auto_sync = False
        self.wiki_view_status.set('正在加载 Wiki 原网页；若出现人机验证，请在页内完成。')
        try:
            self._sync_wiki_view()
            view.set_color_scheme(self.theme.dark)
            view.start(self.wiki_frame.winfo_id(), self.wiki_frame.winfo_width(),
                       self.wiki_frame.winfo_height())
        except Exception as exc:
            self._on_wiki_view_event(view, 'error', str(exc))

    def _resize_wiki_view(self, event):
        if self._wiki_view:
            try:
                self._wiki_view.resize(event.width, event.height)
            except OSError:
                self._on_wiki_view_event(self._wiki_view, 'error', 'Wiki 网页调整大小失败，可重新打开网页')

    def _close_wiki_view(self):
        if self._wiki_view:
            view = self._wiki_view
            view.close()
            self._wiki_view = None

    def _navigate_wiki(self, action):
        self.add_view_mode.set('wiki')
        self._show_addable_view()
        if self._wiki_view:
            self._wiki_view.navigate(action)

    def _sync_wiki_view(self):
        view = getattr(self, '_wiki_view', None)
        if view:
            installed = {m['mod_id']: m for m in self._merged_registry()}
            view.update(self.db.wiki_mods(), installed, self.busy)
            self._schedule_wiki_auto_sync(view, self.wiki_frame, '_wiki_view', '_wiki_auto_sync', self.refresh_wiki)

    def _schedule_wiki_auto_sync(self, view, frame, current_attr, flag_attr, sync):
        # 正文若恰好在其他任务 busy 期间加载，空闲后补同步；排队回调再次检查，避免重复查询。
        if self.busy or getattr(self, flag_attr) or not view.ready or not frame.winfo_ismapped():
            return
        def resume():
            if (getattr(self, current_attr) is view and not self.busy and not getattr(self, flag_attr)
                    and view.ready and frame.winfo_ismapped()):
                setattr(self, flag_attr, True)
                sync()
        self.root.after_idle(resume)

    def _on_wiki_view_event(self, view, kind, value):
        if view is not self._wiki_view:
            return  # 关闭或重试前的浏览器不能再向新窗口投递动作。
        if kind == 'attach':
            try:
                view.attach(value, self.wiki_frame.winfo_width(), self.wiki_frame.winfo_height())
            except OSError:
                self._on_wiki_view_event(view, 'error', 'Wiki 网页无法嵌入窗口，可重试或使用离线目录')
        elif kind == 'error':
            self._close_wiki_view()
            self.wiki_view_status.set(f'网页未能打开：{value}。已保留离线目录；点「Wiki 原网页」可重试。')
            self.add_view_mode.set('offline')
            self._show_addable_view()
        elif kind == 'page':
            view.resize(self.wiki_frame.winfo_width(), self.wiki_frame.winfo_height())
            count, matched = value.get('rows', 0), value.get('matched', 0)
            if count:
                self.wiki_view_status.set(f'Wiki 原网页：{count} 个条目，{matched} 个已匹配管理目录。'
                                          '网页刷新与管理目录同步分别进行。')
                if not self._wiki_auto_sync and not self.busy:
                    self._wiki_auto_sync = True
                    self.refresh_wiki()
            elif wiki_browser.is_catalog_url(value.get('url'), view.page_url):
                self.wiki_view_status.set('正在等待 Wiki 正文或人机验证；也可随时切换「离线目录」。')
            else:
                self.wiki_view_status.set('正在浏览 Wiki 参考页面；点「返回可添加MOD」回到安装目录。')
        elif kind == 'action':
            self._handle_wiki_action(view, value)
        elif kind == 'icons':
            if wiki_browser.is_catalog_url(value.get('page'), view.page_url):
                self._apply_wiki_icons(value.get('icons', []))

    def _handle_wiki_action(self, view, event):
        # 网页只能提出公开条目的操作意图；端别、源、资产与文件路径仍取自本地数据库。
        if self.busy or _has_grab(self.root):
            return
        action = event.get('action')
        if action == 'open':
            from urllib.parse import urlsplit
            url = event.get('url', '')
            try:
                parsed = urlsplit(url)
                if parsed.scheme in ('https', 'http') and parsed.hostname and not parsed.username:
                    webbrowser.open(url)
            except ValueError:
                pass
            return
        if not wiki_browser.is_catalog_url(event.get('page'), view.page_url):
            return
        if action == 'sync':
            self.refresh_wiki()
            return
        entry = next((e for e in self.db.wiki_mods() if e['id'] == event.get('id')), None)
        if entry is None:
            return
        if action == 'install':
            self.install_addable(entries=[entry])
        elif action == 'detail':
            self.show_addable_detail(entry=entry)
        elif action == 'manage':
            self.nb.select(0)
            self.refresh_installed()
            installed = next((m for m in self._merged_registry() if m['mod_id'] == entry['id']), None)
            if installed:
                self._show_inst_detail(installed)

    def _build_unmanaged_tab(self, tab):
        hint = ttk.Label(tab, text="以下 jar 未被识别（GTNH核心mod等不在可添加列表中的会出现在这里，请勿误删）:",
                         font=FONT)
        hint.pack(fill="x", padx=6, pady=(4, 0))
        self._auto_wraplength(hint)
        bar = ttk.Frame(tab)
        bar.pack(fill="x", padx=6, pady=2)
        ttk.Label(bar, text="搜索:").pack(side="left")
        self.um_search = tk.StringVar()
        self.um_search.trace_add("write", lambda *a: self._debounce_um_search())
        self.um_search_entry = ttk.Entry(bar, textvariable=self.um_search, width=26)
        self.um_search_entry.pack(side="left", padx=(2, 0))
        self._wrap_bar(bar)
        cols = ("side", "file", "ver", "mtime", "size")
        heads = ("端别", "文件名", "识别版本", "修改时间", "大小(KB)")
        tree_frame = ttk.Frame(tab)
        tree_frame.pack(fill="both", expand=True, padx=6)
        self.um_tree = ttk.Treeview(tree_frame, columns=cols, show="headings")
        self._enable_mod_icons(self.um_tree)
        for c, h, w in zip(cols, heads, (70, 380, 90, 130, 80)):
            self.um_tree.heading(c, text=h)
            self.um_tree.column(c, width=w, anchor="w")
        self.um_tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(self.um_tree, tree_frame)
        self.um_tree._view_key = "unmanaged"
        self._make_sortable(self.um_tree, desc_first_cols=("mtime", "size"))
        self._restore_view(self.um_tree)
        self.um_tree.bind("<Button-3>", lambda e: self._popup(self.um_tree, self._um_menu, e))
        self.um_tree.bind("<Double-1>", self._um_reveal)
        btns = ttk.Frame(tab)
        btns.pack(fill="x", padx=6, pady=4)
        ttk.Button(btns, text="关联到已有条目", command=self.associate_unmanaged).pack(side="left", padx=2)
        ttk.Button(btns, text="注册为自定义mod", command=self.register_unmanaged).pack(side="left", padx=2)
        ttk.Button(btns, text="忽略此文件", command=self.ignore_unmanaged).pack(side="left", padx=2)
        ttk.Button(btns, text="全部忽略", command=self.ignore_all_unmanaged).pack(side="left", padx=2)
        ttk.Button(btns, text="恢复已排除文件", command=self.restore_ignored).pack(side="left", padx=2)
        ttk.Button(btns, text="重新扫描", command=self.refresh_unmanaged).pack(side="left", padx=2)
        self._wrap_bar(btns)

    def _build_custom_tab(self, tab):
        cols = ("name", "cn", "side", "type", "src")
        heads = ("名称", "中文名", "端别", "源类型", "源")
        tree_frame = ttk.Frame(tab)
        tree_frame.pack(fill="both", expand=True, padx=6, pady=4)
        self.cust_tree = ttk.Treeview(tree_frame, columns=cols, show="headings")
        self._enable_mod_icons(self.cust_tree)
        for c, h, w in zip(cols, heads, (200, 120, 70, 110, 360)):
            self.cust_tree.heading(c, text=h)
            self.cust_tree.column(c, width=w, anchor="w")
        self.cust_tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(self.cust_tree, tree_frame)
        self.cust_tree._view_key = "custom"
        self._make_sortable(self.cust_tree)
        self._restore_view(self.cust_tree)
        self.cust_tree.bind("<Button-3>", lambda e: self._popup(self.cust_tree, self._cust_menu, e))
        btns = ttk.Frame(tab)
        btns.pack(fill="x", padx=6, pady=4)
        ttk.Button(btns, text="添加", command=self.add_custom_dialog).pack(side="left", padx=2)
        ttk.Button(btns, text="编辑", command=self.edit_custom_dialog).pack(side="left", padx=2)
        ttk.Button(btns, text="删除", command=self.remove_custom).pack(side="left", padx=2)
        ttk.Button(btns, text="批量确认GTNH源",
                   command=self._bulk_confirm_gtnh_sources).pack(side="left", padx=2)
        self._wrap_bar(btns)

    def _build_settings_tab(self, tab):
        footer = ttk.Frame(tab)
        footer.pack(side='bottom', fill='x', padx=12, pady=6)
        self.settings_save_button = ttk.Button(footer, text='保存全部设置', command=self.save_settings)
        self.settings_save_button.pack(side='right')
        ttk.Label(footer, text='目录和常规设置需保存；网络设置可独立保存并测试。').pack(side='left')
        viewport = ttk.Frame(tab)
        viewport.pack(fill='both', expand=True)
        canvas = tk.Canvas(viewport, highlightthickness=0)
        scrollbar = ttk.Scrollbar(viewport, orient='vertical', command=canvas.yview)
        scrollbar.pack(side='right', fill='y')
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side='left', fill='both', expand=True)
        body = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=body, anchor='nw')
        body.bind('<Configure>', lambda event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(window, width=event.width))
        self.settings_canvas = canvas
        tab = body
        # ---- 目录 ----
        f = ttk.LabelFrame(tab, text="mods 目录")
        f.pack(fill="x", padx=12, pady=(12, 6))

        def path_row(row, label, attr):
            ttk.Label(f, text=label).grid(row=row, column=0, sticky="w", pady=6)
            e = ttk.Entry(f, width=60)
            e.grid(row=row, column=1, sticky="we", padx=6)
            setattr(self, attr, e)

            def browse():
                p = filedialog.askdirectory(title=label)
                if p:
                    e.delete(0, "end")
                    e.insert(0, p)
            ttk.Button(f, text="浏览...", command=browse).grid(row=row, column=2)

        def auto_detect_instance():
            p = filedialog.askdirectory(title="选择整合包实例根目录（如 Prism/HMCL 实例文件夹）或 mods 目录")
            if not p:
                return
            from gtnhmod.config import detect_instance_paths
            res = detect_instance_paths(p)
            found = []
            if res["client_mods"]:
                self.client_entry.delete(0, "end")
                self.client_entry.insert(0, str(res["client_mods"]))
                found.append("客户端 mods: " + res["client_mods"].name)
            if res["server_mods"]:
                self.server_entry.delete(0, "end")
                self.server_entry.insert(0, str(res["server_mods"]))
                found.append("服务端 mods: " + res["server_mods"].name)
            if res["gtnh_version"]:
                self.gtnh_entry.delete(0, "end")
                self.gtnh_entry.insert(0, res["gtnh_version"])
                found.append("GTNH 版本: " + res["gtnh_version"])
            if found:
                messagebox.showinfo("识别成功", "已自动识别并填入:\n" + "\n".join(found))
            else:
                messagebox.showwarning("提示", "未在该目录或子目录下识别到 mods 文件夹，请手动选择具体路径。")

        auto_bar = ttk.Frame(f)
        auto_bar.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
        ttk.Button(auto_bar, text="智能识别实例目录...", command=auto_detect_instance).pack(side="left")
        ttk.Label(auto_bar, text="（直接选取 Prism/MultiMC/HMCL 实例根目录，自动探测 mods 路径与版本）",
                  style="Muted.TLabel").pack(side="left", padx=6)

        path_row(1, "客户端 mods 目录", "client_entry")
        path_row(2, "服务端 mods 目录", "server_entry")
        f.columnconfigure(1, weight=1)

        # ---- 资源包 / 光影包目录 ----
        pf = ttk.LabelFrame(tab, text="资源包与光影目录（留空则按客户端 mods 目录自动推断）")
        pf.pack(fill="x", padx=12, pady=6)

        def pack_dir_row(row, label, kind):
            ttk.Label(pf, text=label).grid(row=row, column=0, sticky="w", pady=6)
            e = ttk.Entry(pf, width=60)
            e.grid(row=row, column=1, sticky="we", padx=6)
            setattr(self, f"pack_{kind}_entry", e)

            def browse():
                p = filedialog.askdirectory(title=label)
                if p:
                    e.delete(0, "end")
                    e.insert(0, p)

            def auto():
                p = filedialog.askdirectory(title="选择整合包实例根目录（或 .minecraft / mods 目录）")
                if not p:
                    return
                res = packmod.detect_pack_dirs(p)
                found = []
                for k, dirname in packmod.DIR_NAMES.items():
                    got = res.get(dirname)
                    if got:
                        getattr(self, f"pack_{k}_entry").delete(0, "end")
                        getattr(self, f"pack_{k}_entry").insert(0, str(got))
                        found.append(f"{dirname}: {got}")
                if found:
                    messagebox.showinfo("识别成功", "已自动填入:\n" + "\n".join(found))
                else:
                    messagebox.showwarning(
                        "提示", "未在该目录下找到 resourcepacks / shaderpacks 文件夹。\n"
                                "目录可能尚未创建（启动一次游戏即可生成），可手动指定。")

            ttk.Button(pf, text="浏览...", command=browse).grid(row=row, column=2)
            ttk.Button(pf, text="自动检测", command=auto).grid(row=row, column=3, padx=(4, 0))

        pack_dir_row(0, "资源包目录 resourcepacks", "resourcepack")
        pack_dir_row(1, "光影包目录 shaderpacks", "shader")
        pf.columnconfigure(1, weight=1)
        ttk.Label(pf, text="说明：资源包放入 resourcepacks（保留 .zip 不解压），光影包放入 shaderpacks；"
                           "光影包压缩包内必须直接含 shaders 文件夹，多包一层时游戏读不到配置。",
                  wraplength=780, style="Muted.TLabel", justify="left").grid(
            row=2, column=0, columnspan=4, sticky="we", padx=6, pady=(0, 6))

        # ---- 网络（GitHub / 代理模式）----
        nf = ttk.LabelFrame(tab, text="网络与代理连接")
        nf.pack(fill="x", padx=12, pady=6)

        ttk.Label(nf, text="代理模式:").grid(row=0, column=0, sticky="w", pady=4)
        self.proxy_mode = tk.StringVar(value="system")
        pm_frame = ttk.Frame(nf)
        pm_frame.grid(row=0, column=1, sticky="w", padx=6, pady=4)
        
        def on_proxy_mode_change():
            state = "normal" if self.proxy_mode.get() == "custom" else "disabled"
            self.proxy_entry.configure(state=state)

        ttk.Radiobutton(pm_frame, text="跟随系统代理", variable=self.proxy_mode,
                        value="system", command=on_proxy_mode_change).pack(side="left", padx=(0, 8))
        ttk.Radiobutton(pm_frame, text="直接连接（不走代理）", variable=self.proxy_mode,
                        value="direct", command=on_proxy_mode_change).pack(side="left", padx=8)
        ttk.Radiobutton(pm_frame, text="自定义代理", variable=self.proxy_mode,
                        value="custom", command=on_proxy_mode_change).pack(side="left", padx=8)

        ttk.Label(nf, text="自定义代理地址（host:port）:").grid(row=1, column=0, sticky="w", pady=4)
        self.proxy_entry = ttk.Entry(nf, width=38)
        self.proxy_entry.grid(row=1, column=1, sticky="we", padx=6, pady=4)

        ttk.Label(nf, text="GitHub Token（可选，提高限额）:").grid(row=2, column=0, sticky="w", pady=4)
        self.token_entry = ttk.Entry(nf, width=38, show="*")
        self.token_entry.grid(row=2, column=1, sticky="we", padx=6, pady=4)

        tbtns = ttk.Frame(nf)
        tbtns.grid(row=0, column=2, rowspan=3, sticky="ns", padx=8)
        ttk.Button(tbtns, text="保存并测试 GitHub API", command=self.save_and_test_network_settings).pack(fill="x", pady=2)
        ttk.Button(tbtns, text="仅测试当前输入", command=self.test_network_settings).pack(fill="x", pady=2)
        ttk.Button(tbtns, text="测试下载连通性", command=self.test_download_connectivity).pack(fill="x", pady=2)

        ttk.Label(nf, text="Token: github.com/settings/tokens；保存并测试后即可用于安装/更新。",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=3, sticky="w", pady=(2, 4))
        nf.columnconfigure(1, weight=1)

        # ---- 常规 ----
        gf = ttk.LabelFrame(tab, text="常规")
        gf.pack(fill="x", padx=12, pady=6)
        ttk.Label(gf, text="检查更新结果缓存（小时）").grid(row=0, column=0, sticky="w", pady=6)
        self.interval_entry = ttk.Entry(gf, width=10)
        self.interval_entry.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(gf, text="每mod备份保留数").grid(row=1, column=0, sticky="w", pady=6)
        self.backup_entry = ttk.Entry(gf, width=10)
        self.backup_entry.grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(gf, text="GTNH整合包版本（仅供说明提示）").grid(row=2, column=0, sticky="w", pady=6)
        self.gtnh_entry = ttk.Entry(gf, width=10)
        self.gtnh_entry.grid(row=2, column=1, sticky="w", padx=6)
        ttk.Label(gf, text="外观").grid(row=3, column=0, sticky="w", pady=6)
        self.theme_var = tk.StringVar(value=theme.MODE_LABELS[self.theme.mode])
        theme_combo = ttk.Combobox(gf, textvariable=self.theme_var, state="readonly", width=12,
                                   values=[theme.MODE_LABELS[m] for m in theme.MODES])
        theme_combo.grid(row=3, column=1, sticky="w", padx=6)
        # 外观即时生效并单独保存，不必点「保存全部设置」
        theme_combo.bind("<<ComboboxSelected>>", lambda _e: self.change_theme(next(
            m for m in theme.MODES if theme.MODE_LABELS[m] == self.theme_var.get())))
        act = ttk.Frame(gf)
        act.grid(row=4, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Button(act, text="打开操作日志", command=self._open_log_file).pack(side="left", padx=8)

        # ---- Wiki 反爬 Cookie（站点开启 Cloudflare 人机验证后使用）----
        wf = ttk.LabelFrame(tab, text="Wiki 反爬 Cookie（Cloudflare 人机验证）")
        wf.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Label(wf, text="Wiki Cookie").grid(row=0, column=0, sticky="w", pady=4)
        self.wiki_cookie_entry = ttk.Entry(wf, width=60)
        self.wiki_cookie_entry.grid(row=0, column=1, sticky="we", padx=6)
        ttk.Label(wf, text="配套 User-Agent").grid(row=1, column=0, sticky="w", pady=4)
        self.wiki_ua_entry = ttk.Entry(wf, width=60)
        self.wiki_ua_entry.grid(row=1, column=1, sticky="we", padx=6)
        def import_local_wiki_file():
            p = filedialog.askopenfilename(
                title="选择本地 Wiki 离线文本文件（如 wiki_sample.txt 或保存的 wikitext）",
                filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")]
            )
            if not p:
                return
            try:
                data = Path(p).read_text(encoding="utf-8", errors="replace")
                result = wikimod.import_wiki_text(self.cfg, self.db, data)
                self.refresh_addable()
                messagebox.showinfo(
                    "导入成功",
                    f"已导入 Wiki 离线数据：{len(result.mods)} 个条目，"
                    f"{len(result.changes or [])} 处变化。")
                self._log(f"已导入 Wiki 离线数据: {Path(p).name}（来源=import）")
            except Exception as e:
                messagebox.showerror("导入失败", str(e))

        wbtns = ttk.Frame(wf)
        wbtns.grid(row=2, column=0, columnspan=2, sticky="w", padx=2, pady=4)
        ttk.Button(wbtns, text="从剪贴板导入 cURL", command=self.import_wiki_curl).pack(side="left")
        ttk.Button(wbtns, text="导入本地 Wiki 离线文件...", command=import_local_wiki_file).pack(side="left", padx=6)
        ttk.Button(wbtns, text="测试抓取", command=self.test_wiki_fetch).pack(side="left", padx=6)
        ttk.Button(wbtns, text="清除", command=self.clear_wiki_cookie).pack(side="left")
        ttk.Label(wf, text="获取方法：浏览器打开 wiki 并通过人机验证 → F12 → Network → 刷新页面 → "
                           "点第一个文档请求 → 右键 Copy → Copy as cURL → 点「从剪贴板导入 cURL」。"
                           "cf_clearance 与浏览器 UA/出口 IP 绑定：若上面配了代理，浏览器需走同一出口；"
                           "Cookie 过期后重新导入即可。",
                  wraplength=780, style="Muted.TLabel", justify="left").grid(
            row=3, column=0, columnspan=2, sticky="we", padx=6, pady=(0, 6))
        wf.columnconfigure(1, weight=1)
        self.wiki_cookie_entry.insert(0, self.cfg.wiki_cookie)
        self.wiki_ua_entry.insert(0, self.cfg.wiki_ua)

        self.client_entry.insert(0, str(self.cfg.client_mods_dir or ""))
        self.server_entry.insert(0, str(self.cfg.server_mods_dir or ""))
        self.pack_resourcepack_entry.insert(
            0, self.cfg.pack_folders.get("resourcepack") or "")
        self.pack_shader_entry.insert(0, self.cfg.pack_folders.get("shader") or "")
        self.token_entry.insert(0, self.cfg.github_token)
        p = self.cfg.proxy
        if p and not p.get("host"):
            self.proxy_mode.set("direct")
            self.proxy_entry.configure(state="disabled")
        elif p and p.get("host"):
            self.proxy_mode.set("custom")
            self.proxy_entry.insert(0, f'{p["host"]}:{p.get("port", "")}')
            self.proxy_entry.configure(state="normal")
        else:
            self.proxy_mode.set("system")
            self.proxy_entry.configure(state="disabled")
        self.interval_entry.insert(0, str(self.cfg.check_interval_hours))
        self.backup_entry.insert(0, str(self.cfg.backup_keep))
        self.gtnh_entry.insert(0, self.cfg.data.get("gtnh_version") or "")

        def scroll_settings(event):
            canvas.yview_scroll(-int(event.delta / 120) or (-1 if event.delta > 0 else 1), 'units')
            return 'break'
        def bind_wheel(widget):
            widget.bind('<MouseWheel>', scroll_settings, add='+')
            for child in widget.winfo_children():
                bind_wheel(child)
        bind_wheel(body)
        canvas.bind('<MouseWheel>', scroll_settings)

    # ---------- 通用 ----------
    def _log(self, msg):
        utils.append_log(self.cfg.data_dir, msg)
        # 已在底部才自动滚动；用户往上翻看历史时不打扰
        at_bottom = self.log.yview()[1] >= 0.99
        self.log.configure(state="normal")
        self.log.insert("end", f"{utils.now_str()}  {msg}\n")
        if at_bottom:
            self.log.see("end")
        self.log.configure(state="disabled")

    def clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _open_log_file(self):
        log_path = utils.log_file_path(self.cfg.data_dir)
        if log_path.exists():
            os.startfile(log_path)
        else:
            messagebox.showinfo("提示", "暂无操作日志（执行过安装/更新/开关等操作后生成）")

    def _set_busy(self, busy: bool):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in self.busy_buttons:
            b.configure(state=state)
        for b in getattr(self, '_pack_action_buttons', ()):
            b.configure(state=state)
        self._sync_update_button()
        self._sync_pack_update_buttons()
        if getattr(self, "history_view", None) is not None:
            self.history_view.sync_buttons()
        if busy:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
            fn = getattr(self, "_pending_debounce", None)
            if fn is not None:
                self._pending_debounce = None
                self.root.after(50, fn)  # 补执行 busy 期间挂起的刷新
            if getattr(self, "_pending_pack_refresh", False):
                self._pending_pack_refresh = False
                self.root.after(50, self.refresh_packs)
        self._sync_wiki_view()
        self._sync_pack_wiki_view()
        if not busy and getattr(self, '_pending_wiki_icons', None):
            icons, self._pending_wiki_icons = self._pending_wiki_icons, None
            self._apply_wiki_icons(icons)
        if not busy and getattr(self, '_pending_pack_icons', None):
            icons, self._pending_pack_icons = self._pending_pack_icons, None
            self._apply_pack_icons(icons)

    def _push_progress(self, done, total, label):
        """后台线程推送进度事件。"""
        self.queue.put(("_progress", None, (done, total, label)))

    def _on_progress(self, payload):
        done, total, label = payload
        if total:
            self.progress.configure(mode="determinate", maximum=100, value=0)
            self.progress.stop()
            self.progress.configure(value=min(100.0, done * 100.0 / total))
        self.status_var.set(label)

    def _download_progress_cb(self, label):
        """单文件下载的字节级进度回调（按百分比节流）。"""
        state = {"last_pct": -1}

        def cb(done, total):
            if not total:
                return
            pct = int(done * 100 / total)
            if pct != state["last_pct"]:
                state["last_pct"] = pct
                self._push_progress(done, total,
                                    f"{label} {done / 1048576:.1f}/{total / 1048576:.1f} MB")
        return cb

    def _run_async(self, fn, on_done=None, *, blocking=True):
        """后台执行；只读补充查询可不占用退出保护，结果仍在主线程处理。"""

        if blocking:
            self._active_jobs = getattr(self, '_active_jobs', 0) + 1
        def worker():
            try:
                result = fn()
                self.queue.put(("_done" if blocking else "_background_done", on_done, result))
            except Exception as e:
                self.queue.put(("_error" if blocking else "_background_error", on_done, str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def _on_tab_changed(self, event):
        """切换页签时刷新对应页（设置页除外）。"""
        if self.busy:
            return  # 后台任务进行中（可能正写 packs_db），避免并发读写
        self._merged_cache = None
        idx = self.nb.index("current")
        (self.refresh_installed, self.refresh_addable,
         self.refresh_unmanaged, self.refresh_custom,
         self.refresh_packs, lambda: None, self.history_view.refresh)[idx]()

    def _poll_queue(self):
        if self._closing:
            return
        try:
            while True:
                item = self.queue.get_nowait()
                kind, payload = item[0], item[1:]
                if kind == "log":
                    self._log(payload[0])
                elif kind == "busy":
                    self._set_busy(payload[0])
                elif kind == "refresh":
                    self.refresh_all()
                elif kind == 'wiki_view':
                    self._on_wiki_view_event(*payload)
                elif kind == 'mod_icon':
                    self._on_mod_icon(*payload)
                elif kind == 'pack_wiki_view':
                    self._on_pack_view_event(*payload)
                elif kind == "_progress":
                    self._on_progress(payload[1])
                elif kind in ("_done", "_background_done"):
                    if kind == "_done":
                        self._active_jobs = max(0, getattr(self, '_active_jobs', 0) - 1)
                    if payload[0]:
                        payload[0](payload[1])
                elif kind in ("_error", "_background_error"):
                    if kind == "_error":
                        self._active_jobs = max(0, getattr(self, '_active_jobs', 0) - 1)
                    msg = payload[1]
                    self._log(f"[错误] {msg}")
                    if kind == "_error":
                        self._set_status(f"操作失败：{msg}")
                    if payload[0]:
                        # 有回调的（批量流程逐项跳过等）由回调决定呈现方式，
                        # 避免网络断开时 N 个失败连弹 N 个模态框
                        payload[0](None)
                    elif kind == "_error":
                        self._set_busy(False)
                        messagebox.showerror("操作失败", msg)
        except queue.Empty:
            pass
        except Exception:
            # 单个回调异常不能杀死事件泵（否则 busy 永久卡死、界面假死）
            self._report_cb_exc(*sys.exc_info())
            if not getattr(self, '_active_jobs', 0):
                self._set_busy(False)
        finally:
            try:
                if not self._closing:
                    enabled = not self.busy and not _has_grab(self.root)
                    for view in (self._wiki_view, self._pack_view):
                        if view:
                            view.enable(enabled)
            except Exception:
                self._report_cb_exc(*sys.exc_info())
            finally:
                # 浏览器状态同步或异常报告失败也不能中断完成通知的轮询。
                if not self._closing:
                    try:
                        self.root.after(100, self._poll_queue)
                    except tk.TclError:
                        pass  # 窗口已销毁（退出中）

    def refresh_all(self):
        self.refresh_installed()
        self.refresh_addable()
        self.refresh_unmanaged()
        self.refresh_custom()
        self.refresh_packs()

    # ---------- 资源包与光影页 ----------
    def show_pack_detail(self):
        sel = self._selected_packs()
        if not sel:
            messagebox.showinfo("提示", "请先选中一个条目")
            return
        self._pack_detail_dialog(sel[0])

    def _pack_detail_dialog(self, entry):
        kind = entry.get("kind")
        top = self._dialog(f"详情 - {entry.get('name_en') or entry['id']}", "720x600")
        head = ttk.Frame(top)
        head.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(head, text=entry.get("name_en") or entry["id"],
                  font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        meta = [f"类型：{packwiki.KIND_LABELS.get(kind, kind)}",
                f"分类：{entry.get('category') or '—'}",
                f"作者：{entry.get('author') or '—'}"]
        if entry.get("loader"):
            meta.append(f"加载器：{entry['loader'].replace(chr(10), '/')}")
        if entry.get("local"):
            meta.append("整合包自带（无需下载，游戏内直接启用）")
        ttk.Label(head, text="　|　".join(meta), style="Muted.TLabel",
                  wraplength=680, justify="left").pack(anchor="w", pady=(2, 0))
        if entry.get("version_requirements"):
            reqs = "、".join(
                f"{r['version']}" + {"below": " 以下", "above": " 以上"}.get(r["relation"], "")
                for r in entry["version_requirements"])
            ttk.Label(head, text=f"版本提示：{reqs}", style="Warn.TLabel").pack(anchor="w")

        body = tk.Text(top, wrap="word", height=14, font=FONT)
        body.pack(fill="both", expand=True, padx=10, pady=6)
        inst = packmod.installed_index(self.packs).get((kind, entry["id"])) or {}
        lines = []
        if entry.get("scope"):
            lines.append(f"【范围】\n{entry['scope']}")
        if entry.get("desc"):
            lines.append(f"【说明】\n{entry['desc']}")
        if inst:
            lines.append("【本地已装】\n"
                         f"{inst.get('file_name')}（版本 {inst.get('version') or '未识别'}）\n"
                         f"记录时间：{inst.get('installed_at') or '—'}"
                         + (f"\n提示：{inst['note']}" if inst.get("note") else ""))
            lines.append('【管理状态】\n' + ('文件可用' if inst.get('enabled', True) else '文件已禁用')
                         + ('；已锁定自动更新' if inst.get('locked') else '；未锁定自动更新'))
        lines.append(f"【安装目录】\n{packmod.folder_hint(self.cfg, kind)}")
        links = (entry.get("urls") or {}).get("links") or []
        if links:
            lines.append("【链接】\n" + "\n".join(f"· {x['label']}  {x['url']}" for x in links))
        else:
            lines.append("【链接】\n（整合包自带，无下载链接）")
        body.insert("1.0", "\n\n".join(lines))
        body.configure(state="disabled")

        # ---- 下载源 / 候选资产选择 ----
        src_row = ttk.Frame(top)
        src_row.pack(fill="x", padx=10, pady=(0, 4))
        auto_url = packmod.entry_auto_url(entry)
        if entry.get("local"):
            ttk.Label(src_row, text="整合包自带资源包，无需下载安装。",
                      style="Muted.TLabel").pack(anchor="w")
        elif not auto_url:
            primary = (entry.get("urls") or {}).get("primary") or ""
            ttk.Label(src_row, text=f"此条目需手动下载：{packmod.host_note(primary)}",
                      style="Warn.TLabel", wraplength=680,
                      justify="left").pack(anchor="w")
            ttk.Label(src_row, text=f"下载后放入：{packmod.folder_hint(self.cfg, kind)}",
                      style="Muted.TLabel", wraplength=680,
                      justify="left").pack(anchor="w")

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=10, pady=(2, 10))

        def open_primary():
            url = (entry.get("urls") or {}).get("primary")
            if url:
                webbrowser.open(url)
            else:
                messagebox.showinfo("提示", "该条目没有可打开的链接")

        ttk.Button(btns, text="打开下载页面", command=open_primary).pack(side="left", padx=2)
        if auto_url:
            def do_install():
                top.destroy()
                self._install_packs([entry])
            if inst:
                ttk.Button(btns, text='选择版本安装…',
                           command=lambda: (top.destroy(), self._pack_asset_dialog(entry))).pack(side='left', padx=2)
            else:
                ttk.Button(btns, text="安装", command=do_install).pack(side="left", padx=2)
            ttk.Button(btns, text="选择下载资产...",
                       command=lambda: self._pack_asset_dialog(entry)).pack(side="left", padx=2)
        if not entry.get("local"):
            ttk.Button(btns, text="设置下载源...",
                       command=lambda: self._pack_source_dialog(entry, top)).pack(side="left", padx=2)
            if entry.get("bound_source"):
                ttk.Button(btns, text="恢复wiki链接",
                           command=lambda: self._pack_clear_source(entry, top)).pack(side="left", padx=2)
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right", padx=2)

    def _pack_source_dialog(self, entry, parent=None):
        """手动指定下载源：wiki 链接过时时（组织页/旧仓库）由用户补正。

        绑定后 ``entry_auto_url`` 优先使用该地址，刷新 wiki 也不会丢。
        """
        if self.busy:
            return
        current = entry.get("bound_source") or ""
        wiki_url = (entry.get("urls") or {}).get("github") or \
                   (entry.get("urls") or {}).get("modrinth") or \
                   (entry.get("urls") or {}).get("primary") or ""
        top = self._dialog("设置下载源", "640x300")
        ttk.Label(top, text=f"{entry.get('name_en') or entry['id']}",
                  font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", padx=10, pady=(10, 2))
        ttk.Label(top, text="wiki 上的链接可能已过时（组织页 / 旧仓库 / 非仓库地址）。\n"
                            "填 GitHub 仓库或 Modrinth 项目页即可一键下载；留空并确定＝恢复用 wiki 链接。",
                  style="Muted.TLabel", justify="left").pack(anchor="w", padx=10)
        if wiki_url:
            ttk.Label(top, text=f"wiki 当前链接：{wiki_url}",
                      style="Warn.TLabel", wraplength=600,
                      justify="left").pack(anchor="w", padx=10, pady=(4, 0))
        ttk.Label(top, text="新的下载源：").pack(anchor="w", padx=10, pady=(8, 0))
        var = tk.StringVar(value=current)
        ttk.Entry(top, textvariable=var, width=78).pack(fill="x", padx=10)
        ttk.Label(top, text="可填 https://github.com/作者/仓库（或 owner/repo）、"
                            "https://modrinth.com/shader/项目名",
                  style="Muted.TLabel").pack(anchor="w", padx=10, pady=(2, 0))

        def confirm():
            try:
                res = packmod.set_download_source(self.packs, entry["id"], var.get())
            except Exception as e:
                messagebox.showerror("设置失败", str(e))
                return
            if res["kind"] == "cleared":
                self._log(f"已恢复 {entry.get('name_en')} 使用 wiki 链接")
            else:
                self._log(f"已为 {entry.get('name_en')} 绑定下载源：{var.get().strip()}")
                if res.get("note"):
                    self._log(f"  提示：{res['note']}")
            top.destroy()
            if parent is not None and parent.winfo_exists():
                parent.destroy()
            self._invalidate_pack_checks()
            self.refresh_packs()

        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Button(bar, text="确定", command=confirm).pack(side="left", padx=2)
        ttk.Button(bar, text="取消", command=top.destroy).pack(side="right", padx=2)

    def _pack_clear_source(self, entry, parent=None):
        if self.busy:
            return
        try:
            packmod.set_download_source(self.packs, entry["id"], "")
        except Exception as e:
            messagebox.showerror("操作失败", str(e))
            return
        self._log(f"已恢复 {entry.get('name_en')} 使用 wiki 链接")
        if parent is not None and parent.winfo_exists():
            parent.destroy()
        self._invalidate_pack_checks()
        self.refresh_packs()

    def _pack_asset_dialog(self, entry):
        """查询上游候选资产并绑定（多资产仓库必须由用户确定）。"""
        if self.busy:
            messagebox.showinfo("提示", "有后台任务正在执行，请稍候")
            return
        self._set_busy(True)
        self._log(f"正在查询 {entry.get('name_en') or entry['id']} 的下载资产...")

        def work():
            return packmod.list_assets(self.cfg, entry, force=True)

        def done(res):
            self._set_busy(False)
            if res is None:
                return
            if not res.ok:
                messagebox.showwarning("没有可用资产", res.note or "上游没有可下载文件")
                return
            top = self._dialog("选择下载资产", "760x420")
            ttk.Label(top, text=f"{entry.get('name_en') or entry['id']}　来源：{res.note}",
                      font=FONT).pack(anchor="w", padx=10, pady=(10, 2))
            frame = ttk.Frame(top)
            frame.pack(fill="both", expand=True, padx=10, pady=4)
            lb = tk.Listbox(frame, font=FONT, exportselection=False)
            lb.pack(side="left", fill="both", expand=True)
            self._attach_scrollbar(lb, frame)
            for a in res.assets:
                lb.insert("end", f"{a.file_name}    版本={a.version or '—'}")
            chosen = packmod.pick_asset(res, entry)
            if chosen is not None:
                try:
                    idx = [a.url for a in res.assets].index(chosen.url)
                    lb.selection_set(idx)
                    lb.see(idx)
                except ValueError:
                    pass

            def confirm():
                sel = lb.curselection()
                if not sel:
                    messagebox.showinfo("提示", "请先选择一个文件")
                    return
                asset = res.assets[sel[0]]
                self.packs.update_entry(entry["id"], {
                    "bound_source": res.url,
                    "source_override": True,
                    "asset_regex": re.escape(asset.file_name),
                })
                self._log(f"已绑定下载资产：{asset.file_name}")
                top.destroy()
                self._invalidate_pack_checks()
                self.refresh_packs()

            def install_chosen():
                selected = lb.curselection()
                if not selected:
                    messagebox.showinfo('提示', '请先选择一个版本文件')
                    return
                asset = res.assets[selected[0]]
                rec = self.packs.installed(entry['kind']).get(entry['id']) or {}
                if not rec.get('enabled', True):
                    messagebox.showinfo('文件已禁用', '请先在已安装页启用文件，再选择版本安装。')
                    return
                prompt = f"安装 {asset.file_name}（版本 {asset.version or '未知'}）？\n现有包会先备份。"
                if rec.get('locked'):
                    prompt += '\n当前条目已锁定，此次手动安装后仍保留锁定。'
                if not messagebox.askyesno('确认安装所选版本', prompt):
                    return
                plan = packmod.InstallPlanItem(entry['id'], entry.get('name_en') or entry['id'],
                    entry['kind'], 'update' if rec else 'install', version=asset.version,
                    file_name=asset.file_name, asset=asset)
                top.destroy()
                self._invalidate_pack_checks()
                self._run_pack_installs([plan], {entry['id']: res})

            bar = ttk.Frame(top)
            bar.pack(fill="x", padx=10, pady=(2, 10))
            ttk.Button(bar, text="绑定此文件", command=confirm).pack(side="left", padx=2)
            ttk.Button(bar, text='安装选中版本', command=install_chosen).pack(side='left', padx=2)
            ttk.Button(bar, text="取消", command=top.destroy).pack(side="right", padx=2)

        self._run_async(work, done)

    def install_selected_packs(self):
        if self.pack_nb.index('current') == 0:
            self.update_selected_packs()
            return
        sel = self._selected_packs()
        if not sel:
            messagebox.showinfo("提示", "请先选中要安装的条目")
            return
        if any(e['id'] in self.packs.installed(e['kind']) for e in sel):
            messagebox.showinfo('条目已安装', '请在“已安装”页检查更新，或在详情中明确选择要安装的版本。')
            return
        self._install_packs(sel)

    def _install_packs(self, entries):
        if self.busy:
            messagebox.showinfo("提示", "有后台任务正在执行，请稍候")
            return
        kind_dirs = {}
        for e in entries:
            kind = e.get("kind")
            folder = packmod.resolve_pack_dir(self.cfg, kind)
            if folder is None:
                messagebox.showerror(
                    "未设置目录",
                    f"未确定 {packmod.DIR_NAMES.get(kind, kind)} 目录。\n"
                    "请在「设置」页填写客户端整合包目录，或直接指定该文件夹。")
                return
            kind_dirs[kind] = folder

        self._set_busy(True)
        self._log(f"正在查询 {len(entries)} 个条目的下载源...")
        results: dict = {}

        def work():
            plans = packmod.plan_install(
                self.cfg, self.packs, entries, results=results,
                progress_cb=lambda m: self.queue.put(("log", m, None)))
            return plans

        def planned(plans):
            self._set_busy(False)
            if plans is None:
                return
            todo = [p for p in plans if p.action in ("install", "update")]
            skipped = [p for p in plans if p.action == "skip"]
            manual = [p for p in plans if p.action == "manual"]
            errors = [p for p in plans if p.action == "error"]
            if errors:
                for p in errors:
                    self._log(f"[错误] {p.name}: {p.detail}")
            if not todo:
                msg = "没有需要安装/更新的条目。"
                if skipped:
                    msg += f"\n跳过 {len(skipped)} 个（已最新、本地更高或版本无法比较）。"
                if manual:
                    msg += f"\n{len(manual)} 个需要手动下载（见「打开下载页面」）。"
                if errors:
                    msg += f"\n{len(errors)} 个查询失败。"
                messagebox.showinfo("无需操作", msg)
                self.refresh_packs()
                return
            lines = [f"{'更新' if p.action == 'update' else '安装'}  {p.name}"
                     f"  →  {p.version or '未知版本'}  ({p.file_name or ''})"
                     for p in todo]
            if skipped:
                lines.append(f"—— 跳过 {len(skipped)} 个（已最新/本地更高/无法比较）")
            if manual:
                lines.append(f"—— {len(manual)} 个需手动下载："
                             + "、".join(p.name for p in manual[:6])
                             + ("..." if len(manual) > 6 else ""))
            if not messagebox.askyesno(
                    "确认安装计划",
                    "将执行以下操作（旧文件自动备份）：\n\n" + "\n".join(lines[:30])
                    + ("\n..." if len(lines) > 30 else "")):
                return
            self._run_pack_installs(todo, results)

        self._run_async(work, planned)

    def _run_pack_installs(self, plans, results, *, snapshot=None):
        """按计划逐项下载安装；单项失败不影响其他。"""
        by_id = {e["id"]: e for e in self.packs.by_kind(include_removed=True)}
        self._set_busy(True)
        ok_count, fail_count = 0, 0
        installed_keys: list = []   # 安装成功的 (kind, pack_id)，供清除"可更新"标记

        def work():
            nonlocal ok_count, fail_count
            for p in plans:
                entry = by_id.get(p.pack_id)
                if not entry:
                    continue
                if snapshot is not None:
                    reason = packmod.validate_checked_updates(self.cfg, self.packs, snapshot, [p])
                    if reason:
                        fail_count += 1
                        self.queue.put(('log', f'[错误] {reason}'))
                        if getattr(self, "history", None) is not None:
                            self.history.event("安装资源包与光影", {"action": "error"},
                                               item_id=p.pack_id, side="client")
                        continue
                asset = p.asset
                if asset is None and results.get(p.pack_id):
                    asset = packmod.pick_asset(results[p.pack_id], entry)
                if asset is None:
                    fail_count += 1
                    self.queue.put(("log", f"[错误] {p.name}: 无法确定下载资产", None))
                    if getattr(self, "history", None) is not None:
                        self.history.event("安装资源包与光影", {"action": "error"},
                                           item_id=p.pack_id, side="client")
                    continue
                self.queue.put(("log", f"正在下载 {p.name} ...", None))
                ok, msg = packmod.apply_install(
                    self.cfg, self.packs, entry, asset,
                    progress_cb=self._download_progress_cb(p.name))
                if ok:
                    ok_count += 1
                    installed_keys.append((entry.get("kind"), p.pack_id))
                    self.queue.put(("log", f"[完成] {p.name}: {msg}", None))
                else:
                    fail_count += 1
                    self.queue.put(("log", f"[错误] {p.name}: {msg}", None))
            return {"ok": ok_count, "fail": fail_count,
                    "installed_keys": installed_keys}

        def done(res):
            self._set_busy(False)
            if res:
                self._log(f"资源包/光影安装结束：成功 {res['ok']} 个，失败 {res['fail']} 个")
            # 刚装成功的条目其"可更新 → x"标记已过时，先清掉再刷新
            for key in res.get("installed_keys", []) if res else []:
                self._pack_updates.pop(key, None)
            self.refresh_packs()
            if res and res["fail"]:
                messagebox.showwarning("部分失败",
                                       f"成功 {res['ok']} 个，失败 {res['fail']} 个；"
                                       "详见日志区。")

        self._run_async(historymod.job(self, work, "批量安装资源包与光影"), done)

    def open_pack_page(self):
        sel = self._selected_packs()
        if not sel:
            messagebox.showinfo("提示", "请先选中一个条目")
            return
        url = (sel[0].get("urls") or {}).get("primary")
        if not url:
            messagebox.showinfo("提示", "该条目没有下载链接（整合包自带资源包）")
            return
        webbrowser.open(url)

    def open_pack_folder(self):
        kind = self._pack_kind()
        selected = self._selected_packs()
        if kind is None and selected:
            kind = selected[0]['kind']
        if kind is None:
            messagebox.showinfo('选择类型', '请先选择条目，或把类型筛选为资源包或光影包。')
            return
        folder = packmod.resolve_pack_dir(self.cfg, kind)
        if not folder:
            messagebox.showerror("未设置目录",
                                 "请在「设置」页填写客户端整合包目录，或直接指定该文件夹")
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror("无法创建目录", str(e))
            return
        os.startfile(folder)

    def pack_backup_dialog(self):
        kind = self._pack_kind()
        backups = packmod.list_backups(self.cfg, kind)
        top = self._dialog("备份与恢复", "760x460")
        ttk.Label(top, text=f"{packwiki.KIND_LABELS.get(kind, '资源包与光影')} 备份"
                            f"（安装/更新前自动保留，最多 {self.cfg.backup_keep} 份/条目）",
                  font=FONT).pack(anchor="w", padx=10, pady=(10, 2))
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=10, pady=4)
        cols = ("time", "pack", "file", "size")
        tree = ttk.Treeview(frame, columns=cols, show="headings")
        for c, h, w in zip(cols, ("备份时间", "条目", "文件名", "大小"), (140, 160, 300, 90)):
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor="w")
        tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(tree, frame)
        rows = []
        for b in backups:
            iid = str(len(rows))
            tree.insert("", "end", iid=iid,
                        values=(utils.fmt_ts(b["mtime"]), b["pack_id"], b["file_name"],
                                f'{b["size"] / 1024:.0f} KB'))
            rows.append(b)

        def restore():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("提示", "请先选中一条备份")
                return
            rec = rows[int(sel[0])]
            selected_kind = next((k for k, name in packmod.DIR_NAMES.items() if rec['kind'] in (k, name)), kind)
            folder = packmod.resolve_pack_dir(self.cfg, selected_kind)
            if not folder:
                messagebox.showerror("未设置目录", "无法确定安装目录")
                return
            if not messagebox.askyesno("确认", f"恢复 {rec['file_name']} 到\n{folder}\n"
                                              "（同名文件会被覆盖）？"):
                return
            try:
                dest = packmod.restore_installed_backup(self.cfg, self.packs, rec)
            except Exception as e:
                messagebox.showerror("恢复失败", str(e))
                return
            self._log(f"已恢复备份 {rec['file_name']} → {dest}")
            top.destroy()
            self._invalidate_pack_checks()
            self.refresh_packs()

        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=10, pady=(2, 10))
        ttk.Button(bar, text="恢复选中备份", command=restore).pack(side="left", padx=2)
        ttk.Button(bar, text="关闭", command=top.destroy).pack(side="right", padx=2)

    def register_pack_dialog(self):
        """列出目录里没被识别的包，允许登记为自定义条目以跟踪更新。

        典型场景：从 Modrinth 装的 Modernity / Modernity Adjunct 不在 wiki
        「资源包与光影」页面里，工具本来完全不认识它们。
        """
        kind = self._pack_kind()
        try:
            unknown = packmod.unmatched_packs(self.cfg, self.packs, kind)
        except Exception as e:
            messagebox.showerror("扫描失败", str(e))
            return
        if not unknown:
            messagebox.showinfo("提示",
                                f"{packwiki.KIND_LABELS.get(kind, kind)}目录里没有未识别的包。")
            return
        top = self._dialog("未识别的包（可登记为自定义）", "820x480")
        ttk.Label(top, text=f"{packwiki.KIND_LABELS.get(kind, kind)}安装目录里以下文件"
                            "不属于任何 wiki 条目，无法检查更新。\n"
                            "选中后点「登记」，填下载源即可纳入管理；"
                            "登记等于把它当作你自己的条目（wiki 刷新不会删掉）。",
                  justify="left").pack(anchor="w", padx=10, pady=(10, 4))
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=10, pady=4)
        cols = ("file", "ver", "size")
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        for c, h, w in zip(cols, ("文件名", "识别版本", "大小"), (520, 110, 100)):
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor="w")
        tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(tree, frame)
        rows = []
        for k, f in unknown:
            iid = str(len(rows))
            try:
                size = f"{f.path.stat().st_size // 1024} KB"
            except OSError:
                size = "?"
            tree.insert("", "end", iid=iid,
                        values=(f.file_name, f.version or "—", size))
            rows.append((k, f))

        def register_selected():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("提示", "请先选中要登记的包")
                return
            chosen = [rows[int(iid)] for iid in sel]
            if len(chosen) == 1:
                # parent 传外层对话框：登记成功后由 confirm() 一并关闭
                # （表单是按钮回调驱动的，这里拿不到同步返回值）
                self._register_one_pack(chosen[0][0], chosen[0][1], parent=top)
                return
            # 多选时逐个填表太啰嗦：共用一个下载源，名字按文件名生成
            if not messagebox.askyesno(
                    "确认登记",
                    f"将把选中的 {len(chosen)} 个包各登记为一条自定义条目"
                    "（名字取自文件名，可之后在详情里改；下载源留空、稍后单独设置）。\n"
                    "继续？"):
                return
            made = []
            for k, f in chosen:
                name = packmod.suggest_pack_name(f.file_name)
                try:
                    self.packs.add_custom({"kind": k, "name_en": name, "source_url": "",
                                           "aliases": [name]})
                    made.append(name)
                except Exception as e:
                    self._log(f"[错误] 登记 {f.file_name} 失败: {e}")
            if made:
                try:
                    packmod.reconcile_installed(self.cfg, self.packs)
                except Exception:
                    pass
                self._log(f"已登记 {len(made)} 个自定义包：" + "、".join(made))
                top.destroy()
                self.refresh_packs()

        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=10, pady=(2, 10))
        ttk.Button(bar, text="登记选中的包", command=register_selected).pack(side="left", padx=2)
        ttk.Button(bar, text="关闭", command=top.destroy).pack(side="right", padx=2)

    def _register_one_pack(self, kind, pack_file, parent=None):
        """单个未识别包的登记表单。返回是否成功登记。"""
        top = self._dialog("登记自定义包", "680x400")
        ttk.Label(top, text=f"文件：{pack_file.file_name}" if pack_file else '添加自定义资源包或光影',
                  font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=10, pady=(10, 2))
        form = ttk.Frame(top)
        form.pack(fill="x", padx=10, pady=6)
        ttk.Label(form, text="英文名（匹配已装文件用）:").grid(row=0, column=0, sticky="w", pady=5)
        name_var = tk.StringVar(value=packmod.suggest_pack_name(pack_file.file_name) if pack_file else '')
        ttk.Entry(form, textvariable=name_var, width=52).grid(row=0, column=1, sticky="we", pady=5)
        ttk.Label(form, text="中文名（可选）:").grid(row=1, column=0, sticky="w", pady=5)
        cn_var = tk.StringVar()
        ttk.Entry(form, textvariable=cn_var, width=52).grid(row=1, column=1, sticky="we", pady=5)
        ttk.Label(form, text="类型:").grid(row=2, column=0, sticky="w", pady=5)
        kind_var = tk.StringVar(value=kind)
        ttk.Combobox(form, textvariable=kind_var, state="readonly", width=20,
                     values=tuple(packmod.DIR_NAMES)).grid(row=2, column=1, sticky="w", pady=5)
        ttk.Label(form, text="下载源:").grid(row=3, column=0, sticky="w", pady=5)
        url_var = tk.StringVar()
        ttk.Entry(form, textvariable=url_var, width=52).grid(row=3, column=1, sticky="we", pady=5)
        form.columnconfigure(1, weight=1)
        ttk.Label(top, text="下载源可填 GitHub 仓库（或 owner/repo）或 Modrinth 项目页，"
                            "例如 https://modrinth.com/resourcepack/modernity/versions\n"
                            "留空则只登记、不检查更新（仍可手动「设置下载源」补上）。",
                  style="Muted.TLabel", justify="left").pack(anchor="w", padx=10)

        def confirm():
            name = name_var.get().strip()
            if not name:
                messagebox.showerror("错误", "英文名不能为空")
                return
            try:
                pack_id = self.packs.add_custom({
                    "kind": kind_var.get(),
                    "name_en": name,
                    "name_cn": cn_var.get().strip(),
                    "source_url": url_var.get().strip(),
                    "aliases": [packmod.suggest_pack_name(pack_file.file_name)] if pack_file else [],
                })
            except Exception as e:
                messagebox.showerror("登记失败", str(e))
                return
            try:
                packmod.reconcile_installed(self.cfg, self.packs, kinds=[kind_var.get()])
            except Exception:
                pass
            self._log(f"已登记自定义包 {name}（id={pack_id}）")
            top.destroy()
            if parent is not None and parent.winfo_exists():
                parent.destroy()
            self.refresh_packs()

        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=10, pady=(8, 10))
        ttk.Button(bar, text="登记", command=confirm).pack(side="left", padx=2)
        ttk.Button(bar, text="取消", command=top.destroy).pack(side="right", padx=2)

    def _pack_menu(self, menu, iid=None):
        page = self.pack_nb.index('current')
        if page == 2:
            menu.add_command(label='关联已有条目', command=self.associate_selected_pack)
            menu.add_command(label='登记为自定义包', command=self.register_unmanaged_pack)
            menu.add_command(label='忽略选中', command=self.ignore_selected_packs)
            menu.add_command(label='恢复忽略', command=self.restore_ignored_packs)
            menu.add_command(label='重新扫描', command=self.refresh_packs)
            return
        menu.add_command(label="详情", command=self.show_pack_detail)
        menu.add_command(label='更新选中' if page == 0 else '安装', command=self.install_selected_packs)
        menu.add_command(label="设置下载源...",
                         command=lambda: self._selected_packs()
                         and self._pack_source_dialog(self._selected_packs()[0]))
        menu.add_command(label="选择下载资产...",
                         command=lambda: self._selected_packs()
                         and self._pack_asset_dialog(self._selected_packs()[0]))
        menu.add_command(label="打开下载页面", command=self.open_pack_page)
        menu.add_separator()
        menu.add_command(label="检查更新", command=self.check_pack_updates)
        if page == 0:
            menu.add_command(label='启用文件', command=lambda: self._change_pack_enabled(True))
            menu.add_command(label='禁用文件', command=lambda: self._change_pack_enabled(False))
            menu.add_command(label='锁定/解锁', command=self._toggle_pack_lock)
            menu.add_command(label='卸载', command=self.uninstall_selected_packs)
        menu.add_command(label="打开安装目录", command=self.open_pack_folder)
        menu.add_command(label="备份与恢复", command=self.pack_backup_dialog)
        menu.add_command(label="重新扫描", command=self.refresh_packs)

    # ---------- 已安装页 ----------
    def _merged_registry(self):
        """build_merged_registry 结果缓存：一次刷新内复用，搜索/状态栏不再重复扫盘。"""
        if self._merged_cache is None:
            self._merged_cache = updater.build_merged_registry(self.cfg, self.db, self.installed)
        return self._merged_cache

    def _debounce_inst_search(self):
        self._debounce("_inst_search_after", self._render_installed)

    def _debounce_add_search(self):
        self._debounce("_add_search_after", self.refresh_addable)

    def _debounce_um_search(self):
        self._debounce("_um_search_after", self.refresh_unmanaged)

    def _debounce(self, attr, fn):
        """搜索防抖：200ms 内连续输入只触发最后一次刷新；busy 时记挂起，
        操作结束后自动补执行（搜索词与列表不再不同步）。"""
        if self.busy:
            self._pending_debounce = fn
            return
        if getattr(self, attr, None):
            self.root.after_cancel(getattr(self, attr))
        setattr(self, attr, self.root.after(200, fn))

    def _inst_rows(self):
        """合并注册表 + 端别过滤 + 搜索 + 仅可更新过滤。"""
        merged = self._merged_registry()
        filt = self.side_filter.get()
        kw = self.search_var.get().strip().lower()
        only_upd = self.only_update.get()
        rows = []
        for m in merged:
            m = self._checked_status(m)
            if filt != "all" and m["install_side"] != filt:
                continue
            if only_upd and m["status"] != "update_avail":
                continue
            hay = " ".join((m["name_en"], m["name_cn"] or "", m["mod_id"],
                            *(st.get("file_name") or "" for st in m["sides"].values()))).lower()
            if kw and kw not in hay:
                continue
            rows.append(m)
        return rows

    def _current_check_items(self, mod_id):
        """本次检查中仍然有效的条目。

        检查之后在详情里更新、重新绑定来源、确认平台或锁定过的 MOD，旧结果不再代表
        它的状态（否则会一直显示过时的「需手动处理」），改用安装记录的状态。"""
        snapshot = getattr(self, "_checked_updates", None)
        if not snapshot:
            return []
        memo_key = (id(snapshot), id(getattr(self, "_merged_cache", None)))
        if getattr(self, "_check_memo_key", None) != memo_key:
            self._check_memo_key, self._check_memo = memo_key, {}
        if mod_id not in self._check_memo:
            items = [p for p in snapshot["plan"] if p["mod_id"] == mod_id]
            # 任一端过时就整体不用：只剩另一端的「已最新」会掩盖这一端的「可更新」
            stale = any(updater.validate_checked_updates(
                self.cfg, self.db, self.installed, snapshot, [p]) for p in items)
            self._check_memo[mod_id] = [] if stale else items
        return self._check_memo[mod_id]

    def _checked_status(self, mod):
        items = self._current_check_items(mod["mod_id"])
        if not items:
            entry = self.db.get(mod["mod_id"]) or {}
            if mod.get("status") == "installed" and entry.get("source_type") in (None, "", "manual"):
                # 无需检查即可知道：没有下载源就无法检测更新，直接提示去绑定
                return {**mod, "status": "no_source"}
            return mod
        mod = dict(mod)
        actions = {p["action"] for p in items}
        if any(p.get("no_source") for p in items):
            mod["status"] = "no_source"
        elif "update" in actions:
            mod["status"] = "update_avail"
        elif "error" in actions:
            mod["status"] = "query_failed"
            mod["latest_version"] = ""
        elif any("无法比较版本" in (p.get("note") or "") for p in items):
            mod["status"] = "unknown_version"
        elif "manual" in actions:
            mod["status"] = "manual"
        elif "manual_downgrade" in actions:
            mod["status"] = "local_newer"
        else:
            mod["status"] = "installed"
        return mod

    def refresh_installed(self):
        if not hasattr(self, "inst_tree"):
            return
        self._merged_cache = None  # 磁盘/数据库可能已变化
        self._render_installed()
        self._sync_update_button()  # 按钮数量跟随列表里的「可更新」

    @staticmethod
    def _name_cell(m) -> str:
        """名称列：中文名为主（括号附英文名），无中文名用英文名。"""
        cn, en = (m.get("name_cn") or "").strip(), m.get("name_en") or m["mod_id"]
        base = f"{cn}（{en}）" if cn and cn != en else en
        lock = "🔒" if m["locked"] else ""
        dup = " ⚠重复jar" if m.get("duplicates") else ""
        return base + lock + dup

    @staticmethod
    def _fmt_ver(v) -> str:
        """版本显示统一 v 前缀（解析结果自带 v 时不叠加，如 v1.85-Multi 不变 vv…）。"""
        v = str(v or "").strip()
        if not v:
            return ""
        if v[0] in "vV" and v[1:2].isdigit():
            return "v" + v[1:]
        return "v" + v if v[0].isdigit() else v

    @staticmethod
    def _display_version(local, latest):
        """已装版本与最新发布是同一版本、只是写法不同时（jar 自标 v1.85-Multi，
        发布标签 v1.85-Multiplayer），显示发布的完整名称，避免两列看起来不一致。"""
        if not local or not latest or local == latest:
            return local
        try:
            return latest if updater.compare(latest, local) == 0 else local
        except updater.VersionParseError:
            return local

    @staticmethod
    def _version_cell(m) -> str:
        """已装版本列：双端一致只显示一份；不一致或部分禁用时分别标注（✗=禁用）。"""
        def cell(side):
            st = m["sides"].get(side)
            if not st:
                return None
            return GuiApp._fmt_ver(GuiApp._display_version(st.get("version"), m.get("latest_version"))
                                   or "?") + ("" if st["enabled"] else "✗")
        c, s = cell("client"), cell("server")
        if c and s:
            return c if c == s else f"客 {c} / 服 {s}"
        return c or s or "—"

    def _open_inst_detail_selection(self):
        """回车键：打开当前选中已安装mod的详情。"""
        sel = self._selected_inst()
        if sel:
            self._show_inst_detail(sel[0])

    def _render_installed(self):
        """用（缓存的）注册表重绘已安装列表，尽量恢复选中与滚动位置。"""
        keep_sel = set(self.inst_tree.selection())
        keep_yview = self.inst_tree.yview()
        self._clear_mod_icon_targets(self.inst_tree)
        self.inst_tree.delete(*self.inst_tree.get_children())
        self.inst_rows = {}
        # 新手引导：两端目录均未配置时显示
        if not self.cfg.client_mods_dir and not self.cfg.server_mods_dir:
            self.guide.pack(fill="x", padx=6, pady=(0, 4), before=self.inst_tree_frame)
        else:
            self.guide.pack_forget()
        for i, m in enumerate(self._inst_rows()):
            status = m["status"]
            base = {"update_avail": "upd", "update_incompat": "incompat",
                    "disabled": "dis"}.get(status, "")
            # 锁定优先级最高：锁定的 mod 不会被"全部更新"动到，整行蓝紫提示"这个不会动"，
            # 状态列注明是否恰好有新版
            if m["locked"]:
                tags = ("locked",)
                if status == "update_avail":
                    status_txt = "可更新（已锁定）"
                elif status == "update_incompat":
                    status_txt = "有新版（可能不兼容，已锁定）"
                else:
                    status_txt = "已锁定"
            elif base == "upd":
                tags, status_txt = ("upd",), STATUS_CN[status]
            elif base == "incompat":
                tags, status_txt = ("incompat",), STATUS_CN[status]
            elif base == "dis":
                tags, status_txt = ("dis",), STATUS_CN["disabled"]
            else:
                tags = ("odd",) if i % 2 else ()
                status_txt = STATUS_CN.get(status, status)
            self.inst_tree.insert(
                "", "end", iid=m["mod_id"], tags=tags,
                values=(self._name_cell(m),
                        INSTALL_SIDE_CN.get(m["install_side"], m["install_side"]),
                        self._version_cell(m),
                        m["install_time"] or "—",
                        self._fmt_ver(m["latest_version"]),
                        status_txt))
            self.inst_rows[m["mod_id"]] = m
            self._set_mod_icon(self.inst_tree, m['mod_id'], self.db.get(m['mod_id']))
        # 底部状态栏（路径缩略显示，完整路径见设置页）
        merged = self._merged_registry()
        client = self._short_path(str(self.cfg.client_mods_dir or "未设置"))
        server = self._short_path(str(self.cfg.server_mods_dir or "未设置"))
        self._set_status(f"客户端: {client}   服务端: {server}   "
                         f"已装受管mod: {len(merged)} 个"
                         f"（显示 {len(self.inst_rows)} 个）")
        self._after_tree_fill(self.inst_tree)
        if keep_sel:
            self.inst_tree.selection_set([i for i in keep_sel if i in self.inst_rows])
        if keep_yview[0] > 0:
            self.inst_tree.yview_moveto(keep_yview[0])

    @staticmethod
    def _short_path(p: str, max_parts: int = 2) -> str:
        """状态栏用的路径缩略：保留盘符与最后两级目录（F:\…\instance\mods）。"""
        if not p or p == "未设置":
            return p
        path = Path(p)
        parts = path.parts
        if len(parts) <= max_parts + 1:
            return p
        return str(path.drive + "\\…\\" + "\\".join(parts[-max_parts:]))

    def _selected_inst(self):
        sel = self.inst_tree.selection()
        return [self.inst_rows[i] for i in sel if i in self.inst_rows]

    def check_updates(self):
        if self.busy:
            return
        if not self._dirs_ok():
            return
        self._checked_updates = None
        self._set_busy(True)
        self._log("开始检查更新（已安装且未锁定的mod）...")
        progress_cb = lambda done, total, name: self._push_progress(
            done, total, f"检查更新 {done}/{total}: {name}")
        self._run_async(
            lambda: updater.check_update_plan(self.cfg, self.db, self.installed,
                                              progress_cb=progress_cb),
            on_done=self._on_update_check_done)

    def _sync_update_button(self):
        """按列表中「可更新」的数量启用全部更新，与是否点过「检查更新」无关。"""
        if not hasattr(self, "btn_update_all"):
            return
        count = len(self._updatable_ids())
        self.btn_update_all.configure(text=f"全部更新 ({count})" if count else "全部更新",
                                      state="normal" if count and not self.busy else "disabled")

    def _on_update_check_done(self, snapshot):
        self._checked_updates = snapshot
        self._set_busy(False)
        if snapshot is None:
            return
        for item in snapshot["plan"]:
            side = "、".join(SIDE_LABELS[s] for s in item["sides"])
            note = item.get("note") or item["action"]
            if item["action"] == "update":
                note = f'{utils.vlabel(item["current_version"])} → {utils.vlabel(item["target_version"])} 可更新'
            self._log(f'{"[错误] " if item["action"] == "error" else ""}{side} {item["name"]}: {note}')
        counts = {action: len({p["mod_id"] for p in snapshot["plan"] if p["action"] == action})
                  for action in ("update", "uptodate", "manual", "manual_downgrade", "error")}
        self._log(f'检查完成：{counts["update"]} 个可自动更新，{counts["uptodate"]} 个已最新，'
                  f'{counts["manual"] + counts["manual_downgrade"]} 个需手动处理，'
                  f'{counts["error"]} 个查询失败。全部更新将使用本次结果。')
        self.refresh_installed()

    def _on_check_done(self, results):
        if results is None:
            self._set_busy(False)
            return
        self._set_busy(False)
        reg = updater.build_registry(self.cfg, self.db, self.installed)
        counts = updater.summarize_check(results, reg)
        for side, mod_id, info, err in sorted(results, key=lambda r: r[1]):
            entry = self.db.get(mod_id) or {}
            name = entry.get("name_en") or mod_id
            if err:
                self._log(f"[错误] {SIDE_LABELS[side]} {name}: {err}")
                continue
            if not info or not info.latest_version:
                self._log(f"{SIDE_LABELS[side]} {name}: {info.note if info else '无信息'}")
                continue
            cur = (reg[side].get(mod_id) or {}).get("version")
            st = updater.installed_status(reg[side].get(mod_id) or {}, info)
            if st == 'local_newer':
                self._log(f"{SIDE_LABELS[side]} {name}: 本地 {utils.vlabel(cur)} 高于上游 {utils.vlabel(info.latest_version)}，不会自动降级")
            elif st == 'update' and not info.candidates:
                self._log(f"{SIDE_LABELS[side]} {name}: 有新版 {utils.vlabel(info.latest_version)}，需手动选择资产或下载")
            elif st == "update":
                self._log(f"{SIDE_LABELS[side]} {name}: {utils.vlabel(cur)} → {utils.vlabel(info.latest_version)} 可更新")
            elif st == "uptodate":
                self._log(f"{SIDE_LABELS[side]} {name}: {utils.vlabel(cur)} 已最新")
            else:
                self._log(f"{SIDE_LABELS[side]} {name}: 当前{utils.vlabel(cur)}，最新{utils.vlabel(info.latest_version)}（请手动判断）")
            if info.note:
                self._log(f"  提示：{info.note}")
            if info.candidates is None and info.latest_version:
                self._log(f"  （{name} 无自动下载资产，需手动下载）")
        self._log(f"检查完成：{counts['update']} 个可自动更新，{counts['uptodate']} 个已最新，"
                  f"{counts['manual']} 个需手动处理，{counts['unknown']} 个无法比较，{counts['error']} 个查询失败")
        self.refresh_installed()


    def _show_update_plan_dialog(self, plan: list, on_confirm, *, checked_at=None, snapshot=None):
        """展示更新计划表格，用户一次确认后执行，不逐个弹窗打扰。"""
        if not plan:
            messagebox.showinfo("提示", "没有需要更新的 mod（全部已是最新或已锁定）。")
            return
        if checked_at is None:
            checked_at = time.monotonic()

        self._set_busy(True)
        top = self._dialog("确认更新计划", "760x450", modal=False)

        def on_destroy(event):
            if event.widget is top:
                self._set_busy(False)

        top.bind("<Destroy>", on_destroy, add="+")
        f = ttk.Frame(top)
        f.pack(fill="both", expand=True, padx=10, pady=8)

        # 统计
        updatable = [p for p in plan if p["action"] == "update"]
        ttk.Label(f, text=f"共检查 {len({p['mod_id'] for p in plan})} 个 mod，{len(updatable)} 项端别计划可更新（选用最新发布，含测试版）。",
                  font=FONT).pack(anchor="w", pady=(0, 6))

        cols = ("name", "sides", "cur", "target", "prerelease", "status")
        heads = ("Mod 名称", "端别", "当前版本", "目标版本", "测试版", "说明/状态")
        widths = (220, 80, 110, 110, 60, 150)

        tree_frame = ttk.Frame(f)
        tree_frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="browse")
        for c, h, w in zip(cols, heads, widths):
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor="w")
        tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(tree, tree_frame)

        for p in plan:
            side_txt = "、".join(SIDE_LABELS.get(s, s) for s in p["sides"])
            pre_txt = "✓ 是" if p["prerelease"] else "否"
            tree.insert("", "end", values=(
                p["name"], side_txt, p["current_version"],
                p["target_version"] or "—", pre_txt, p["note"]
            ))

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=10, pady=(0, 10))

        def execute():
            top.destroy()
            on_confirm(plan, checked_at=checked_at, snapshot=snapshot)

        label = (f"立即执行更新 ({len(updatable)} 项)" if updatable
                 else "查看检查结果")
        ttk.Button(btns, text=label, command=execute).pack(side="left")
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="right")

    def update_selected(self):
        sel = self._selected_inst()
        if not sel:
            messagebox.showinfo("提示", "请先选中要更新的mod（Ctrl可多选）")
            return
        if self.busy:
            return
        self._use_checked_updates({m["mod_id"] for m in sel})

    def _start_update_flow(self, mods, mode="pick"):
        """逐个处理：弹版本选择器 → 更新 → 下一个（单个mod失败不影响其他）。

        mode="recommend" 跳过版本选择器，直接用最新 GTNH 发布（含测试版）。
        """
        self._pending_updates = list(mods)
        self._update_total = len(mods)
        self._update_recommend = mode == "recommend"
        self._update_results = []
        self._set_busy(True)
        self._process_next_update()

    def _process_next_update(self):
        if not self._pending_updates:
            self._finish_updates()
            return
        m = self._pending_updates.pop(0)
        entry = self.db.get(m["mod_id"]) or {}
        idx = self._update_total - len(self._pending_updates)  # pop 后即第 idx 个（1-based）
        self._push_progress(idx, self._update_total,
                            f"批量更新 {idx}/{self._update_total}: {m['name_en']}")
        if getattr(self, "_update_recommend", False):
            self._run_update_one(m, None)  # 推荐模式：跳过版本选择器
            return
        self._log(f"正在获取 {m['name_en']} 的可用版本列表...")
        self._run_async(
            lambda: updater.list_install_options(entry, self.cfg, self.db, force=True),
            on_done=lambda result: self._on_versions_for_update(result, m))

    def _on_versions_for_update(self, result, m):
        if result is None:
            self._log(f"[错误] {m['name_en']}: 获取版本列表失败，已跳过")
            self._process_next_update()
            return
        options, err = result
        if err:
            self._log(f"[错误] {m['name_en']}: 获取版本列表失败（{err}），已跳过")
            self._process_next_update()
            return
        if not options:
            # manual/curseforge 源无版本列表 → 直接更新到最新
            self._run_update_one(m, None, prefetched=result)
            return
        cur = m["sides"].get("client") or next(iter(m["sides"].values()))
        ver = self._version_picker(options, current=cur["version"], prefer_latest=True,
                                   title=f"选择要更新到的版本 - {m['name_en']}")
        if ver is None:
            self._log(f"已跳过 {m['name_en']}（未选择版本）")
            self._process_next_update()
            return
        # update_mod 的预取参数固定为 (options, error)，不能只传 options 列表；
        # 否则版本数大于 2 时会在内部解包时报 too many values to unpack。
        self._run_update_one(m, ver, prefetched=result)

    def _run_update_one(self, m, ver, prefetched=None):
        self._set_busy(True)

        def job():
            out = []
            for side in m["sides"]:
                try:
                    r = updater.update_mod(self.cfg, self.db, self.installed,
                                           m["mod_id"], side, version=ver,
                                           progress_cb=self._download_progress_cb(
                                               f"下载 {m['name_en']}"),
                                           prefetched=prefetched)
                except Exception as e:  # 单个mod异常不影响其他
                    r = {"action": "error", "error": str(e)}
                r["side"], r["mod_id"], r["name"] = side, m["mod_id"], m["name_en"]
                out.append(r)
            return out

        def done(rs):
            self._update_results.extend(rs or [])
            self._process_next_update()
        self._run_async(historymod.job(self, job, "更新所选 MOD"), on_done=done)

    def _finish_updates(self):
        self._on_update_done(self._update_results)

    def update_all(self):
        if self.busy:
            return
        self._use_checked_updates()

    def _updatable_ids(self) -> set:
        """列表中标为「可更新」的 MOD（未锁定、已启用）；全部更新按钮以此为准。"""
        return {m["mod_id"] for m in map(self._checked_status, self._merged_registry())
                if m["status"] == "update_avail" and not m.get("locked")}

    def _use_checked_updates(self, target_ids=None, *, allow_fetch=True):
        """全部更新 / 更新选中。

        列表里有「可更新」就能用，不要求先点「检查更新」：本次会话已有下载信息且
        本地状态未变的条目直接使用；缺少或已过时的条目先只针对它们获取下载信息，
        再统一展示确认表。"""
        wanted = set(target_ids) if target_ids is not None else self._updatable_ids()
        if not wanted:
            messagebox.showinfo("没有可更新的 MOD", "列表中没有标记为「可更新」的 MOD。")
            return
        snapshot = getattr(self, "_checked_updates", None)
        covered = {p["mod_id"] for p in snapshot["plan"]} if snapshot else set()
        plan = deepcopy([p for p in snapshot["plan"] if p["action"] == "update"
                         and p["mod_id"] in wanted]) if snapshot else []
        plan, changed = (updater.split_checked_updates(self.cfg, self.db, self.installed, snapshot, plan)
                         if snapshot else ([], []))
        need = (wanted - covered) | {p["mod_id"] for p in changed}
        if need and allow_fetch:
            self._fetch_then_update(need, target_ids)
            return
        if not plan:
            messagebox.showinfo("没有可自动更新的项目",
                                "这些 MOD 当前没有可自动安装的更新（可能已是最新、需手动处理或查询失败），"
                                "请查看列表状态和操作日志。")
            return
        self._log(f'准备更新 {len({p["mod_id"] for p in plan})} 个 MOD。')
        self._show_update_plan_dialog(plan, self._execute_update_plan,
                                      checked_at=snapshot["checked_at"], snapshot=snapshot)

    def _fetch_then_update(self, mod_ids, target_ids):
        """只为需要的 MOD 获取最新下载信息，完成后进入确认表。"""
        self._set_busy(True)
        self._log(f"正在获取 {len(mod_ids)} 个 MOD 的最新下载信息...")
        progress_cb = lambda done, total, name: self._push_progress(
            done, total, f"获取下载信息 {done}/{total}: {name}")

        def done(fresh):
            self._set_busy(False)
            if fresh is None:
                return
            self._merge_checked_updates(fresh, mod_ids)
            self.refresh_installed()
            self._use_checked_updates(target_ids, allow_fetch=False)

        self._run_async(lambda: updater.check_update_plan(
            self.cfg, self.db, self.installed, progress_cb=progress_cb,
            target_mod_ids=set(mod_ids)), on_done=done)

    def _merge_checked_updates(self, fresh, mod_ids):
        """用新获取的结果替换这些 MOD 的旧条目，其余条目保留。"""
        old = getattr(self, "_checked_updates", None)
        if not old:
            self._checked_updates = fresh
            return
        keep = [p for p in old["plan"] if p["mod_id"] not in mod_ids]
        context = {k: v for k, v in old["context"].items() if k[1] not in mod_ids}
        context.update(fresh["context"])
        self._checked_updates = {"plan": keep + fresh["plan"], "checked_at": fresh["checked_at"],
                                 "context": context}

    def _execute_update_plan(self, plan: list, *, checked_at=None, snapshot=None):
        """一次确认后执行计划中的所有更新项，消除二次联网与多余弹窗。"""
        reason = updater.validate_checked_updates(self.cfg, self.db, self.installed, snapshot, plan)
        if reason:
            self._checked_updates = None
            self._set_busy(False)
            self._sync_update_button()
            messagebox.showinfo("需要重新检查", reason)
            return
        # 只消费本次执行的条目；其余检查结果仍可用于「全部更新」/「更新选中」
        done_ids = {p["mod_id"] for p in plan}
        self._checked_updates = {**snapshot, "plan": [p for p in snapshot["plan"]
                                                      if p["mod_id"] not in done_ids]}
        updatable = [p for p in plan if p["action"] == "update"]
        self._set_busy(True)
        self._log(f"开始执行更新计划（共 {len(updatable)} 项端别计划）...")

        def job():
            results = []
            update_index = 0
            for p in plan:
                if p["action"] != "update":
                    for side in p["sides"]:
                        if getattr(self, "history", None) is not None and p["action"] in (
                                "error", "manual", "manual_downgrade"):
                            self.history.event("应用检查出的更新", {"action": p["action"]},
                                               item_id=p["mod_id"], side=side)
                        results.append({"action": p["action"], "side": side,
                                        "mod_id": p["mod_id"], "name": p["name"],
                                        "note": p.get("note"), "error": p.get("note")})
                    continue
                update_index += 1
                self._push_progress(update_index, len(updatable),
                                    f"更新中 {update_index}/{len(updatable)}: {p['name']}")
                for side in p["sides"]:
                    try:
                        r = updater.update_mod(
                            self.cfg, self.db, self.installed, p["mod_id"], side,
                            # 自动计划仍需按此刻的本地版本比较，不能变成强制降级/重装。
                            version=None,
                            progress_cb=self._download_progress_cb(f"下载 {p['name']}"),
                            prefetched=p["prefetched"]
                        )
                    except Exception as e:
                        r = {"action": "error", "error": str(e)}
                    r["side"], r["mod_id"], r["name"] = side, p["mod_id"], p["name"]
                    results.append(r)
            return results

        self._run_async(historymod.job(self, job, "应用检查出的更新"), on_done=lambda rs: self._on_update_done(rs or []))

    def _offer_open_download_page(self, entry):
        """manual 源的引导闭环：询问是否打开下载页（对齐 CLI）。"""
        urls = (entry or {}).get("urls") or {}
        url = updater.current_source_url(entry or {}) or urls.get("preferred") or urls.get("github") or urls.get("curseforge")
        if url and messagebox.askyesno("需要手动下载", f"打开下载页面？\n{url}"):
            webbrowser.open(url)

    @staticmethod
    def _manual_download_links(entries):
        items, seen = [], set()
        for entry in entries:
            urls = entry.get('urls') or {}
            url = (updater.current_source_url(entry) or urls.get('preferred')
                   or urls.get('github') or urls.get('curseforge'))
            if url and url not in seen:
                seen.add(url)
                items.append((entry.get('name_en') or entry.get('id') or '下载页面', url))
        return items

    def _on_update_done(self, results):
        self._set_busy(False)
        n_ok = 0
        for r in results:
            name = r.get("name") or r.get("mod_id", "?")
            label = SIDE_LABELS.get(r.get("side", "?"), r.get("side", "?"))
            if r["action"] == "updated":
                n_ok += 1
                self._log(f"已更新 {label} {name}: {utils.vlabel(r['from'])} → {utils.vlabel(r['to'])}")
                if r.get("body"):
                    self._log(f"  更新日志: {r['body'][:200]}…")
                if r.get("warning"):
                    self._log(f"  [端别提示] {r['warning']}")
            elif r["action"] == "uptodate":
                self._log(f"{label} {name}: {r.get('note') or '已是最新'}")
            elif r["action"] in ("manual", "manual_downgrade"):
                self._log(f"{label} {name}: {r.get('note') or '需手动下载'}")
            elif r["action"] == "skipped_incompatible":
                self._log(f"[跳过] {label} {name}: {r.get('note')}")
            else:
                self._log(f"[错误] {label} {name}: {r.get('error')}")
                if r.get("warning"):
                    self._log(f"  [端别提示] {r['warning']}")
            if r.get("leftover"):
                self._log(f"[提示] {label} 旧版本文件被占用未能移除: {'、'.join(r['leftover'])}"
                          "（请关闭游戏/服务端后右键「清理重复jar」）")
        self._log(f"完成：成功更新 {n_ok} 个端别操作")
        self.refresh_all()
        if results:
            self._update_summary_dialog(results)

    def _update_summary_dialog(self, results):
        """批量更新完成后的摘要窗：成功/失败/需手动分组，可看完整更新日志。"""
        groups = {"updated": [], "error": [], "manual": [], "uptodate": []}
        for r in results:
            name = f"{SIDE_LABELS.get(r.get('side', '?'), '?')} {r.get('name') or r.get('mod_id', '?')}"
            if r["action"] == "updated":
                groups["updated"].append((name, r))
            elif r["action"] in ("manual", "manual_downgrade", "skipped_incompatible"):
                groups["manual"].append((name + f"：{r.get('note') or '需手动'}", r))
            elif r["action"] == "uptodate":
                groups["uptodate"].append((name, r))
            else:
                groups["error"].append((name + f"：{r.get('error') or '失败'}", r))
        top = tk.Toplevel(self.root)
        top.bind("<Escape>", lambda _e: top.destroy())
        top.title("批量更新完成")
        top.geometry("720x480")
        top.transient(self.root)
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        t = tk.Text(frame, wrap="word", font=FONT)
        t.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(t, frame)

        def section(title, items, with_body=False):
            if not items:
                return
            nl = chr(10)
            t.insert("end", f"■ {title}（{len(items)} 个）" + nl, "h")
            for name, r in items:
                t.insert("end", "  ● " + name + nl)
                if with_body and r.get("body"):
                    indented = nl + "    ".join(("    " + r["body"].strip()[:600]).split(nl))
                    t.insert("end", "    " + indented.strip() + nl)
            t.insert("end", nl)
        t.tag_configure("h", font=(FONT[0], FONT[1], "bold"))
        section("已更新", groups["updated"], with_body=True)
        section("已是最新", groups["uptodate"])
        section("需手动处理", groups["manual"])
        section("失败", groups["error"])
        n_upd = len(groups["updated"])
        n_fail = len(groups["error"]) + len(groups["manual"])
        t.insert("end", f"合计：成功 {n_upd}，已最新 {len(groups['uptodate'])}，"
                        f"需手动 {len(groups['manual'])}，失败 {len(groups['error'])}")
        t.configure(state="disabled")
        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right")
        manual_entries = self._manual_download_links(
            [r.get('entry') for _name, r in groups['manual'] if r.get('entry')])
        if manual_entries:
            ttk.Button(btns, text="打开手动处理下载页",
                       command=lambda: self._open_link_items(manual_entries)).pack(side="left")

    def _check_not_busy(self) -> bool:
        """操作前检查；busy 时给出反馈而不是静默吞掉。"""
        if self.busy:
            messagebox.showinfo("提示", "有操作正在进行，请等它完成后再试")
            return False
        return True

    def toggle_selected(self):
        sel = self._selected_inst()
        if not sel:
            messagebox.showinfo("提示", "请先选中要切换的mod")
            return
        if not self._check_not_busy():
            return
        # 确认框在主线程弹；文件操作移后台线程（不冻结界面、不与更新并发）
        jobs = []
        for m in sel:
            want = not all(st["enabled"] for st in m["sides"].values())
            if not want and self.cfg.data.get("core_mod_confirm") \
                    and not messagebox.askyesno("确认", f"禁用 {m['name_en']}？\n（影响端别：{INSTALL_SIDE_CN[m['install_side']]}）"):
                return
            jobs.append((m, want))
        self._set_busy(True)

        def job():
            out = []
            for m, want in jobs:
                for side in m["sides"]:
                    r = updater.set_enabled(self.cfg, self.db, self.installed,
                                            m["mod_id"], side, want)
                    out.append((want, side, m["name_en"], r))
            return out

        def done(out):
            self._set_busy(False)
            for want, side, name, r in out:
                if r["action"] in ("enabled", "disabled"):
                    self._log(f"已{'启用' if want else '禁用'} {SIDE_LABELS[side]} {name}")
                elif r["action"] != "unchanged":
                    self._log(f"[错误] {SIDE_LABELS[side]} {name}: {r.get('error')}")
            self.refresh_installed()
        self._run_async(historymod.job(self, job, "批量切换启用状态"), on_done=done)

    def toggle_one_side(self, m, side, enable):
        """按端别单独启用/禁用（双端安装的mod）。"""
        if not self._check_not_busy():
            return
        self._set_busy(True)

        def job():
            return updater.set_enabled(self.cfg, self.db, self.installed,
                                       m["mod_id"], side, enable)

        def done(r):
            self._set_busy(False)
            if r["action"] in ("enabled", "disabled"):
                self._log(f"已{'启用' if enable else '禁用'} {SIDE_LABELS[side]} {m['name_en']}")
            elif r["action"] != "unchanged":
                self._log(f"[错误] {SIDE_LABELS[side]} {m['name_en']}: {r.get('error')}")
            self.refresh_installed()
        self._run_async(job, on_done=done)

    def lock_selected(self):
        sel = self._selected_inst()
        if not sel:
            messagebox.showinfo("提示", "请先选中mod")
            return
        if not self._check_not_busy():
            return
        jobs = [(m, not m["locked"]) for m in sel]
        self._set_busy(True)

        def job():
            out = []
            for m, new in jobs:
                for side in m["sides"]:
                    updater.set_lock(self.installed, m["mod_id"], side, new)
                out.append((m["name_en"], new))
            return out

        def done(out):
            self._set_busy(False)
            for name, new in out:
                self._log(f"{name}: 已{'锁定' if new else '解锁'}（两端同步）")
            self.refresh_installed()
        self._run_async(historymod.job(self, job, "批量切换更新锁定"), on_done=done)

    def exclude_selected(self):
        sel = self._selected_inst()
        if not sel:
            messagebox.showinfo("提示", "请先选中要剔除的mod")
            return
        if not self._check_not_busy():
            return
        names = "、".join(m["name_en"] for m in sel)
        if not messagebox.askyesno("确认", f"从受管列表剔除 {names}？\n"
                                    "（不会删除文件；可在「未受管MOD」页的“恢复已排除文件”中恢复显示）"):
            return
        self._set_busy(True)

        def job():
            return [(m["name_en"],
                     updater.exclude_installed(self.cfg, self.db, self.installed, m["mod_id"]))
                    for m in sel]

        def done(out):
            self._set_busy(False)
            for name, files in out:
                self._log(f"已剔除 {name}: {', '.join(files) or '无文件'}")
            self.refresh_all()
        self._run_async(historymod.job(self, job, "批量排除受管内容"), on_done=done)

    def delete_selected(self):
        sel = self._selected_inst()
        if not sel:
            messagebox.showinfo("提示", "请先选中要删除的mod")
            return
        if not self._check_not_busy():
            return
        names = "\n".join("  " + m["name_en"]
                          + f"（{INSTALL_SIDE_CN[m['install_side']]}）" for m in sel)
        if not messagebox.askyesno(
                "确认删除",
                f"删除选中的 {len(sel)} 个mod？\n{names}\n\n"
                "jar 会移入 data/backup 备份目录并加 .deleted 后缀，可手动恢复"):
            return
        self._set_busy(True)

        def job():
            return [(m["name_en"],
                     updater.delete_mod(self.cfg, self.db, self.installed, m["mod_id"]))
                    for m in sel]

        def done(out):
            self._set_busy(False)
            for name, r in out:
                if r["action"] == "deleted":
                    for d in r["deleted"]:
                        self._log(f"已删除 {d}")
                if r.get("error"):
                    self._log(f"[错误] 删除 {name}: {r['error']}")
            self.refresh_all()
        self._run_async(historymod.job(self, job, "批量移除 MOD 至备份"), on_done=done)

    def open_link_selected(self):
        sel = self._selected_inst()
        items = []
        for m in sel:
            entry = self.db.get(m["mod_id"]) or {}
            url = (entry.get("urls") or {}).get("github") or (entry.get("urls") or {}).get("curseforge")
            if url:
                items.append((m["name_en"], url))
        self._open_link_items(items)

    def _open_link_items(self, items):
        """单个直接打开；多个弹链接清单（避免一次炸开 N 个浏览器标签）。"""
        if not items:
            messagebox.showinfo("提示", "选中的mod没有可用下载链接")
            return
        if len(items) == 1:
            webbrowser.open(items[0][1])
            self._log(f"已打开下载页: {items[0][0]}")
            return
        top = self._dialog(f"链接清单（{len(items)} 个）", "680x380")
        ttk.Label(top, text="双击行打开；「复制全部链接」可批量粘贴。").pack(
            anchor="w", padx=8, pady=(8, 2))
        lb = tk.Listbox(top, width=92, height=14, font=FONT, exportselection=False)
        lb.pack(fill="both", expand=True, padx=8, pady=4)
        for label, url in items:
            lb.insert("end", f"{label} - {url}")

        def open_sel():
            i = lb.curselection()
            if i:
                webbrowser.open(items[i[0]][1])
                self._log(f"已打开下载页: {items[i[0]][0]}")
        lb.bind("<Double-Button-1>", lambda _e: open_sel())
        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(btns, text="打开选中", command=open_sel).pack(side="left")

        def copy_all():
            text = (chr(10) + "").join(u for _, u in items)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._log(f"已复制 {len(items)} 个链接到剪贴板")
        ttk.Button(btns, text="复制全部链接", command=copy_all).pack(side="left", padx=6)
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right")

    def _open_link_mod(self, m):
        entry = self.db.get(m["mod_id"]) or {}
        url = (entry.get("urls") or {}).get("github") or (entry.get("urls") or {}).get("curseforge")
        if url:
            webbrowser.open(url)
            self._log(f"已打开 {m['name_en']} 下载页")
        else:
            self._log(f"{m['name_en']} 没有可用下载链接")

    def _check_single(self, m):
        """右键：只检查这一个mod的更新。"""
        if self.busy:
            return
        # 只让这个 MOD 的旧检查结果失效，其余条目仍可「全部更新」
        snapshot = self._checked_updates
        if snapshot:
            self._checked_updates = {**snapshot, "plan": [
                p for p in snapshot["plan"] if p["mod_id"] != m["mod_id"]]}
        self._set_busy(True)
        self._log(f"检查更新: {m['name_en']}...")
        self._run_async(
            lambda: updater.check_updates(self.cfg, self.db, self.installed,
                                          only={m["mod_id"]}, force=True),
            on_done=self._on_check_done)

    def _on_inst_double(self, event):
        # 双击 → 查看详情（与可添加页一致；资源管理器定位在右键菜单）
        iid = self.inst_tree.identify_row(event.y)
        m = self.inst_rows.get(iid)
        if m:
            self._show_inst_detail(m)

    # ---------- 右键菜单 ----------
    def _inst_menu(self, menu, iid):
        m = self.inst_rows.get(iid)
        if not m:
            menu.add_command(label="（未选中mod）", state="disabled")
            return
        self._add_target_menu(menu, self.db.get(m["mod_id"]))
        sel = self._selected_inst()
        multi = len(sel) > 1
        tag = f"（选中{len(sel)}个）" if multi else ""
        menu.add_command(label="查看详情", command=lambda: self._show_inst_detail(m))
        menu.add_command(label=f"检查更新: {m['name_en']}", command=lambda: self._check_single(m))
        if multi:
            menu.add_command(label=f"批量更新{tag}",
                             command=lambda: self._start_update_flow(list(sel)))
        else:
            menu.add_command(label="更新...", command=lambda: self._start_single_update(m))
        if multi:
            menu.add_command(label=f"回滚到更新前版本{tag}",
                             command=lambda: self._rollback_mods(list(sel)))
        else:
            menu.add_command(label="回滚到更新前版本...",
                             command=lambda: self._rollback_mods([m]))
        if multi:
            # 多选时批量操作（与单选同菜单，按选中数标注）
            menu.add_command(label=f"启用/禁用{tag}", command=self.toggle_selected)
            menu.add_command(label=f"锁定/解锁{tag}", command=self.lock_selected)
            menu.add_command(label=f"打开下载页{tag}", command=self.open_link_selected)
        else:
            menu.add_command(label="启用/禁用", command=self.toggle_selected)
            menu.add_command(label="锁定/解锁", command=self.lock_selected)
            menu.add_command(label="打开下载页", command=lambda: self._open_link_mod(m))
            menu.add_command(label="浏览备份…", command=lambda: self._backup_dialog(m))
        # 双端安装时可按端别单独启停（对齐 CLI 能力）
        if not multi and len(m["sides"]) > 1:
            sub2 = tk.Menu(menu, tearoff=0)
            for s, st in m["sides"].items():
                want = not st["enabled"]
                label = f"{'禁用' if st['enabled'] else '启用'}（{SIDE_LABELS[s]}）"
                sub2.add_command(label=label,
                                 command=lambda s=s, w=want: self.toggle_one_side(m, s, w))
            menu.add_cascade(label="按端别启用/禁用", menu=sub2)
        menu.add_separator()
        sides = list(m["sides"])
        if len(sides) == 1:
            menu.add_command(label=f"在资源管理器中打开（{SIDE_LABELS[sides[0]]}）",
                             command=lambda: self.reveal_mod(m, sides[0]))
        else:
            sub = tk.Menu(menu, tearoff=0)
            for s in sides:
                sub.add_command(label=SIDE_LABELS[s],
                                command=lambda s=s: self.reveal_mod(m, s))
            menu.add_cascade(label="在资源管理器中打开", menu=sub)
        menu.add_separator()
        if multi:
            menu.add_command(label=f"删除mod...{tag}", command=self.delete_selected)
            menu.add_command(label=f"从列表剔除{tag}", command=self.exclude_selected)
        else:
            menu.add_command(label="删除mod...", command=self.delete_selected)
            menu.add_command(label="从列表剔除", command=self.exclude_selected)
        if m.get("duplicates"):
            menu.add_separator()
            menu.add_command(label=f"清理重复jar（{sum(len(v) for v in m['duplicates'].values())}个）",
                             command=lambda: self._cleanup_dups(m))

    def _backup_overview_dialog(self):
        """全局备份总览：跨mod列出全部备份，支持定位与删除。"""
        top = self._dialog("备份管理（全部）", "880x480")
        summary = tk.StringVar()
        ttk.Label(top, textvariable=summary,
                  font=FONT).pack(anchor="w", padx=8, pady=(8, 2))
        ttk.Label(top, text="选中一行后定位备份，或双击直接定位；删除仅处理选中的文件。",
                  font=FONT).pack(anchor="w", padx=8, pady=(0, 4))
        cols = ("side", "mod", "file", "time", "size")
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=4)
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        for c, h, w in zip(cols, ("端别", "mod", "备份文件", "备份时间", "大小(KB)"),
                           (70, 200, 380, 120, 70)):
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor="w")
        tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(tree, frame)

        def reload_rows():
            keep = set(tree.selection())
            tree.delete(*tree.get_children())
            data = updater.list_backups(self.cfg)
            n, total_bytes = 0, 0
            for side in ("client", "server"):
                for mod, files in data.get(side, {}).items():
                    for p in files:
                        try:
                            stat = p.stat()
                            stamp = re.match(r"^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_", p.name)
                            ts = (f"{stamp[1]}-{stamp[2]}-{stamp[3]} {stamp[4]}:{stamp[5]}:{stamp[6]}"
                                  if stamp else self._fmt_time(stat.st_ctime))
                            kb = stat.st_size // 1024
                            total_bytes += stat.st_size
                        except OSError:
                            ts, kb = "?", "?"
                        entry = self.db.get(mod) or {}
                        label = entry.get("name_cn") or entry.get("name_en") or mod
                        tree.insert("", "end", iid=f"{side}|{mod}|{p}",
                                    values=(SIDE_LABELS[side], label, p.name, ts, kb))
                        n += 1
            tree.selection_set([iid for iid in keep if tree.exists(iid)])
            summary.set(f"共 {n} 个备份，合计 {total_bytes / (1024 * 1024):.1f} MB")
            return n

        reload_rows()

        def selected():
            got = []
            for iid in tree.selection():
                side, mod, path = iid.split("|", 2)
                got.append((side, mod, Path(path)))
            return got

        def do_reveal():
            got = selected()
            if len(got) != 1:
                messagebox.showinfo("选择备份", "请先选择一个备份文件，再点击定位；也可以双击一行。", parent=top)
                return
            self._reveal(got[0][2])

        def double_click(event):
            iid = tree.identify_row(event.y)
            if iid:
                tree.selection_set(iid)
                do_reveal()

        tree.bind("<Double-Button-1>", double_click)
        tree.bind("<Return>", lambda _event: do_reveal())

        def do_delete():
            if self.busy:
                messagebox.showinfo("提示", "有更新/安装正在进行，请等它完成后再删除")
                return
            got = selected()
            if not got:
                messagebox.showinfo("选择备份", "请先选择要删除的备份文件。", parent=top)
                return
            if not messagebox.askyesno("删除备份",
                                       f"删除选中的 {len(got)} 个备份文件？（不可恢复）"):
                return
            n = 0
            for side, mod, p in got:
                try:
                    p.unlink()
                    n += 1
                    self._log(f"已删除备份 {side}/{mod}: {p.name}")
                except OSError as e:
                    messagebox.showerror("删除失败", f"{p.name}: {e}")
            if n:
                reload_rows()
                self._log(f"已删除 {n} 个备份文件")

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(btns, text="定位选中备份", command=do_reveal).pack(side="left")
        ttk.Button(btns, text="打开备份目录", command=lambda: self._reveal(self.cfg.backup_dir)).pack(side="left", padx=6)
        ttk.Button(btns, text="删除选中", command=do_delete).pack(side="left", padx=6)
        ttk.Button(btns, text="刷新", command=reload_rows).pack(side="left", padx=6)
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right")

    def _show_inst_detail(self, m):
        """已安装 mod 的详情窗口：端别版本/文件、远端最新、wiki 详情。"""
        e = self.db.get(m["mod_id"]) or {}
        src = updater.current_source_url(e)
        lines = [
            f"名称: {m['name_en']} {m.get('name_cn') or ''}",
            f"分类: {m.get('group')} / {m.get('category')}",
            f"安装端别: {INSTALL_SIDE_CN.get(m.get('install_side'), '?')}",
            f"状态: {STATUS_CN.get(m.get('status'), m.get('status'))}"
            + ("（已锁定，跳过检查更新）" if m.get("locked") else ""),
            f"下载源: {src or '（无）'}",
        ]
        for side in SIDES:
            st = m["sides"].get(side)
            if not st:
                continue
            dups = list(st.get("duplicates") or [])
            lines.append(f"\n{SIDE_LABELS[side]}绑定的jar（{1 + len(dups)}个）:")
            lines.append(f"  ● {st.get('file_name')}（当前使用 {utils.vlabel(st.get('version'))}）")
            for d in dups:
                lines.append(f"  ○ {d}（重复，建议清理）")
            if st.get("latest_version"):
                lines.append(f"  远端最新: {utils.vlabel(st['latest_version'])}")
        if e.get("desc"):
            lines.append(f"\n简介:\n{e['desc']}")
        if e.get("detail"):
            lines.append(f"\n详细信息:\n{e['detail']}")
        top = self._dialog(f"{m['name_en']} {m.get('name_cn') or ''}", "680x460")
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        t = tk.Text(frame, wrap="word", font=FONT)
        t.insert("1.0", "\n".join(lines))
        t.configure(state="disabled")
        t.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(t, frame)
        # 操作按钮（更新/回滚/下载页/定位），先关窗再触发避免模态叠加
        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        first_side = next(iter(m["sides"]), "client")
        ttk.Button(btns, text="更新…",
                   command=lambda: (top.destroy(), self._start_single_update(m))
                   ).pack(side="left")
        ttk.Button(btns, text="回滚…",
                   command=lambda: (top.destroy(), self._rollback_mods([m]))
                   ).pack(side="left", padx=6)
        entry = self.db.get(m["mod_id"]) or {}
        url = updater.current_source_url(entry) or (entry.get("urls") or {}).get("curseforge")
        if url:
            ttk.Button(btns, text="打开下载页",
                       command=lambda u=url: webbrowser.open(u)).pack(side="left", padx=6)
        ttk.Button(btns, text="打开目录",
                   command=lambda: self.reveal_mod(m, first_side)).pack(side="left", padx=6)
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right")

    def _backup_dialog(self, m):
        """备份管理：列出该mod的全部备份，可恢复任意版本（对齐 CLI 菜单9）。"""
        by_side = updater.list_backups(self.cfg)
        rows = [(side, p) for side in ("client", "server")
                for p in by_side.get(side, {}).get(m["mod_id"], [])]
        top = self._dialog(f"备份管理 - {m['name_en']}", "720x400")
        ttk.Label(top, text="按备份时间倒序；选中一份后点「恢复」，当前文件会先自动备份。",
                  font=FONT).pack(anchor="w", padx=8, pady=(8, 2))
        cols = ("side", "file", "time")
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=4)
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="browse")
        for c, h, w in zip(cols, ("端别", "备份文件", "备份时间"), (80, 440, 140)):
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor="w")
        tree.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(tree, frame)
        for side, p in rows:
            try:
                ts = self._fmt_time(p.stat().st_mtime)
            except OSError:
                ts = "?"
            tree.insert("", "end", iid=f"{side}|{p}",
                        values=(SIDE_LABELS[side], p.name, ts))
        if not rows:
            tree.insert("", "end", values=("—", "（暂无备份）", "—"))

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        sel_var = {"p": None}

        def selected():
            iid = tree.selection()[0] if tree.selection() else None
            if not iid:
                return None
            side, _, path = iid.partition("|")
            return side, Path(path)

        def do_restore():
            # 对话框可能开着时后台开始了更新（如"全部更新"），恢复必须避开并发
            if self.busy:
                messagebox.showinfo("提示", "有更新/安装正在进行，请等它完成后再恢复")
                return
            got = selected()
            if not got:
                return
            side, path = got
            if not messagebox.askyesno(
                    "确认恢复",
                    f"恢复 {SIDE_LABELS[side]} 的 {path.name}？\n当前文件会先自动备份。"):
                return
            self._set_busy(True)

            def job():
                return updater.restore_backup(self.cfg, self.db, self.installed,
                                              side, path)

            def done(r):
                self._set_busy(False)
                if r["action"] == "restored":
                    self._log(f"已恢复 {m['name_en']}（{SIDE_LABELS[side]}）→ {r['file']}")
                    top.destroy()
                    self.refresh_installed()
                else:
                    messagebox.showerror("恢复失败", r.get("error") or "未知错误")
            self._run_async(job, on_done=done)

        def do_reveal():
            got = selected()
            if got:
                self._reveal(got[1])

        ttk.Button(btns, text="恢复选中备份", command=do_restore).pack(side="left")
        ttk.Button(btns, text="在资源管理器中打开", command=do_reveal).pack(side="left", padx=6)
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right")

    def _cleanup_dups(self, m):
        dups = []
        for side, names in (m.get("duplicates") or {}).items():
            dups += [f"{SIDE_LABELS[side]}: {n}" for n in names]
        msg = (f"清理 {m['name_en']} 的重复jar？\n"
               "（保留最近一次安装/回滚的版本，其余备份到 data/backup 后移除）\n\n"
               f"将清理:\n  " + ("\n  ".join(dups) or "无"))
        if not messagebox.askyesno("确认", msg):
            return
        r = updater.cleanup_duplicates(self.cfg, self.db, self.installed, m["mod_id"])
        for k in r.get("kept") or []:
            self._log(f"保留 {k}")
        if r["action"] == "cleaned":
            for c in r["cleaned"]:
                self._log(f"已清理重复jar {c}")
        else:
            self._log(f"{m['name_en']} 没有需要清理的重复jar")
        for s in r.get("skipped") or []:
            self._log(f"[提示] {s} 未能移除（文件被占用？请关闭游戏/服务端后重试）")
        self.refresh_all()

    def _start_single_update(self, m):
        if self.busy:
            return
        if not messagebox.askyesno("确认", f"更新 {m['name_en']}（所有已装端别）？"):
            return
        self._start_update_flow([m])

    def _rollback_mods(self, mods):
        """一键回滚：恢复每端最近一次更新/替换前的备份 jar。"""
        if self.busy:
            return
        names = "、".join(m["name_en"] for m in mods)
        if not messagebox.askyesno("确认", f"回滚 {names} 到更新前版本？\n"
                                   "（取两端最近一次更新/替换前的备份；"
                                   "双端会恢复到同一版本，当前版本会先备份）"):
            return
        self._set_busy(True)
        self._log(f"开始回滚 {names} ...")

        def job():
            out = []
            for m in mods:
                for r in updater.rollback_mod(self.cfg, self.db, self.installed,
                                              m["mod_id"]):
                    r["mod_id"], r["name"] = m["mod_id"], m["name_en"]
                    out.append(r)
            return out

        def done(rs):
            self._set_busy(False)
            for r in rs or []:
                label = SIDE_LABELS.get(r.get("side", "?"), "?")
                if r["action"] == "restored":
                    self._log(f"已回滚 {label} {r['name']} → {r['file']}")
                    if r.get("leftover"):
                        self._log(f"[提示] {label} 旧版本文件被占用未能移除: "
                                  f"{'、'.join(r['leftover'])}"
                                  "（请关闭游戏/服务端后右键「清理重复jar」）")
                elif r["action"] == "nobackup":
                    self._log(f"{label} {r['name']}: 没有可回滚的备份")
                else:
                    self._log(f"[错误] {label} {r['name']}: {r.get('error')}")
            self.refresh_all()
        self._run_async(historymod.job(self, job, "回滚所选 MOD"), on_done=done)

    def _add_menu(self, menu, iid):
        e = self.add_rows.get(iid)
        if not e:
            menu.add_command(label="（未选中mod）", state="disabled")
            return
        self._add_target_menu(menu, e)
        sel = self._selected_addable()
        menu.add_command(label="查看详情", command=self.show_addable_detail)
        if len(sel) > 1:
            menu.add_command(label=f"批量安装选中({len(sel)}个，自动选择端别)",
                             command=self._batch_install)
        else:
            menu.add_command(label="安装（自动选择端别）", command=self.install_addable)
        menu.add_command(label="打开下载页面", command=self.open_link_addable)
        menu.add_separator()
        menu.add_command(label="编辑中文名...", command=lambda: self._edit_name_cn(e))
        menu.add_command(label="选择下载源...", command=lambda: self._bind_source_dialog(e))

    def _edit_name_cn(self, e):
        """编辑/新增中文名（留空恢复wiki原名）。"""
        top = self._dialog(f"编辑中文名 - {e['name_en']}", "420x150")
        ttk.Label(top, text="中文名（留空=恢复wiki原文）:", font=FONT).pack(anchor="w", padx=12, pady=(12, 4))
        var = tk.StringVar(value=e.get("name_cn") or "")
        ent = ttk.Entry(top, textvariable=var, width=40)
        ent.pack(fill="x", padx=12)
        ent.focus_set()

        def ok():
            r = updater.set_name_cn(self.db, e["id"], var.get())
            if r["action"] == "saved":
                self._log(f"{e['name_en']}: 中文名已更新为 {r['name_cn'] or '（恢复wiki原名）'}")
                top.destroy()
                self.refresh_all()
            else:
                messagebox.showerror("错误", r.get("error"), parent=top)
        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="保存", command=ok).pack(side="left", padx=2)
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="left", padx=6)
        top.transient(self.root)
        top.grab_set()

    def _batch_install(self, entries=None):
        """批量安装选中的mod（按各自端别声明自动选择端别；逐个进行，失败不中断）。"""
        sel = list(entries) if entries is not None else self._selected_addable()
        if not sel:
            messagebox.showinfo("提示", "请先选中mod")
            return
        if self.busy:
            return
        if not messagebox.askyesno("确认", f"批量安装 {len(sel)} 个mod？\n"
                                    "（按每个mod的端别标注自动选择安装位置；装最新版本）"):
            return
        self._set_busy(True)
        self._log(f"批量安装 {len(sel)} 个mod（自动端别）...")

        def job():
            out = []
            done = 0
            for e in sel:
                sides, note = updater.auto_install_sides(e, self.cfg)
                done += 1
                self._push_progress(done, len(sel),
                                    f"批量安装 {done}/{len(sel)}: {e['name_en'] or e['id']}")
                for side in sides:
                    try:
                        r = updater.install_mod(self.cfg, self.db, self.installed,
                                                e["id"], side)
                    except Exception as exc:
                        r = {"action": "error", "error": str(exc)}
                    r["side"], r["name"] = side, e["name_en"] or e["id"]
                    out.append(r)
                if note:
                    out.append({"action": "skip", "name": e["name_en"] or e["id"], "note": note})
            return out

        self._run_async(historymod.job(self, job, "批量安装 MOD"), on_done=self._on_install_batch_done)

    def _confirm_gtnh_source(self, entry):
        if not self._check_not_busy():
            return
        confirmed = (entry.get("source") or {}).get("target_profile") == "gtnh"
        if confirmed:
            prompt = "撤销此源的 GTNH 确认？无游戏平台标识的文件将再次要求确认。"
        else:
            source = updater.current_source_url(entry) or (entry.get("source") or {}).get("path", "")
            prompt = (f"请先核实此源确实用于 GTNH：\n{source}\n\n"
                      "确认后允许使用未写游戏平台的文件；明确属于其他 Minecraft 版本或加载器的文件仍会被排除。")
        if not messagebox.askyesno("下载源的游戏平台", prompt):
            return
        result = updater.confirm_gtnh_source(self.db, entry["id"], not confirmed)
        if result["action"] == "confirmed":
            self._log("源确认已保存，请重新检查更新；" + ("已撤销确认" if confirmed else "已确认用于 GTNH"))
        else:
            messagebox.showerror("无法确认", result.get("error"))

    def _bulk_confirm_gtnh_sources(self, entries=None):
        """一次确认多个仍缺少 GTNH 平台证据的自定义源。"""
        if not self._check_not_busy():
            return
        if entries is None:
            selected = set(self.cust_tree.selection())
            pool = ([e for e in self.cust_rows if e["id"] in selected]
                    or list(self.cust_rows))
        else:
            pool = list(entries)
        required = [e for e in pool
                    if source_confirmation_state(e) == "required"]
        if not required:
            messagebox.showinfo("提示", "当前没有需要确认的 GTNH 下载源")
            return
        lines = "\n".join(
            f"- {e.get('name_en') or e['id']}: "
            f"{updater.current_source_url(e) or (e.get('source') or {}).get('path', '')}"
            for e in required)
        if not messagebox.askyesno(
                "批量确认 GTNH 下载源",
                f"以下 {len(required)} 个来源仍缺少游戏平台标识：\n\n{lines}\n\n"
                "确认后允许使用未写游戏平台的文件；明确属于其他 Minecraft 版本或加载器的文件仍会被排除。"):
            return
        failed = []
        for e in required:
            result = updater.confirm_gtnh_source(self.db, e["id"], True)
            if result.get("action") != "confirmed":
                failed.append(f"{e.get('name_en') or e['id']}: {result.get('error')}")
        if failed:
            messagebox.showerror("部分确认失败", "\n".join(failed))
        self._log(f"批量确认 GTNH 下载源：成功 {len(required) - len(failed)} 个"
                  + (f"，失败 {len(failed)} 个" if failed else ""))
        self.refresh_custom()

    def _add_target_menu(self, menu, entry):
        if not entry:
            return
        state = source_confirmation_state(entry)
        if state == "confirmed":
            menu.add_command(label="撤销 GTNH 源确认…",
                             command=lambda: self._confirm_gtnh_source(entry))
        elif state == "required":
            menu.add_command(label="确认此源用于 GTNH…",
                             command=lambda: self._confirm_gtnh_source(entry))

    def _bind_source_dialog(self, e, on_close=None):
        """选择该mod的一个下载链接绑定为下载源（检查更新/下载用它）。

        on_close: 绑定窗关闭（无论成功/取消）后的回调——调用方（如详情窗）
        用它把模态还给自己并刷新内容。
        """
        cand = updater.bindable_links(e)
        if not cand:
            if messagebox.askyesno("链接列表缺失",
                                   "该mod的下载链接列表不完整（可能是旧版工具保存的数据）。\n"
                                   "是否现在刷新Wiki数据以获取完整链接？"):
                self.refresh_wiki()
            return
        cur = updater.current_source_url(e)
        top = self._dialog(f"选择下载源 - {e['name_en']}", "640x360")
        if on_close is not None:
            # 窗口销毁（取消/Esc/绑定成功）后异步回调：放在主 root 上执行，
            # 那时绑定窗已完全销毁，调用方重新 grab/刷新才安全
            def _on_destroy(_e):
                if _e.widget is top:
                    self.root.after(10, on_close)
            top.bind("<Destroy>", _on_destroy)
        var = tk.StringVar(value=cur)
        for l in cand:
            mark = "  ← 当前绑定" if l["url"] == cur else ""
            tk.Radiobutton(top, text=f"{l['label']} - {l['url']}{mark}",
                           variable=var, value=l["url"], font=FONT,
                           wraplength=600, justify="left",
                           anchor="w").pack(anchor="w", padx=12, pady=3, fill="x")

        def ok():
            r = updater.bind_source(self.db, e["id"], var.get())
            if r["action"] == "bound":
                self._log(f"{e['name_en']}: 已绑定下载源 {var.get()}")
                top.destroy()
                self.refresh_addable()
            else:
                messagebox.showerror("绑定失败", r.get("error"), parent=top)
        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="绑定此链接", command=ok).pack(side="left", padx=2)
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="left", padx=6)
        top.transient(self.root)
        top.grab_set()

    def _um_menu(self, menu, iid):
        match = next(((s, f) for i, s, f in self.um_rows if i == iid), None)
        if not match:
            menu.add_command(label="（未选中文件）", state="disabled")
            return
        side, f = match
        menu.add_command(label="关联到已有条目", command=self.associate_unmanaged)
        menu.add_command(label="注册为自定义mod", command=self.register_unmanaged)
        menu.add_command(label="忽略此文件", command=self.ignore_unmanaged)
        menu.add_command(label="在资源管理器中打开", command=lambda: self._reveal(f.path))

    def _cust_menu(self, menu, iid):
        e = self.db.get(iid)
        if not e:
            menu.add_command(label="（未选中条目）", state="disabled")
            return
        self._add_target_menu(menu, e)
        if any(source_confirmation_state(x) == "required"
               for x in self.cust_rows):
            menu.add_command(label="批量确认待定GTNH源…",
                             command=self._bulk_confirm_gtnh_sources)
        menu.add_command(label="编辑", command=lambda: self._custom_source_dialog(e))
        menu.add_command(label="删除", command=self.remove_custom)

    # ---------- 可添加页 ----------
    def _installed_marks(self) -> dict:
        """{mod_id: install_side}，用于标记可添加列表中已安装的mod。"""
        marks = {}
        for m in self._merged_registry():
            marks[m["mod_id"]] = m["install_side"]
        return marks

    def _addable_row_style(self, e, installed: bool, i: int) -> tuple:
        """可添加行的 (tags, 名称文本)。优先级：已安装(✓绿字) > 新增(🆕浅黄底) > 隔行灰。"""
        if installed:
            return ("inst",), "✓ " + e["name_en"]
        if e["id"] in getattr(self, "_new_ids", ()):
            return ("new",), "🆕 " + e["name_en"]
        if i % 2:
            return ("odd",), e["name_en"]
        return (), e["name_en"]

    def _clear_new_mark(self, e) -> None:
        """查看详情后清除该行的新增高亮（原地更新，不整页刷新）。"""
        if e["id"] not in getattr(self, "_new_ids", ()):
            return
        self._new_ids.discard(e["id"])
        if not hasattr(self, "add_tree") or not e["id"] in self.add_rows:
            return
        i = list(self.add_tree.get_children("")).index(e["id"])
        tags, name_txt = self._addable_row_style(e, e["id"] in self._installed_marks(), i)
        self.add_tree.item(e["id"], tags=tags,
                           values=(name_txt,) + tuple(self.add_tree.set(e["id"], c) for c in
                                                      ("cn", "side", "cat", "installed", "updated", "desc")))

    def refresh_addable(self):
        if not hasattr(self, "add_tree"):
            return
        entries = self.db.wiki_mods()
        groups = {}
        for e in entries:
            groups.setdefault(f"{e['group']}/{e['category']}", []).append(e)
        cats = sorted(groups, key=lambda k: (k.split("/")[0] != "星门规则", k))
        if not self.cat_var.get() or self.cat_var.get() not in cats:
            if cats:
                self.cat_var.set(cats[0])
        self.cat_combo["values"] = cats
        keep_sel = set(self.add_tree.selection())
        keep_yview = self.add_tree.yview()
        self._clear_mod_icon_targets(self.add_tree)
        self.add_tree.delete(*self.add_tree.get_children())
        cur = self.cat_var.get()
        kw = self.add_search.get().strip().lower()
        marks = self._installed_marks()
        self.add_rows = {}
        for i, e in enumerate(sorted(groups.get(cur, []), key=lambda x: x["id"])):
            hay = " ".join((e["name_en"], e["name_cn"] or "", e["desc"] or "",
                            e["category"] or "")).lower()
            if kw and kw not in hay:
                continue
            if self.only_uninstalled.get() and e["id"] in marks:
                continue
            side_txt = SIDE_LABELS.get(e["side"], e["side"]) + ("?" if e["side_uncertain"] else "")
            installed_txt = INSTALL_SIDE_CN.get(marks.get(e["id"]), "")
            tags, name_txt = self._addable_row_style(e, e["id"] in marks, i)
            desc = e["desc"] or ""
            self.add_tree.insert("", "end", iid=e["id"], tags=tags,
                                 values=(name_txt, e["name_cn"], side_txt,
                                         e["category"], installed_txt or "—",
                                         ((e.get("release_date") or "")
                                          .replace("T", " "))[:16] or "—",
                                         desc[:60] + ("…" if len(desc) > 60 else "")))
            self.add_rows[e["id"]] = e
            self._set_mod_icon(self.add_tree, e['id'], e)
        n_new = sum(1 for i in self.add_rows if i in self._new_ids)
        self._set_status(f"可添加MOD：分类「{cur}」共 {len(groups.get(cur, []))} 个"
                         f"，显示 {len(self.add_rows)} 个"
                         + (f"，本次新增 {n_new} 个（🆕）" if n_new else ""))
        self._after_tree_fill(self.add_tree)
        if keep_sel:
            self.add_tree.selection_set([i for i in keep_sel if i in self.add_rows])
        if keep_yview[0] > 0:
            self.add_tree.yview_moveto(keep_yview[0])
        self._sync_wiki_view()

    def _selected_addable(self):
        sel = self.add_tree.selection()
        return [self.add_rows[i] for i in sel if i in self.add_rows]

    def show_addable_detail(self, entry=None):
        sel = [entry] if entry is not None else self._selected_addable()
        if not sel:
            return
        e = sel[0]
        self._clear_new_mark(e)  # 查看过详情后不再高亮"新增"
        nav_ids = ([e['id'] for e in self.db.wiki_mods()] if entry is not None else
                   list(self.add_tree.get_children("")))
        top = self._dialog(f"{e['name_en']} {e['name_cn']}", "680x520")
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        t = tk.Text(frame, wrap="word", font=FONT)
        t.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(t, frame)

        # 逐行写入并记录链接位置（双击打开）；绑定源后 fill() 原地重填（下载源行会变）
        links = (e.get("urls") or {}).get("links") or []

        def fill():
            t.configure(state="normal")
            t.delete("1.0", "end")
            offset = 0
            installed_now = INSTALL_SIDE_CN.get(
                (self._installed_marks().get(e["id"])), "未安装")

            def emit(line, link_url=None):
                nonlocal offset
                t.insert("end", line + "\n")
                if link_url:
                    start = offset + line.rindex(link_url)
                    tag = f"lnk{offset}{start}"
                    t.tag_configure(tag, foreground=self.theme.color("link"), underline=True)
                    t.tag_add(tag, f"1.0+{start}c", f"1.0+{end_c(start, link_url)}c")
                    t.tag_bind(tag, "<Double-Button-1>",
                               lambda _e, u=link_url: webbrowser.open(u))
                    t.tag_bind(tag, "<Enter>",
                               lambda _e: t.configure(cursor="hand2"))
                    t.tag_bind(tag, "<Leave>",
                               lambda _e: t.configure(cursor=""))
                offset += len(line) + 1

            emit(f"名称: {e['name_en']} {e['name_cn']}")
            emit(f"分类: {e['group']} / {e['category']}")
            emit("端别: " + SIDE_LABELS.get(e["side"], e["side"])
                 + ("（wiki标注不确定）" if e["side_uncertain"] else ""))
            emit(f"已安装: {installed_now}")
            emit("发布时间: " + (((e.get("release_date") or "").replace("T", " "))[:16]
                                or "（未知，检查更新后获取）"))
            emit("下载源: " + (updater.current_source_url(e) or "（默认第一个GitHub链接）"))
            if e.get("compat"):
                emit("兼容性（wiki 标注）:")
                for r in e["compat"]:
                    emit("  - " + (r.get("raw") or str(r)))
            if links:
                emit("链接（双击打开）:")
                for l in links:
                    emit(f"  - {l['label']}: {l['url']}", link_url=l["url"])
            if e.get("desc"):
                emit("")
                emit("简介: " + e["desc"])
            emit("")
            emit("详细信息:")
            emit(e.get("detail") or "（无）")
            t.configure(state="disabled")

        def end_c(start, url):
            return start + len(url)

        fill()

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        url = (e.get("urls") or {}).get("github") or (e.get("urls") or {}).get("curseforge")
        if url:
            ttk.Button(btns, text="打开下载页",
                       command=lambda u=url: webbrowser.open(u)).pack(side="left")
        ttk.Button(btns, text="绑定源…",
                   command=lambda: self._bind_source_dialog(
                       e, on_close=lambda: (top.grab_set(), fill()))
                   ).pack(side="left", padx=6)
        ttk.Button(btns, text="安装…",
                   command=lambda: (top.destroy(), self._batch_install([e]))
                   ).pack(side="left", padx=6)
        # 上一个/下一个：配合 🆕 新增审阅流，在当前视图顺序内翻页
        idx = nav_ids.index(e["id"]) if e["id"] in nav_ids else 0
        ttk.Label(btns, text=f" {idx + 1}/{len(nav_ids)} ").pack(side="left", padx=4)
        if idx > 0:
            ttk.Button(btns, text="◀ 上一个",
                       command=lambda: self._reopen_addable_detail(nav_ids[idx - 1], top)
                       ).pack(side="left")
        if idx < len(nav_ids) - 1:
            ttk.Button(btns, text="下一个 ▶",
                       command=lambda: self._reopen_addable_detail(nav_ids[idx + 1], top)
                       ).pack(side="left")
        ttk.Button(btns, text="关闭", command=top.destroy).pack(side="right")

    def _reopen_addable_detail(self, mod_id, old_top=None):
        """详情窗的上一个/下一个：先关掉旧窗（否则点一次叠一层），再开新窗。"""
        if old_top is not None:
            old_top.destroy()
        if self.add_view_mode.get() == 'wiki':
            entry = self.db.get(mod_id)
            if entry:
                self.show_addable_detail(entry=entry)
            return
        if mod_id in self.add_rows:
            self.add_tree.selection_set(mod_id)
            self.add_tree.see(mod_id)
            self.show_addable_detail()
        else:
            entry = self.db.get(mod_id)
            if entry:
                self.show_addable_detail(entry=entry)

    def install_addable(self, entries=None):
        """安装：按mod端别声明自动选择端别。"""
        sel = list(entries) if entries is not None else self._selected_addable()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择mod")
            return
        if self.busy:
            return
        if len(sel) > 1:
            self._batch_install(sel)
            return
        e = sel[0]
        sides, note = updater.auto_install_sides(e, self.cfg)
        if not sides:
            messagebox.showerror("错误", note or "两端mods目录均未设置，请先到「设置」页配置")
            return
        side_txt = "、".join(SIDE_LABELS[s] for s in sides)
        if not messagebox.askyesno("确认", f"安装 {e['name_en']} 到 {side_txt}？\n"
                                            f"（自动判断：该mod标注为{SIDE_LABELS.get(e.get('side') or 'both', '?')}）"
                                            + (f"\n{note}" if note else "")):
            return
        self._set_busy(True)
        self._log(f"正在获取 {e['name_en']} 的可用版本列表...")
        self._run_async(
            lambda: updater.list_install_options(e, self.cfg, self.db, force=True),
            on_done=lambda result: self._on_versions_for_install(result, e, sides, note))

    def _on_versions_for_install(self, result, e, sides, note):
        self._set_busy(False)
        if result is None:
            return
        options, err = result
        if err:
            messagebox.showerror("获取版本列表失败", err)
            self._log(f"[错误] {e['name_en']}: {err}")
            return
        if not options:
            # manual/curseforge 源无版本列表 → 直接原流程
            self._run_install(e, sides, None, note, prefetched=result)
            return
        ver = self._version_picker(options, current=None,
                                   title=f"选择要安装的版本 - {e['name_en']}")
        if ver is None:
            return
        self._run_install(e, sides, ver, note, prefetched=result)

    def _run_install(self, e, sides, ver, note="", prefetched=None):
        self._set_busy(True)
        self._log(f"开始安装 {e['name_en']}（{ver or '最新'}）→ "
                  + "、".join(SIDE_LABELS[s] for s in sides) + "...")
        if note:
            self._log(f"  {note}")

        def job():
            out = []
            for side in sides:
                r = updater.install_mod(self.cfg, self.db, self.installed, e["id"], side,
                                        version=ver,
                                        progress_cb=self._download_progress_cb(
                                            f"下载 {e['name_en']}"),
                                        prefetched=prefetched)
                r["side"], r["name"] = side, e["name_en"] or e["id"]
                out.append(r)
            return out
        self._run_async(historymod.job(self, job, "安装 MOD"), on_done=self._on_install_batch_done)

    def _on_install_batch_done(self, rs):
        self._set_busy(False)
        n_ok = 0
        for r in rs or []:
            label = SIDE_LABELS.get(r.get("side", "?"), "?")
            if r["action"] == "installed":
                n_ok += 1
                self._log(f"已安装到{label}: {r['name']} {utils.vlabel(r['version'])}")
            elif r["action"] == "skip":
                self._log(f"已跳过 {r['name']}: {r.get('note')}")
            elif r["action"] == "manual":
                self._log(f"{label} {r['name']}: {r.get('note') or '需手动下载'}")
            elif r["action"] == "skipped_incompatible":
                self._log(f"[跳过] {label} {r['name']}: {r.get('note')}")
            else:
                self._log(f"[错误] {label} {r['name']}: {r.get('error')}")
                if r.get("warning"):
                    self._log(f"  [端别提示] {r['warning']}")
            if r.get("leftover"):
                self._log(f"[提示] {label} 旧版本文件被占用未能移除: {'、'.join(r['leftover'])}"
                          "（请关闭游戏/服务端后右键「清理重复jar」）")
        self._log(f"批量安装完成：成功 {n_ok} 个端别操作")
        self.refresh_all()
        if any(r.get('action') in ('manual', 'error') or r.get('leftover') for r in rs or []):
            self._install_summary_dialog(rs)

    def _install_summary_dialog(self, results):
        top = self._dialog('安装结果', '760x420', modal=False)
        text = tk.Text(top, wrap='word', font=FONT)
        text.pack(fill='both', expand=True, padx=10, pady=10)
        labels = {'installed': '安装成功', 'manual': '需手动处理', 'error': '失败', 'skip': '已跳过'}
        for result in results:
            text.insert('end', f"{SIDE_LABELS.get(result.get('side'), '')} {result.get('name', '?')}: "
                        f"{labels.get(result['action'], result['action'])} "
                        f"{result.get('error') or result.get('note') or result.get('version') or ''}\n")
            if result.get('leftover'):
                text.insert('end', '旧文件未移除：' + '、'.join(result['leftover']) + '\n')
        text.configure(state='disabled')
        manual = self._manual_download_links(
            [r.get('entry') for r in results if r.get('action') == 'manual' and r.get('entry')])
        bar = ttk.Frame(top)
        bar.pack(fill='x', padx=10, pady=(0, 10))
        if manual:
            ttk.Button(bar, text='打开手动处理下载页', command=lambda: self._open_link_items(manual)).pack(side='left')
        ttk.Button(bar, text='关闭', command=top.destroy).pack(side='right')

    def _version_picker(self, options, current=None, title="选择版本", prefer_latest=False):
        """模态版本选择对话框：更新时可优先预选最新版，否则预选已装/推荐版。"""
        top = self._dialog(title, "640x500")
        gtnh = self.cfg.data.get("gtnh_version") or ""
        ttk.Label(top, text=f"你的整合包版本: {gtnh or '（未设置，不影响选版）'}",
                  font=FONT).pack(anchor="w", padx=10, pady=(10, 2))
        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=10)
        ttk.Label(bar, text="过滤:").pack(side="left")
        filter_var = tk.StringVar()
        ttk.Entry(bar, textvariable=filter_var, width=16).pack(side="left", padx=4)
        only_compat = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="仅显示适配", variable=only_compat).pack(side="left", padx=4)
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=10, pady=4)
        lb = tk.Listbox(frame, width=70, height=12, font=FONT, exportselection=False)
        lb.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(lb, frame)
        detail = tk.Text(top, height=6, wrap="word", font=FONT, state="disabled")
        detail.pack(fill="x", padx=10, pady=4)

        def row_text(o):
            marks = []
            if o["recommended"]:
                marks.append("默认")
            if o["latest"]:
                marks.append("最新")
            if o.get("target_status", "eligible") != "eligible":
                marks.append("游戏平台需确认")
            if o.get("prerelease"):
                marks.append("预发布")
            if o["compat"] == "incompatible":
                marks.append("兼容说明警告·仅供参考")
            if current and o["version"] == current:
                marks.append("已安装")
            pub = (o.get("published_at") or "")[:10]
            tag = f"  [{'/'.join(marks)}]" if marks else ""
            return f"{o['version']}{tag}" + (f"  {pub}" if pub else "")

        shown = []  # 与 Listbox 行一一对应的 options 子集

        def show_body(o):
            detail.configure(state="normal")
            detail.delete("1.0", "end")
            body = (o.get("body") or "（该版本无更新日志）").strip()
            if o["compat"] == "incompatible":
                body = ("⚠ 按 wiki 兼容表可能与 GTNH " + gtnh
                        + " 不适配" + chr(10) * 2) + body
            body = (o.get("target_reason") or "") + chr(10) + body
            detail.insert("1.0", body)
            detail.configure(state="disabled")

        def repopulate(*_a):
            nonlocal shown
            kw = filter_var.get().strip().lower()
            shown = [o for o in options
                     if (not only_compat.get() or o["compat"] != "incompatible")
                     and (not kw or kw in o["version"].lower()
                          or kw in (o.get("body") or "").lower())]
            lb.delete(0, "end")
            for o in shown:
                lb.insert("end", row_text(o))
            if not shown:
                detail.configure(state="normal")
                detail.delete("1.0", "end")
                detail.insert("1.0", "（没有符合过滤条件的版本）")
                detail.configure(state="disabled")
                return
            preselect()

        def on_sel(event):
            idx = lb.curselection()
            if idx:
                show_body(shown[idx[0]])
        lb.bind("<<ListboxSelect>>", on_sel)

        def preselect():
            prefer = None
            if prefer_latest:
                prefer = next((o for o in shown if o["latest"]),
                              shown[0] if shown else None)
            if prefer is None and current:
                prefer = next((o for o in shown if o["version"] == current), None)
            if prefer is None:
                prefer = next((o for o in shown if o["recommended"]),
                              shown[0] if shown else None)
            if prefer is not None:
                i = shown.index(prefer)
                lb.selection_set(i)
                lb.see(i)
                show_body(prefer)

        result = {"version": None}

        def ok():
            idx = lb.curselection()
            if not idx:
                # 无选中（如刚输入过滤条件）→ 回退推荐行而不是静默取消
                prefer = next((o for o in shown if o["recommended"]),
                              shown[0] if shown else None)
                if prefer is None:
                    top.destroy()
                    return
                i = shown.index(prefer)
                lb.selection_set(i)
                lb.see(i)
            selected = shown[lb.curselection()[0]]
            if selected.get("target_status", "eligible") != "eligible":
                messagebox.showinfo("游戏平台需确认", selected.get("target_reason") or
                                    "请在列表右键菜单中核实并确认下载源，再重新获取版本。", parent=top)
                return
            if selected.get('asset_ambiguous'):
                candidate = self._mod_asset_picker(selected.get('candidates') or [])
                if candidate is None:
                    return
                selected['candidates'] = [candidate]
                selected['asset_ambiguous'] = False
            result["version"] = selected["version"]
            top.destroy()

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=10, pady=8)
        ttk.Button(btns, text="使用选中版本", command=ok).pack(side="left", padx=2)
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="left", padx=6)
        lb.bind("<Double-Button-1>", lambda e: ok())   # 双击即确认
        top.bind("<Return>", lambda e: ok())           # 回车即确认

        # 初始化必须在 preselect/ok 及全部控件绑定完成之后；repopulate 会调用
        # preselect，顺序放错会让确认按钮和双击绑定都无法创建（v1.5.0 回归）。
        filter_var.trace_add("write", lambda *a: repopulate())
        only_compat.trace_add("write", lambda *a: repopulate())
        repopulate()

        top.transient(self.root)
        top.grab_set()
        top.wait_window()
        return result["version"]

    def _mod_asset_picker(self, candidates):
        top = self._dialog('选择下载资产', '640x300')
        ttk.Label(top, text='同一发布包含多个 jar，请根据用途选择具体文件。').pack(anchor='w', padx=10, pady=10)
        lb = tk.Listbox(top, exportselection=False)
        lb.pack(fill='both', expand=True, padx=10)
        for candidate in candidates:
            lb.insert('end', candidate.file_name)
        result = [None]
        def choose():
            selection = lb.curselection()
            if not selection:
                messagebox.showinfo('请选择文件', '请先选中一个 jar。', parent=top)
                return
            result[0] = candidates[selection[0]]
            top.destroy()
        bar = ttk.Frame(top)
        bar.pack(fill='x', padx=10, pady=10)
        ttk.Button(bar, text='使用选中文件', command=choose).pack(side='left')
        ttk.Button(bar, text='取消', command=top.destroy).pack(side='right')
        lb.bind('<Double-Button-1>', lambda event: choose())
        top.bind('<Return>', lambda event: choose())
        top.wait_window()
        return result[0]

    def open_link_addable(self):
        sel = self._selected_addable()
        if not sel:
            return
        items = []
        for e in sel:
            url = (e["urls"] or {}).get("github") or (e["urls"] or {}).get("curseforge")
            if url:
                items.append((e["name_en"], url))
        self._open_link_items(items)

    def refresh_wiki(self):
        if self.busy:
            return
        self._set_busy(True)
        self._log("正在抓取 wiki 数据...")
        view = getattr(self, '_wiki_view', None)
        use_embedded = view is not None and view.ready
        progress_cb = lambda msg: self.queue.put(("log", msg))
        def job():
            try:
                if use_embedded:
                    return view.fetch_wiki()
                return wikimod.sync_wiki(
                    self.cfg, self.db,
                    interactive=True,
                    progress_cb=progress_cb,
                    apply_merge=False,
                )
            except Exception as e:
                # 让 Wiki 刷新自己的完成回调呈现错误；不把失败变成
                # “回调收到 None 后静默结束”的假成功体验。
                return {"error": str(e)}
        self._run_async(job, on_done=self._on_wiki_done)

    def _on_wiki_done(self, r):
        if r is None:
            self._set_busy(False)
            self._log("[错误] Wiki 刷新未返回结果")
            return
        if isinstance(r, dict) and r.get("error"):
            self._set_busy(False)
            msg = r["error"]
            self._log(f"[错误] Wiki 刷新失败: {msg}")
            messagebox.showerror("刷新Wiki失败", msg)
            return
        if not isinstance(r, wikimod.WikiSyncResult):
            self._set_busy(False)
            self._log("[错误] Wiki 刷新返回了未知结果")
            return
        for w in r.warnings:
            self._log(f"[警告] {w}")
        self._log(
            f"Wiki 读取证据：发起 {r.request_count} 个网络请求；通道={r.channel}；"
            f"响应={r.response_bytes} 字节；内容指纹={r.text_hash[:12]}")
        if r.source != "online":
            self.refresh_addable()
            self._set_busy(False)
            self._log("Wiki 未在线同步：已保留本地目录和上次在线成功时间；"
                      "本次显示的是最近缓存，不是新抓取结果")
            return
        try:
            before = {m["id"] for m in self.db.mods}
            r = wikimod.apply_wiki_result(self.cfg, self.db, r)
            changes = r.changes or []
            self._wiki_auto_sync = True
        except Exception as e:
            self._log(f"[错误] {e}")
            messagebox.showerror("刷新Wiki失败", str(e))
            self._set_busy(False)
            return
        self._merged_cache = None  # 新目录可能识别出之前未受管的 JAR，立即重算网页安装状态。
        # 本次新增的 mod 高亮显示（查看详情后清除；下次刷新覆盖）
        self._new_ids = {m["id"] for m in self.db.mods} - before
        if self._new_ids:
            self._log(f"本次新增 {len(self._new_ids)} 个mod，已在可添加列表中高亮"
                      "（🆕 标记，查看详情后取消）")
        wiki_count = len(self.db.wiki_mods())
        custom_count = len(self.db.custom_mods())
        delta = f"{len(changes)} 处变化" if changes else "内容没有变化"
        self._log(f"Wiki 在线完成：目录 {wiki_count} 个条目，{delta}；"
                  f"自定义源 {custom_count} 个")
        for c in changes[:30]:
            self._log(f"  - {c}")
        self.refresh_addable()
        # 目录同步完成即释放界面；工作线程只读快照、返回查询结果，
        # 主线程回调再写 DB，避免并发修改目录。
        self._set_busy(False)
        import copy
        entries = copy.deepcopy(self.db.all())
        self._log("Wiki 刷新完成；正在后台获取下载页发布时间...")
        self._release_dates_cancel.set()
        cancel = self._release_dates_cancel = threading.Event()
        self._run_async(
            lambda: updater.fetch_release_dates(self.cfg, entries, cancel_event=cancel),
            on_done=lambda result: self._on_release_dates_done(result, entries=entries)
            if not cancel.is_set() else None,
            blocking=False)

    def _on_release_dates_done(self, result, *, entries=None):
        # 日期查询不占用 busy，不能在完成时解除其他安装/更新任务的锁。
        if result is None:
            self._log("[错误] 下载页发布时间后台获取失败；已保留原有日期")
            return
        dates = result.get("dates", {})
        if entries is not None:
            # 用户可能在查询期间重新绑定下载源；拒绝回填旧源的日期。
            unchanged = set()
            for old in entries:
                current = self.db.get(old["id"])
                if current and all(current.get(key) == old.get(key)
                                   for key in ("source_type", "source")):
                    unchanged.add(old["id"])
            dates = {mod_id: date for mod_id, date in dates.items() if mod_id in unchanged}
        updated = updater.apply_release_dates(self.db, dates)
        self._log(f"下载页发布时间已更新：{updated} 个，"
                  f"{result.get('failed', 0)} 个失败（检查 {result.get('checked', 0)} 个 GitHub 源）")
        for mod_id, error in result.get("errors", {}).items():
            self._log(f"[警告] {mod_id} 发布时间获取失败：{error}")
        self.refresh_addable()

    # ---------- 未受管页 ----------
    def _um_rows(self):
        return updater.unmatched_files(self.cfg, self.db)

    def _fmt_time(self, ts):
        return utils.fmt_ts(ts) or "—"

    def refresh_unmanaged(self):
        if not hasattr(self, "um_tree"):
            return
        kw = getattr(self, "um_search", tk.StringVar()).get().strip().lower()
        keep_yview = self.um_tree.yview()
        self._clear_mod_icon_targets(self.um_tree)
        self.um_tree.delete(*self.um_tree.get_children())
        self.um_rows = []
        for side in SIDES:
            for f in self._um_rows()[side]:
                if kw and kw not in f.file_name.lower():
                    continue
                iid = f"{side}|{f.file_name}"
                try:
                    st = f.path.stat()
                    mtime, size = self._fmt_time(st.st_mtime), f"{st.st_size // 1024}K"
                except OSError:
                    mtime, size = "?", "?"
                self.um_tree.insert("", "end", iid=iid,
                                    values=(SIDE_LABELS[side], f.file_name,
                                            f.version or "", mtime, size))
                self.um_rows.append((iid, side, f))
                self._set_mod_icon(self.um_tree, iid, {'id': f.name_part or f.file_name,
                                                      'name_en': f.name_part}, [f.path])
        self._set_status(f"未受管文件：{len(self.um_rows)} 个")
        self._after_tree_fill(self.um_tree)
        if keep_yview[0] > 0:
            self.um_tree.yview_moveto(keep_yview[0])

    def _um_reveal(self, event):
        """双击未受管文件 → 资源管理器定位。"""
        iid = self.um_tree.identify_row(event.y)
        match = next(((s, f) for i, s, f in self.um_rows if i == iid), None)
        if match:
            self._reveal(match[1].path)

    def ignore_all_unmanaged(self):
        rows = self._um_rows()
        total = sum(len(v) for v in rows.values())
        if not total:
            messagebox.showinfo("提示", "没有未受管文件")
            return
        if not messagebox.askyesno("确认", f"忽略全部 {total} 个未受管文件？\n"
                                   "（GTNH核心mod建议忽略；可在「恢复已排除文件」中恢复显示）"):
            return
        service = getattr(self, "history", None)
        ctx = service.operation("批量排除文件") if service is not None else contextlib.nullcontext()
        with ctx:
            for side in SIDES:
                for f in rows[side]:
                    updater.ignore_unmanaged(self.cfg, f.file_name)
        self._log(f"已忽略全部 {total} 个未受管文件")
        self.refresh_unmanaged()

    def _selected_um(self):
        sel = self.um_tree.selection()
        return [(s, f) for i, s, f in self.um_rows if i in sel]

    def associate_unmanaged(self):
        sel = self._selected_um()
        if not sel:
            messagebox.showinfo("提示", "请先选中文件")
            return
        f_names = "、".join(f.file_name for _, f in sel)
        top = self._dialog("选择要关联的mod", "640x460")
        ttk.Label(top, text=f"将把 {f_names} 关联到选中的mod条目（可搜索）",
                  font=FONT).pack(anchor="w", padx=8, pady=(8, 2))
        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=8)
        ttk.Label(bar, text="搜索:").pack(side="left")
        kw_var = tk.StringVar()
        ttk.Entry(bar, textvariable=kw_var, width=26).pack(side="left", padx=4)
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=4)
        lb = tk.Listbox(frame, width=72, height=15, font=FONT, exportselection=False)
        lb.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(lb, frame)
        entries = sorted(self.db.all(), key=lambda e: (e["name_en"] or e["id"]).lower())

        def key_of(e):
            return f"{e['name_en'] or e['id']} {e['name_cn'] or ''}".lower()

        shown = []

        def repopulate(*_a):
            nonlocal shown
            kw = kw_var.get().strip().lower()
            named = [(key_of(e), e) for e in entries]
            if kw:
                named = [(k, e) for k, e in named if kw in k]
            named.sort(key=lambda x: x[0])
            shown = [e for _, e in named]
            lb.delete(0, "end")
            for e in shown:
                lb.insert("end", f"{e['name_en'] or e['id']}（{e['name_cn']}）")
        kw_var.trace_add("write", lambda *a: repopulate())
        repopulate()

        # 按未受管文件名与条目英文名的包含关系预选最可能的条目
        first_file = (sel[0][1].name_part or sel[0][1].file_name).lower()
        for i, e in enumerate(shown):
            if e["name_en"] and len(e["name_en"]) >= 4 and e["name_en"].lower() in first_file:
                lb.selection_set(i)
                lb.see(i)
                break

        def ok():
            idx = lb.curselection()
            if not idx:
                return
            e = shown[idx[0]]
            service = getattr(self, "history", None)
            ctx = service.operation("关联受管 MOD") if service is not None else contextlib.nullcontext()
            with ctx:
                for side, f in sel:
                    updater.associate_unmanaged(self.db, e["id"], f.name_part or f.file_name)
            self._log(f"已关联到 {e['name_en'] or e['id']}，重新扫描后生效")
            top.destroy()
            self.refresh_unmanaged()
        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(btns, text="确认关联", command=ok).pack(side="left", padx=2)
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="left", padx=6)

    def register_unmanaged(self):
        sel = self._selected_um()
        if not sel:
            messagebox.showinfo("提示", "请先选中文件")
            return
        names = (chr(10) + "").join("  " + f.file_name for _, f in sel)
        if not messagebox.askyesno(
                "注册为自定义mod",
                "注册 " + str(len(sel)) + " 个文件为自定义源？"
                "（端别默认双端，之后可在「自定义源」页修改）" + chr(10) + names):
            return
        service = getattr(self, "history", None)
        ctx = service.operation("登记受管 MOD") if service is not None else contextlib.nullcontext()
        with ctx:
            for side, f in sel:
                eid = updater.register_unmanaged(self.cfg, self.db, side, f.file_name)
                self._log(f"已注册为自定义mod: {eid}（端别默认为双端，可在「自定义源」页修改）")
        self.refresh_unmanaged()
        self.refresh_custom()

    def ignore_unmanaged(self):
        sel = self._selected_um()
        if not sel:
            messagebox.showinfo("提示", "请先选中文件")
            return
        service = getattr(self, "history", None)
        ctx = service.operation("排除文件") if service is not None else contextlib.nullcontext()
        with ctx:
            for side, f in sel:
                updater.ignore_unmanaged(self.cfg, f.file_name)
                self._log(f"已忽略 {f.file_name}")
        self.refresh_unmanaged()

    def restore_ignored(self):
        ignored = list(self.cfg.data.get("ignored_files") or [])
        if not ignored:
            messagebox.showinfo("提示", "没有被剔除/忽略的文件")
            return
        top = self._dialog("恢复已排除文件", "560x320")
        frame = ttk.Frame(top)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        lb = tk.Listbox(frame, width=70, height=14, font=FONT, selectmode="extended")
        lb.pack(side="left", fill="both", expand=True)
        self._attach_scrollbar(lb, frame)
        for name in ignored:
            lb.insert("end", name)

        def ok():
            service = getattr(self, "history", None)
            ctx = service.operation("恢复排除文件") if service is not None else contextlib.nullcontext()
            with ctx:
                for idx in lb.curselection():
                    updater.unignore(self.cfg, ignored[idx])
                    self._log(f"已恢复显示: {ignored[idx]}")
            top.destroy()
            self.refresh_all()
        ttk.Button(top, text="恢复选中文件（重新显示）", command=ok).pack(pady=4)

    # ---------- 自定义源页 ----------
    def refresh_custom(self):
        if not hasattr(self, "cust_tree"):
            return
        self._clear_mod_icon_targets(self.cust_tree)
        self.cust_tree.delete(*self.cust_tree.get_children())
        self.cust_rows = []
        for e in self.db.custom_mods():
            src = e.get("source") or {}
            src_txt = (f"{src.get('owner', '')}/{src.get('repo', '')}" if e["source_type"] == "github"
                       else (e.get("urls") or {}).get("curseforge", "") if e["source_type"] == "curseforge"
                       else src.get("path", "") if e["source_type"] == "local_folder" else "")
            self.cust_tree.insert("", "end", iid=e["id"],
                                  values=(e["name_en"] or e["id"], e["name_cn"],
                                          SIDE_LABELS.get(e["side"], e["side"]),
                                          e["source_type"], src_txt))
            self.cust_rows.append(e)
            self._set_mod_icon(self.cust_tree, e['id'], e)
        self._set_status(f"自定义源：{len(self.cust_rows)} 个")
        self._after_tree_fill(self.cust_tree)

    def add_custom_dialog(self):
        self._custom_source_dialog()

    def edit_custom_dialog(self):
        sel = self.cust_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选中条目")
            return
        e = self.db.get(sel[0])
        if e:
            self._custom_source_dialog(e)

    def _custom_source_dialog(self, existing=None):
        editing = existing is not None
        top = self._dialog("编辑自定义源" if editing else "添加自定义源", "520x400")
        f = ttk.Frame(top)
        f.pack(fill="both", expand=True, padx=10, pady=10)
        ttk.Label(f, text="类型:").grid(row=0, column=0, sticky="w", pady=4)
        initial_type = (existing or {}).get("source_type") or "github"
        kind = tk.StringVar(value=initial_type)
        ttk.Combobox(f, textvariable=kind, state="readonly", width=22,
                     values=("github", "curseforge", "local_folder", "manual")).grid(row=0, column=1, sticky="w")
        ttk.Label(f, text="英文名(匹配jar用):").grid(row=1, column=0, sticky="w", pady=4)
        en = ttk.Entry(f, width=30)
        en.insert(0, (existing or {}).get("name_en") or "")
        en.grid(row=1, column=1, sticky="w")
        ttk.Label(f, text="中文名(可选):").grid(row=2, column=0, sticky="w", pady=4)
        cn = ttk.Entry(f, width=30)
        cn.insert(0, (existing or {}).get("name_cn") or "")
        cn.grid(row=2, column=1, sticky="w")
        ttk.Label(f, text="端别:").grid(row=3, column=0, sticky="w", pady=4)
        side = tk.StringVar(value=(existing or {}).get("side") or "both")
        ttk.Combobox(f, textvariable=side, state="readonly", width=22,
                     values=("client", "server", "both")).grid(row=3, column=1, sticky="w")
        old_src = (existing or {}).get("source") or {}
        old_urls = (existing or {}).get("urls") or {}
        src_label = ttk.Label(f, text="源:")
        src_label.grid(row=4, column=0, sticky="w", pady=4)
        src = ttk.Entry(f, width=40)
        src.grid(row=4, column=1, sticky="we")
        regex_label = ttk.Label(f, text="文件名匹配正则（可选）:")
        regex_entry = ttk.Entry(f, width=30)

        def browse_src():
            d = filedialog.askdirectory(title="选择本地目录")
            if d:
                src.delete(0, "end")
                src.insert(0, d)
        browse_btn = ttk.Button(f, text="浏览...", command=browse_src)
        browse_btn.grid(row=4, column=2)
        # 自己绑定的下载源默认视为 GTNH 用；明确标注其他 MC 版本或加载器的文件仍会被排除
        gtnh_var = tk.BooleanVar(value=(old_src.get("target_profile") == "gtnh") if editing else True)
        gtnh_check = ttk.Checkbutton(f, variable=gtnh_var,
                                     text="确认这个下载源发布的是 GTNH（1.7.10）版本")

        def on_kind(*_a):
            k = kind.get()
            is_local = k == "local_folder"
            is_manual = k == "manual"
            src_label.configure(text={"github": "GitHub owner/repo:",
                                      "curseforge": "CurseForge 页面链接:",
                                      "local_folder": "本地目录:",
                                      "manual": "（手动维护，无源）"}.get(k, "源:"))
            if is_local:
                browse_btn.grid()
                regex_label.grid(row=5, column=0, sticky='w', pady=4)
                regex_entry.grid(row=5, column=1, sticky="w")
            elif k == 'github':
                browse_btn.grid_remove()
                regex_label.configure(text='下载资产文件名正则（可选）:')
                regex_label.grid(row=5, column=0, sticky='w', pady=4)
                regex_entry.grid(row=5, column=1, sticky='w')
            else:
                browse_btn.grid_remove()
                regex_label.grid_remove()
                regex_entry.grid_remove()
            src.configure(state="disabled" if is_manual else "normal")
            if k in ("github", "local_folder"):
                gtnh_check.grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))
            else:
                gtnh_check.grid_remove()

        kind.trace_add("write", lambda *a: on_kind())
        if initial_type == "github":
            src.insert(0, f"{old_src.get('owner', '')}/{old_src.get('repo', '')}")
            regex_entry.insert(0, old_src.get('asset_regex') or '')
        elif initial_type == "curseforge":
            src.insert(0, old_urls.get("curseforge") or "")
        elif initial_type == "local_folder":
            src.insert(0, old_src.get("path") or "")
            regex_entry.insert(0, old_src.get("name_regex") or "")
        on_kind()

        def ok():
            k = kind.get()
            name_en = en.get().strip()
            if not name_en:
                messagebox.showwarning("提示", "英文名不能为空", parent=top)
                return
            fields = {"name_en": name_en, "name_cn": cn.get().strip(), "side": side.get(),
                      "source_type": k, "source": {}, "urls": {
                          "github": None, "curseforge": None, "mcmod": None,
                          "bilibili": None, "other": [], "links": []},
                      "source_override": True}
            if k == "github":
                raw_source = src.get().strip()
                url = raw_source if '://' in raw_source else 'https://github.com/' + raw_source
                repo = wikimod.github_repo_from_url(url)
                if not repo:
                    messagebox.showwarning("提示", "GitHub源需填 owner/repo", parent=top)
                    return
                url = f"https://github.com/{repo[0]}/{repo[1]}"
                fields["source"] = {"owner": repo[0], "repo": repo[1],
                                     "asset_regex": regex_entry.get().strip(), "exclude_regex": wikimod.DEFAULT_EXCLUDE_REGEX}
                if initial_type == 'github' and repo == (old_src.get('owner'), old_src.get('repo')):
                    for key in ('tag_regex', 'exclude_regex'):
                        if key in old_src:
                            fields['source'][key] = old_src[key]
                fields["urls"].update(github=url, links=[{"url": url, "label": "github"}])
            elif k == "curseforge":
                url = src.get().strip()
                if not url or "curseforge.com" not in url.lower():
                    messagebox.showwarning("提示", "CurseForge源需填写 curseforge.com 页面链接", parent=top)
                    return
                fields["urls"].update(curseforge=url, links=[{"url": url, "label": "curseforge"}])
            elif k == "local_folder":
                p = src.get().strip()
                if not p:
                    messagebox.showwarning("提示", "请填写本地目录路径", parent=top)
                    return
                fields["source"] = {"path": p, "name_regex": regex_entry.get().strip()}
            if k in ('github', 'local_folder'):
                # 平台确认来自本对话框当前的勾选，不从旧来源继承
                fields["source"]["target_profile"] = "gtnh" if gtnh_var.get() else "unknown"
                try:
                    re.compile(regex_entry.get().strip())
                except re.error as error:
                    messagebox.showwarning('正则无效', str(error), parent=top)
                    return
            if editing:
                self.db.update_custom(existing["id"], fields)
                self._log(f"已编辑自定义源: {existing['id']}")
            else:
                # add_custom 通过 github_url/curseforge_url 写入链接
                if k == "github":
                    fields["github_url"] = fields["urls"]["github"]
                elif k == "curseforge":
                    fields["curseforge_url"] = fields["urls"]["curseforge"]
                self.db.add_custom(fields)
                self._log(f"已添加自定义源: {name_en}")
            top.destroy()
            self.refresh_all()

        ttk.Button(f, text="保存" if editing else "添加", command=ok).grid(row=7, column=1, sticky="w", pady=10)
        ttk.Button(f, text="取消", command=top.destroy).grid(row=7, column=1, sticky="e", pady=10)
        top.transient(self.root)
        top.grab_set()

    def remove_custom(self):
        sel = self.cust_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选中条目")
            return
        e = self.db.get(sel[0])
        if e and messagebox.askyesno("确认", f"删除自定义源 {e['name_en']}？\n（不影响已安装的文件）"):
            self.db.remove_custom(e["id"])
            self.refresh_custom()

    # ---------- 设置页 ----------
    def _save_wiki_cookie_from_ui(self):
        self.cfg.set_wiki_cookie(self.wiki_cookie_entry.get().strip(),
                                 self.wiki_ua_entry.get().strip())

    def import_wiki_curl(self):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            messagebox.showerror("错误", "剪贴板为空，请先在浏览器 DevTools 里 Copy as cURL")
            return
        cookie, ua = cookies.parse_paste(text)
        if not cookie and not ua:
            messagebox.showerror(
                "错误", "未能从剪贴板解析出 Cookie/User-Agent。\n"
                        "请复制「Copy as cURL」内容，或直接粘贴 Cookie 请求头的值。")
            return
        self.wiki_cookie_entry.delete(0, "end")
        if cookie:
            self.wiki_cookie_entry.insert(0, cookie)
        self.wiki_ua_entry.delete(0, "end")
        if ua:
            self.wiki_ua_entry.insert(0, ua)
        self._save_wiki_cookie_from_ui()
        self._log(f"Wiki Cookie 已导入并保存"
                  f"（{len(cookie.split(';')) if cookie else 0} 个cookie，UA{'已' if ua else '未'}导入）")

    def clear_wiki_cookie(self):
        self.wiki_cookie_entry.delete(0, "end")
        self.wiki_ua_entry.delete(0, "end")
        self.cfg.set_wiki_cookie("", "")
        self._log("Wiki Cookie 已清除")

    def test_wiki_fetch(self):
        if self.busy:
            return
        self._save_wiki_cookie_from_ui()
        self._set_busy(True)
        self._log("正在测试 wiki 抓取...")
        progress_cb = lambda msg: self.queue.put(("log", msg))
        def job():
            try:
                return wikimod.sync_wiki(
                    self.cfg, self.db,
                    interactive=True,
                    progress_cb=progress_cb,
                    apply_merge=False,
                )
            except Exception as e:
                return {"error": str(e)}
        self._run_async(job, on_done=self._on_wiki_test_done)

    def _on_wiki_test_done(self, r):
        self._set_busy(False)
        if r is None:
            self._log("[错误] Wiki 测试未返回结果")
            return
        if isinstance(r, dict) and r.get("error"):
            self._log(f"[错误] Wiki 测试失败: {r['error']}")
            messagebox.showerror("测试抓取失败", r["error"])
            return
        if not isinstance(r, wikimod.WikiSyncResult):
            self._log("[错误] Wiki 测试返回了未知结果")
            return
        evidence = (f"发起 {r.request_count} 个网络请求，通道={r.channel}，"
                    f"响应 {r.response_bytes} 字节，内容指纹={r.text_hash[:12]}")
        self._log("Wiki 读取证据：" + evidence)
        if r.source != "online":
            msg = "读取到缓存，但没有完成在线同步"
            self._log("[警告] " + msg)
            messagebox.showwarning("测试未在线成功", msg)
        elif r.mods:
            msg = f"在线抓取成功，解析到 {len(r.mods)} 个mod；{evidence}"
            self._log(f"[OK] {msg}")
            messagebox.showinfo("测试成功", msg)
        else:
            self._log("[失败] 抓取到内容但解析不到mod（Cookie 可能已过期，或页面结构变更）")
            messagebox.showwarning("测试失败", "抓取内容解析不到mod，请重新导入有效的 Cookie")


    def test_download_connectivity(self):
        """测试文件下载链路连通性。"""
        try:
            proxy = self._current_proxy_from_ui()
        except ValueError as e:
            messagebox.showerror("代理设置错误", str(e))
            return
        if self.busy:
            return
        self._set_busy(True)
        self._log("测试文件下载链路...")

        def job():
            import time
            t0 = time.time()
            # 测一个轻量公开下载点
            url = "https://raw.githubusercontent.com/GTNewHorizons/GT-New-Horizons-Modpack/master/README.md"
            raw = net.http_get(url, proxy=proxy, retries=0, timeout=15)
            elapsed = time.time() - t0
            return len(raw), elapsed

        def done(res):
            self._set_busy(False)
            if isinstance(res, tuple):
                sz, el = res
                msg = f"下载链路测试通过！耗时 {el:.2f} 秒（读取 {sz} 字节）"
                self._log(f"[OK] {msg}")
                messagebox.showinfo("下载连通性正常", msg)
            else:
                self._log(f"[失败] 下载测试失败: {res}")
                messagebox.showerror("下载失败", f"无法下载文件: {res}")

        self._run_async(job, on_done=done)

    def _current_proxy_from_ui(self):
        mode = getattr(self, "proxy_mode", None)
        if not mode:
            return self.cfg.proxy
        m = mode.get()
        if m == "direct":
            return {"host": "", "port": 0} # 直连
        if m == "custom":
            p = self.proxy_entry.get().strip()
            if not p:
                raise ValueError("自定义代理地址不能为空")
            host, separator, port = p.rpartition(":")
            if not separator or not host:
                raise ValueError("自定义代理格式应为 host:port")
            try:
                port_num = int(port)
            except ValueError:
                raise ValueError("代理端口必须是数字") from None
            if not 1 <= port_num <= 65535:
                raise ValueError("代理端口必须在 1 到 65535 之间")
            return {"host": host, "port": port_num}
        return None # 跟随系统

    def test_network_settings(self):
        """用输入框当前的 Token/代理请求 GitHub API，报告连通性与剩余配额。"""
        token = self.token_entry.get().strip()
        try:
            proxy = self._current_proxy_from_ui()
        except ValueError as e:
            messagebox.showerror("代理设置错误", str(e))
            return
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if self.busy:
            return
        self._set_busy(True)
        self._log("测试 GitHub 连接...")

        last_error = [None]

        def job():
            try:
                raw = net.http_get("https://api.github.com/rate_limit",
                                   headers=headers, proxy=proxy, retries=0)
                return json.loads(raw).get("resources", {}).get("core", {})
            except Exception as exc:
                last_error[0] = str(exc)
                raise

        def done(core):
            self._set_busy(False)
            if core:
                unsaved = token != self.cfg.github_token or proxy != self.cfg.proxy
                exhausted = core.get('remaining') == 0
                show = messagebox.showwarning if exhausted else messagebox.showinfo
                show(
                    "配额已耗尽" if exhausted else "连接成功",
                    ("GitHub API 配额已耗尽，请等待配额恢复。" if exhausted else "GitHub API 连接正常。") + chr(10)
                    + f"剩余配额: {core.get('remaining')}/{core.get('limit')}" + chr(10)
                    + ("本次测试使用输入框中的 Token" if token else "匿名访问（建议配置 Token 提高限额）")
                    + ("\nToken 或代理尚未保存，请点「保存设置」后再安装/更新。" if unsaved else "\n当前网络设置已保存。"))
            elif last_error[0] is not None:
                messagebox.showerror("GitHub API 连接失败", last_error[0])
            elif core is not None:
                messagebox.showwarning("响应异常", "连接成功但响应格式不符")
        self._run_async(job, on_done=done)

    def save_and_test_network_settings(self):
        """独立提交 Token/代理，再测试已生效的配置；无需保存无关目录设置。"""
        if self.busy or getattr(self, '_active_jobs', 0):
            messagebox.showinfo('任务尚未完成', '请等后台任务完成后再保存网络设置。')
            return
        try:
            proxy = self._current_proxy_from_ui()
        except ValueError as error:
            messagebox.showerror('代理设置错误', str(error))
            return
        previous = self.cfg.data
        updated = dict(previous)
        updated['github_token'] = self.token_entry.get().strip()
        updated['proxy'] = proxy
        self.cfg.data = updated
        try:
            self.cfg.save()
        except OSError as error:
            self.cfg.data = previous
            messagebox.showerror('保存失败', f'网络设置未生效：{error}')
            return
        self._log('网络设置已保存，正在测试 GitHub API。')
        self.test_network_settings()

    def save_settings(self):
        if getattr(self, 'busy', False) or getattr(self, '_active_jobs', 0):
            messagebox.showinfo("任务尚未完成", "请等后台任务完成后再保存设置，避免操作途中更换目录或网络配置。")
            return
        client_path = self.client_entry.get().strip()
        server_path = self.server_entry.get().strip()
        for side, raw_path in (("客户端", client_path), ("服务端", server_path)):
            p = Path(raw_path) if raw_path else None
            if p and not p.is_dir():
                if not messagebox.askyesno("确认",
                        f"{side} mods 目录不存在：\n{p}\n仍要保存吗？（之后可再改）"):
                    return
        try:
            proxy = self._current_proxy_from_ui()
            interval = float(self.interval_entry.get().strip() or 6)
            backup_keep = int(self.backup_entry.get().strip() or 3)
        except ValueError:
            messagebox.showerror("错误", "请检查代理地址、缓存时长和备份数格式")
            return
        if not math.isfinite(interval) or interval < 0 or backup_keep < 1:
            messagebox.showerror("错误", "缓存时长必须是有限的非负数，备份数至少为 1")
            return

        # 所有输入都通过校验后才一次性替换配置，避免旧实现把目录提前写入。
        updated = dict(self.cfg.data)
        updated["mods_folders"] = {"client": client_path, "server": server_path}
        updated["pack_folders"] = {
            "resourcepack": self.pack_resourcepack_entry.get().strip(),
            "shader": self.pack_shader_entry.get().strip(),
        }
        updated["github_token"] = self.token_entry.get().strip()
        updated["proxy"] = proxy
        updated["check_interval_hours"] = interval
        updated["backup_keep"] = backup_keep
        updated["gtnh_version"] = self.gtnh_entry.get().strip()
        updated["wiki_cookie"] = self.wiki_cookie_entry.get().strip()
        updated["wiki_ua"] = self.wiki_ua_entry.get().strip()
        previous = self.cfg.data
        self.cfg.data = updated
        try:
            self.cfg.save()
        except OSError as error:
            self.cfg.data = previous
            messagebox.showerror('保存失败', f'设置未生效：{error}')
            return
        self._log("设置已保存")
        messagebox.showinfo("已保存", "设置已保存，列表即将刷新")
        self.refresh_all()

    def _dirs_ok(self) -> bool:
        if not self.cfg.client_mods_dir and not self.cfg.server_mods_dir:
            messagebox.showerror("错误", "客户端/服务端 mods 目录均未设置，请先到「设置」页配置")
            return False
        return True

    def run(self):
        self.root.mainloop()


def run():
    data_dir = utils.resolve_data_dir()
    try:  # 高分屏 DPI 感知（Win 8.1+；失败不影响运行）
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        app = GuiApp(data_dir)
        app.run()
    except Exception:
        # pyw 无控制台：启动错误写入文件，方便排查
        try:
            import traceback
            err_file = data_dir / "logs" / "gui_error.log"
            err_file.parent.mkdir(parents=True, exist_ok=True)
            with open(err_file, "a", encoding="utf-8") as f:
                f.write(f"[{utils.now_str()}]\n{traceback.format_exc()}\n")
        except OSError:
            pass
        raise


if __name__ == "__main__":
    run()
