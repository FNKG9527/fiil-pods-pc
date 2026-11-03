"""无边框自绘控件：分段选择器、开关、卡片。

为什么不用 ttk 原生控件：Windows 的 vista 主题把 Button / Checkbutton 画成带凹槽的
灰方块，同一个界面上既有 ttk 的立体按钮又有 tk 的扁平 Label，视觉语言直接分裂
——这是「廉价」的主要来源。这里用 tk.Frame + tk.Label + Canvas 自绘三个最常用的
控件，再统一收口到一套配色与尺寸上，界面才会显得是「一个人画的」。

三个控件都不依赖 ttk 主题，可在 Tk 默认主题下正常显示；所有颜色都来自 ui_theme，
不在这里写字面量。
"""

from __future__ import annotations

import tkinter as tk
from typing import Any, Callable, Sequence

import ui_theme as theme


def _bg(widget: Any) -> str:
    try:
        return str(widget.cget("bg"))
    except (tk.TclError, AttributeError):
        return theme.color("card")


class Card(tk.Frame):
    """白底卡片：标题行 + 内容区，可选右侧动作区。

    取代原来的「卡片 + 左侧 3px 语义色竖条」：彩色竖条一多，整屏就像调色板；
    这一版只用一层极浅的描边把卡片从底色上浮起来，语义色留给真正需要报警的状态。
    """

    def __init__(self, master: Any, title: str, *, hint: str = "",
                 wrap: int | None = None, **kwargs: Any) -> None:
        super().__init__(master, bg=theme.color("card"),
                         highlightthickness=1,
                         highlightbackground=theme.color("border"),
                         **kwargs)
        self._wrap = wrap or theme.LEFT_PANE_WIDTH - 40

        self.head = tk.Frame(self, bg=theme.color("card"))
        self.head.pack(fill=tk.X, padx=theme.PANEL_PADX,
                       pady=(theme.PANEL_PADY, theme.SPACE["sm"]))

        self.lbl_title = tk.Label(
            self.head, text=title, bg=theme.color("card"), fg=theme.color("text"),
            font=(theme.FONT_UI, theme.FONT_SIZE_TITLE, "bold"), anchor=tk.W)
        self.lbl_title.pack(side=tk.LEFT)

        self.lbl_hint = tk.Label(
            self.head, text=hint, bg=theme.color("card"), fg=theme.color("faint"),
            font=(theme.FONT_UI, theme.FONT_SIZE_SMALL), anchor=tk.W)
        if hint:
            self.lbl_hint.pack(side=tk.LEFT, padx=(theme.SPACE["md"], 0))

        #: 标题行右侧的挂载点，供「刷新」这类动作按钮使用。
        #: 这里不 pack：Tk 的 Frame 即使没有子控件也会占 1px，五张卡都塞一个空 Frame
        #: 会污染布局树；真正要放按钮的卡片自己 pack 一下即可（fill=tk.X 不会跑位）。
        self.actions = tk.Frame(self.head, bg=theme.color("card"))

        self.body = tk.Frame(self, bg=theme.color("card"))
        self.body.pack(fill=tk.BOTH, expand=True, padx=theme.PANEL_PADX,
                       pady=(0, theme.PANEL_PADY))

        self._note: tk.Label | None = None
        self._note_text = ""

    def note(self, text: str, tone: str = "faint") -> None:
        """卡片脚注：小字、淡色、自动换行。重复调用只更新文字，不会叠出第二行。"""
        self._note_text = text
        if not text:
            if self._note is not None:
                self._note.configure(text="")
            return
        if self._note is None:
            self._note = tk.Label(
                self.body, bg=theme.color("card"), fg=theme.color(tone),
                font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
                justify=tk.LEFT, anchor=tk.W, wraplength=self._wrap)
            self._note.pack(fill=tk.X, pady=(theme.SPACE["sm"], 0))
        self._note.configure(text=text, fg=theme.color(tone))


class Segmented(tk.Frame):
    """分段选择器：一排等宽互斥选项，选中项白底 + 细描边，未选中项落在浅色底槽上。

    比一排独立按钮安静得多——用户一眼看到「一组里选了哪个」，而不是「五个一样的
    按钮里猜哪个是当前值」。这也是 macOS / Windows 11 设置页的通行做法。
    """

    def __init__(self, master: Any, options: Sequence[tuple[Any, str]], *,
                 command: Callable[[Any], None] | None = None,
                 width: int | None = None, **kwargs: Any) -> None:
        super().__init__(master, bg=theme.color("track"), padx=2, pady=2, **kwargs)
        self._command = command
        self._buttons: dict[Any, tk.Label] = {}
        self._order: list[Any] = []
        self._value: Any = None
        self._enabled = True
        self._width = width
        #: 等宽用的 uniform 组名；同一控件内所有选项共用一列规则
        self._uniform = f"seg{id(self)}"

        for value, label in options:
            self._buttons[value] = self._make_cell(label)
            self._order.append(value)
        self._layout()

        if self._buttons:
            self.set(next(iter(self._buttons)))

    def _make_cell(self, label: str) -> tk.Label:
        cell = tk.Label(
            self, text=label, bg=theme.color("track"), fg=theme.color("muted"),
            font=(theme.FONT_UI, theme.FONT_SIZE_BASE),
            padx=theme.SPACE["md"], pady=theme.SPACE["xs"] - 1,
            # 描边厚度恒为 1px：选中时只换颜色，不换厚度。若选中才加 1px 描边，
            # 整行会随选择变化 2px，下面的卡片跟着上下跳。
            highlightthickness=1, highlightbackground=theme.color("track"),
            cursor="hand2", anchor=tk.CENTER)
        if self._width is not None:
            cell.configure(width=self._width)
        cell.bind("<Button-1>", lambda _e, w=cell: self._on_click(self._value_of(w)))
        cell.bind("<Enter>", lambda _e, w=cell: self._on_enter(self._value_of(w)))
        cell.bind("<Leave>", lambda _e, w=cell: self._on_leave(self._value_of(w)))
        return cell

    def _value_of(self, cell: tk.Label) -> Any:
        for v, c in self._buttons.items():
            if c is cell:
                return v
        return None

    def _layout(self) -> None:
        """按 _order 重排成等宽的一行。

        用 grid + uniform 而不是 pack(expand=True)：pack 会把剩余空间平均分给各格，
        但每格的「自然宽度」已经由文字长度决定了，结果是「高/中/低/静音」四格
        80/80/80/93px —— 一排里最后一格更宽，看着就是没对齐。
        """
        for col, value in enumerate(self._order):
            self.columnconfigure(col, weight=1, uniform=self._uniform)
            self._buttons[value].grid(row=0, column=col, sticky="nsew")

    # -- 对外 ---------------------------------------------------------------
    @property
    def cells(self) -> dict[Any, tk.Label]:
        """选项值 → 承载它的 Label。给需要「按值找控件」的旧代码留的入口。"""
        return dict(self._buttons)

    @property
    def value(self) -> Any:
        return self._value

    def set(self, value: Any) -> None:
        """设置当前值（不触发 command）。未知值会被忽略。"""
        if value not in self._buttons:
            return
        self._value = value
        for v, lbl in self._buttons.items():
            selected = v == value
            # 字重也保持 normal：粗体字宽不同，会把这排选项的宽度挤来挤去。
            # 选中的区别只有「白底 + 深字」，已经足够醒目。
            lbl.configure(
                bg=theme.color("thumb") if selected else theme.color("track"),
                fg=theme.color("text") if selected else theme.color("muted"),
                highlightbackground=theme.color("border") if selected
                else theme.color("track"))

    def clear(self) -> None:
        """回到「未读回」状态：全部落回底槽，不给用户假信息。"""
        self._value = None
        for lbl in self._buttons.values():
            lbl.configure(bg=theme.color("track"), fg=theme.color("faint"),
                          highlightbackground=theme.color("track"))

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        for v, lbl in self._buttons.items():
            if not enabled:
                lbl.configure(cursor="", fg=theme.color("faint"))
            else:
                lbl.configure(cursor="hand2",
                              fg=theme.color("text") if v == self._value
                              else theme.color("muted"))

    def add(self, value: Any, label: str, *, before: Any = None) -> tk.Label:
        """动态补一个选项（例如 GAIA 机型的「音乐 / 视频」低延迟档），返回新格子。"""
        cell = self._make_cell(label)
        self._buttons[value] = cell
        at = self._order.index(before) if before in self._order else len(self._order)
        self._order.insert(at, value)
        self._layout()
        if self._value is not None:
            self.set(self._value)
        return cell

    # -- 内部 ---------------------------------------------------------------
    def _on_click(self, value: Any) -> None:
        if not self._enabled:
            return
        self.set(value)
        if self._command is not None:
            self._command(value)

    def _on_enter(self, value: Any) -> None:
        if not self._enabled:
            return
        lbl = self._buttons.get(value)
        if lbl is not None and value != self._value:
            lbl.configure(bg=theme.color("border_soft"), fg=theme.color("text"))

    def _on_leave(self, value: Any) -> None:
        lbl = self._buttons.get(value)
        if lbl is not None and value != self._value:
            lbl.configure(bg=theme.color("track"), fg=theme.color("muted"))


class Toggle(tk.Frame):
    """开关控件：左侧文字、右侧 34x18 胶囊滑块。

    用自绘开关替代 ttk.Checkbutton：勾选框的小方块在 9 号字旁边显得局促，
    开关的「开/关」两态也比勾选框更符合「模式」这种语义。
    """

    WIDTH = 34
    HEIGHT = 18

    def __init__(self, master: Any, text: str, *,
                 command: Callable[[bool], None] | None = None,
                 label_width: int = 0, **kwargs: Any) -> None:
        """label_width > 0 时把文字列锁成该像素宽，让一列开关的滑块竖直对齐。

        用像素而不是字符宽：中文字符宽度和位数不是一回事，「LDAC 高清」按字符算
        只有 8 格，实际却要 59px，算出来的格子会把字裁掉。

        实现用 grid 的 columnconfigure(minsize=...)，不要套 pack_propagate(False)
        的容器 Frame —— 那种容器不指定 height 时高度是 1px，里面的文字会被压扁到
        看不见（height 只有 1 像素，字还在，但一个像素也显不出来）。
        """
        super().__init__(master, bg=_bg(master), **kwargs)
        self._command = command
        self._on = False
        self._enabled = True

        self.lbl = tk.Label(self, text=text, bg=_bg(master), fg=theme.color("text"),
                            font=(theme.FONT_UI, theme.FONT_SIZE_BASE), anchor=tk.W)
        self.lbl.grid(row=0, column=0, sticky="w")
        if label_width:
            self.columnconfigure(0, minsize=label_width)

        self.canvas = tk.Canvas(self, width=self.WIDTH, height=self.HEIGHT,
                                bg=_bg(master), highlightthickness=0, bd=0,
                                cursor="hand2")
        self.canvas.grid(row=0, column=1, padx=(theme.SPACE["lg"], 0))
        self.canvas.bind("<Button-1>", lambda _e: self.toggle())
        self.lbl.bind("<Button-1>", lambda _e: self.toggle())
        self._paint()

    # -- 对外 ---------------------------------------------------------------
    def get(self) -> bool:
        return self._on

    def set(self, on: bool) -> None:
        """设置状态（不触发 command）。"""
        self._on = bool(on)
        self._paint()

    def toggle(self) -> None:
        if not self._enabled:
            return
        self._on = not self._on
        self._paint()
        if self._command is not None:
            self._command(self._on)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self.canvas.configure(cursor="hand2" if enabled else "")
        self.lbl.configure(fg=theme.color("text") if enabled else theme.color("faint"))
        self._paint()

    # -- 内部 ---------------------------------------------------------------
    def _paint(self) -> None:
        c = self.canvas
        c.delete("all")
        if not self._enabled:
            track = theme.color("border")
        elif self._on:
            track = theme.color("accent")
        else:
            track = theme.color("track")
        # 用两个圆弧 + 一个矩形拼出胶囊（Tk canvas 没有圆角矩形）
        r = self.HEIGHT // 2
        c.create_oval(0, 0, self.HEIGHT, self.HEIGHT, fill=track, outline=track)
        c.create_rectangle(r, 0, self.WIDTH - r, self.HEIGHT, fill=track, outline=track)
        c.create_oval(self.WIDTH - self.HEIGHT, 0, self.WIDTH, self.HEIGHT,
                      fill=track, outline=track)
        knob_x = self.WIDTH - self.HEIGHT + 2 if self._on else 2
        c.create_oval(knob_x, 2, knob_x + self.HEIGHT - 4, self.HEIGHT - 2,
                      fill=theme.color("thumb"), outline="")


class QuietButton(tk.Label):
    """扁平文字按钮：无边框、悬停才浮出浅底。

    主窗口里出现频率最高的是「刷新 / 后台运行 / 退出」这类次要动作，ttk 按钮的
    立体边缘会把它们抬到和主操作一样重；扁平后界面立刻安静。
    """

    def __init__(self, master: Any, text: str, command: Callable[[], None], *,
                 primary: bool = False, **kwargs: Any) -> None:
        bg = theme.color("accent") if primary else _bg(master)
        fg = theme.color("on_accent") if primary else theme.color("muted")
        super().__init__(master, text=text, bg=bg, fg=fg,
                         font=(theme.FONT_UI, theme.FONT_SIZE_BASE),
                         padx=theme.SPACE["md"], pady=theme.SPACE["xs"],
                         cursor="hand2", **kwargs)
        self._command = command
        self._primary = primary
        self._base_bg = bg
        self.bind("<Button-1>", lambda _e: self._command())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _on_enter(self, _e: Any = None) -> None:
        self.configure(bg=theme.color("accent_hover") if self._primary
                       else theme.color("card_alt"))

    def _on_leave(self, _e: Any = None) -> None:
        self.configure(bg=self._base_bg)
