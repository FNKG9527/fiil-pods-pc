"""设置窗口（Toplevel）：左侧分页，右侧表单；日志页也在这里。

为什么是独立窗口而不是主窗口的一个标签页：用户要求「添加软件设置页面、把日志移到
设置页面」，而日志要占很大面积、且需要能一边看日志一边操作主窗口。做成独立
Toplevel 后两者可以并排，主窗口也能缩到只放控制。

线程约束：本模块所有方法都必须在 Tk 主线程调用。日志由主窗口的 pump 喂进来，
不在这里读队列。
"""

from __future__ import annotations

import csv
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

import settings as st
import settings_form as sf
import ui_theme as theme
import ui_widgets as ui
from log_store import LogStore


class SettingsWindow:
    """设置窗口。由 App 持有单例，关闭时只 withdraw 不销毁，避免反复重建。"""

    def __init__(
        self,
        root: tk.Tk,
        *,
        store: LogStore,
        current: st.Settings,
        on_apply: Callable[[st.Settings], None],
        on_save: Callable[[st.Settings], None],
        log_text: tk.Text | None = None,
    ) -> None:
        self.root = root
        self.store = store
        self._on_apply = on_apply
        self._on_save = on_save

        self.win = tk.Toplevel(root)
        self.win.title("设置 — FIIL 耳机控制")
        # 尺寸按内容实测来定：三个设置页里最宽的是「连接」页 632px、最高的是「日志」页
        # 435px，整个 Notebook 自然尺寸 712x463，加上标题条与 1px 分界线约 732x550。
        # 写死 900x680 会左右各空 84px、上下各空 82px，看着又大又空。
        self.win.geometry("760x572")
        self.win.minsize(730, 540)
        self.win.transient(root)
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        self.win.configure(bg=theme.color("bg"))
        self._center_on(root)

        self._settings = current
        self._vars: dict[str, tk.Variable] = {}

        self._build()
        self._load_into_widgets(current)
        self.hide()

    def _center_on(self, root: tk.Tk) -> None:
        """把设置窗摆在主窗口正中。

        默认 Tk 会把 Toplevel 丢到屏幕左上角（WM 自己挑位置），用户点「设置」后
        视线要横跨整个屏幕去找新窗口。挂在主窗口中心最省事，也用不上 WM 的启发式。
        """
        try:
            root.update_idletasks()
            rw, rh = root.winfo_width(), root.winfo_height()
            if rw <= 1 or rh <= 1:
                return
            w, h = 760, 572
            x = root.winfo_rootx() + max(0, (rw - w) // 2)
            y = root.winfo_rooty() + max(0, (rh - h) // 2)
            # 别把窗口推出屏幕：小屏幕上取 0 起
            x = max(0, min(x, root.winfo_screenwidth() - w))
            y = max(0, min(y, root.winfo_screenheight() - h))
            self.win.geometry(f"+{x}+{y}")
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- 构建
    def _build(self) -> None:
        # 顶部标题条：与主窗口同款的白底 + 1px 分界线，让两个窗口看起来是同一个软件
        head = tk.Frame(self.win, bg=theme.color("header_bg"))
        head.pack(fill=tk.X, side=tk.TOP)
        inner = tk.Frame(head, bg=theme.color("header_bg"))
        inner.pack(fill=tk.X, padx=theme.SPACE["xl"], pady=theme.SPACE["md"])
        tk.Label(inner, text="设置", bg=theme.color("header_bg"),
                 fg=theme.color("header_text"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_BRAND, "bold")).pack(side=tk.LEFT)
        tk.Label(inner, text="连接 · 界面 · 行为 · 日志", bg=theme.color("header_bg"),
                 fg=theme.color("header_muted"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=(theme.SPACE["md"], 0))
        tk.Frame(self.win, bg=theme.color("border_soft"), height=1).pack(fill=tk.X, side=tk.TOP)

        outer = tk.Frame(self.win, bg=theme.color("bg"))
        outer.pack(fill=tk.BOTH, expand=True)

        self.nb = ttk.Notebook(outer)
        self.nb.pack(fill=tk.BOTH, expand=True,
                     padx=theme.SPACE["lg"], pady=(theme.SPACE["md"], 0))

        self._build_settings_tabs(self.nb)
        self._build_log_tab(self.nb)

        # 底部动作条：与主窗口同一套扁平按钮语言。ttk 按钮的凹槽边会把「保存」
        # 这种主操作和旁边的控件拉到同一个重量级，扁平之后主次才分得开。
        tk.Frame(outer, bg=theme.color("border_soft"), height=1).pack(fill=tk.X)
        bar = tk.Frame(outer, bg=theme.color("bg"))
        bar.pack(fill=tk.X, padx=theme.SPACE["lg"], pady=theme.SPACE["md"])
        ui.QuietButton(bar, "恢复默认", self._on_reset).pack(side=tk.LEFT)
        self.lbl_hint = tk.Label(bar, text="", bg=theme.color("bg"),
                                 fg=theme.color("muted"),
                                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL))
        self.lbl_hint.pack(side=tk.LEFT, padx=theme.SPACE["lg"])
        ui.QuietButton(bar, "保存", self._on_save_clicked, primary=True).pack(side=tk.RIGHT)
        ui.QuietButton(bar, "应用", self._on_apply_clicked).pack(
            side=tk.RIGHT, padx=(0, theme.SPACE["md"]))
        ui.QuietButton(bar, "取消", self._on_cancel).pack(
            side=tk.RIGHT, padx=(0, theme.SPACE["md"]))

    #: 设置项的标签列宽（像素）。22 个字符放不下「启动时自动连接上次的设备」，
    #: 按字符算会被裁；这里按像素给，下面的输入控件才能竖直对齐。
    LABEL_WIDTH = 210

    def _build_settings_tabs(self, nb: ttk.Notebook) -> None:
        for section in sf.SECTIONS:
            page = tk.Frame(nb, bg=theme.color("card"))
            nb.add(page, text=section.title)
            inner = tk.Frame(page, bg=theme.color("card"))
            inner.pack(fill=tk.BOTH, expand=True,
                       padx=theme.SPACE["xl"], pady=theme.SPACE["lg"])

            if section.note:
                tk.Label(inner, text=section.note, bg=theme.color("card"),
                         fg=theme.color("muted"), justify=tk.LEFT, anchor=tk.W,
                         font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
                         wraplength=660).pack(anchor=tk.W, pady=(0, theme.SPACE["md"]))

            for row in section.rows:
                self._build_row(inner, row)

    def _build_row(self, page: tk.Frame, row: sf.FormRow) -> None:
        line = tk.Frame(page, bg=theme.color("card"))
        line.pack(fill=tk.X, pady=theme.SPACE["sm"])
        line.columnconfigure(0, minsize=self.LABEL_WIDTH)

        if row.kind == sf.BOOL:
            var = tk.BooleanVar(value=False)
            self._vars[row.key] = var
            ui.Toggle(line, row.label, command=lambda on, v=var: v.set(bool(on)),
                      label_width=self.LABEL_WIDTH).grid(row=0, column=0, sticky="w")
        else:
            tk.Label(line, text=row.label, bg=theme.color("card"),
                     fg=theme.color("text"), anchor=tk.W,
                     font=(theme.FONT_UI, theme.FONT_SIZE_BASE)).grid(
                row=0, column=0, sticky="w")
            var = tk.StringVar(value="")
            self._vars[row.key] = var
            bounds = row.bounds() or (0, 999)
            step = 0.5 if row.decimals else 1
            ttk.Spinbox(line, from_=bounds[0], to=bounds[1], increment=step,
                        textvariable=var, width=10).grid(row=0, column=1, sticky="w")
            if row.unit:
                tk.Label(line, text=row.unit, bg=theme.color("card"),
                         fg=theme.color("muted"),
                         font=(theme.FONT_UI, theme.FONT_SIZE_BASE)).grid(
                    row=0, column=2, sticky="w", padx=(theme.SPACE["sm"], 0))

        if row.hint:
            tk.Label(line, text=row.hint, bg=theme.color("card"),
                     fg=theme.color("faint"), anchor=tk.W, justify=tk.LEFT,
                     font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
                     wraplength=640).grid(row=1, column=0, columnspan=3, sticky="w",
                                          pady=(2, 0))

    def _build_log_tab(self, nb: ttk.Notebook) -> None:
        page = tk.Frame(nb, bg=theme.color("card"))
        nb.add(page, text="日志")

        bar = tk.Frame(page, bg=theme.color("card"))
        bar.pack(fill=tk.X, padx=theme.SPACE["lg"], pady=(theme.SPACE["md"], 0))
        for text, cmd, padx in (("复制全部", self.copy_log, 0),
                                ("导出 TXT", self.export_txt, theme.SPACE["md"]),
                                ("导出 CSV", self.export_csv, theme.SPACE["md"]),
                                ("清空", self.clear_log, theme.SPACE["md"])):
            ui.QuietButton(bar, text, cmd).pack(side=tk.LEFT, padx=(padx, 0))
        tk.Label(bar, text="（日志从主界面移到了这里；关掉主窗口也会继续记录）",
                 bg=theme.color("card"), fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=theme.SPACE["lg"])

        tk.Frame(page, bg=theme.color("border_soft"), height=1).pack(
            fill=tk.X, padx=theme.SPACE["lg"], pady=(theme.SPACE["md"], 0))

        wrap = tk.Frame(page, bg=theme.color("card"))
        wrap.pack(fill=tk.BOTH, expand=True,
                  padx=theme.SPACE["lg"], pady=theme.SPACE["md"])
        self.txt = tk.Text(wrap, font=(theme.FONT_MONO, 9), wrap=tk.NONE, undo=False)
        ys = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=self.txt.yview)
        xs = ttk.Scrollbar(wrap, orient=tk.HORIZONTAL, command=self.txt.xview)
        self.txt.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.txt.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        for tag, color_name in theme.LOG_TAG_COLORS.items():
            self.txt.tag_configure(tag, foreground=theme.color(color_name))

        self.lbl_dropped = tk.Label(page, text="", bg=theme.color("card"),
                                    fg=theme.color("warn"),
                                    font=(theme.FONT_UI, theme.FONT_SIZE_SMALL))
        self.lbl_dropped.pack(anchor=tk.W, padx=theme.SPACE["lg"],
                              pady=(theme.SPACE["sm"], theme.SPACE["sm"]))

    # ------------------------------------------------------------ 数据绑定
    def _load_into_widgets(self, current: st.Settings) -> None:
        for key, text in sf.to_values(current).items():
            var = self._vars.get(key)
            if var is None:
                continue
            if isinstance(var, tk.BooleanVar):
                var.set(getattr(current, key))
            else:
                var.set(text)

    def _collect(self) -> tuple[st.Settings, list[str]]:
        raw = {key: var.get() for key, var in self._vars.items()}
        return sf.from_values(self._settings, raw)

    # --------------------------------------------------------------- 动作
    def _on_save_clicked(self) -> None:
        new, warnings = self._collect()
        if warnings:
            messagebox.showwarning("部分设置未生效", "\n".join(warnings), parent=self.win)
        self._settings = new
        self._on_save(new)
        self.lbl_hint.configure(text=f"已保存 {datetime.now():%H:%M:%S}")

    def _on_apply_clicked(self) -> None:
        new, warnings = self._collect()
        if warnings:
            messagebox.showwarning("部分设置未生效", "\n".join(warnings), parent=self.win)
        self._settings = new
        self._on_apply(new)
        self.lbl_hint.configure(text="已应用（未保存到文件）")

    def _on_cancel(self) -> None:
        self._load_into_widgets(self._settings)
        self.hide()

    def _on_reset(self) -> None:
        if not messagebox.askyesno("恢复默认", "把所有设置恢复为出厂默认值？", parent=self.win):
            return
        self._settings = st.DEFAULTS
        self._load_into_widgets(st.DEFAULTS)
        self.lbl_hint.configure(text="已恢复默认（点「保存」才写入文件）")

    # --------------------------------------------------------------- 显示
    def show(self, page: str | None = None) -> None:
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        if page:
            for i in range(self.nb.index("end")):
                if self.nb.tab(i, "text") == page:
                    self.nb.select(i)
                    break

    def hide(self) -> None:
        self.win.withdraw()

    @property
    def visible(self) -> bool:
        try:
            return bool(self.win.winfo_exists()) and self.win.state() != "withdrawn"
        except tk.TclError:
            return False

    # --------------------------------------------------------------- 日志
    def append_log(self, tag: str, clock: str, text: str) -> None:
        """主窗口把每条日志同时写进缓冲与这里（窗口隐藏时 Text 依然存在）。"""
        try:
            self.txt.insert(tk.END, f"{clock}  {text}\n", tag)
            # 超出缓冲容量时 Text 也要跟着裁，否则长时间挂机会越积越多
            lines = int(self.txt.index("end-1c").split(".")[0])
            excess = lines - self.store.capacity
            if excess > 0:
                self.txt.delete("1.0", f"{excess + 1}.0")
            if self.autoscroll:
                self.txt.see(tk.END)
            if self.store.dropped:
                self.lbl_dropped.configure(text=f"（已丢弃最早的 {self.store.dropped} 条）")
        except tk.TclError:
            pass

    #: 由 App 注入，跟随设置里的「自动滚动」
    autoscroll: bool = True

    def copy_log(self) -> None:
        self.win.clipboard_clear()
        self.win.clipboard_append(self.txt.get("1.0", tk.END))

    def export_txt(self, out_dir: Path) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.win,
            initialdir=str(out_dir),
            initialfile=f"fiil_log_{datetime.now():%Y%m%d_%H%M%S}.txt",
            defaultextension=".txt",
            filetypes=[("文本", "*.txt"), ("全部", "*.*")],
        )
        if not path:
            return
        Path(path).write_text(self.txt.get("1.0", tk.END), encoding="utf-8")

    def export_csv(self, out_dir: Path) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.win,
            initialdir=str(out_dir),
            initialfile=f"fiil_log_{datetime.now():%Y%m%d_%H%M%S}.csv",
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv"), ("全部", "*.*")],
        )
        if not path:
            return
        rows = self.store.csv_rows()
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=["time", "dir", "data", "note"])
            writer.writeheader()
            writer.writerows(rows)

    def clear_log(self) -> None:
        self.txt.delete("1.0", tk.END)
        self.store.clear()
        self.lbl_dropped.configure(text="")

    def sync_from_store(self) -> None:
        """缓冲被外部改动（如缩容）后，用缓冲内容整体重画 Text。"""
        try:
            self.txt.delete("1.0", tk.END)
            for entry in self.store.entries():
                self.txt.insert(tk.END, entry.line() + "\n", entry.tag)
            if self.autoscroll:
                self.txt.see(tk.END)
        except tk.TclError:
            pass


def open_settings(app: Any, page: str | None = None) -> SettingsWindow:
    """惰性创建并显示设置窗口（App 侧只调这个）。"""
    win: SettingsWindow | None = getattr(app, "settings_window", None)
    if win is None or not win.win.winfo_exists():
        win = SettingsWindow(
            app.root,
            store=app.log_store,
            current=app.settings,
            on_apply=app.apply_settings,
            on_save=app.save_settings,
        )
        app.settings_window = win
    win.show(page)
    return win
