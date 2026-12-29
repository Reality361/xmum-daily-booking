"""Windows GUI for XMUM Daily Booking. No network access until user action."""

import json
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from dataclasses import asdict
from datetime import datetime, time, timedelta
from pathlib import Path
from tkinter import ttk, messagebox, simpledialog, scrolledtext

import library_booking as b
from browser_login import browser_session

DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "XMUMDailyBooking"
DAYS = ("当天  +0", "明天  +1", "后天  +2")
NAMES = {f"{name}  (ID {key})": key for key, name in b.ROOMS.items()}
ROOM_CHOICES = {f"{name}（任一间）": key for key, (name, _) in b.ROOM_TYPES.items()} | NAMES
NO_BACKUP = "不设备选"


class SimpleGUI:
    def __init__(self, root, folder=DATA):
        self.root, self.folder = root, folder
        folder.mkdir(parents=True, exist_ok=True)
        self.config = folder / "plan.json"
        self.vault = b.SessionFile(folder)
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.busy = self.running = False
        self.closing = False
        self.active = None
        self.inputs = []
        self.after_id = None
        plan = b.Plan(refresh=True)
        if self.config.exists():
            try:
                plan = b.Plan(**json.loads(self.config.read_text(encoding="utf-8")))
            except Exception:
                messagebox.showwarning("配置无法读取", "已显示默认选项，请核实并保存后再启动。")
        root.title("XMUM  ·  图书馆每日预约 3.2")
        root.configure(bg="#f3f6f9")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        root.option_add("*Font", ("Microsoft YaHei UI", 10))
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            ".", font=("Microsoft YaHei UI", 10), background="#ffffff", foreground="#182f42"
        )
        style.configure("TButton", padding=(10, 6), background="#eef3f7", borderwidth=0)
        style.map("TButton", background=[("active", "#e1eaf0")])
        style.configure("Primary.TButton", foreground="white", background="#007469")
        style.map("Primary.TButton", background=[("disabled", "#becacf"), ("active", "#005e55")])
        style.configure("TCombobox", padding=5, arrowsize=14)
        style.map("TCombobox", fieldbackground=[("readonly", "white")])
        style.configure("TEntry", padding=5)
        style.configure("TCheckbutton", background="white")
        style.map("TCheckbutton", background=[("active", "white")])
        header = tk.Frame(root, bg="#152f42", padx=23, pady=15)
        header.grid(row=0, column=0, sticky="ew")
        self.state = tk.StringVar(value="未启动")
        self.clock = tk.StringVar()
        tk.Label(
            header,
            text="图书馆每日预约",
            font=("Microsoft YaHei UI", 16, "bold"),
            fg="white",
            bg="#152f42",
        ).pack(side="left")
        tk.Label(header, textvariable=self.state, bg="#152f42", fg="#87e6d1").pack(
            side="left", padx=18
        )
        tk.Label(header, textvariable=self.clock, fg="white", bg="#152f42").pack(side="right")
        body = ttk.Frame(root, padding=(18, 13))
        body.grid(row=1, column=0, sticky="ew", padx=16, pady=(14, 10))
        body.columnconfigure(0, weight=1)
        self.room = tk.StringVar(
            value=next(name for name, key in ROOM_CHOICES.items() if key == plan.room)
        )
        self.slot = tk.StringVar(value=plan.slot)
        self.backup_slot = tk.StringVar(value=plan.backup_slot or NO_BACKUP)
        self.offset = tk.StringVar(value=DAYS[plan.offset])
        self.trigger = tk.StringVar(value=plan.trigger)
        self.refresh = tk.BooleanVar(value=plan.refresh)
        fields = [
            ("房间或类型", self.room, tuple(ROOM_CHOICES), 29),
            ("首选时段", self.slot, b.SLOTS, 14),
            ("备选时段", self.backup_slot, (NO_BACKUP, *b.SLOTS), 14),
            ("预约哪一天", self.offset, DAYS, 12),
            ("每日触发", self.trigger, None, 10),
        ]
        for i, (label, var, options, width) in enumerate(fields):
            ttk.Label(body, text=label).grid(row=0, column=i, sticky="w", pady=(0, 5))
            if options:
                widget = ttk.Combobox(
                    body, values=options, textvariable=var, width=width, state="readonly"
                )
            else:
                widget = ttk.Entry(body, textvariable=var, width=width)
            widget.grid(row=1, column=i, sticky="ew", padx=(0, 10 if i < len(fields) - 1 else 0))
            self.inputs.append((widget, "readonly" if options else "normal"))
        self.preview = tk.StringVar()
        ttk.Label(
            body,
            textvariable=self.preview,
            foreground="#00665b",
            background="#e6f6f1",
            padding=(12, 10),
        ).grid(row=2, column=0, columnspan=len(fields), sticky="ew", pady=(12, 9))
        checks = ttk.Checkbutton(
            body,
            text="每日预约运行时，每 30 分钟检查登录并保存学校下发的 Cookie",
            variable=self.refresh,
        )
        checks.grid(row=3, column=0, columnspan=len(fields), sticky="w")
        self.inputs.append((checks, "normal"))
        login = ttk.Frame(body)
        login.grid(row=4, column=0, columnspan=len(fields), sticky="ew", pady=(11, 0))
        self.auth = tk.StringVar()
        self.update_auth()
        ttk.Label(login, textvariable=self.auth, foreground="#45647a").pack(side="left")

        def button(parent, text, command, primary=False, lock=True):
            item = ttk.Button(
                parent,
                text=text,
                command=command,
                style="Primary.TButton" if primary else "TButton",
            )
            item.pack(side="left", padx=(0, 7))
            if lock:
                self.inputs.append((item, "normal"))
            return item

        links = ttk.Frame(login)
        links.pack(side="right")
        button(links, "浏览器登录", self.login)
        menu_button = ttk.Menubutton(links, text="登录选项")
        menu = tk.Menu(menu_button, tearoff=False)
        menu.add_command(label="打开学校预约页", command=lambda: webbrowser.open(b.BASE + b.PAGE))
        menu.add_command(label="手动导入 Cookie", command=self.paste)
        menu.add_command(label="清除本机登录", command=self.clear)
        menu_button.configure(menu=menu)
        menu_button.pack(side="left", padx=(0, 7))
        self.inputs.append((menu_button, "normal"))
        button(links, "我的预约", lambda: webbrowser.open(b.HISTORY), lock=False)
        actions = ttk.Frame(body)
        actions.grid(row=5, column=0, columnspan=len(fields), sticky="ew", pady=(13, 0))
        button(actions, "启动每日预约", lambda: self.launch(True), True)
        self.cancel = button(actions, "停止", self.cancel_run, lock=False)
        self.cancel.configure(state="disabled")
        button(actions, "仅检查，不提交", lambda: self.launch(False))
        button(actions, "验证续期 65 分钟", lambda: self.launch(False, True))
        button(actions, "保存设置", self.save)
        button(actions, "使用说明", self.help, lock=False)
        bottom = ttk.Frame(root, padding=(18, 12))
        bottom.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 14))
        title = ttk.Frame(bottom)
        title.pack(fill="x", pady=(0, 6))
        ttk.Label(title, text="运行记录", font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Label(
            title, text="最小化后继续运行  ·  退出、关机或睡眠会影响预约", foreground="#526c80"
        ).pack(side="right")
        self.log = scrolledtext.ScrolledText(
            bottom,
            height=7,
            width=76,
            wrap="word",
            state="disabled",
            borderwidth=0,
            bg="#f5f8fa",
            fg="#27435a",
            padx=9,
            pady=8,
            font=("Microsoft YaHei UI", 9),
        )
        self.log.pack(fill="both", expand=True)
        self.logfile = folder / "activity.log"
        if self.logfile.exists():
            self.append(
                "\n".join(
                    self.logfile.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
                )
            )
        self.report("选择预约计划后启动。需要登录时会打开学校页面。")
        self.poll()
        root.update_idletasks()
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())

    def plan(self):
        t = self.trigger.get().strip()
        if len(t) == 5:
            t += ":00"
        return b.Plan(
            ROOM_CHOICES[self.room.get()],
            self.slot.get(),
            t,
            DAYS.index(self.offset.get()),
            self.refresh.get(),
            "" if self.backup_slot.get() == NO_BACKUP else self.backup_slot.get(),
        )

    def update_auth(self):
        self.auth.set(
            "已保存登录会话" if self.vault.path.exists() else "尚未登录"
        )

    def save(self):
        try:
            plan = self.plan()
            b.atomic(self.config, json.dumps(asdict(plan), indent=2).encode("utf-8"))
            self.report("已保存设置。")
            return plan
        except (ValueError, KeyError, b.BookingError, OSError) as exc:
            messagebox.showerror("请检查设置", str(exc))

    def paste(self):
        raw = simpledialog.askstring(
            "导入登录信息",
            "登录学校预约页，在 F12 → 网络中刷新并选择 library-space-booking 请求。\n"
            "复制请求标头中的 Cookie 值，粘贴到下方。无需填写 _token。\n"
            "仅在本机用当前 Windows 账户加密保存。",
            show="*",
            parent=self.root,
        )
        if not raw:
            return
        try:
            self.vault.save(b.parse_cookie(raw))
            self.update_auth()
            self.report("登录信息已更新。点击“仅检查，不提交”验证。")
        except b.LoginError as exc:
            messagebox.showerror("导入失败", str(exc))
        except OSError:
            messagebox.showerror("导入失败", "无法写入本地登录文件。")

    def clear(self):
        if messagebox.askyesno(
            "清除登录", "仅删除本程序保存的登录信息，保留防重复提交记录。确定吗？"
        ):
            self.vault.path.unlink(missing_ok=True)
            self.update_auth()

    def help(self):
        messagebox.showinfo(
            "使用说明",
            "1. 点击“浏览器登录”，在 Edge 的学校页面完成登录。程序自动接收并验证会话。"
            "也可以直接检查或启动预约，程序会在需要时打开登录窗口。\n\n"
            "2. 每日触发按马来西亚时间 UTC+8 计算。后天表示在 22 日零点预约 24 日。"
            "检查按钮读取当前日期加偏移的页面，不会预约。\n\n"
            "3. 可选指定房间或同类型任一间。只有首选时段没有空位时，才查看已设置的备选时段。\n\n"
            "4. 启动后保持程序运行、电脑联网且不睡眠。登录检查可选，服务器仍可能要求重新登录。"
            "按停止后可以修改预约设置。\n\n"
            "5. 每个账户每个目标日期最多提交一次。如结果不明、已取消或需要改约，请在学校网站办理。\n\n"
            f"设置与日志保存在 {self.folder}",
        )

    def report(self, text):
        self.events.put(("log", f"{b.now():%m-%d %H:%M:%S}   {text}"))

    def append(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def launch(self, live, watch=False):
        if self.busy:
            return
        plan = self.save()
        if not plan:
            return
        if live:
            due = plan.next_run(b.now())
            if not messagebox.askokcancel(
                "启动自动提交",
                f"首次触发（UTC+8）  {due:%Y-%m-%d %H:%M:%S}\n"
                f"首次预约  {plan.describe(plan.target(due))}\n\n"
                "之后每天按同一规则自动提交，直至停止。请确认本人会到场使用。",
            ):
                return
            if due < b.now():
                messagebox.showinfo(
                    "已过触发时间", "确认期间已经过了触发时间，请重新确认下一次计划。"
                )
                return
        status = "只读验证中" if watch else "定时运行中" if live else "检查中"
        self.begin(status, self.worker, plan, live, due if live else None, watch, live=live, plan=plan)

    def begin(self, status, target, *args, live=False, plan=None):
        self.busy, self.running, self.active = True, live, plan
        self.stop.clear()
        for widget, _ in self.inputs:
            widget.configure(state="disabled")
        self.cancel.configure(state="normal")
        self.state.set(status)
        if live and plan:
            self.report(f"已启动，每日 {plan.trigger} 按马来西亚时间执行。")
        threading.Thread(target=target, args=args, daemon=True).start()

    def login(self):
        if not self.busy:
            self.begin("等待学校登录", self.login_only)

    def login_only(self):
        try:
            self.connect_login()
        except b.LoginError as exc:
            self.report(str(exc))
            self.events.put(("auth", "登录未完成"))
        finally:
            self.events.put(("done", None))

    def connect_login(self):
        if self.stop.is_set():
            return False
        self.report("请在 Edge 的学校页面完成登录。")
        self.events.put(("auth", "请在 Edge 完成登录"))
        try:
            cookies = browser_session(self.stop)
            if self.stop.is_set():
                return False
            if not cookies:
                raise b.LoginError("登录窗口已关闭或等待超时。请重新发起操作。")
            portal = b.Portal(self.vault, cookies, stop=self.stop)
            try:
                portal.page(b.now().date())
            finally:
                portal.close()
        except (b.BookingError, OSError, b.http.client.HTTPException) as exc:
            if self.stop.is_set():
                return False
            if isinstance(exc, b.BookingError):
                raise b.LoginError(str(exc)) from None
            raise b.LoginError("无法打开 Edge 或验证登录，请检查连接后再试。") from None
        if self.stop.is_set():
            return False
        self.report("学校登录已验证，会话已保存在本机。")
        self.events.put(("auth", "已验证登录"))
        return True

    def worker(self, plan, live, due, watch=False):
        prepared = None

        def probe(day):
            portal = b.Portal(self.vault, stop=self.stop)
            try:
                portal.page(day)
                return portal.note
            finally:
                portal.close()

        def prepare(timeout):
            nonlocal prepared
            portal = None
            try:
                portal = b.Portal(self.vault, stop=self.stop)
                portal.warm_up(timeout)
                prepared = portal
            except (b.BookingError, OSError, b.http.client.HTTPException):
                if portal:
                    portal.close()

        def request(day, submit):
            nonlocal prepared
            portal = None
            try:
                if self.stop.is_set():
                    return
                if live and not submit:
                    note = probe(day)
                    if self.stop.is_set():
                        return
                    self.report("登录有效。" + note)
                    self.events.put(("auth", "已验证登录"))
                    return
                self.report(("定时执行，正在查空位  " if submit else "只读检查  ") + plan.describe(day))
                if submit and prepared:
                    portal, prepared = prepared, None
                    portal.report = self.report
                else:
                    portal = b.Portal(self.vault, stop=self.stop, report=self.report)
                state, msg = b.execute(
                    portal, self.folder, plan, day, submit, self.stop.is_set, wait=self.stop.wait
                )
                self.report(msg)
                if portal.note:
                    self.report(portal.note)
                if state == "unknown":
                    self.events.put(("auth", "结果待核实，请查看我的预约"))
                elif not submit:
                    self.events.put(("auth", "已验证登录"))
            except b.LoginError:
                raise
            except b.RequestStopped:
                return
            except b.BookingError as exc:
                self.report(str(exc))
            except TimeoutError:
                self.report("读取学校页面超时，已结束本次查询。")
                return "network"
            except (OSError, b.http.client.HTTPException) as exc:
                self.report(f"读取学校页面失败（{type(exc).__name__}）。")
                return "network"
            except Exception as exc:
                self.report(f"操作中断（{type(exc).__name__}），请检查网络和预约记录。")
            finally:
                if portal:
                    portal.close()

        def action(day, submit):
            try:
                return request(day, submit)
            except b.LoginError as exc:
                self.report(str(exc))
            if not self.connect_login():
                self.stop.set()
                return
            if submit:
                trigger_day = day - timedelta(days=plan.offset)
                due_today = datetime.combine(trigger_day, time.fromisoformat(plan.trigger), b.MYT)
                if (b.now() - due_today).total_seconds() > b.GRACE:
                    self.report("重新登录时已超过触发时间 5 分钟，本次跳过。")
                    return
            return request(day, submit)

        try:
            if watch:
                if self.vault.path.exists() or self.connect_login():
                    b.observe(self.stop, probe, self.report)
            elif live:
                if not self.vault.path.exists() and not self.connect_login():
                    return
                b.schedule(plan, self.stop, action, self.report, first_run=due, prepare=prepare)
            else:
                action(plan.target(b.now()), False)
        except b.RequestStopped:
            pass
        except b.LoginError as exc:
            self.report(str(exc))
            self.events.put(("auth", "登录未完成，可重新连接"))
        except b.BookingError as exc:
            self.report(str(exc))
        except Exception as exc:
            self.report(f"操作未完成（{type(exc).__name__}）。请检查连接。")
        finally:
            if prepared:
                prepared.close()
            self.events.put(("done", None))

    def cancel_run(self):
        self.stop.set()
        self.state.set("正在停止")
        self.cancel.configure(state="disabled")
        self.report("已请求停止。")

    def close(self):
        if self.busy:
            if messagebox.askyesno(
                "停止并退出？", "退出后不再预约。若要继续，请选择“否”并最小化窗口。"
            ):
                self.closing = True
                self.cancel_run()
        else:
            self.root.destroy()

    def poll(self):
        current = b.now()
        self.clock.set(f"UTC+8   {current:%m-%d  %H:%M:%S}")
        try:
            plan = self.active or self.plan()
            due = plan.next_run(current)
            self.preview.set(
                f'{"下次触发" if self.running else "计划预览"}   {due:%m-%d  %H:%M:%S}    →    {plan.describe(plan.target(due))}'
            )
        except (ValueError, KeyError, b.BookingError):
            self.preview.set("请检查房间、触发时间和预约时段。")
        while not self.events.empty():
            kind, text = self.events.get_nowait()
            if kind == "log":
                self.append(text)
                try:
                    with self.logfile.open("a", encoding="utf-8") as f:
                        f.write(text + "\n")
                except OSError:
                    self.append("日志写入失败。")
            elif kind == "auth":
                self.auth.set(text)
            elif kind == "done":
                stopped = self.stop.is_set()
                self.busy = self.running = False
                self.active = None
                self.state.set("未启动")
                self.cancel.configure(state="disabled")
                for widget, state in self.inputs:
                    widget.configure(state=state)
                if stopped:
                    if self.auth.get() == "请在 Edge 完成登录":
                        self.update_auth()
                    self.report("已停止。")
                if self.closing:
                    self.root.destroy()
                    return
        self.after_id = self.root.after(250, self.poll)


if __name__ == "__main__":
    import ctypes

    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    if "--self-test" in sys.argv:
        import tempfile

        root.withdraw()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            app = SimpleGUI(root, folder)
            app.vault.save({b.SESSION: "offline-test"})
            assert app.vault.load()[b.SESSION] == "offline-test"
            assert app.plan() == b.Plan(refresh=True) and len(NAMES) == 43
            b.ssl.create_default_context()
            with b.sqlite3.connect(":memory:") as db:
                db.execute("SELECT 1")
            root.update()
            root.destroy()
    else:
        # A second process could replace the cookie while a scheduled task is active.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        lock = kernel.CreateMutexW(None, False, r"Local\XMUMDailyBooking_v3")
        if not lock or ctypes.get_last_error() == 183:
            root.withdraw()
            messagebox.showinfo("图书馆预约", "无法启动新窗口，请检查程序是否已在运行。")
            root.destroy()
            sys.exit(1)
        app = SimpleGUI(root)
        root.mainloop()
