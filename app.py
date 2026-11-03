"""FIIL 耳机控制 —— FIIL 蓝牙耳机的 PC 控制台（tkinter + Bleak）

运行：
    python app.py

设计约束（来自任务书）：
  * 界面面向普通用户，日常操作（降噪 / 低延迟 / 提示音量）必须一屏可达。
  * 每一行发送/接收的字节仍要显示来源与响应，供 Android 模块复用。
  * 无法验证的控制功能只保留在「高级工具 → 原始 Hex」，不进入语义化控件。
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

import overview as ov
import settings as st
import ui_state
import ui_theme as theme
import ui_widgets as ui
from ble_worker import BleWorker, Command, Event
from fiil_protocol import MafMode
from log_store import LogStore
from quick_controls import ControlState, menu_model
from scroll_frame import ScrollFrame
from tray_support import TrayIcon, build_menu_items, load_tray_backend
from window_lifecycle import MainThreadDispatcher, WindowLifecycle

#: 产品名：窗口标题、顶栏、托盘提示、退出确认都从这里取，改名只需改这一行。
APP_NAME = "FIIL 耳机控制"
#: 副标题：一句话说清它是干什么的，比一串技术名词好懂。
APP_SUBTITLE = "蓝牙耳机控制台"
#: 兼容旧引用；进程名与安装包仍叫 FiilPodsPC（改了会丢已记住的耳机地址与升级链）。
APP_TITLE = APP_NAME
#: 卡片里「小标题 + 控件」那一排的小标题列宽（像素）。按字符宽度算会裁字。
SUB_LABEL_WIDTH = 56
#: 一行开关左侧文字的列宽（像素），三行滑块因此能竖直对齐。
SWITCH_LABEL_WIDTH = 78
#: 状态总览的列数。七项按两列排（4 行），按三列排会剩两格空位。
OVERVIEW_COLUMNS = 2
APP_VERSION = "1.5.0"


def _app_dir() -> Path:
    """可写数据目录：打包成 exe 后程序目录通常在 Program Files（只读），
    所以冻结运行时把 out/ 与设备表放到 %LOCALAPPDATA%\\FiilPodsPC；源码运行时仍用脚本目录。"""
    if getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "FiilPodsPC"
    return Path(__file__).resolve().parent


OUT_DIR = _app_dir() / "out"
SETTINGS_FILE = _app_dir() / "settings.json"
WINDOW_FILE = _app_dir() / "window.json"


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME}  v{APP_VERSION}")

        # 设置先加载：窗口尺寸、扫描超时等都取决于它
        self.settings, setting_warnings = st.load(SETTINGS_FILE)
        self.log_store = LogStore(capacity=self.settings.log_max_lines)
        size = ui_state.load(WINDOW_FILE) if self.settings.remember_window else ui_state.WindowSize()
        self.root.geometry(size.geometry())
        self.root.minsize(*ui_state.MIN_SIZE)

        self.evt_q: queue.Queue[Event] = queue.Queue()
        self.cmd_q: queue.Queue[Command] = queue.Queue()
        self.worker = BleWorker(self.evt_q, self.cmd_q)
        self.worker.start()
        self._push_worker_config()

        self.connected = False
        self.scan_results: list[tuple[str, str, int | None, Any]] = []
        self.battery_state: Any = None

        # 写后读回校验：记下期望值，收到回读时比对（None = 当前无待校验项）
        self.maf_expect: int | None = None
        self.cinema_expect: bool | None = None
        self.ll_expect: int | None = None
        self.mp_expect: bool | None = None
        self.tone_expect: int | None = None
        self.ldac_expect: bool | None = None

        # 托盘菜单用的最后已知状态（None = 还没读到，不要编造默认值）
        self.maf_value: int | None = None
        self.ll_value: int | None = None
        self.cinema_value: bool | None = None
        self.mp_value: bool | None = None
        self.tone_value: int | None = None
        self.ldac_value: bool | None = None
        self.ldac_unlocked: bool | None = None

        # 托盘与主线程调度：pystray 在自己的线程跑，所有 Tk 动作都排回主线程
        self._dispatch_q: queue.Queue = queue.Queue()
        self._dispatcher = MainThreadDispatcher(
            self._dispatch_q, threading.get_ident(),
            lambda exc: self._append("err", "", f"!! 托盘回调异常：{exc!r}"),
        )
        backend = load_tray_backend()
        self.tray = TrayIcon(backend, f"{APP_NAME}  v{APP_VERSION}", self._on_tray_action)
        self.settings_window = None

        self._build_ui()
        self._apply_settings_to_ui()
        self._refresh_overview()
        self._prefill_last_addr()
        self.lifecycle = WindowLifecycle(root, self.tray, self.worker)
        self._install_window_callbacks()

        for warning in setting_warnings:
            self._append("sys", "", f"[设置] {warning}")

        # 托盘必须等界面建好后再启动：不可用时要往日志区写原因
        if backend.available and not self.tray.start(self._tray_items()):
            self._append("sys", "", f"[托盘] 初始化失败：{self.tray.error or '原因未知'}；程序保持普通窗口模式。")
        elif not backend.available:
            self._append("sys", "", f"[托盘] 不可用：{backend.error}")

        self.root.after(60, self._pump)

        # 启动后直接隐藏到托盘（开机自启场景）；没有托盘时不能把用户困在看不见的窗口里
        if self.settings.auto_hide_to_tray and getattr(self.tray, "available", False):
            self.root.after(300, self.hide_to_tray)

    def _prefill_last_addr(self) -> None:
        """启动时把上次连过的地址填好：耳机不广播时一键即可连上，不用去翻日志。"""
        try:
            from ble_worker import _load_known_devices
            table = _load_known_devices()
            if not table:
                return
            addr = max(
                table.items(),
                key=lambda kv: str(kv[1].get("last_connected") or ""),
            )[0]
            self.var_addr.set(addr)
            name = str(table.get(addr, {}).get("name") or "").strip()
            self.status.set(
                f"上次连接：{name or 'FIIL 耳机'} [{addr}] —— 可直接点「连接」"
            )
            # 设置里开了自动连接就直接连，省掉一次手动点击
            if self.settings.auto_connect:
                self.root.after(600, lambda: self.worker.submit(Command("connect", addr)))
                self._append("sys", "", f"[设置] 启动自动连接已开启，正在连接上次设备 {addr}")
        except Exception:  # noqa: BLE001 - 预填失败不影响启动
            pass

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        """v1.5.0 版式：一条白色标题条 + 一条连接条 + 左右双栏。

        与 v1.4.0 的差别只在视觉语言：深色品牌带、每张卡片的 3px 彩色竖条、ttk 立体
        按钮全部退场，改用中性灰阶 + 1px 描边 + 自绘分段器/开关。控件名与事件处理
        （_handle_event / 各 _on_set_*）一行没动，界面只是这些属性的另一种画法。
        """
        self._apply_ttk_style()
        self.root.configure(bg=theme.color("bg"))

        self._build_header()
        self._build_connect_bar()

        # ---- 主体：左控制 / 右状态总览 ----
        body = tk.Frame(self.root, bg=theme.color("bg"))
        body.pack(fill=tk.BOTH, expand=True,
                  padx=theme.SPACE["xl"], pady=theme.SPACE["sm"])

        left = ScrollFrame(body, width=theme.LEFT_PANE_WIDTH)
        left.pack(side=tk.LEFT, fill=tk.Y)
        # 1120x720 下左栏四张卡正好一屏放完（实测内容 559px / 视口 561px），不出滚动条；
        # 窗口缩到最小高度 620 时就放不下了，所以仍套滚动容器兜底。
        self.left_scroll = left

        right = tk.Frame(body, bg=theme.color("bg"))
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(theme.SPACE["xl"], 0))

        self._build_left(left.body)
        self._build_right(right)

        # ---- 底部状态栏 ----
        self.status = tk.StringVar(value="就绪 · 先扫描设备，选中 FIIL 耳机后连接")
        bar = tk.Label(self.root, textvariable=self.status, anchor=tk.W,
                       bg=theme.color("bg"), fg=theme.color("faint"),
                       font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
                       padx=theme.SPACE["xl"], pady=theme.SPACE["sm"])
        bar.pack(fill=tk.X, side=tk.BOTTOM)

        # 自绘控件不持有真值：BooleanVar / StringVar 仍是唯一真值源，控件靠 trace 跟随。
        # 这样托盘、写后读回校验、掉线清空三条既有链路都不用改一行。
        for var in (self.maf_var, self.ll_var, self.tone_var):
            var.trace_add("write", lambda *_: self._refresh_control_states())
        self.ldac_lock_var.trace_add("write", lambda *_: self._sync_lock_label())
        self._refresh_control_states()

    def _apply_ttk_style(self) -> None:
        """让 ttk 的底色跟上主题。

        ttk.Frame 默认画系统灰（#f0f0f0），与卡片的纯白撞在一起会显脏；
        这里只改底色与 Notebook 页签的配色，Combobox / Spinbox 仍用系统原生绘制，
        保证键盘与无障碍行为不变。
        """
        try:
            style = ttk.Style()
            style.configure("TFrame", background=theme.color("bg"))
            style.configure("TNotebook", background=theme.color("bg"), borderwidth=0)
            style.configure("TNotebook.Tab", padding=(theme.SPACE["lg"], theme.SPACE["sm"]),
                            font=(theme.FONT_UI, theme.FONT_SIZE_BASE))
        except tk.TclError:
            pass

    def _build_header(self) -> None:
        """白色标题条：左边品牌名 + 版本，右边三个低调文字按钮。

        去掉深色带与 2px 亮蓝分割线后，界面从「一块深蓝压着一堆灰框」变成一张
        干净的白纸；层次靠 1px 浅灰分界线，不靠颜色。
        """
        head = tk.Frame(self.root, bg=theme.color("header_bg"))
        head.pack(fill=tk.X, side=tk.TOP)

        inner = tk.Frame(head, bg=theme.color("header_bg"))
        inner.pack(fill=tk.X, padx=theme.SPACE["xl"], pady=theme.SPACE["md"])

        tk.Label(inner, text=APP_NAME, bg=theme.color("header_bg"),
                 fg=theme.color("header_text"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_BRAND, "bold")).pack(side=tk.LEFT)
        tk.Label(inner, text=APP_SUBTITLE, bg=theme.color("header_bg"),
                 fg=theme.color("header_muted"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=(theme.SPACE["md"], 0))
        tk.Label(inner, text=f"v{APP_VERSION}", bg=theme.color("header_bg"),
                 fg=theme.color("header_muted"),
                 font=theme.mono_font(theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=(theme.SPACE["md"], 0))

        for text, cmd in (("退出", self.request_exit),
                          ("后台运行", self.hide_to_tray),
                          ("设置", self.open_settings)):
            ui.QuietButton(inner, text, cmd).pack(side=tk.RIGHT, padx=(theme.SPACE["sm"], 0))

        tk.Frame(self.root, bg=theme.color("border_soft"), height=1).pack(fill=tk.X)

    def _build_connect_bar(self) -> None:
        """设备连接条：扫描 / 选择 / 连接 / 断开 + 状态胶囊，第二行是直连地址。"""
        bar = tk.Frame(self.root, bg=theme.color("card"),
                       highlightthickness=1,
                       highlightbackground=theme.color("border"))
        bar.pack(fill=tk.X, padx=theme.SPACE["xl"], pady=(theme.SPACE["md"], 0))

        row = tk.Frame(bar, bg=theme.color("card"))
        row.pack(fill=tk.X, padx=theme.PANEL_PADX, pady=(theme.PANEL_PADY, theme.SPACE["sm"]))

        ui.QuietButton(row, "扫描设备", self._on_scan).pack(side=tk.LEFT)
        self.cmb_dev = ttk.Combobox(row, width=38, state="readonly",
                                    font=(theme.FONT_UI, theme.FONT_SIZE_BASE))
        self.cmb_dev.pack(side=tk.LEFT, padx=theme.SPACE["md"])
        # 主操作用实心蓝：整屏只有这一个按钮是蓝的，视线自然落到「连接」上
        self.btn_conn = ui.QuietButton(row, "连接", self._on_connect, primary=True)
        self.btn_conn.pack(side=tk.LEFT)
        ui.QuietButton(row, "断开", self._on_disconnect).pack(
            side=tk.LEFT, padx=(theme.SPACE["sm"], 0))

        # 状态胶囊：浅底 + 同色文字（不是色块压白字）。整屏唯一的实心色块留给
        # 「连接」按钮，状态只在需要时轻轻亮一下，界面才不会又变回一块调色板。
        # 仍是 tk.Label —— _handle_event 里直接 configure(bg=/fg=) 换色，
        # 换成自绘控件反而要多一条同步链路。
        self.lbl_state = tk.Label(row, text="未连接", fg=theme.color("muted"),
                                  bg=theme.color("card_alt"),
                                  padx=theme.SPACE["lg"], pady=theme.SPACE["xs"] - 1,
                                  font=(theme.FONT_UI, theme.FONT_SIZE_SMALL, "bold"))
        self.lbl_state.pack(side=tk.RIGHT)

        # ---- 直连地址（扫描不到时的逃生通道）----
        # 实测：FIIL 双模耳机被经典蓝牙占用时不再发 BLE 广播，但它仍可用地址直连。
        row2 = tk.Frame(bar, bg=theme.color("card"))
        row2.pack(fill=tk.X, padx=theme.PANEL_PADX, pady=(0, theme.PANEL_PADY))
        tk.Label(row2, text="直连地址", bg=theme.color("card"), fg=theme.color("muted"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(side=tk.LEFT)
        self.var_addr = tk.StringVar(value="")
        ttk.Entry(row2, textvariable=self.var_addr, width=18,
                  font=theme.mono_font()).pack(side=tk.LEFT, padx=theme.SPACE["sm"])
        ui.QuietButton(row2, "按地址连接", self._on_connect_addr).pack(side=tk.LEFT)
        tk.Label(row2, text="耳机不出现在扫描列表时用；上次连过的地址会自动记住",
                 bg=theme.color("card"), fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=theme.SPACE["md"])

    # -- 界面小工具 -----------------------------------------------------------
    def _readback(self, parent: Any, var: tk.StringVar, *,
                  side: str = tk.LEFT, padx: int = 0,
                  grid_column: int | None = None) -> tk.Label:
        """耳机真实回报值：小字、淡蓝，提示「这是读回来的，不是你点的」。

        父容器用 grid 排布时传 grid_column（pack 和 grid 不能在同一个容器里混用）；
        不传就按 pack(side=...) 放在旁边。
        """
        lbl = tk.Label(parent, textvariable=var, bg=theme.color("card"),
                       fg=theme.color("accent"),
                       font=(theme.FONT_UI, theme.FONT_SIZE_SMALL), anchor=tk.W)
        if grid_column is None:
            lbl.pack(side=side, padx=padx)
        else:
            lbl.grid(row=0, column=grid_column, sticky="e", padx=padx)
        return lbl

    def _switch_row(self, parent: Any, text: str, var_on: tk.BooleanVar,
                    state_var: tk.StringVar, command: Any) -> Any:
        """一行开关：左文字 + 胶囊滑块，右读回值。

        var_on 仍是 tk.BooleanVar —— 它是整个程序唯一的真值源（托盘、写后校验、
        掉线回滚都读写它）。这里先把变量改掉再回调，既有的 _on_set_* 才读得到新值。
        """
        row = tk.Frame(parent, bg=theme.color("card"))
        row.pack(fill=tk.X, pady=(0, theme.SPACE["sm"]))

        def on_click(on: bool) -> None:
            var_on.set(bool(on))
            command()

        # 文字列按像素锁宽：三行开关的滑块才能竖直对齐（「LDAC 高清」比另外两个长）
        toggle = ui.Toggle(row, text, command=on_click, label_width=SWITCH_LABEL_WIDTH)
        toggle.pack(side=tk.LEFT)
        # 变量被别处改动（读回 / 托盘 / 未连接回滚）时，滑块跟着动
        var_on.trace_add("write", lambda *_, v=var_on, w=toggle: w.set(bool(v.get())))
        self._readback(row, state_var, side=tk.RIGHT)
        return toggle

    def _build_left(self, parent: Any) -> None:
        wrap = theme.LEFT_PANE_WIDTH - 70

        # ---- 电量 ----
        card = ui.Card(parent, "电量", wrap=wrap)
        card.pack(fill=tk.X, pady=(0, theme.PANEL_GAP))
        ui.QuietButton(card.actions, "刷新", self._on_refresh_all).pack(side=tk.RIGHT)
        card.actions.pack(side=tk.RIGHT)

        grid = tk.Frame(card.body, bg=theme.color("card"))
        grid.pack(fill=tk.X)
        # 竖排（标签在上、数值在下）而不是「标签 数值 标签 数值」横排：
        # 横排时 3 组在 420px 宽度里放不下，第三组的数字会被父容器裁掉。
        for col in range(3):
            grid.columnconfigure(col, weight=1, uniform="bat")

        self.bat_vars = {}
        self.bat_labels = {}
        self.bat_bars: dict[str, tk.Canvas] = {}
        for i, (key, label) in enumerate((("left", "左耳"), ("right", "右耳"), ("case", "充电盒"))):
            cell = tk.Frame(grid, bg=theme.color("card"))
            cell.grid(row=0, column=i, sticky="nsew", padx=(0, theme.SPACE["md"]))
            lbl = tk.Label(cell, text=label, bg=theme.color("card"),
                           fg=theme.color("faint"),
                           font=(theme.FONT_UI, theme.FONT_SIZE_SMALL), anchor=tk.W)
            lbl.pack(fill=tk.X)
            self.bat_labels[key] = lbl
            v = tk.StringVar(value="--")
            self.bat_vars[key] = v
            tk.Label(cell, textvariable=v, bg=theme.color("card"), fg=theme.color("text"),
                     font=theme.value_font(), anchor=tk.W).pack(fill=tk.X)
            # 3px 细条：纯数字太干，一根进度条把「还剩多少」变成一眼可扫的图形。
            # Canvas 自绘是因为 ttk.Progressbar 在 vista 主题下强制 20px 高且带边框。
            bar = tk.Canvas(cell, height=4, bg=theme.color("track"),
                            highlightthickness=0, bd=0)
            bar.pack(fill=tk.X, pady=(theme.SPACE["xs"], 0))
            self.bat_bars[key] = bar

        # ---- 降噪模式 MAF ----
        card = ui.Card(parent, "降噪模式", hint="MAF", wrap=wrap)
        card.pack(fill=tk.X, pady=(0, theme.PANEL_GAP))

        self.maf_var = tk.StringVar(value="--")
        # 五档全部实机验证（exp_maf_five.py → docs/evidence/maf_five_20261025.txt）：
        # 逐档 SET 0→4，ACK 均成功，@3.0s 读回均等于写入值。
        # 文案用 FIIL+ 原文（关闭/降噪/开放/兼听/风中），不用「监听/自适应」等外部叫法。
        mrow = tk.Frame(card.body, bg=theme.color("card"))
        mrow.pack(fill=tk.X)
        self.maf_seg = ui.Segmented(
            mrow,
            ((int(MafMode.OFF), "关闭"),
             (int(MafMode.NOISE_CANCEL), "降噪"),
             (int(MafMode.OPEN), "开放"),
             (int(MafMode.LISTEN), "兼听"),
             (int(MafMode.WIND), "风中")),
            command=self._on_pick_maf)
        self.maf_seg.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._readback(mrow, self.maf_var, padx=(theme.SPACE["md"], 0))
        card.note("五档均已实测通过，切换约 2s 生效。")

        # ---- 模式开关（影院 / 畅连 / LDAC）----
        # 三者都是「开关 + 读回值」的同构结构，分三张卡片会各多出标题与内边距，
        # 合并成一张既省竖向空间，语义上也确实同属「开关类」。
        card = ui.Card(parent, "模式开关", wrap=wrap)
        card.pack(fill=tk.X, pady=(0, theme.PANEL_GAP))

        self.cinema_on = tk.BooleanVar(value=False)
        self.cinema_state = tk.StringVar(value="--")
        self.chk_cinema = self._switch_row(card.body, "影院模式", self.cinema_on,
                                           self.cinema_state, self._on_set_cinema)

        self.mp_on = tk.BooleanVar(value=False)
        self.mp_state = tk.StringVar(value="--")
        self.chk_mp = self._switch_row(card.body, "蓝牙畅连", self.mp_on,
                                       self.mp_state, self._on_set_multipoint)

        self.ldac_on = tk.BooleanVar(value=False)
        self.ldac_state = tk.StringVar(value="--")
        self.chk_ldac = self._switch_row(card.body, "LDAC 高清", self.ldac_on,
                                         self.ldac_state, self._on_set_ldac)

        # 未激活时的告警：平时是空字符串。用一个始终存在的容器包住，只显隐里面的
        # 标签，避免反复 pack/pack_forget 把后面脚注的顺序打乱。
        self._lock_box = tk.Frame(card.body, bg=theme.color("card"))
        self._lock_box.pack(fill=tk.X)
        self.ldac_lock_var = tk.StringVar(value="")
        self.lbl_ldac_lock = tk.Label(
            self._lock_box, textvariable=self.ldac_lock_var, bg=theme.color("warn_soft"),
            fg=theme.color("warn"), font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
            justify=tk.LEFT, anchor=tk.W, wraplength=wrap,
            padx=theme.SPACE["md"], pady=theme.SPACE["sm"])
        self._lock_shown = False

        card.note("畅连切换会断链 10~20s 后自动重连；LDAC 需先在手机 App 激活，"
                  "与低延迟互斥。")

        # ---- 声音（低延迟 + 提示音量合一张卡）----
        # 两个都是「一行分段器 + 读回值」的同构结构，分成两张卡会各多出一层卡片
        # 描边、一个标题行和一份内边距；合起来左栏正好排满一屏，不用滚动。
        card = ui.Card(parent, "声音", wrap=wrap)
        # 最后一张卡不再留底部间隔：它下面是「高级工具」，那里已经有一段 pady
        card.pack(fill=tk.X)

        self.ll_var = tk.StringVar(value="--")
        self.tone_var = tk.StringVar(value="--")

        def sub_row(label: str, var: tk.StringVar,
                    row_pady: int) -> tuple[tk.Frame, tk.Frame]:
            """一行：[分组名] [分段器] [读回]，返回 (整行, 分段器专用格)。

            分组名列宽用 grid 的 minsize 锁成像素：按字符宽（width=5）算只有 34px，
            「提示音量」自然宽 44px，会把它裁掉 9px。也不能用 pack_propagate(False)
            的容器 Frame —— 那种容器不指定 height 时高度只有 1px，文字会被压扁。
            """
            row = tk.Frame(card.body, bg=theme.color("card"))
            row.pack(fill=tk.X, pady=(row_pady, 0))
            row.columnconfigure(0, minsize=SUB_LABEL_WIDTH)
            row.columnconfigure(1, weight=1)
            tk.Label(row, text=label, bg=theme.color("card"), fg=theme.color("muted"),
                     font=(theme.FONT_UI, theme.FONT_SIZE_SMALL), anchor=tk.W).grid(
                row=0, column=0, sticky="w")
            cell = tk.Frame(row, bg=theme.color("card"))
            cell.grid(row=0, column=1, sticky="ew")
            self._readback(row, var, grid_column=2, padx=(theme.SPACE["md"], 0))
            return row, cell

        lrow, lcell = sub_row("低延迟", self.ll_var, 0)
        self.ll_seg = ui.Segmented(lcell, ((0, "关闭"), (1, "开启")),
                                   command=self._on_set_low_latency)
        self.ll_seg.pack(fill=tk.X)
        # Mate 机型（含本机 Key Max）只有 0=关闭 / 1=开启两档 —— 实测 SET 2/3 被耳机拒绝。
        # 先按两档建；读到 2/3（GAIA 机型）时由 _ensure_ll_buttons 动态补上音乐/视频。
        self.ll_btns: dict[int, Any] = dict(self.ll_seg.cells)

        _trow, tcell = sub_row("提示音量", self.tone_var, theme.SPACE["md"])
        # 线值反序：0=高 / 1=中 / 2=低 / 3=静音（FIIL 原文 f43_select_operate_volume）
        self.tone_seg = ui.Segmented(
            tcell, ((0, "高"), (1, "中"), (2, "低"), (3, "静音")),
            command=self._on_set_tone)
        self.tone_seg.pack(fill=tk.X)
        self.tone_btns: dict[int, Any] = dict(self.tone_seg.cells)

        card.note("Mate 机型低延迟只有两档，下发音乐/视频会被 ACK 拒绝（不是没生效）。")

        self._refresh_control_states()

    def _build_right(self, parent: Any) -> None:
        """右侧：状态总览 + 高级工具。

        v1.2.0 起「收发日志 / 解析结果」两个标签页已搬进设置窗口的日志页，
        主窗口右侧只留一眼看完的状态表，不用再切标签。
        """
        box = tk.Frame(parent, bg=theme.color("card"),
                       highlightthickness=1, highlightbackground=theme.color("border"))
        box.pack(fill=tk.BOTH, expand=True)

        head = tk.Frame(box, bg=theme.color("card"))
        head.pack(fill=tk.X, padx=theme.PANEL_PADX,
                  pady=(theme.PANEL_PADY, theme.SPACE["md"]))
        tk.Label(head, text="状态总览", bg=theme.color("card"), fg=theme.color("text"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_TITLE, "bold")).pack(side=tk.LEFT)
        tk.Label(head, text="连接后自动读取", bg=theme.color("card"), fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=(theme.SPACE["md"], 0))
        ui.QuietButton(head, "刷新全部状态", self._on_refresh_all).pack(side=tk.RIGHT)

        # 状态总览：两列网格。七项按三列排的话，最后一行只剩 LDAC 一格、
        # 右下空掉三分之二，看着像没排完；两列是 4 行，每一格也更宽，
        # 长读数（降噪模式名、LDAC 状态）不会换行。
        grid = tk.Frame(box, bg=theme.color("card"))
        grid.pack(fill=tk.X, padx=theme.PANEL_PADX)
        for col in range(OVERVIEW_COLUMNS):
            grid.columnconfigure(col, weight=1, uniform="card")

        self.overview_cards: dict[str, tuple[tk.Frame, tk.Label, tk.Label]] = {}
        #: 每格左侧的状态点（随 tone 变色）
        self.overview_stripes: dict[str, tk.Frame] = {}
        #: 每格的内容区
        self.overview_inner: dict[str, tk.Frame] = {}
        self._overview_grid = grid

        # 原始 Hex 放右栏：左栏已排满，右栏在状态表下面还有一大片空白。
        # 把「手写字节」这种宽表格性质的输入搬过来，右侧就从「只读总览」变成
        # 「总览 + 高级工具」，两栏高度也平衡了。
        #
        # 顺序固定为「总览 → 工具 → 指路」，且一律 side=TOP：曾经把工具钉在底边
        # （side=BOTTOM），结果展开它时整块面板向"上"长高，按钮自己跳走 128px，
        # 鼠标底下的控件被换成了别的 —— 内容只能向下生长。
        self._build_hex_panel(box)

        # 弹性占位：窗口拉高时多余的空白落在这里，而不是把工具区顶飞
        tk.Frame(box, bg=theme.color("card"), height=0).pack(fill=tk.BOTH, expand=True)

        tk.Label(box, text="收发日志（原始字节）与解析结果在「设置 → 日志」页，"
                           "关掉主窗口仍继续记录。",
                 bg=theme.color("card"), fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
                 anchor=tk.W, justify=tk.LEFT).pack(
            fill=tk.X, padx=theme.PANEL_PADX,
            pady=(0, theme.PANEL_PADY))

    def _build_hex_panel(self, parent: Any) -> None:
        """右栏「高级工具」：默认折叠，点标题展开手写字节与静默监听。

        这两个功能属于逆向取证（发原始命令 / 被动收原始字节），与左栏的日常开关
        不是同一类操作；默认收起，主界面才「简单」。
        """
        wrap = 620  # 右栏比左栏宽得多，脚注按右栏宽度折行
        box = tk.Frame(parent, bg=theme.color("card"))
        box.pack(fill=tk.X, padx=theme.PANEL_PADX, pady=(theme.SPACE["lg"], theme.SPACE["md"]))

        head = tk.Frame(box, bg=theme.color("card"))
        head.pack(fill=tk.X)
        self._adv_open = False
        self._adv_btn = ui.QuietButton(head, "▸ 高级工具", self._toggle_advanced)
        self._adv_btn.pack(side=tk.LEFT)
        tk.Label(head, text="原始 Hex · 静默监听", bg=theme.color("card"),
                 fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=theme.SPACE["md"])

        body = tk.Frame(box, bg=theme.color("card"))
        self._adv_body = body

        erow = tk.Frame(body, bg=theme.color("card"))
        erow.pack(fill=tk.X, pady=(theme.SPACE["md"], 0))
        self.ent_hex = ttk.Entry(erow, font=theme.mono_font())
        self.ent_hex.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.ent_hex.insert(0, "00 27 01 00 02 01 00")
        ui.QuietButton(erow, "发送", self._on_send_hex).pack(
            side=tk.LEFT, padx=(theme.SPACE["md"], 0))

        quick = tk.Frame(body, bg=theme.color("card"))
        quick.pack(fill=tk.X, pady=(theme.SPACE["md"], 0))
        presets = [
            ("setUnlock", "00 27 01 00 04 FF 02 02 34"),
            ("GET_VERSION", "00 27 01 00 02 02 00"),
            ("GET_EQ", "00 27 01 00 02 04 00"),
            ("SET_MAF=1", "00 2C 01 00 01 01"),
            ("SET_CI=1", "00 32 01 00 01 01"),
        ]
        for label, hx in presets:
            ui.QuietButton(quick, label,
                           lambda h=hx: self._fill_hex(h)).pack(
                side=tk.LEFT, padx=(0, theme.SPACE["sm"]))

        tk.Label(body, text="帧结构 [seq][cid][type][rsv][lenF][cmdId][plen][payload…]；"
                            "上面所有按钮最终都是拼出这样一串字节。",
                 bg=theme.color("card"), fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL),
                 justify=tk.LEFT, anchor=tk.W, wraplength=wrap).pack(
            fill=tk.X, pady=(theme.SPACE["sm"], 0))

        tk.Frame(body, bg=theme.color("border_soft"), height=1).pack(
            fill=tk.X, pady=(theme.SPACE["md"], theme.SPACE["sm"]))

        lrow = tk.Frame(body, bg=theme.color("card"))
        lrow.pack(fill=tk.X)
        self.listen_secs = tk.StringVar(value="60")
        tk.Label(lrow, text="静默监听", bg=theme.color("card"), fg=theme.color("muted"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=(0, theme.SPACE["sm"]))
        ttk.Spinbox(lrow, from_=10, to=300, width=5,
                    textvariable=self.listen_secs).pack(side=tk.LEFT)
        tk.Label(lrow, text="秒，只收不发，用于抓取耳机主动上报",
                 bg=theme.color("card"), fg=theme.color("faint"),
                 font=(theme.FONT_UI, theme.FONT_SIZE_SMALL)).pack(
            side=tk.LEFT, padx=(theme.SPACE["sm"], theme.SPACE["md"]))
        ui.QuietButton(lrow, "开始", self._on_listen).pack(
            side=tk.LEFT, padx=(0, theme.SPACE["sm"]))
        ui.QuietButton(lrow, "停止",
                       lambda: self.worker.submit(Command("stop_listen"))).pack(side=tk.LEFT)

    def _toggle_advanced(self) -> None:
        """展开 / 收起高级工具。标题行的箭头跟着变，用户一眼知道点它能开合。"""
        self._adv_open = not self._adv_open
        if self._adv_open:
            self._adv_body.pack(fill=tk.X, pady=(theme.SPACE["sm"], 0))
            self._adv_btn.configure(text="▾ 高级工具")
        else:
            self._adv_body.pack_forget()
            self._adv_btn.configure(text="▸ 高级工具")

    def _make_card(self, key: str, label: str, row: int, col: int,
                   span: int = 1) -> None:
        """建一格状态：6px 状态点 + 标签 + 读数。

        v1.4.0 的「左侧 3px 彩条 + 整块淡底」在七格并排时会变成一块调色板；
        这一版只让状态点带色，卡片本身保持白底，七格看起来才像一张状态表。
        """
        cell = tk.Frame(self._overview_grid, bg=theme.color("card"))
        cell.grid(row=row, column=col, columnspan=span, sticky="nsew",
                  padx=theme.SPACE["sm"], pady=theme.SPACE["sm"])
        # 设置里关掉总览时，后建的卡片也要立刻隐藏，不能等下次应用设置
        if not self.settings.show_status_overview:
            cell.grid_remove()

        head = tk.Frame(cell, bg=theme.color("card"))
        head.pack(fill=tk.X, padx=theme.CARD_PADX, pady=(theme.CARD_PADY, 0))
        dot = tk.Frame(head, bg=theme.color("idle"), width=6, height=6)
        dot.pack(side=tk.LEFT)
        lbl = tk.Label(head, text=label, bg=theme.color("card"), fg=theme.color("faint"),
                       font=(theme.FONT_UI, theme.FONT_SIZE_SMALL), anchor=tk.W)
        lbl.pack(side=tk.LEFT, padx=(theme.SPACE["sm"], 0))

        val = tk.Label(cell, text="--", bg=theme.color("card"), fg=theme.color("idle"),
                       font=theme.value_font(), anchor=tk.W)
        val.pack(fill=tk.X, padx=theme.CARD_PADX, pady=(0, theme.CARD_PADY))

        self.overview_cards[key] = (cell, lbl, val)
        self.overview_stripes[key] = dot
        self.overview_inner[key] = cell

    def _refresh_overview(self) -> None:
        """按当前已知状态重画总览。未知项一律 --，绝不用默认值冒充读数。"""
        items = ov.build_overview(
            connected=self.connected,
            maf=self.maf_value,
            low_latency=self.ll_value,
            cinema=self.cinema_value,
            multipoint=self.mp_value,
            tone=self.tone_value,
            battery=self.battery_state,
            ldac=self.ldac_value,
            ldac_unlocked=self.ldac_unlocked,
        )
        # 末行落单时让最后一格横跨整行：七项两列排下来末行只剩 LDAC 一格，
        # 与其留半行空白，不如让它当宽行，承住这台机器最长的那个读数。
        span_last = len(items) % OVERVIEW_COLUMNS == 1
        for i, item in enumerate(items):
            if item.key not in self.overview_cards:
                span = OVERVIEW_COLUMNS if (span_last and i == len(items) - 1) else 1
                self._make_card(item.key, item.label, i // OVERVIEW_COLUMNS,
                                i % OVERVIEW_COLUMNS, span=span)
            _card, lbl, val = self.overview_cards[item.key]
            lbl.configure(text=item.label)
            val.configure(text=item.value, fg=theme.tone_color(item.tone))
            self._paint_card(item.key, item.tone)

    def _paint_card(self, key: str, tone: str) -> None:
        """按 tone 只染色状态点，卡片本身保持白底 —— 配色克制才有「高级」感。"""
        dot = self.overview_stripes.get(key)
        if dot is not None:
            dot.configure(bg=theme.tone_color(tone))

    def _refresh_control_states(self) -> None:
        """把最新的读回值灌进自绘控件（幂等；读到 None 时退回未选状态）。

        自绘控件不是真值源：maf_value / ll_value / tone_value 才是。这三个 StringVar
        一有写入就调用本方法，界面因此永远跟着「耳机说的」走，而不是「用户点的」走。
        """
        for seg, value in ((getattr(self, "maf_seg", None), self.maf_value),
                           (getattr(self, "ll_seg", None), self.ll_value),
                           (getattr(self, "tone_seg", None), self.tone_value)):
            if seg is None:
                continue
            if value is None:
                seg.clear()
            else:
                seg.set(int(value))

    def _sync_lock_label(self) -> None:
        """LDAC 未激活告警：有文字才占位，没文字时连底色都不露出来。"""
        lbl = getattr(self, "lbl_ldac_lock", None)
        if lbl is None:
            return
        text = (self.ldac_lock_var.get() or "").strip()
        if text and not self._lock_shown:
            lbl.pack(fill=tk.X, pady=(theme.SPACE["sm"], 0))
            self._lock_shown = True
        elif not text and self._lock_shown:
            lbl.pack_forget()
            self._lock_shown = False

    def _on_pick_maf(self, value: Any) -> None:
        """分段器传回的是线值整数，转成 MafMode 再交给既有动作（与托盘同一入口）。"""
        self._on_set_maf(MafMode(int(value)))

    # -------------------------------------------------------------- 事件泵
    def _pump(self) -> None:
        self._dispatcher.pump()
        dirty_overview = False
        try:
            while True:
                evt = self.evt_q.get_nowait()
                self._handle_event(evt)
                if evt.kind in ("conn", "maf", "lowlatency", "cinema", "multipoint",
                                "tone", "battery", "ldac", "ldac_unlock"):
                    dirty_overview = True
                if evt.kind in ("conn", "maf", "lowlatency", "cinema", "multipoint", "tone",
                                "ldac", "ldac_unlock"):
                    self._refresh_tray_menu()
        except queue.Empty:
            pass
        if dirty_overview:
            self._refresh_overview()
        self.root.after(60, self._pump)

    # -------------------------------------------------------------- 托盘协调
    def _control_snapshot(self) -> ControlState:
        return ControlState(
            connected=self.connected,
            maf=self.maf_value,
            low_latency=self.ll_value,
            cinema=self.cinema_value,
            multipoint=self.mp_value,
            tone=self.tone_value,
            ldac=self.ldac_value,
            ldac_unlocked=self.ldac_unlocked,
        )

    def _tray_items(self) -> list:
        return build_menu_items(
            menu_model(self._control_snapshot()),
            window_visible=not self.lifecycle.hidden,
        )

    def _refresh_tray_menu(self) -> None:
        if getattr(self.tray, "available", False):
            self.tray.update(self._tray_items())

    def _on_tray_action(self, item) -> None:
        """pystray 线程的回调入口：只投递，不碰 Tk。"""
        self._dispatcher.submit(lambda: self._apply_tray_action(item))

    def _apply_tray_action(self, item) -> None:
        action = item.action
        if action == "show":
            self.show_window()
        elif action == "hide":
            self.hide_to_tray()
        elif action == "exit":
            self.request_exit()
        elif action == "connect":
            self.show_window()
            self._on_connect_addr()
        elif action == "disconnect":
            self._on_disconnect()
        elif action == "refresh":
            self._on_refresh_all()
        elif action.startswith("set:"):
            self.run_tray_control(action.split(":", 1)[1], item.value)

    def run_tray_control(self, action: str, value: Any) -> None:
        """复用主窗口的既有动作，不另造协议帧；未连接时静默忽略而不是弹窗。"""
        if not self.connected:
            self.status.set("未连接：快捷切换需要先连接耳机。")
            return
        if action == "maf":
            self._on_set_maf(MafMode(int(value)))
        elif action == "low_latency":
            self._on_set_low_latency(int(value))
        elif action == "cinema":
            self.cinema_on.set(bool(value))
            self._on_set_cinema()
        elif action == "multipoint":
            self.mp_on.set(bool(value))
            self._on_set_multipoint()
        elif action == "tone":
            self._on_set_tone(int(value))
        elif action == "ldac":
            self.ldac_on.set(bool(value))
            self._on_set_ldac()

    # -------------------------------------------------------------- 设置
    def open_settings(self, page: str | None = None) -> None:
        import settings_window as sw

        self.settings_window = sw.open_settings(self, page)
        self.settings_window.autoscroll = bool(self.settings.autoscroll)
        # 打开时把缓冲里的历史日志整体灌进去，用户看到的是完整记录而不是打开之后的增量
        self.settings_window.sync_from_store()

    def apply_settings(self, new: st.Settings) -> None:
        """「应用」：立刻生效但不写文件。"""
        self.settings = new
        self._apply_settings_to_ui()
        self._push_worker_config()

    def save_settings(self, new: st.Settings) -> None:
        """「保存」：写文件 + 立刻生效。写失败要让用户知道，不能静默吞掉。"""
        self.settings = new
        self._apply_settings_to_ui()
        self._push_worker_config()
        try:
            st.save(SETTINGS_FILE, new)
        except OSError as exc:
            messagebox.showerror("保存失败", f"设置文件写入失败：\n{exc}", parent=self.root)

    def _push_worker_config(self) -> None:
        """把连接相关设置推给后台线程（它是唯一真正连蓝牙的地方）。"""
        try:
            self.worker.submit(Command("config", (self.settings.scan_timeout,
                                                  self.settings.connect_timeout)))
        except Exception:  # noqa: BLE001 - 后台线程已退出时忽略
            pass

    def _apply_settings_to_ui(self) -> None:
        """把设置里影响界面的部分同步到控件上（幂等，可反复调）。"""
        self.log_store.set_capacity(self.settings.log_max_lines)
        win = self.settings_window
        if win is not None and getattr(win, "win", None) is not None:
            win.autoscroll = bool(self.settings.autoscroll)
            try:
                win.txt.configure(font=(theme.FONT_MONO, self.settings.log_font_size))
            except tk.TclError:
                pass
        if not self.settings.show_status_overview:
            for _card, _lbl, _val in self.overview_cards.values():
                _card.grid_remove()
        else:
            for _card, _lbl, _val in self.overview_cards.values():
                _card.grid()
        self._apply_ldac_lock()

    # -------------------------------------------------------------- 窗口
    def _install_window_callbacks(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.bind("<Configure>", self._on_configure)

    def _on_configure(self, event: Any) -> None:
        """只记窗口自身的尺寸变化（子控件也会触发 <Configure>，要过滤掉）。"""
        if event.widget is not self.root:
            return
        self._last_size = (int(event.width), int(event.height))

    def _save_window_size(self) -> None:
        if not self.settings.remember_window:
            return
        width, height = getattr(self, "_last_size", ui_state.DEFAULT_SIZE)
        try:
            ui_state.save(WINDOW_FILE, ui_state.WindowSize(width, height))
        except OSError:
            pass

    def show_window(self) -> None:
        if self.lifecycle.exiting:
            return
        self.lifecycle.show()
        self._refresh_tray_menu()

    def hide_to_tray(self) -> None:
        if self.lifecycle.hide():
            self._refresh_tray_menu()
            return
        if self.lifecycle.exiting:
            return
        # 没有托盘时绝不假装已进后台：保持窗口并说明退出方式
        messagebox.showinfo(
            "系统托盘不可用",
            "当前环境无法创建托盘图标，窗口已保持显示。\n"
            "如需关闭程序，请点主窗口的「退出程序」。",
        )

    def request_exit(self) -> None:
        if self.settings.confirm_before_exit and not self.lifecycle.exiting:
            if not messagebox.askyesno("退出", f"确定退出 {APP_NAME}？\n退出后将断开与耳机的连接。"):
                return
        self._save_window_size()
        try:
            self._dispatcher.close()
        except Exception:  # noqa: BLE001
            pass
        self.lifecycle.exit()

    def _draw_battery_bar(self, slot: str, percent: int | None) -> None:
        """把电量百分比画成一条细进度条。低于 20% 转红，20~40% 转橙。

        颜色分档不是装饰：电量是这张卡里唯一会随时间恶化的读数，用颜色区分
        「正常 / 该充电了 / 快没电」比只给数字更快被注意到。
        """
        bar = self.bat_bars.get(slot)
        if bar is None:
            return
        bar.delete("all")
        if percent is None:
            return
        pct = max(0, min(100, int(percent)))
        width = bar.winfo_width()
        if width <= 1:
            # 首次 set 时控件还没 geometry 完，用自然宽度占位，回调里会再画一次
            width = 120
        if pct >= 40:
            fill = theme.color("ok")
        elif pct >= 20:
            fill = theme.color("warn")
        else:
            fill = theme.color("error")
        bar.create_rectangle(0, 0, int(width * pct / 100), 4, fill=fill, width=0)

    def _handle_event(self, e: Event) -> None:
        """把后台线程发来的事件翻译成界面状态。"""
        if e.kind == "log":
            self._append("sys", e.clock, e.text)
            # 连上后读到真实型号（GET_DEVICE_NAME）时，把扫描列表那一项就地改名，
            # 免得下次还要靠「误打误撞点 MAC」才找得到耳机。
            if e.text.startswith("设备名："):
                self._rename_current_device(e.text.split("：", 1)[1].strip())
        elif e.kind == "tx":
            self._append("tx", e.clock, "TX  " + e.text)
        elif e.kind == "rx":
            self._append("rx", e.clock, "RX  " + e.text)
        elif e.kind == "error":
            self._append("err", e.clock, "!!  " + e.text)
            self.status.set(e.text.splitlines()[0][:160])
        elif e.kind == "state":
            self.lbl_state.configure(text=e.text)
        elif e.kind == "conn":
            self.connected = bool((e.payload or {}).get("connected"))
            switching = "切换中" in (e.text or "")
            tone = "warn" if switching else ("ok" if self.connected else "error")
            # 状态胶囊是「色块 + 白字」的样式：底色跟着连接态走（切换中橙、
            # 已连接绿、掉线红），而不是只改文字颜色 —— 只改字色时底色永远是灰的，
            # 远看还是一坨灰块，这正是「素」的一部分。
            self.lbl_state.configure(text=e.text, bg=theme.tone_soft(tone),
                                     fg=theme.tone_color(tone))
            if not self.connected and not switching:
                # 真正的掉线才清空读数；畅连主从互换是预期行为，界面保留旧值避免闪烁
                self.battery_state = None
                self.maf_value = None
                self.ll_value = None
                self.cinema_value = None
                self.mp_value = None
                self.tone_value = None
                for v in self.bat_vars.values():
                    v.set("--")
                self.maf_var.set("--")
                self.cinema_state.set("--")
        elif e.kind == "scan":
            self.scan_results = e.payload or []
            items = []
            for row in self.scan_results:
                addr, name, rssi = row[0], row[1], row[2]
                oui_hit = row[4] if len(row) > 4 else False
                is_fiil = oui_hit or "FIIL" in (name or "").upper()
                tag = "★ " if is_fiil else "  "
                if rssi is not None:
                    rssi_txt = f"RSSI {rssi}"
                elif row[3] is None:
                    # 来自 known_devices.json 的补录行：耳机此刻没广播，没有 RSSI
                    rssi_txt = "未广播·已知设备"
                else:
                    rssi_txt = "RSSI ?"
                items.append(f"{tag}{name or '(无名)'}  [{addr}]  {rssi_txt}")
            self.cmb_dev["values"] = items
            if items:
                fiil = [i for i, it in enumerate(items) if it.startswith("★")]
                self.cmb_dev.current(fiil[0] if fiil else 0)
            self.status.set(e.text)
            self._append("sys", e.clock, f"[扫描] {e.text}")
            if any(it.startswith("★") for it in items):
                self._append("sys", e.clock,
                             "[扫描] ★ 标记 = FIIL（OUI B0:F1:A3 / FF:F1:A3 或名称命中）。"
                             "BLE 广播常不带名字，连上后会自动读取真实型号。")
            if not any(it.startswith("★") for it in items):
                # 实测：耳机被经典蓝牙占用时会停止 BLE 广播，扫不到是常态而非故障。
                # 这里必须给出可操作提示，否则用户只会看到一屏无名 MAC。
                self._append("sys", e.clock,
                             "[扫描] 没有发现 FIIL 设备。若耳机正被电脑/手机用蓝牙连着，"
                             "它会停止 BLE 广播 —— 请用上方「直连地址」连接"
                             "（上次连过的地址已自动预填）。")
        elif e.kind == "battery":
            b = e.payload
            self.battery_state = b
            if b.single is not None:
                # 单电池机型（Key Max / Aviator 等 F042·F046 族）：只有一个电池，
                # 官方源码 F046HomeFragment.setElectricity 只取 payload[1]。
                # 不能摊成「左 -- / 右 xx% / 盒 --」，那是三耳机型的语义。
                self.bat_labels["left"].configure(text="耳机电量")
                self.bat_vars["left"].set(f"{b.single}%")
                self._draw_battery_bar("left", b.single)
                for key in ("right", "case"):
                    self.bat_labels[key].configure(text="")
                    self.bat_vars[key].set("")
                    self._draw_battery_bar(key, None)
            else:
                self.bat_labels["left"].configure(text="左耳")
                self.bat_labels["right"].configure(text="右耳")
                self.bat_labels["case"].configure(text="充电盒")
                self.bat_vars["left"].set("--" if b.left is None else f"{b.left}%")
                self.bat_vars["right"].set("--" if b.right is None else f"{b.right}%")
                self.bat_vars["case"].set("--" if b.case is None else f"{b.case}%")
                self._draw_battery_bar("left", b.left)
                self._draw_battery_bar("right", b.right)
                self._draw_battery_bar("case", b.case)
            self._parse_line(f"电量  {e.text}")
        elif e.kind == "maf":
            payload = e.payload or {}
            val = payload.get("value")
            label = payload.get("label", e.text)
            self.maf_value = val
            self.maf_var.set(f"{label} ({val})" if val is not None else str(label))
            self._parse_line(e.text)
            # 写后校验：把读回值与会话里记下的「期望值」比对
            if self.maf_expect is not None:
                if val == self.maf_expect:
                    self.status.set(f"MAF 校验通过：{label}")
                else:
                    self.status.set(
                        f"MAF 未确认：期望 {self.maf_expect}，读回 {val}（2s 内读回旧值属正常）")
                self.maf_expect = None
        elif e.kind == "cinema":
            on = bool((e.payload or {}).get("on"))
            self.cinema_value = on
            self.cinema_on.set(on)
            self.cinema_state.set("开" if on else "关")
            self._parse_line(e.text)
            if self.cinema_expect is not None:
                self.status.set(
                    "影院 校验通过" if on == self.cinema_expect
                    else f"影院 未确认：期望 {self.cinema_expect}，读回 {on}")
                self.cinema_expect = None
        elif e.kind == "parse":
            self._parse_line(e.text)
        elif e.kind == "lowlatency":
            payload = e.payload or {}
            val = payload.get("value")
            label = payload.get("label", e.text)
            self.ll_value = val
            self.ll_var.set(f"{label}" if val is not None else "--")
            self._parse_line(e.text)
            self._ensure_ll_buttons(val)
            if self.ll_expect is not None:
                self.status.set(
                    "低延迟 校验通过" if val == self.ll_expect
                    else f"低延迟 未确认：期望 {self.ll_expect}，读回 {val}")
                self.ll_expect = None
        elif e.kind == "multipoint":
            on = bool((e.payload or {}).get("on"))
            self.mp_value = on
            self.mp_on.set(on)
            self.mp_state.set("开" if on else "关")
            self._parse_line(e.text)
            if self.mp_expect is not None:
                self.status.set(
                    "畅连 校验通过" if on == self.mp_expect
                    else f"畅连 未确认：期望 {self.mp_expect}，读回 {on}")
                self.mp_expect = None
        elif e.kind == "tone":
            payload = e.payload or {}
            val = payload.get("value")
            label = payload.get("label", e.text)
            self.tone_value = val
            self.tone_var.set(str(label))
            self._parse_line(e.text)
            if self.tone_expect is not None:
                self.status.set(
                    "提示音量 校验通过" if val == self.tone_expect
                    else f"提示音量 未确认：期望 {self.tone_expect}，读回 {val}")
                self.tone_expect = None
        elif e.kind == "ldac":
            on = bool((e.payload or {}).get("on"))
            self.ldac_value = on
            self.ldac_on.set(on)
            self.ldac_state.set("开" if on else "关")
            self._parse_line(e.text)
            if self.ldac_expect is not None:
                self.status.set(
                    "LDAC 校验通过" if on == self.ldac_expect
                    else f"LDAC 未确认：期望 {self.ldac_expect}，读回 {on}")
                self.ldac_expect = None
        elif e.kind == "ldac_unlock":
            unlocked = bool((e.payload or {}).get("unlocked"))
            self.ldac_unlocked = unlocked
            self._parse_line(e.text)
            self._apply_ldac_lock()
        elif e.kind == "setack":
            payload = e.payload or {}
            ok = bool(payload.get("ok"))
            name = payload.get("name", "")
            # 被拒绝时给出可操作的解释（低延迟 2/3 档在 Mate 机型上是预期行为）
            if not ok and "低延迟" in name:
                self.status.set(
                    "低延迟：耳机拒绝了这一档 —— Mate 机型（Key Max）只支持「关闭 / 开启」两档，"
                    "音乐/视频档需要 GAIA 机型")
            elif not ok:
                self.status.set(f"{name} 被耳机拒绝")
            self._parse_line(e.text)

    def _append(self, tag: str, clock: str, text: str) -> None:
        """写一条日志：先进缓冲（窗口关着也不丢），再同步给设置窗口的日志页。"""
        direction = "TX" if tag == "tx" else ("RX" if tag == "rx" else "")
        self.log_store.add(tag, clock, text, direction=direction)
        win = self.settings_window
        if win is not None and getattr(win, "win", None) is not None:
            win.append_log(tag, clock, text)

    def _parse_line(self, text: str) -> None:
        self._append("parse", f"{datetime.now():%H:%M:%S}", text)

    # ------------------------------------------------------------- 动作回调
    def _rename_current_device(self, name: str) -> None:
        """连上后从耳机读到真实型号时，把下拉框里那一项就地改名。

        BLE 广播常不带名字，扫描列表只能显示 MAC / 「FIIL 设备（型号待连接后读取）」。
        连上后 GET_DEVICE_NAME 会返回真实名（如 "FIIL Key Max"），此时把列表项改掉，
        下次同一地址再扫描也能立刻认出来（配合配对缓存）。"""
        try:
            idx = self.cmb_dev.current()
            if idx < 0 or idx >= len(self.scan_results):
                return
            row = list(self.scan_results[idx])
            addr = row[0]
            row[1] = name
            # 第 5 列 = 是否 FIIL；读到真名即算命中
            if len(row) > 4:
                row[4] = True
            else:
                row.append(True)
            self.scan_results[idx] = tuple(row)
            rssi = row[2]
            rssi_txt = f"RSSI {rssi}" if rssi is not None else "RSSI ?"
            items = list(self.cmb_dev["values"])
            items[idx] = f"★ {name}  [{addr}]  {rssi_txt}"
            self.cmb_dev["values"] = items
            self.cmb_dev.current(idx)
        except Exception:  # noqa: BLE001 - 改名失败不影响使用
            pass

    def _on_scan(self) -> None:
        self.status.set("扫描中（8 秒）…")
        self.worker.submit(Command("scan"))

    def _on_connect_addr(self) -> None:
        """按手填/记住的 BLE 地址直连（耳机不广播时的唯一入口）。"""
        addr = (self.var_addr.get() or "").strip().upper()
        if not addr:
            messagebox.showwarning("缺少地址", "请先填写耳机的 BLE 地址，例如 B0:F1:A3:00:00:01。")
            return
        # 规范化：允许用户粘 "b0f1a3000001" / "b0-f1-a3-00-00-01" 这类写法
        raw = "".join(ch for ch in addr if ch.isalnum())
        if len(raw) != 12 or any(c not in "0123456789ABCDEF" for c in raw):
            messagebox.showwarning("地址格式不对",
                                   "BLE 地址应为 12 位十六进制，如 B0:F1:A3:00:00:01。")
            return
        addr = ":".join(raw[i:i + 2] for i in range(0, 12, 2))
        self.worker.submit(Command("connect", addr))
        self.status.set(f"正在连接 {addr} …")

    def _on_connect(self) -> None:
        idx = self.cmb_dev.current()
        if idx < 0 or idx >= len(self.scan_results):
            messagebox.showwarning("未选择设备", "请先扫描并选择一个设备。")
            return
        addr = self.scan_results[idx][0]
        self.worker.submit(Command("connect", addr))
        self.status.set(f"正在连接 {addr} …")

    def _on_disconnect(self) -> None:
        self.worker.submit(Command("disconnect"))

    def _on_refresh_all(self) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            return
        self.worker.submit(Command("call", ("request_battery", "GET_BATTERY")))
        self.root.after(120, lambda: self.worker.submit(Command("call", ("request_version", "GET_VERSION"))))
        self.root.after(240, lambda: self.worker.submit(Command("call", ("request_device_name", "GET_DEVICE_NAME"))))
        self.root.after(360, lambda: self.worker.submit(Command("call", ("request_maf", "GET_MAF"))))
        self.root.after(480, lambda: self.worker.submit(Command("call", ("request_cinema", "GET_SPATIAL"))))
        self.root.after(600, lambda: self.worker.submit(Command("call", ("request_low_latency", "GET_LOW_LATENCY"))))
        self.root.after(720, lambda: self.worker.submit(Command("call", ("request_multipoint", "GET_MULTIPOINT"))))
        self.root.after(840, lambda: self.worker.submit(Command("call", ("request_tone_volume", "GET_TONE"))))
        self.root.after(960, lambda: self.worker.submit(Command("call", ("request_ldac_unlock", "GET_LDAC_UNLOCK"))))
        self.root.after(1080, lambda: self.worker.submit(Command("call", ("request_ldac_switch", "GET_LDAC_SWITCH"))))
        self.status.set("已请求全部状态（依次读取）")

    def _send_preset(self, name: str, builder: str) -> None:
        self.worker.submit(Command("call", (builder, name)))

    def _on_set_maf(self, mode: MafMode) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            return
        self.maf_expect = int(mode)
        self.worker.submit(Command("set", ("set_maf", mode, f"SET_MAF={int(mode)}({mode.label_cn})")))
        self.status.set(f"已下发 MAF={mode.label_cn}，等待读回校验…")
        # MAF 实测生效延迟 1.75~2.0s（PROTOCOL_PC.md §6.5）：
        # 600ms 读回必然是旧值，所以只做「快照」；真正的判定放在 2.2s。
        self.root.after(600, lambda: self._send_preset("GET_MAF(600ms 快照)", "request_maf"))
        self.root.after(2200, lambda: self._send_preset("GET_MAF(2.2s 复核)", "request_maf"))

    def _on_set_cinema(self) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            self.cinema_on.set(not self.cinema_on.get())  # 回滚 UI
            return
        on = self.cinema_on.get()
        self.cinema_expect = on
        self.worker.submit(Command("set", ("set_cinema", on, f"SET_SPATIAL={'1' if on else '0'}")))
        self.status.set(f"已下发影院={'开' if on else '关'}，等待读回校验…")
        # 影院实测 ≤0.3s 即生效（PROTOCOL_PC.md §6.6）
        self.root.after(500, lambda: self._send_preset("GET_SPATIAL(校验)", "request_cinema"))

    # -- 低延迟 ---------------------------------------------------------------
    def _ensure_ll_buttons(self, val: int | None) -> None:
        """读到 2/3 说明这是 GAIA 四档机型，动态补出「音乐 / 视频」两个按钮。

        Mate 机型（Key Max 等）只有 0/1 两档，SET 2/3 会被耳机在 ACK 里拒绝，
        所以默认不显示，免得用户以为按钮坏了。
        """
        if val is None or val in (0, 1):
            return
        for v, label in ((2, "音乐"), (3, "视频")):
            if v not in self.ll_btns:
                # 插在「关闭 / 开启」之间，四档顺序才和耳机线值一致
                self.ll_btns[v] = self.ll_seg.add(v, label, before=1)

    def _on_set_low_latency(self, level: int) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            return
        self.ll_expect = level
        label = {0: "关闭", 1: "开启", 2: "音乐", 3: "视频"}.get(level, str(level))
        self.worker.submit(Command("set", ("set_low_latency", level,
                                           f"SET_LOW_LATENCY={level}({label})")))
        self.status.set(f"已下发低延迟={label}，等待读回校验…")
        # 低延迟实测 0.3s 内生效（set_matrix 实验），1.2s 足够
        self.root.after(1200, lambda: self._send_preset("GET_LOW_LATENCY(校验)",
                                                        "request_low_latency"))

    # -- 蓝牙畅连 -------------------------------------------------------------
    def _on_set_multipoint(self) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            self.mp_on.set(not self.mp_on.get())
            return
        on = self.mp_on.get()
        self.mp_expect = on
        self.worker.submit(Command("set", ("set_multipoint", on,
                                           f"SET_MULTIPOINT={'1' if on else '0'}")))
        self.status.set(f"已下发畅连={'开' if on else '关'} —— 耳机将切换主从角色并主动断开 BLE，"
                        "程序会自动等待并重连（约 10~20 秒），请勿手动操作。")
        # 畅连切换后 BLE 必断，1.5s 后的读回一定落到「未连接」。校验改在自动重连
        # 成功后由握手重读完成（见 ble_worker._reconnect_loop），这里不再定时发 GET。

    # -- LDAC 高清解码 ---------------------------------------------------------
    def _apply_ldac_lock(self) -> None:
        """按激活态启用/禁用 LDAC 开关，并把原因写清楚。

        未激活时耳机不接受开关（协议层也没有可离线完成的激活手段），
        所以这里禁用控件而不是让用户点了之后看到「被耳机拒绝」。
        """
        unlocked = self.ldac_unlocked
        if unlocked is None:
            self.ldac_lock_var.set("")
            state = "disabled"
        elif unlocked:
            self.ldac_lock_var.set("")
            state = "normal"
        else:
            self.ldac_lock_var.set(
                "⚠ 未激活：请先在手机 FIIL+ App 中完成 LDAC 激活（激活码由 FIIL 服务器下发，"
                "本程序无法代办）。激活后回到这里点「刷新全部状态」即可开关。")
            state = "disabled"
        try:
            # 自绘开关没有 ttk 的 state 选项，用 set_enabled 表达同一件事
            self.chk_ldac.set_enabled(state == "normal")
        except Exception:  # noqa: BLE001 - 控件已销毁（窗口正在关闭）
            pass

    def _on_set_ldac(self) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            self.ldac_on.set(not self.ldac_on.get())
            return
        if not self.ldac_unlocked:
            messagebox.showwarning(
                "LDAC 未激活",
                "LDAC 需要先在手机 FIIL+ App 中激活（激活码由 FIIL 服务器下发，PC 端离线无法代办）。"
                "激活后回到本程序点「刷新全部状态」即可直接开关。",
                parent=self.root)
            self.ldac_on.set(bool(self.ldac_value))
            return
        on = self.ldac_on.get()
        self.ldac_expect = on
        if on:
            # 官方 App 在开 LDAC 前先关低延迟：两者互斥，不关会互相顶掉。
            self.ll_expect = 0
            self.worker.submit(Command("set", ("set_low_latency", 0, "SET_LOW_LATENCY=0(开LDAC前)")))
            self.status.set("正在关闭低延迟（LDAC 与低延迟互斥），随后开启 LDAC…")
            self.root.after(400, lambda: self._submit_ldac(True))
        else:
            self._submit_ldac(False)

    def _submit_ldac(self, on: bool) -> None:
        self.worker.submit(Command("set", ("set_ldac_switch", on,
                                           f"SET_LDAC={'1' if on else '0'}")))
        self.status.set(f"已下发 LDAC={'开' if on else '关'}，等待读回校验…"
                        "（切换后耳机可能短暂重连）")
        # 开关生效 + 可能的链路抖动，留足 2s 再读回
        self.root.after(2000, lambda: self._send_preset("GET_LDAC_SWITCH(校验)",
                                                        "request_ldac_switch"))

    # -- 语音提示音量 ---------------------------------------------------------
    def _on_set_tone(self, level: int) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            return
        self.tone_expect = level
        label = {0: "高", 1: "中", 2: "低", 3: "静音"}.get(level, str(level))
        self.worker.submit(Command("set", ("set_tone_volume", level,
                                           f"SET_TONE={level}({label})")))
        self.status.set(f"已下发提示音量={label}，等待读回校验…")
        self.root.after(800, lambda: self._send_preset("GET_TONE(校验)",
                                                       "request_tone_volume"))

    def _fill_hex(self, hx: str) -> None:
        self.ent_hex.delete(0, tk.END)
        self.ent_hex.insert(0, hx)

    def _on_send_hex(self) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            return
        hx = self.ent_hex.get().strip()
        self.worker.submit(Command("send_hex", hx, "原始 Hex"))

    def _on_listen(self) -> None:
        if not self.connected:
            messagebox.showwarning("未连接", "请先连接耳机。")
            return
        try:
            secs = float(self.listen_secs.get())
        except ValueError:
            secs = 60.0
        self.worker.submit(Command("listen", secs))
        messagebox.showinfo(
            "监听已开始",
            f"正在记录 {secs:.0f} 秒内的全部 notify。\n\n"
            "如果一直没有数据，请先在耳机上做一次操作（切换降噪 / 摘下耳机 / 调整音量），"
            "或者用上方按钮发一条查询命令触发上报。",
        )

    # ------------------------------------------------------------- 日志导出
    # 复制/导出/清空现在都在设置窗口的「日志」页上（v1.2.0 把日志整体搬过去），
    # 主窗口不再持有 Text 控件，所以这里不再有导出动作。
    def _copy_log(self) -> None:
        """兼容旧调用：转发给设置窗口的日志页。"""
        win = self.settings_window
        if win is not None and getattr(win, "win", None) is not None:
            win.copy_log()
            self.status.set("已复制全部日志到剪贴板")
        else:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.log_store.as_text())
            self.status.set("已复制全部日志到剪贴板")

    def _export_txt(self) -> None:
        win = self.settings_window
        if win is not None and getattr(win, "win", None) is not None:
            win.export_txt(OUT_DIR)
        else:
            self._open_settings_and_hint("日志页可以导出 TXT")

    def _export_csv(self) -> None:
        win = self.settings_window
        if win is not None and getattr(win, "win", None) is not None:
            win.export_csv(OUT_DIR)
        else:
            self._open_settings_and_hint("日志页可以导出 CSV")

    def _clear_log(self) -> None:
        self.log_store.clear()
        win = self.settings_window
        if win is not None and getattr(win, "win", None) is not None:
            win.sync_from_store()
        self.status.set("日志已清空")

    def _open_settings_and_hint(self, what: str) -> None:
        self.open_settings("日志")
        self.status.set(what)


def main() -> None:
    # 高分屏下不开 DPI 感知，tkinter 界面会被系统位图拉伸而发虚
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001 - 老系统或非 Windows 直接跳过
        pass

    root = tk.Tk()
    try:
        style = ttk.Style()
        style.theme_use("vista")
    except tk.TclError:
        pass
    icon = Path(__file__).resolve().parent / "build" / "app.ico"
    if getattr(sys, "frozen", False):
        icon = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "app.ico"
    try:
        if icon.exists():
            root.iconbitmap(default=str(icon))
    except Exception:  # noqa: BLE001 - 没有图标也要能启动
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
