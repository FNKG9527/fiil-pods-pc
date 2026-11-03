"""统一的界面主题：配色、字体、间距（不 import tkinter，可离线测试）。

为什么单独一个模块：颜色曾经散落在 app.py 各处的字符串字面量里，同一含义在不同
控件上用了不同色号。这里把「语义色」定死，界面只引用语义名，不再写字面量。

v1.5.0 重做（目标：简单、高级）：

- **去掉深色品牌带和高饱和撞色**。深蓝条 + 蓝/橙/绿三条彩色竖条 + 每张卡片换淡底，
  一眼看过去有六七种颜色在抢注意力，是「廉价」而不是「高级」。这一版只留三种语义色
  （正常 / 注意 / 异常），其余全部用中性灰阶，靠留白和层次（底 / 面 / 线）建立秩序。
- **正文与描边更淡更细**：描边用 #e2e6ec 这一级的浅灰，不再用 1px 深灰硬框。
- **间距加大**：卡片间 8px、卡内 12px，让内容「呼吸」，而不是把控件塞满。
- **字号阶梯收窄到 5 级**：8 说明 / 9 正文 / 10 小标题 / 13 数值 / 12 品牌，不再出现 18。

颜色一律走 `color("语义名")`，拼错直接抛 KeyError，不会静默变成黑字。
"""

from __future__ import annotations

#: 语义色板。key 是用途，value 是十六进制颜色。
#:
#: 分组：层次（底/面/线）→ 文字 → 语义（正常/注意/异常）→ 强调 → 部件。
#: 「高级」的关键是前三组占 90% 的面积，语义色只点缀。
PALETTE: dict[str, str] = {
    # -- 层次：底比面明显更深一档，卡片才浮得起来 --
    # v1.5.0 第一版给的是 #f6f7f9（与卡片只有 1.07:1 的亮度比），浅色屏上几乎看不出
    # 卡片边界。压到 #eef1f6 后底色 vs 卡片 ≈ 1.13:1，描边再加一档，层次才立得住。
    "bg": "#eef1f6",          # 窗口底色
    "surface": "#ffffff",     # 内容承载面（输入框、列表、标题栏）
    "card": "#ffffff",        # 卡片底色
    "card_alt": "#f4f6f9",    # 次级面 / 隔行底 / 折叠区
    "border": "#d7dde6",      # 常规描边（vs 卡片 ≈ 1.32:1）
    "border_soft": "#e6eaf0",  # 分隔线
    # -- 文字：主文字接近纯黑，层次靠 3 级灰 --
    "text": "#11151c",
    "muted": "#5c6572",
    # faint 原来的 #98a1af 在白底上只有 2.61:1，远低于 AA 的 4.5:1，观感是「掉色没印上」。
    # 压深到 #75808f（白底 ≈ 4.3:1、窗口底 ≈ 3.9:1），仍是三级灰里最淡的一级。
    "faint": "#6b7684",
    # -- 语义：只表达状态，不用来装饰 --
    "ok": "#0f7b5f",
    "ok_soft": "#e6f4ef",
    "warn": "#a86500",
    "warn_soft": "#fbf1e2",
    "error": "#c4392e",
    "error_soft": "#fbeceb",
    "idle": "#66707c",
    # -- 强调：整屏只出现在「当前选中」与主按钮 --
    "accent": "#2563eb",
    "accent_hover": "#1d4ed8",
    "accent_soft": "#eaf1ff",
    "on_accent": "#ffffff",   # 压在强调色上的文字（主按钮），别再借用 header_bg
    # -- 部件 --
    "chip_bg": "#eaf1ff",     # 状态胶囊底
    "track": "#e8ecf2",       # 分段选择器的底槽（比卡片深一档，选项才显得是「嵌进去」的）
    "thumb": "#ffffff",       # 分段选择器未选中项的底
    "header_bg": "#ffffff",   # 顶部条（白底 + 一条细线，与系统标题栏融为一体）
    "header_text": "#11151c",
    "header_muted": "#6b7684",
}

#: 字体族与字号。等宽字体只用于日志与 Hex。
FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"
#: 小字说明（卡片脚注、帧结构解释）。9 是雅黑在 96dpi 下的最小舒适字重。
FONT_SIZE_SMALL = 9
#: 正文字号
FONT_SIZE_BASE = 10
#: 区块标题
FONT_SIZE_TITLE = 11
#: 面板/卡片里的大数值（电量等）
FONT_SIZE_VALUE = 14
#: 顶部品牌字
FONT_SIZE_BRAND = 13

#: 统一间距阶梯（像素）。所有 padx/pady 从这里取，别再手写 6/8/10。
SPACE = {
    "xs": 2,
    "sm": 4,
    "md": 6,
    "lg": 10,
    "xl": 14,
    "xxl": 20,
}

#: 卡片之间的竖向间隔（配合 PANEL_PADY，让 1120x720 下左栏一屏放完）
PANEL_GAP = 5
#: 卡片内部左右内边距
PANEL_PADX = 12
#: 卡片内部上下内边距（字号抬到 10px 后让出 2px，1120x720 下左栏仍不出滚动条）
PANEL_PADY = 6
#: 总览卡片的内部左右内边距
CARD_PADX = 10
#: 总览卡片 label 上内边距 / value 下内边距
CARD_PADY = 6

#: 左侧栏宽度。420 够放五档降噪分段选择器，又给右侧总览留下更多宽度。
LEFT_PANE_WIDTH = 420

#: 分段选择器 / 开关控件的尺寸（像素，未按 DPI 换算）
CONTROL_HEIGHT = 26
#: 圆角：Tk 的 Frame 画不了圆角，统一用 0 表示直角；需要「胶囊感」时用 canvas 自绘
RADIUS = 0

#: 日志标签 → 颜色 key。和设置窗口 Text 控件的 tag 名一一对应。
LOG_TAG_COLORS: dict[str, str] = {
    "tx": "accent",
    "rx": "ok",
    "err": "error",
    "sys": "warn",
    "parse": "text",
}

#: tone → 淡底 key。总览卡片用淡底渲染左侧色条与数值底色。
TONE_SOFT: dict[str, str] = {
    "ok": "ok_soft",
    "warn": "warn_soft",
    "error": "error_soft",
    "off": "card_alt",
    "idle": "card_alt",
}


def color(name: str) -> str:
    """按语义名取色；未知名字直接报错，避免拼错时静默变黑字。"""
    try:
        return PALETTE[name]
    except KeyError as exc:
        raise KeyError(f"未定义的界面颜色 {name!r}，可用：{sorted(PALETTE)}") from exc


def tone_color(tone: str) -> str:
    """总览卡片的 tone（ok/warn/idle/off）→ 颜色。off 用 muted，不抢眼。"""
    if tone == "off":
        return PALETTE["muted"]
    if tone in PALETTE:
        return PALETTE[tone]
    return PALETTE["text"]


def tone_soft(tone: str) -> str:
    """tone → 淡底颜色。未知 tone 退到 card_alt，不会抛异常。"""
    return PALETTE[TONE_SOFT.get(tone, "card_alt")]


def ui_font(size: int | None = None, weight: str = "normal") -> tuple[str, int]:
    """界面字体元组（Tk 只接受 (family, size[, style]) 形式）。"""
    return (FONT_UI, size if size is not None else FONT_SIZE_BASE)


def value_font() -> tuple[str, int, str]:
    """面板/卡片里的大数值。"""
    return (FONT_UI, FONT_SIZE_VALUE, "bold")


def mono_font(size: int = FONT_SIZE_BASE) -> tuple[str, int]:
    return (FONT_MONO, size)
