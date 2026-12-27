"""历史列表、精确差异与基准确认；文件读取交给后台任务。"""
import tkinter as tk
from tkinter import messagebox, ttk

from .history import (
    STATUS_LABELS,
    _hash,
    _scope_label,
    describe_delta,
    diff,
    format_operation,
    format_summary,
    has_changes,
)


STATUS_TONE = {
    "baseline": "ok",
    "applied": "ok",
    "no_changes": "muted",
    "failed": "error",
    "partial": "warn",
    "blocked": "warn",
    "interrupted": "error",
    "running": "warn",
    "local_changes": "warn",
    "unverified": "warn",
}


class HistoryView:
    def __init__(self, app, parent):
        self.app = app
        self.snapshot = None
        self._can_accept = False

        bar = ttk.Frame(parent, padding=(8, 6))
        bar.pack(fill="x")
        self.summary = tk.StringVar(value="打开版本历史页后读取当前受管内容清单。")
        self.summary_label = ttk.Label(bar, textvariable=self.summary, justify="left")
        self.summary_label.pack(fill="x")
        app._auto_wraplength(self.summary_label)

        actions = ttk.Frame(bar)
        actions.pack(fill="x", pady=(6, 0))
        self.refresh_button = ttk.Button(actions, text="刷新当前状态", command=self.refresh)
        self.refresh_button.pack(side="left", padx=2)
        self.local_button = ttk.Button(actions, text="查看本地改动", command=self.show_local)
        self.local_button.pack(side="left", padx=2)
        self.accept_button = ttk.Button(actions, text="记录当前改动", command=self.accept, state="disabled")
        self.accept_button.pack(side="left", padx=2)
        self.compare_button = ttk.Button(actions, text="与当前比较", command=self.compare_current)
        self.compare_button.pack(side="left", padx=2)
        app._wrap_bar(actions)

        pane = ttk.Panedwindow(parent, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        left = ttk.Frame(pane, width=260, height=180)
        left.pack_propagate(False)
        right = ttk.Frame(pane, width=320, height=180)
        right.pack_propagate(False)
        pane.add(left, weight=2)
        pane.add(right, weight=3)

        cols = ("time", "label", "status", "version")
        heads = ("时间", "操作", "结果", "方案版本")
        widths = (135, 160, 145, 95)
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        for key, title, width in zip(cols, heads, widths):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        app.theme.register_tree(self.tree, {
            **{status: {"foreground": tone} for status, tone in STATUS_TONE.items()},
            "odd": {"background": "odd"},
        })
        self.tree.pack(side="left", fill="both", expand=True)
        app._attach_scrollbar(self.tree, left)
        self.tree._view_key = "history"
        app._make_sortable(self.tree, desc_first_cols=("time",))
        app._restore_view(self.tree)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_selected())
        self.tree.bind("<Return>", lambda _e: self.show_selected())

        self.detail = tk.Text(
            right, wrap="word", state="disabled", font=app.theme.font, width=24, height=10
        )
        self.detail.pack(side="left", fill="both", expand=True)
        app._attach_scrollbar(self.detail, right)
        self._apply_detail_theme()
        app.theme.on_change(self._on_theme_change)

        self.footer_label = ttk.Label(
            parent,
            style="Muted.TLabel",
            justify="left",
            text="仅记录受管内容清单与操作历史；单文件恢复请使用备份管理，确认基准仅更新历史记录。",
        )
        self.footer_label.pack(fill="x", padx=8, pady=(0, 6))
        app._auto_wraplength(self.footer_label)

    def _on_theme_change(self, _name):
        self._apply_detail_theme()

    def _apply_detail_theme(self):
        try:
            if not self.detail.winfo_exists():
                return
        except tk.TclError:
            return
        font = self.app.theme.font
        bold_font = (font[0], font[1], "bold") if isinstance(font, tuple) and len(font) >= 2 else font
        self.detail.tag_configure("heading", font=bold_font, foreground=self.app.theme.color("fg"))
        self.detail.tag_configure("muted", foreground=self.app.theme.color("muted"))
        self.detail.tag_configure("ok", foreground=self.app.theme.color("ok"))
        self.detail.tag_configure("warn", foreground=self.app.theme.color("warn"))
        self.detail.tag_configure("error", foreground=self.app.theme.color("error"))

    def sync_buttons(self):
        try:
            if not self.refresh_button.winfo_exists():
                return
        except tk.TclError:
            return
        busy = bool(self.app.busy)
        normal = "disabled" if busy else "normal"
        for btn in (self.refresh_button, self.local_button, self.compare_button):
            btn.configure(state=normal)
        self.accept_button.configure(state="normal" if (not busy and self._can_accept) else "disabled")

    def _set_detail(self, text, *, header_tag=None, status_tag=None):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            tags = ()
            if idx == 0 and header_tag:
                tags = (header_tag,)
            elif idx == 1 and status_tag:
                tags = (status_tag,)
            elif line.startswith("    SHA-256  "):
                tags = ("muted",)
            self.detail.insert("end", line + ("\n" if idx < len(lines) - 1 else ""), tags)
        self.detail.configure(state="disabled")

    def refresh(self):
        if self.app.busy:
            return
        self._can_accept = False
        self.app._set_busy(True)
        self.summary.set("正在读取受管文件并计算哈希…")

        def work():
            try:
                return self.app.history.status(), None
            except Exception as exc:
                return None, str(exc)

        def done(result):
            self.app._set_busy(False)
            try:
                if not self.tree.winfo_exists():
                    return
            except tk.TclError:
                return
            snapshot, error = result or (None, "状态读取失败，请刷新重试。")
            self.snapshot = snapshot
            if error:
                self._can_accept = False
                self.summary.set("历史读取失败；原记录已保留。")
                self._set_detail(error, header_tag="error")
                self.sync_buttons()
                return
            selected = self.tree.selection()
            scroll = self.tree.yview()
            self.tree.delete(*self.tree.get_children())
            for i, op in enumerate(reversed(snapshot["state"]["operations"])):
                status = op.get("status", "")
                tags = tuple(t for t in (status if status in STATUS_TONE else "", "odd" if i % 2 else "") if t)
                version_cell = op["version"][:10] if op.get("version") else "—"
                self.tree.insert(
                    "", "end", iid=op["id"], tags=tags,
                    values=(op["started_at"], op["label"], STATUS_LABELS.get(status, status), version_cell),
                )
            self.app._after_tree_fill(self.tree)
            if scroll[0] > 0:
                self.tree.yview_moveto(scroll[0])
            current, delta = snapshot["current"], snapshot["delta"]
            self.summary.set(format_summary(snapshot))
            self._can_accept = bool(has_changes(delta) and not current["issues"] and current["roots"])
            self.sync_buttons()
            if selected and self.tree.exists(selected[0]):
                self.tree.selection_set(selected[0])
                self.show_selected()
            else:
                self.show_local()

        self.app._run_async(work, on_done=done)

    def show_local(self):
        if not self.snapshot:
            return
        delta = self.snapshot["delta"]
        lines = ["当前状态与最近成功基准的差异", "", describe_delta(delta)]
        for issue in self.snapshot["current"]["issues"]:
            target = f" {issue['id']}" if issue.get("id") else ""
            lines.append(f"无法完整读取：{_scope_label(issue['scope'])}{target}")
        self._set_detail("\n".join(lines), header_tag="heading")

    def selected(self):
        if not self.snapshot or not self.tree.selection():
            return None
        key = self.tree.selection()[0]
        return next((op for op in self.snapshot["state"]["operations"] if op["id"] == key), None)

    def show_selected(self):
        op = self.selected()
        if not op:
            return
        try:
            text = format_operation(self.app.history, op)
            self._set_detail(text, header_tag="heading", status_tag=STATUS_TONE.get(op.get("status")))
        except Exception as exc:
            self._set_detail(str(exc), header_tag="error")

    def compare_current(self):
        op = self.selected()
        if not op or not op.get("after"):
            messagebox.showinfo("选择历史记录", "请先选择有完整后置清单的历史记录。")
            return
        try:
            target = self.app.history.manifest(op["after"])
            self._set_detail(
                "所选历史与当前状态差异（只读）\n\n" + describe_delta(diff(target, self.snapshot["current"])),
                header_tag="heading",
            )
        except Exception as exc:
            self._set_detail(str(exc), header_tag="error")

    def accept(self):
        if self.app.busy or not self.snapshot:
            return
        self.show_local()
        if not messagebox.askyesno(
            "记录当前改动",
            "将预览中的当前状态记录为新基准？\n"
            "仅更新历史基准记录，不修改游戏文件。",
        ):
            return
        expected = _hash(self.snapshot["current"])
        self._can_accept = False
        self.app._set_busy(True)

        def work():
            try:
                self.app.history.accept_current(expected=expected)
                return None
            except Exception as exc:
                return str(exc)

        def done(error):
            self.app._set_busy(False)
            if error:
                messagebox.showerror("未记录新基准", error)
            elif self.tree.winfo_exists():
                self.tree.selection_remove(self.tree.selection())
            self.refresh()

        self.app._run_async(work, on_done=done)
