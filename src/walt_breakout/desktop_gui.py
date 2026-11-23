"""Native desktop UI for paper research. No real order controls are exposed."""

from __future__ import annotations

import math
import tkinter as tk
from collections import defaultdict, deque
from datetime import datetime
from tkinter import messagebox, ttk

from .desktop_core import DesktopController

BG = "#F3F6F8"
WHITE = "#FFFFFF"
INK = "#172A38"
MUTED = "#697D8C"
LINE = "#E2E9EE"
ACCENT = "#087F72"
NAV = "#112936"
SYMBOLS = ("BTC", "ETH", "SOL", "HYPE")
PROFILES = {
    "Наблюдение · входы заблокированы": "guarded",
    "Виртуальная торговля · 5 USDT": "isolated",
}


def money(value, decimals=2):
    try:
        return f"{float(value):,.{decimals}f}".replace(",", " ")
    except (TypeError, ValueError):
        return "—"


class DesktopApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Breakout Desk — Paper Bot")
        self.geometry("1200x820")
        self.minsize(1060, 760)
        self.configure(bg=BG)
        self.controller = DesktopController()
        self.settings = self.controller.load_settings()
        self.last_event = 0
        self.last_price_stamp = None
        self.prices = defaultdict(lambda: deque(maxlen=180))
        self.chart_symbol = "BTC"
        self.active_page = "Обзор"
        self.closing = False
        self._style()
        self._layout()
        try:
            self.iconbitmap(str(self.controller.project_root / "assets" / "breakout.ico"))
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(250, self._refresh)
        if self.token.get():
            self.after(700, self._check_telegram)

    def _style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        self.option_add("*Font", "{Segoe UI} 10")
        style.configure(
            "TButton",
            padding=(14, 9),
            background=WHITE,
            foreground=INK,
            borderwidth=0,
            font=("Segoe UI", 10),
        )
        style.map("TButton", background=[("active", "#E6EFEE")])
        style.configure(
            "Accent.TButton", background=ACCENT, foreground=WHITE, font=("Segoe UI", 10, "bold")
        )
        style.map("Accent.TButton", background=[("disabled", "#A3BBB8"), ("active", "#096E64")])
        style.configure(
            "TCombobox",
            padding=8,
            fieldbackground=WHITE,
            background=WHITE,
            foreground=INK,
            arrowsize=14,
        )
        style.configure("TEntry", padding=9, fieldbackground=WHITE, bordercolor=LINE)
        style.configure(
            "Treeview",
            background=WHITE,
            fieldbackground=WHITE,
            foreground=INK,
            rowheight=36,
            borderwidth=0,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Treeview.Heading",
            background="#F5F8FA",
            foreground=MUTED,
            relief="flat",
            padding=(8, 10),
            font=("Segoe UI", 9),
        )
        style.map("Treeview", background=[("selected", "#DBEFEB")], foreground=[("selected", INK)])
        style.configure("TCheckbutton", background=WHITE, foreground=INK, padding=4)

    def label(self, parent, text="", *, size=10, bold=False, color=INK, bg=WHITE, **kwargs):
        return tk.Label(
            parent,
            text=text,
            fg=color,
            bg=bg,
            font=("Segoe UI", size, "bold" if bold else "normal"),
            **kwargs,
        )

    def _layout(self):
        sidebar = tk.Frame(self, bg=NAV, width=214)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        brand = tk.Frame(sidebar, bg=NAV)
        brand.pack(fill="x", padx=23, pady=(28, 4))
        self.label(brand, "↗", size=28, bold=True, color="#6EE0C2", bg=NAV).pack(anchor="w")
        self.label(brand, "BREAKOUT", size=17, bold=True, color=WHITE, bg=NAV).pack(anchor="w")
        self.label(brand, "DESK  /  PAPER BOT", size=9, color="#9DB2BD", bg=NAV).pack(
            anchor="w", pady=(4, 30)
        )
        self.nav_buttons = {}
        for index, name in enumerate(("Обзор", "Журнал", "Telegram"), 1):
            button = tk.Button(
                sidebar,
                text=f"  {index:02d}    {name}",
                anchor="w",
                command=lambda n=name: self.show_page(n),
                bg=NAV,
                activebackground="#21424E",
                activeforeground=WHITE,
                fg="#B3C5CF",
                bd=0,
                padx=16,
                pady=13,
                font=("Segoe UI", 11),
                cursor="hand2",
            )
            button.pack(fill="x", padx=12, pady=3)
            self.nav_buttons[name] = button
        footer = tk.Frame(sidebar, bg=NAV)
        footer.pack(side="bottom", fill="x", padx=22, pady=25)
        self.label(footer, "●  PAPER MODE", size=10, bold=True, color="#6EE0C2", bg=NAV).pack(
            anchor="w"
        )
        self.label(
            footer,
            "Виртуальные средства\nРеальные заявки отключены",
            size=9,
            color="#9DB2BD",
            bg=NAV,
            justify="left",
        ).pack(anchor="w", pady=(9, 0))

        body = tk.Frame(self, bg=BG)
        body.pack(side="left", fill="both", expand=True)
        top = tk.Frame(body, bg=BG)
        top.pack(fill="x", padx=28, pady=(24, 15))
        self.page_title = self.label(top, "Обзор рынка", size=24, bold=True, bg=BG)
        self.page_title.pack(side="left")
        self.run_status = self.label(top, "●  Остановлен", color=MUTED, bg=BG)
        self.run_status.pack(side="right", pady=10)
        self.label(
            body,
            "BTC  /  ETH  /  SOL  /  HYPE     •     Пробои на 1m и 5m",
            color=MUTED,
            size=10,
            bg=BG,
        ).pack(anchor="w", padx=29, pady=(0, 17))
        self.page_area = tk.Frame(body, bg=BG)
        self.page_area.pack(fill="both", expand=True, padx=28, pady=(0, 22))
        self.pages = {n: tk.Frame(self.page_area, bg=BG) for n in ("Обзор", "Журнал", "Telegram")}
        self._overview(self.pages["Обзор"])
        self._journal(self.pages["Журнал"])
        self._telegram(self.pages["Telegram"])
        self.show_page("Обзор")

    def _overview(self, page):
        controls = tk.Frame(page, bg=WHITE, padx=14, pady=13)
        controls.pack(fill="x", pady=(0, 14))
        self.profile = tk.StringVar(
            value=next(
                (k for k, v in PROFILES.items() if v == self.settings.get("profile", "guarded")),
                next(iter(PROFILES)),
            )
        )
        self.profile_box = ttk.Combobox(
            controls, textvariable=self.profile, values=list(PROFILES), state="readonly", width=37
        )
        self.profile_box.pack(side="left")
        self.start_button = ttk.Button(
            controls, text="▶  Запустить", style="Accent.TButton", command=self._start
        )
        self.start_button.pack(side="left", padx=(12, 7))
        self.stop_button = ttk.Button(
            controls, text="■  Остановить", command=self._stop, state="disabled"
        )
        self.stop_button.pack(side="left")
        self.demo_button = ttk.Button(controls, text="Тест без сети", command=self._demo)
        self.demo_button.pack(side="right")

        metrics = tk.Frame(page, bg=BG)
        metrics.pack(fill="x", pady=(0, 14))
        self.metrics = {}
        for i, (key, title, initial, sub) in enumerate(
            (
                ("balance", "ВИРТУАЛЬНЫЙ БАЛАНС", "5.00", "USDT SIM"),
                ("pnl", "РЕЗУЛЬТАТ СЧЁТА", "+0.00", "с учётом модели издержек"),
                ("positions", "ПОЗИЦИИ", "0 / 1", "максимум одна одновременно"),
                ("connection", "ПОТОК ДАННЫХ", "Ожидание", "Hyperliquid · публичные данные"),
            )
        ):
            metrics.columnconfigure(i, weight=1)
            card = tk.Frame(metrics, bg=WHITE, padx=16, pady=16)
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            self.label(card, title, size=8, color=MUTED).pack(anchor="w")
            value = self.label(
                card, initial, size=23 if i != 3 else 17, bold=True, color=ACCENT if i == 1 else INK
            )
            value.pack(anchor="w", pady=(8, 3))
            self.label(card, sub, size=8, color=MUTED).pack(anchor="w")
            self.metrics[key] = value

        middle = tk.Frame(page, bg=BG)
        middle.pack(fill="both", expand=True, pady=(0, 14))
        middle.columnconfigure(0, weight=3)
        middle.columnconfigure(1, weight=2)
        middle.rowconfigure(0, weight=1)
        market = tk.Frame(middle, bg=WHITE, padx=16, pady=15)
        market.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        self.label(market, "Рынки", size=13, bold=True).pack(anchor="w", pady=(0, 12))
        self.market_tree = ttk.Treeview(
            market, columns=("symbol", "price", "state"), show="headings", height=4
        )
        for name, title, width in (
            ("symbol", "Актив", 70),
            ("price", "Цена, USD", 125),
            ("state", "Статус", 165),
        ):
            self.market_tree.heading(name, text=title)
            self.market_tree.column(name, width=width, anchor="w")
        for symbol in SYMBOLS:
            self.market_tree.insert("", "end", iid=symbol, values=(symbol, "—", "Ожидание данных"))
        self.market_tree.pack(fill="both", expand=True)
        self.market_tree.bind("<<TreeviewSelect>>", self._select_market)
        self.label(
            market, "Выберите актив для графика цены за время сессии.", size=8, color=MUTED
        ).pack(anchor="w", pady=(10, 0))
        chart = tk.Frame(middle, bg=WHITE, padx=16, pady=15)
        chart.grid(row=0, column=1, sticky="nsew")
        self.chart_title = self.label(chart, "BTC  /  Цена в сессии", size=13, bold=True)
        self.chart_title.pack(anchor="w")
        self.chart = tk.Canvas(chart, bg=WHITE, height=150, highlightthickness=0)
        self.chart.pack(fill="both", expand=True, pady=(15, 0))
        self.chart.bind("<Configure>", lambda e: self._draw_chart())

        positions = tk.Frame(page, bg=WHITE, padx=16, pady=14)
        positions.pack(fill="x", pady=(0, 12))
        self.label(positions, "Виртуальные позиции", size=13, bold=True).pack(
            anchor="w", pady=(0, 10)
        )
        self.position_tree = ttk.Treeview(
            positions,
            columns=("symbol", "side", "entry", "quantity", "sl", "tp"),
            show="headings",
            height=2,
        )
        for c, title, width in (
            ("symbol", "Актив", 70),
            ("side", "Направление", 110),
            ("entry", "Вход", 115),
            ("quantity", "Количество", 100),
            ("sl", "Stop-loss", 115),
            ("tp", "Take-profit", 115),
        ):
            self.position_tree.heading(c, text=title)
            self.position_tree.column(c, width=width, anchor="w")
        self.position_tree.pack(fill="x")
        self.overview_note = self.label(
            page,
            "Готов к запуску. Реальные средства и позиции Walt не используются.",
            color=MUTED,
            bg=BG,
            anchor="w",
            justify="left",
            wraplength=900,
        )
        self.overview_note.pack(fill="x")

    def _journal(self, page):
        card = tk.Frame(page, bg=WHITE, padx=20, pady=20)
        card.pack(fill="both", expand=True)
        self.label(card, "События бота", size=16, bold=True).pack(anchor="w")
        self.label(
            card, "Соединение, сигналы, виртуальные сделки и причины пропуска входов.", color=MUTED
        ).pack(anchor="w", pady=(6, 18))
        self.log_text = tk.Text(
            card,
            bg="#F7FAFB",
            fg=INK,
            relief="flat",
            wrap="word",
            font=("Consolas", 10),
            padx=14,
            pady=14,
            state="disabled",
        )
        scrollbar = ttk.Scrollbar(card, command=self.log_text.yview)
        scrollbar.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(fill="both", expand=True)

    def _telegram(self, page):
        card = tk.Frame(page, bg=WHITE, padx=26, pady=23)
        card.pack(fill="x")
        self.label(card, "Подключение Telegram", size=18, bold=True).pack(anchor="w")
        self.label(card, "Уведомления о запуске, сбоях и виртуальных сделках.", color=MUTED).pack(
            anchor="w", pady=(7, 20)
        )
        self.token = tk.StringVar(value=self.settings.get("token", ""))
        self.chat_id = tk.StringVar(value=self.settings.get("chat_id", ""))
        self.telegram_enabled = tk.BooleanVar(value=self.settings.get("telegram_enabled", False))
        self.remember_token = tk.BooleanVar(value=self.settings.get("remember_token", False))
        self.label(card, "Токен бота", bold=True).pack(anchor="w", pady=(0, 6))
        self.token_entry = ttk.Entry(card, textvariable=self.token, show="●", width=65)
        self.token_entry.pack(fill="x")
        self.label(
            card,
            "Токен из @BotFather. Значение скрыто и не попадает в журнал.",
            size=9,
            color=MUTED,
        ).pack(anchor="w", pady=(6, 17))
        self.label(card, "Chat ID получателя", bold=True).pack(anchor="w", pady=(0, 6))
        row = tk.Frame(card, bg=WHITE)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.chat_id, width=35).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Найти Chat ID", command=self._find_chat).pack(
            side="left", padx=(12, 0)
        )
        self.label(
            card,
            "Сначала отправьте /start своему боту в Telegram, затем нажмите «Найти Chat ID».",
            color=MUTED,
            size=9,
            wraplength=780,
            justify="left",
        ).pack(anchor="w", pady=(8, 17))
        ttk.Checkbutton(
            card, text="Включить уведомления при следующем запуске", variable=self.telegram_enabled
        ).pack(anchor="w")
        ttk.Checkbutton(
            card,
            text="Запомнить токен на этом компьютере (защита Windows)",
            variable=self.remember_token,
        ).pack(anchor="w", pady=(4, 15))
        buttons = tk.Frame(card, bg=WHITE)
        buttons.pack(fill="x")
        ttk.Button(
            buttons,
            text="Проверить подключение",
            style="Accent.TButton",
            command=self._check_telegram,
        ).pack(side="left")
        ttk.Button(buttons, text="Отправить тестовое сообщение", command=self._send_test).pack(
            side="left", padx=10
        )
        ttk.Button(buttons, text="Сохранить", command=self._save).pack(side="right")
        self.telegram_status = self.label(
            card, "Не подключён", color=MUTED, wraplength=790, justify="left"
        )
        self.telegram_status.pack(anchor="w", pady=(19, 0))
        extra = tk.Frame(page, bg=WHITE, padx=25, pady=20)
        extra.pack(fill="x", pady=15)
        self.label(extra, "Что отправляется", size=12, bold=True).pack(anchor="w")
        self.label(
            extra,
            "Все сообщения помечены PAPER ONLY. Telegram не управляет реальными сделками.\n"
            "Проверка подключения читает сведения о боте. "
            "Тестовое сообщение отправляется отдельной кнопкой.",
            color=MUTED,
            justify="left",
            wraplength=800,
        ).pack(anchor="w", pady=(8, 0))

    def show_page(self, name):
        for page in self.pages.values():
            page.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        for key, btn in self.nav_buttons.items():
            btn.configure(
                bg="#21424E" if key == name else NAV, fg=WHITE if key == name else "#B3C5CF"
            )
        self.page_title.configure(
            text={"Обзор": "Обзор рынка", "Журнал": "Журнал событий", "Telegram": "Telegram"}[name]
        )
        self.active_page = name

    def _settings(self):
        return {
            "profile": PROFILES[self.profile.get()],
            "telegram_enabled": self.telegram_enabled.get(),
            "token": self.token.get().strip(),
            "chat_id": self.chat_id.get().strip(),
            "remember_token": self.remember_token.get(),
        }

    def _save(self):
        try:
            self.controller.save_settings(self._settings())
            self.telegram_status.configure(
                text="Настройки сохранены. Уведомления применятся при следующем запуске.", fg=ACCENT
            )
        except (ValueError, OSError, RuntimeError):
            messagebox.showerror(
                "Настройки", "Не удалось сохранить настройки. Проверьте поля подключения."
            )

    def _start(self):
        values = self._settings()
        try:
            self.controller.save_settings(values)
            self.controller.start(
                profile=values["profile"],
                telegram_enabled=values["telegram_enabled"],
                token=values["token"],
                chat_id=values["chat_id"],
            )
        except (ValueError, OSError, RuntimeError):
            messagebox.showerror(
                "Запуск", "Не удалось запустить бота. Проверьте настройки Telegram и журнал."
            )

    def _stop(self):
        self.controller.stop()

    def _demo(self):
        self.controller.run_demo()
        self.show_page("Журнал")

    def _check_telegram(self):
        self.telegram_status.configure(text="Проверка сведений о боте…", fg=MUTED)
        try:
            self.controller.test_telegram(
                self.token.get().strip(), self.chat_id.get().strip(), send_test=False
            )
        except (ValueError, OSError, RuntimeError):
            self._telegram_input_error()

    def _find_chat(self):
        self.telegram_status.configure(text="Проверка входящих /start…", fg=MUTED)
        try:
            self.controller.detect_telegram_chat(self.token.get().strip())
        except (ValueError, OSError, RuntimeError):
            self._telegram_input_error()

    def _send_test(self):
        self.telegram_status.configure(text="Отправка тестового PAPER-сообщения…", fg=MUTED)
        try:
            self.controller.test_telegram(
                self.token.get().strip(), self.chat_id.get().strip(), send_test=True
            )
        except (ValueError, OSError, RuntimeError):
            self._telegram_input_error()

    def _telegram_input_error(self):
        message = "Проверьте токен бота и Chat ID получателя."
        self.telegram_status.configure(text=message, fg=MUTED)
        messagebox.showerror("Telegram", message)

    def _select_market(self, event=None):
        selected = self.market_tree.selection()
        if selected:
            self.chart_symbol = selected[0]
            self._draw_chart()

    def _draw_chart(self):
        self.chart.delete("all")
        width, height = max(80, self.chart.winfo_width()), max(80, self.chart.winfo_height())
        self.chart_title.configure(text=f"{self.chart_symbol}  /  Цена в сессии")
        samples = list(self.prices[self.chart_symbol])
        if len(samples) < 2:
            self.chart.create_text(
                width / 2,
                height / 2,
                text="Котировки появятся\nпосле запуска",
                fill=MUTED,
                font=("Segoe UI", 10),
                justify="center",
            )
            return
        lo, hi = min(samples), max(samples)
        span = max(hi - lo, abs(hi) * 0.00001, 0.001)
        top, bottom = 28, height - 22
        for n in range(3):
            y = top + (bottom - top) * n / 2
            self.chart.create_line(5, y, width - 5, y, fill=LINE)
        points = []
        for i, v in enumerate(samples):
            points.extend(
                [
                    8 + i * (width - 16) / (len(samples) - 1),
                    bottom - (v - lo) * (bottom - top) / span,
                ]
            )
        self.chart.create_line(*points, fill=ACCENT, width=2.5)
        self.chart.create_text(
            8, 5, text=money(samples[-1], 3), anchor="nw", fill=INK, font=("Segoe UI", 11, "bold")
        )

    def _refresh(self):
        if self.closing:
            return
        snap = self.controller.get_snapshot()
        running = snap.get("running", False)
        self.run_status.configure(
            text="●  " + snap.get("status", "Остановлен"), fg=ACCENT if running else MUTED
        )
        self.start_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")
        self.demo_button.configure(state="disabled" if running else "normal")
        self.profile_box.configure(state="disabled" if running else "readonly")
        account, health = snap.get("account", {}), snap.get("health", {})
        equity = health.get("equity", account.get("equity", account.get("cash", "5")))
        self.metrics["balance"].configure(text=money(equity))
        try:
            pnl = float(equity) - 5.0
        except (TypeError, ValueError):
            pnl = 0.0
        self.metrics["pnl"].configure(text=f"{pnl:+.2f}", fg=ACCENT if pnl >= 0 else "#BA4E40")
        positions = account.get("positions", {})
        self.metrics["positions"].configure(text=f"{len(positions)} / 1")
        connected = health.get("connected", False) and running
        ready = health.get("entries_ready", False)
        self.metrics["connection"].configure(
            text="Подключён" if connected else "Подключение…" if running else "Ожидание",
            fg=ACCENT if connected else MUTED,
        )
        stamp = health.get("timestamp_ms")
        sample_prices = connected and stamp is not None and stamp != self.last_price_stamp
        for symbol in SYMBOLS:
            price = snap.get("prices", {}).get(symbol)
            if price is not None:
                try:
                    val = float(price)
                    if math.isfinite(val) and sample_prices:
                        self.prices[symbol].append(val)
                except (TypeError, ValueError):
                    pass
            self.market_tree.item(
                symbol,
                values=(
                    symbol,
                    money(price, 2 if symbol in ("BTC", "ETH") else 3),
                    ("Данные поступают" if ready else "Входы на паузе")
                    if connected and price
                    else "Ожидание данных",
                ),
            )
        if sample_prices:
            self.last_price_stamp = stamp
        self.position_tree.delete(*self.position_tree.get_children())
        for symbol, pos in positions.items():
            self.position_tree.insert(
                "",
                "end",
                values=(
                    symbol,
                    str(pos.get("side", "")).upper(),
                    money(pos.get("entry"), 3),
                    pos.get("quantity", "—"),
                    money(pos.get("stop"), 3),
                    money(pos.get("target"), 3),
                ),
            )
        if not positions:
            self.position_tree.insert("", "end", values=("—", "Нет позиций", "", "", "", ""))
        telegram = snap.get("telegram", {})
        if telegram.get("message"):
            self.telegram_status.configure(
                text=telegram["message"], fg=ACCENT if telegram.get("verified") else MUTED
            )
        if telegram.get("chat_id") and not self.chat_id.get():
            self.chat_id.set(str(telegram["chat_id"]))
        for entry in self.controller.get_events(after=self.last_event):
            self.last_event = max(self.last_event, entry.get("id", 0))
            stamp = entry.get("time", "")
            if isinstance(stamp, float | int):
                stamp = datetime.fromtimestamp(stamp).strftime("%H:%M:%S")
            self.log_text.configure(state="normal")
            self.log_text.insert(
                "end", f"{stamp}   {entry.get('message', entry.get('type', 'Событие'))}\n"
            )
            if int(self.log_text.index("end-1c").split(".")[0]) > 800:
                self.log_text.delete("1.0", "100.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        note = snap.get("error") or (
            "Поток подключён. Новые виртуальные входы блокируются профилем наблюдения."
            if connected and PROFILES[self.profile.get()] == "guarded"
            else "Виртуальная торговля активна. Средства и позиции Walt не используются."
            if running
            else "Готов к запуску. Реальные средства и позиции Walt не используются."
        )
        self.overview_note.configure(text=note)
        self._draw_chart()
        self.after(700, self._refresh)

    def _close(self):
        self.closing = True
        self.controller.stop()
        self.run_status.configure(text="Остановка…")
        self._wait_close()

    def _wait_close(self):
        if not self.controller.get_snapshot().get("running", False):
            self.destroy()
        else:
            self.after(150, self._wait_close)


def main():
    DesktopApp().mainloop()


if __name__ == "__main__":
    main()
