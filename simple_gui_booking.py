"""Windows GUI for XMUM SuperFastBook - Fastest XMUM Library Room Booking. No network access until user action."""

import json
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from collections import deque
from dataclasses import asdict
from datetime import datetime, time, timedelta
from pathlib import Path
from tkinter import ttk, messagebox, simpledialog, scrolledtext, filedialog
from uuid import uuid4

import library_booking as b
from browser_login import browser_session

def _default_dir():
    """默认配置/日志目录：程序（EXE 或脚本）旁边的 XMUMDailyBookingData/。

    - 打包成 EXE（PyInstaller frozen）：用 EXE 所在目录。
    - 直接跑源码：用 simple_gui_booking.py 所在目录。
    """
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base / "XMUMDailyBookingData"


# 指针文件：固定放在默认目录旁，记录用户自定义的存储路径（纯文本一行绝对路径）。
# 存在且指向可用目录时以它为准，否则回退默认目录。这样“自定义”本身也是显式、可查看的。
PATH_POINTER_NAME = "data_path.txt"


def _pointer_file():
    return _default_dir() / PATH_POINTER_NAME


def _read_custom_dir():
    """读取自定义路径指针。返回 Path 或 None（无自定义/无效）。"""
    try:
        raw = _pointer_file().read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    p = Path(raw)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return p if p.is_dir() else None


def _app_dir():
    """实际使用的配置目录：自定义路径优先，否则默认 EXE 旁的 XMUMDailyBookingData/。"""
    return _read_custom_dir() or _default_dir()


def set_custom_dir(target):
    """把自定义存储路径写入指针文件。target=None 表示恢复默认（删除指针）。"""
    default_dir = _default_dir()
    if target is None:
        pf = _pointer_file()
        try:
            pf.unlink(missing_ok=True)
        except OSError:
            pass
        return default_dir
    p = Path(target).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    default_dir.mkdir(parents=True, exist_ok=True)
    atomic = default_dir / PATH_POINTER_NAME
    tmp = atomic.with_suffix(".tmp")
    tmp.write_text(str(p), encoding="utf-8")
    os.replace(tmp, atomic)
    return p


def migrate_data(src, dst):
    """把配置文件从 src 拷贝到 dst（不覆盖已存在的同名文件）。返回已迁移的文件名列表。"""
    src, dst = Path(src), Path(dst)
    if src == dst or not src.is_dir():
        return []
    dst.mkdir(parents=True, exist_ok=True)
    names = ["plan.json", "login.dat", "history.sqlite3", "activity.log",
             "parallel_profiles.json", "parallel_profiles.csv"]
    moved = []
    for name in names:
        s = src / name
        if not s.exists():
            continue
        d = dst / name
        if d.exists():
            continue
        try:
            import shutil
            if s.is_dir():
                shutil.copytree(s, d)
            else:
                shutil.copy2(s, d)
            moved.append(name)
        except OSError:
            continue
    return moved


DATA = _app_dir()
DAYS = ("当天  +0", "明天  +1", "后天  +2")
NAMES = {f"{name}  (ID {key})": key for key, name in b.ROOMS.items()}
ROOM_CHOICES = (
    {"所有房间（按类别优先级）": b.ALL_ROOMS}
    | {f"{b.ROOM_TYPES[key][0]}（任一间）": key for key in b.ROOM_PRIORITY}
    | NAMES
)
NO_BACKUP = "不设备选"
SEARCH_ORDERS = {"房间优先": b.ROOMS_FIRST, "时段优先": b.SLOTS_FIRST}
SLOT_ORDERS = {"正序（早→晚）": b.SLOTS_ASC, "倒序（晚→早）": b.SLOTS_DESC}
BACKUP_ROOMS = {"限所选房间": "", "同类其他房间": b.SAME_TYPE, "所有其他房间": b.ALL_ROOMS}


def protect_combobox(cb, var):
    """修复 ttk.Combobox(readonly) 的显示 bug。

    在 Windows 上，展开下拉后点击框外空白取消选择时，原生控件会把输入框
    文本清空，但绑定的 textvariable 仍保留原值——表现为“显示空、值还在”。
    这里跟踪最后一个有效值，并在控件失焦/下拉收起后把显示强制同步回该值。
    对可编辑框同样安全：仅在变量有值而显示被清空时才回填。
    """
    if cb is None or var is None:
        return cb
    last = {"value": var.get()}

    def _remember(*_):
        val = var.get()
        if val:
            last["value"] = val

    try:
        var.trace_add("write", _remember)
    except Exception:
        pass

    def _sync():
        val = var.get() or last["value"]
        if not val:
            return
        try:
            if cb.get() == val:
                return
        except Exception:
            pass
        try:
            readonly = cb.cget("state") == "readonly"
            if readonly:
                cb.configure(state="normal")
            cb.set(val)
            if readonly:
                cb.configure(state="readonly")
        except Exception:
            pass

    def _on_focus_out(_event=None):
        cb.after(1, _sync)

    cb.bind("<FocusOut>", _on_focus_out, add="+")
    # 下拉收起（无论选中还是取消）后也校正一次
    cb.bind("<<ComboboxSelected>>", lambda e: (last.update(value=var.get() or last["value"]),
                                               cb.after(1, _sync)), add="+")
    return cb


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
        self.active_batch = None
        self.immediate_day = None
        self.run_id = None
        self.history_window = None
        self.batch_window = None
        self.status_window = None
        self.status_rows = {}
        self.renew_at = b.now() + timedelta(seconds=15)
        self.renew_retried = False
        self.inputs = []
        self.after_id = None
        plan = b.Plan(refresh=True)
        root.title("XMUM SuperFastBook 3.8  ·  最快的 XMUM 图书馆预订器")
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
        # 与主窗口「启动每日预约」同系的强调色，用于「并行预约…」这类并列主入口，
        # 比普通 TButton 醒目，又与主按钮略有区分（略深一档），体现层级。
        style.configure(
            "Accent.TButton", foreground="white", background="#005e55",
            font=("Microsoft YaHei UI", 10, "bold"), padding=(12, 7),
        )
        style.map("Accent.TButton",
                  background=[("disabled", "#becacf"), ("active", "#004d43")])
        # 并行窗口里的启动按钮：与主窗口主按钮完全一致的配色，更大更醒目。
        style.configure(
            "Start.TButton", foreground="white", background="#007469",
            font=("Microsoft YaHei UI", 11, "bold"), padding=(18, 9),
        )
        style.map("Start.TButton",
                  background=[("disabled", "#becacf"), ("active", "#005e55")])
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
            text="XMUM SuperFastBook",
            font=("Microsoft YaHei UI", 17, "bold"),
            fg="white",
            bg="#152f42",
        ).pack(side="left")
        tk.Label(
            header,
            text="最快的 XMUM 图书馆预约器",
            font=("Microsoft YaHei UI", 9),
            fg="#87e6d1",
            bg="#152f42",
        ).pack(side="left", padx=(8, 0))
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
        self.batch_trigger = tk.StringVar(value=b.Plan().trigger)
        self.refresh = tk.BooleanVar(value=plan.refresh)
        self.direct_submit = tk.BooleanVar(value=plan.direct_submit)
        self.all_slots = tk.BooleanVar(value=plan.all_slots)
        self.search_order = tk.StringVar(
            value=next(label for label, order in SEARCH_ORDERS.items() if order == plan.search_order)
        )
        self.slot_order = tk.StringVar(
            value=next(label for label, o in SLOT_ORDERS.items() if o == plan.slot_order)
        )
        self.backup_rooms = tk.StringVar(
            value=next(label for label, scope in BACKUP_ROOMS.items() if scope == plan.backup_rooms)
        )
        fields = [
            ("房间或类型", self.room, tuple(ROOM_CHOICES), 29),
            ("首选时段", self.slot, b.SLOTS, 14),
            ("备选时段", self.backup_slot, (NO_BACKUP, *b.SLOTS), 14),
            ("预约哪一天", self.offset, DAYS, 12),
            ("单条每日触发", self.trigger, None, 12),
        ]
        self.single_fields = []
        for i, (label, var, options, width) in enumerate(fields):
            caption = ttk.Label(body, text=label)
            caption.grid(row=0, column=i, sticky="w", pady=(0, 5))
            if options:
                widget = ttk.Combobox(
                    body, values=options, textvariable=var, width=width, state="readonly"
                )
                protect_combobox(widget, var)
            else:
                widget = ttk.Entry(body, textvariable=var, width=width)
            widget.grid(row=1, column=i, sticky="ew", padx=(0, 10 if i < len(fields) - 1 else 0))
            self.inputs.append((widget, "readonly" if options else "normal"))
            self.single_fields.extend((caption, widget))
        self.preview = tk.StringVar()
        ttk.Label(
            body,
            textvariable=self.preview,
            foreground="#00665b",
            background="#e6f6f1",
            padding=(12, 10),
        ).grid(row=2, column=0, columnspan=len(fields), sticky="ew", pady=(12, 9))
        options = ttk.Frame(body)
        options.grid(row=3, column=0, columnspan=len(fields), sticky="w")
        ttk.Label(options, text="备选房间").pack(side="left", padx=(0, 5))
        fallback = ttk.Combobox(
            options, textvariable=self.backup_rooms, values=tuple(BACKUP_ROOMS),
            state="readonly", width=15,
        )
        protect_combobox(fallback, self.backup_rooms)
        fallback.pack(side="left", padx=(0, 20))
        self.inputs.append((fallback, "readonly"))
        all_slots = ttk.Checkbutton(
            options, text="遍历其余时段", variable=self.all_slots,
        )
        all_slots.pack(side="left", padx=(0, 20))
        self.inputs.append((all_slots, "normal"))
        ttk.Label(options, text="其余时段").pack(side="left", padx=(0, 5))
        slot_order_cb = ttk.Combobox(
            options, textvariable=self.slot_order, values=tuple(SLOT_ORDERS),
            state="readonly", width=13,
        )
        protect_combobox(slot_order_cb, self.slot_order)
        slot_order_cb.pack(side="left", padx=(0, 20))
        self.inputs.append((slot_order_cb, "readonly"))
        ttk.Label(options, text="搜索顺序").pack(side="left", padx=(0, 5))
        priority = ttk.Combobox(
            options, textvariable=self.search_order, values=tuple(SEARCH_ORDERS),
            state="readonly", width=9,
        )
        protect_combobox(priority, self.search_order)
        priority.pack(side="left", padx=(0, 20))
        self.inputs.append((priority, "readonly"))
        checks = ttk.Checkbutton(
            options,
            text="每 30 分钟自动续期",
            variable=self.refresh,
        )
        checks.pack(side="left")
        self.inputs.append((checks, "normal"))
        direct = ttk.Checkbutton(
            options, text="不查直订", variable=self.direct_submit,
        )
        direct.pack(side="left", padx=(12, 0))
        self.inputs.append((direct, "normal"))
        login = ttk.Frame(body)
        login.grid(row=4, column=0, columnspan=len(fields), sticky="ew", pady=(11, 0))
        self.auth = tk.StringVar()
        self.update_auth()
        ttk.Label(login, textvariable=self.auth, foreground="#45647a").pack(side="left")
        self.renew_status = tk.StringVar()
        ttk.Label(login, textvariable=self.renew_status, foreground="#526c80").pack(
            side="left", padx=(12, 0)
        )

        def button(parent, text, command, primary=False, lock=True, accent=False):
            if accent:
                style = "Accent.TButton"
            elif primary:
                style = "Primary.TButton"
            else:
                style = "TButton"
            item = ttk.Button(parent, text=text, command=command, style=style)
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
        button(actions, "并行预约…", self.open_batch, accent=True)
        button(actions, "立即预约", lambda: self.launch(True, immediate=True))
        self.cancel = button(actions, "停止", self.cancel_run, lock=False)
        self.cancel.configure(state="disabled")
        button(actions, "仅检查，不提交", lambda: self.launch(False))
        button(actions, "验证续期 65 分钟", lambda: self.launch(False, True))
        button(actions, "保存设置", self.save)
        button(actions, "载入设置", self.load)
        button(actions, "预约配置", self.show_status, lock=False)
        # 配置文件夹菜单：打开 / 更改位置 / 恢复默认
        folder_btn = ttk.Menubutton(actions, text="配置文件夹")
        folder_menu = tk.Menu(folder_btn, tearoff=False)
        folder_menu.add_command(label="打开配置文件夹", command=self.open_folder)
        folder_menu.add_command(label="更改存储位置…", command=self.choose_folder)
        folder_menu.add_command(label="恢复默认位置", command=self.reset_folder)
        folder_btn.configure(menu=folder_menu)
        folder_btn.pack(side="left", padx=(0, 7))
        self.inputs.append((folder_btn, "normal"))
        button(actions, "使用说明", self.help, lock=False)
        bottom = ttk.Frame(root, padding=(18, 12))
        bottom.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 14))
        title = ttk.Frame(bottom)
        title.pack(fill="x", pady=(0, 6))
        ttk.Label(title, text="运行记录", font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Button(title, text="历史日志", command=self.show_history).pack(side="right")
        ttk.Label(
            title, text="主窗口显示进度和结果", foreground="#526c80"
        ).pack(side="right", padx=12)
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
        try:
            with self.logfile.open(encoding="utf-8", errors="replace") as log:
                recent = deque((line.rstrip("\n") for line in log if " [明细] " not in line), 8)
                if recent:
                    self.append("\n".join(recent))
        except FileNotFoundError:
            pass
        except OSError:
            self.append("无法读取本地历史日志。")
        self.report("选择预约计划后启动。需要登录时会打开学校页面。")
        self.poll()
        root.update_idletasks()
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())

    def plan(self, use_trigger=True):
        t = self.trigger.get().strip() if use_trigger else "00:00:00"
        if len(t) == 5:
            t += ":00"
        return b.Plan(
            room=ROOM_CHOICES[self.room.get()],
            slot=self.slot.get(),
            trigger=t,
            offset=DAYS.index(self.offset.get()),
            refresh=self.refresh.get(),
            backup_slot="" if self.backup_slot.get() == NO_BACKUP else self.backup_slot.get(),
            all_slots=self.all_slots.get(),
            search_order=SEARCH_ORDERS[self.search_order.get()],
            slot_order=SLOT_ORDERS[self.slot_order.get()],
            backup_rooms=BACKUP_ROOMS[self.backup_rooms.get()],
            direct_submit=self.direct_submit.get(),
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

    def load(self):
        try:
            plan = b.Plan(**json.loads(self.config.read_text(encoding="utf-8")))
        except FileNotFoundError:
            messagebox.showinfo("载入设置", "本机还没有保存的设置。", parent=self.root)
            return
        except (ValueError, TypeError, b.BookingError, OSError):
            messagebox.showwarning("载入设置", "无法读取保存的设置。", parent=self.root)
            return
        self.room.set(next(name for name, key in ROOM_CHOICES.items() if key == plan.room))
        self.slot.set(plan.slot)
        self.backup_slot.set(plan.backup_slot or NO_BACKUP)
        self.offset.set(DAYS[plan.offset])
        self.trigger.set(plan.trigger)
        self.refresh.set(plan.refresh)
        self.direct_submit.set(plan.direct_submit)
        self.all_slots.set(plan.all_slots)
        self.search_order.set(next(label for label, order in SEARCH_ORDERS.items() if order == plan.search_order))
        self.slot_order.set(next(label for label, o in SLOT_ORDERS.items() if o == plan.slot_order))
        self.backup_rooms.set(next(label for label, scope in BACKUP_ROOMS.items() if scope == plan.backup_rooms))
        self.report("已载入设置。")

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
            self.renew_at = b.now() + timedelta(seconds=15)
            self.renew_retried = False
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
            self.renew_at = None
            self.update_auth()

    def help(self):
        messagebox.showinfo(
            "使用说明",
            "1. 点击“浏览器登录”，在 Edge 的学校页面完成登录。程序自动接收并验证会话。"
            "也可以直接检查或启动预约，程序会在需要时打开登录窗口。\n\n"
            "2. 每日触发按马来西亚时间 UTC+8 计算。后天表示在 22 日零点预约 24 日。"
            "检查按钮读取当前日期加偏移的页面，不会预约。\n\n"
            "3. 可选指定房间、某类任一间或所有房间。选择所有房间时，按 Student Success Room、小组讨论室（W/E）、"
            "静音自习室、学习室的顺序搜索。可同时勾选“遍历其余时段”。"
            "选定一间房后，可用“备选房间”扩大到同类或全部其他房间。"
            "房间优先会查完当前房间范围的可选时段；时段优先会查完当前时段的所选房间。"
            "通过“历史日志”可按日期、房间或查询编号查阅筛选明细。\n\n"
            "「立即预约」以当前日期加偏移量为目标，只执行一次。\n\n"
            "「不查直订」适用于定时、立即和并行预约，需要指定具体房间。"
            "取消勾选后先查空位。“仅检查，不提交”始终只读。\n\n"
            "4. 勾选“每 30 分钟自动续期”后，只要窗口仍开着（包括最小化），就会只读检查登录。"
            "续期失败且学校要求重新登录时，请点“浏览器登录”。"
            "按停止后可以修改预约设置。\n\n"
            "5. 本机按账号、预约日期、房间和时段防重。同日预约限制由学校服务器判定。\n\n"
            f"设置与日志保存在 {self.folder}",
        )

    def open_folder(self):
        """打开当前配置文件夹（资源管理器）。目录不存在时先创建。"""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(self.folder))  # noqa: S606  Windows 专用
        except OSError as exc:
            messagebox.showerror("打开失败", f"无法打开配置文件夹：\n{exc}")

    def choose_folder(self):
        """选择新的存储路径：把现有配置迁移过去并切换。"""
        initial = str(self.folder)
        chosen = filedialog.askdirectory(
            title="选择配置文件存储位置", initialdir=initial, parent=self.root
        )
        if not chosen:
            return
        target = Path(chosen).expanduser().resolve()
        if target == Path(self.folder).resolve():
            self.report("所选目录就是当前目录，无需更改。")
            return
        # 是否需要把现有配置迁移过去
        moved = []
        has_files = any((Path(self.folder) / n).exists()
                        for n in ("plan.json", "login.dat", "parallel_profiles.json"))
        if has_files and messagebox.askyesno(
            "迁移配置",
            "是否把现有配置（登录、设置、并行方案等）复制到新位置？\n"
            "新位置已有同名文件时不覆盖。选“否”则只切换空目录。",
            parent=self.root,
        ):
            moved = migrate_data(self.folder, target)
        new_dir = set_custom_dir(target)
        self.folder = new_dir
        self.config = new_dir / "plan.json"
        self.vault = b.SessionFile(new_dir)
        self.logfile = new_dir / "activity.log"
        self.update_auth()
        detail = f"，已迁移 {len(moved)} 个文件（{', '.join(moved)}）" if moved else ""
        self.report(f"存储位置已切换到：{new_dir}{detail}")

    def reset_folder(self):
        """恢复默认存储位置（EXE 旁的 XMUMDailyBookingData/）。"""
        default_dir = _default_dir()
        if Path(self.folder).resolve() == default_dir.resolve():
            self.report("当前已是默认存储位置。")
            return
        if messagebox.askyesno(
            "恢复默认位置",
            f"恢复为默认位置？\n{default_dir}\n\n（不会删除自定义目录里的文件）",
            parent=self.root,
        ):
            set_custom_dir(None)
            self.folder = default_dir
            self.config = default_dir / "plan.json"
            self.vault = b.SessionFile(default_dir)
            self.logfile = default_dir / "activity.log"
            self.update_auth()
            self.report(f"已恢复默认存储位置：{default_dir}")

    def report(self, text, *, detail=False):
        stamp = b.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        trace = f" [{self.run_id}]" if self.run_id else ""
        level = " [明细]" if detail else ""
        self.events.put(("detail" if detail else "log", f"{stamp}{trace}{level} {text}"))

    def append(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        excess = int(self.log.index("end-1c").split(".")[0]) - 201
        if excess > 0:
            self.log.delete("1.0", f"{excess + 1}.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def show_status(self):
        """统一查看入口：查看“当前正在进行的预订进程”的配置（单条 / 并行通用）。
        只读、按需手动刷新，不做实时轮询，避免在提交热路径上产生任何开销。"""
        if self.status_window and self.status_window.winfo_exists():
            self.refresh_status()
            self.status_window.lift()
            return
        window = self.status_window = tk.Toplevel(self.root)
        window.title("预约配置 · 当前进行中的预订 · UTC+8")
        window.geometry("760x360")
        wrap = ttk.Frame(window, padding=12)
        wrap.pack(fill="both", expand=True)
        top = ttk.Frame(wrap)
        top.pack(fill="x", pady=(0, 8))
        self.status_summary = tk.StringVar(value="读取中…")
        ttk.Label(top, textvariable=self.status_summary,
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Button(top, text="刷新", command=self.refresh_status).pack(side="right")
        ttk.Button(top, text="打开学校 My Bookings",
                   command=lambda: webbrowser.open(b.HISTORY)).pack(side="right", padx=(0, 8))
        body = ttk.Frame(wrap)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        canvas = tk.Canvas(body, height=140, borderwidth=0, highlightthickness=0)
        bar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        self.status_rows_frame = ttk.Frame(canvas)
        self.status_rows_frame.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.status_rows_frame, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")

        def wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")
        canvas.bind_all("<MouseWheel>", wheel)
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        ttk.Label(wrap,
                  text="说明：这里只显示当前进行中预订的配置（日期·房间·时段·触发·并发），"
                       "不提供实时进度。结果以学校 My Bookings 为准。",
                  foreground="#526c80", wraplength=720, justify="left").pack(anchor="w", pady=(8, 0))
        self.refresh_status()

    def refresh_status(self):
        """读取引擎登记的运行配置并展示；未启动时显示界面当前配置预览。
        只读一次性读取，不启动任何定时刷新。"""
        if not (self.status_window and self.status_window.winfo_exists()):
            return
        try:
            data = b.run_state_snapshot()
        except Exception:
            data = {"phase": "idle"}
        running = bool(self.running or self.busy)
        if data.get("phase") == "idle" and not running:
            summary = "未启动 · 下方为主窗口当前配置预览"
            rows = []
        else:
            kind = "并行预约" if data.get("kind") == "batch" else "单条预约"
            if data.get("phase") == "idle":
                kind = "预订进行中（旧版本）"
            due = data.get("due")
            due_txt = due.astimezone(b.MYT).strftime("%m-%d %H:%M:%S") if due else "—"
            summary = (f"{kind} · 每日触发 {due_txt}（UTC+8）"
                       f" · 并发上限 {data.get('parallel', 1)}")
            rows = []
            for i, t in enumerate(data.get("tasks", []), 1):
                rows.append((f"{i}. {t.get('label', '')}",
                             f"房 {t.get('room', '')}",
                             t.get("slot", "") or ""))
        if not rows:
            try:
                plan = self.active or self.plan()
                day = plan.target(b.now())
                rows = [("1. " + plan.describe(day), f"房 {plan.room}", plan.slot)]
            except (ValueError, KeyError, b.BookingError):
                rows = [("—", "请检查主窗口设置", "")]
        self.status_summary.set(summary)
        frame = self.status_rows_frame
        for widget in frame.winfo_children():
            widget.destroy()
        head = ttk.Frame(frame)
        head.pack(fill="x", pady=(0, 4))
        for text, width in (("预订任务（日期 · 房间 · 时段）", 52), ("房间号", 10), ("时段", 14)):
            ttk.Label(head, text=text, width=width,
                      font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        for label, room, slot in rows:
            line = ttk.Frame(frame)
            line.pack(fill="x", pady=1)
            ttk.Label(line, text=label, width=52).pack(side="left")
            ttk.Label(line, text=room, width=10).pack(side="left")
            ttk.Label(line, text=slot, width=14).pack(side="left")

    def show_history(self):
        if self.history_window and self.history_window.winfo_exists():
            self.history_window.lift()
            return
        window = self.history_window = tk.Toplevel(self.root)
        window.title("预约历史日志 · UTC+8")
        window.geometry("1000x600")
        controls = ttk.Frame(window, padding=12)
        controls.pack(fill="x")
        ttk.Label(controls, text="日期、房间或查询编号").pack(side="left", padx=(0, 8))
        query = ttk.Entry(controls)
        query.pack(side="left", expand=True, fill="x", padx=(0, 8))
        count = tk.StringVar()
        ttk.Label(window, textvariable=count, padding=(12, 0)).pack(anchor="w")
        history = scrolledtext.ScrolledText(window, wrap="word", state="disabled")
        history.pack(expand=True, fill="both", padx=12, pady=12)

        def search(_event=None):
            terms = query.get().casefold().split()
            recent = deque(maxlen=2000)
            total = 0
            try:
                with self.logfile.open(encoding="utf-8", errors="replace") as log:
                    for line in log:
                        folded = line.casefold()
                        if all(term in folded for term in terms):
                            recent.append(line)
                            total += 1
                count.set(f"显示最新 {len(recent)} 条，共匹配 {total} 条")
            except FileNotFoundError:
                count.set("暂无历史日志")
            except OSError:
                count.set("无法读取本地历史日志")
            history.configure(state="normal")
            history.delete("1.0", "end")
            history.insert("end", "".join(recent))
            history.see("end")
            history.configure(state="disabled")

        ttk.Button(controls, text="搜索 / 刷新", command=search).pack(side="left")
        query.bind("<Return>", search)
        query.focus_set()
        search()

    def launch(self, live, watch=False, *, immediate=False):
        if self.busy:
            return
        if immediate:
            try:
                plan = self.plan(use_trigger=False)
            except (ValueError, KeyError, b.BookingError) as exc:
                messagebox.showerror("请检查设置", str(exc))
                return
            if plan.direct_submit and not plan.direct_booking:
                messagebox.showinfo("请选择具体房间", "不查直订需要指定具体房间。")
                return
            day = plan.target(b.now())
            details = ("直接提交首选，明确失败后按备选顺序继续。"
                       if plan.direct_booking else "现在开始查询，找到空位即提交一次预约。")
            if messagebox.askokcancel(
                "确认立即预约",
                f"{plan.describe(day)}\n\n{details}",
                parent=self.root,
            ):
                self.begin(
                    "立即预约中", self.worker, plan, True, None, False, day,
                    plan=plan, immediate_day=day,
                )
            return
        try:
            plan = self.plan()
        except (ValueError, KeyError, b.BookingError) as exc:
            messagebox.showerror("请检查设置", str(exc))
            return
        if live:
            due = plan.next_run(b.now())
            if plan.direct_submit and not plan.direct_booking:
                messagebox.showinfo("请选择具体房间", "不查直订需要指定具体房间。")
                return
            if plan.direct_booking:
                summary = plan.describe(plan.target(due))
                details = "\n到点直接提交首选，明确失败后按备选顺序继续。建议提前两分钟启动。"
            else:
                summary = plan.describe(plan.target(due))
                details = ""
            if not messagebox.askokcancel(
                "启动自动提交",
                f"首次触发（UTC+8）  {due:%Y-%m-%d %H:%M:%S}\n"
                f"首次预约  {summary}{details}\n\n"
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
        if live:
            b.run_state_reset("single", (plan,), due, 1)
        elif immediate:
            b.run_state_reset("single", (plan,), b.now(), 1)

    def open_batch(self):
        if self.busy:
            return
        if self.batch_window and self.batch_window.winfo_exists():
            self.batch_window.lift()
            return
        labels = {room: name for name, room in NAMES.items()}
        primary_room = ROOM_CHOICES[self.room.get()]
        primary_slot = self.slot.get()
        primary_offset = DAYS.index(self.offset.get())
        limit = b.MAX_PARALLEL_BOOKINGS
        # 纯显式存储：打开窗口只用「代码默认值 + 主窗口当前首选」，
        # 绝不自动读取任何历史存储。命名方案只有点「载入」才读取，
        # 只有点「保存配置」才写入。并发上限默认取常量 MAX_PARALLEL_BOOKINGS。
        saved_rows = [{"offset": primary_offset, "room": primary_room,
                       "slot": primary_slot, "cascade": True}]
        parallel = limit

        def clean_rows(rows_in):
            if not isinstance(rows_in, list):
                return []
            return [
                {"offset": r["offset"], "room": r["room"], "slot": r["slot"],
                 "cascade": bool(r.get("cascade", True))}
                for r in rows_in
                if isinstance(r, dict) and r.get("offset") in range(len(DAYS))
                and r.get("slot") in b.SLOTS and r.get("room") in NAMES
            ]

        window = self.batch_window = tk.Toplevel(self.root)
        window.title("并行预约")
        window.transient(self.root)
        window.grab_set()
        panel = ttk.Frame(window, padding=18)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)
        ttk.Label(
            panel,
            text="同一批任务共用下方的并行触发时间。每条任务可单独选择预约日期、房间和时段。",
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 12))
        header = ttk.Frame(panel)
        header.grid(row=1, column=0, columnspan=4, sticky="ew")
        ttk.Label(header, text="日期", width=12).pack(side="left")
        ttk.Label(header, text="房间", width=28).pack(side="left", padx=8)
        ttk.Label(header, text="时段", width=15).pack(side="left")
        task_list = ttk.Frame(panel)
        task_list.grid(row=2, column=0, columnspan=4, sticky="nsew")
        task_list.columnconfigure(0, weight=1)
        task_list.rowconfigure(0, weight=1)
        canvas = tk.Canvas(task_list, height=190, highlightthickness=0,
                           background=ttk.Style(window).lookup("TFrame", "background"))
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(task_list, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        rows_frame = ttk.Frame(canvas)
        rows_window = canvas.create_window(0, 0, window=rows_frame, anchor="nw")
        rows_frame.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox(rows_window)))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(rows_window, width=event.width))

        def scroll_tasks(event):
            widget = event.widget
            while widget is not None and widget is not canvas:
                widget = getattr(widget, "master", None)
            if widget is canvas:
                canvas.yview_scroll(-int(event.delta / 120) or (-1 if event.delta > 0 else 1), "units")
                return "break"

        window.bind("<MouseWheel>", scroll_tasks)
        # 每条任务： (日期Var, 房间Var, 时段Var, 兜底Var)
        row_vars = []

        def add_row(values=None):
            if values:
                offset, room, slot = values[0], values[1], values[2]
                cascade_val = values[3] if len(values) > 3 else True
            else:
                offset, room, slot = primary_offset, primary_room, primary_slot
                cascade_val = True
            var_offset = tk.StringVar(window, value=DAYS[offset])
            var_room = tk.StringVar(window, value=labels.get(room, labels[b.Plan().room]))
            var_slot = tk.StringVar(window, value=slot)
            line = ttk.Frame(rows_frame)
            line.pack(anchor="w", pady=3)
            cb_offset = ttk.Combobox(line, textvariable=var_offset, values=DAYS,
                                     state="readonly", width=12)
            cb_offset.pack(side="left")
            protect_combobox(cb_offset, var_offset)
            cb_room = ttk.Combobox(line, textvariable=var_room, values=tuple(NAMES),
                                   state="readonly", width=28)
            cb_room.pack(side="left", padx=8)
            protect_combobox(cb_room, var_room)
            cb_slot = ttk.Combobox(line, textvariable=var_slot, values=b.SLOTS,
                                   state="readonly", width=15)
            cb_slot.pack(side="left")
            protect_combobox(cb_slot, var_slot)

            def remove():
                if len(row_vars) <= 1:
                    return
                for i, item in enumerate(row_vars):
                    if item[0] is var_offset and item[1] is var_room:
                        row_vars.pop(i)
                        break
                line.destroy()
            var_cascade = tk.BooleanVar(window, value=bool(cascade_val))
            chk = ttk.Checkbutton(line, text="失败后备选", variable=var_cascade)
            chk.pack(side="left", padx=(10, 0))
            ttk.Button(line, text="删除", width=6, command=remove).pack(side="left", padx=8)
            for combo in (cb_offset, cb_room, cb_slot):
                combo.bind("<MouseWheel>", scroll_tasks)
            row_vars.append((var_offset, var_room, var_slot, var_cascade))

        for r in saved_rows:
            add_row((r["offset"], r["room"], r["slot"], r.get("cascade", True)))
        if not row_vars:
            add_row()

        startbar = ttk.Frame(panel)
        startbar.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(12, 4))
        ttk.Label(startbar, text="并行每日触发（UTC+8）").pack(side="left")
        ttk.Entry(startbar, textvariable=self.batch_trigger, width=11).pack(side="left", padx=(8, 0))
        start_btn = ttk.Button(startbar, text="▶  启动每日并行预约", style="Start.TButton")
        start_btn.pack(side="right")  # command 在 start() 定义后绑定

        controls = ttk.Frame(panel)
        controls.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(12, 0))

        def add_visible_row():
            add_row()
            rows_frame.update_idletasks()
            canvas.yview_moveto(1)

        ttk.Button(controls, text="添加同一日期任务", command=add_visible_row).pack(side="left")
        ttk.Label(controls, text="  并发上限").pack(side="left", padx=(12, 6))
        parallel = tk.StringVar(window, value=str(parallel))
        ttk.Spinbox(controls, textvariable=parallel, from_=1,
                    to=b.MAX_PARALLEL_BOOKINGS, state="readonly", width=4).pack(side="left")
        ttk.Checkbutton(controls, text="不查直订", variable=self.direct_submit).pack(side="left", padx=(12, 0))

        # ---- 配置方案：保存 / 载入 / 删除 ----
        def collect_rows():
            return [
                {"offset": DAYS.index(v[0].get()), "room": NAMES[v[1].get()], "slot": v[2].get(),
                 "cascade": bool(v[3].get()) if len(v) > 3 else True}
                for v in row_vars
            ]

        def current_parallel():
            try:
                return max(1, min(limit, int(parallel.get())))
            except (TypeError, ValueError):
                return limit

        def refresh_profile_list(keep=None):
            names = list(b.load_parallel_profiles(self.folder).keys())
            profile_box["values"] = tuple(names)
            if keep and keep in names:
                profile_name.set(keep)
            elif names:
                profile_name.set(names[0])
            else:
                profile_name.set("")
            del_btn.configure(state="normal" if names else "disabled")

        def do_save():
            name = profile_name.get().strip()
            if not name:
                messagebox.showinfo("保存配置", "请先输入配置名称。", parent=window)
                return
            if name == "上次使用":
                messagebox.showinfo("保存配置", "“上次使用”是保留名称，请换个名字。", parent=window)
                return
            rows = collect_rows()
            if not rows:
                messagebox.showinfo("保存配置", "至少保留一条任务。", parent=window)
                return
            try:
                b.save_parallel_profile(self.folder, name, rows, current_parallel())
            except OSError as exc:
                messagebox.showerror("保存配置", f"保存失败：{exc}", parent=window)
                return
            # 保存后自动同步一份 CSV（JSON 为准，CSV 仅作可编辑副本）
            csv_path = ""
            try:
                all_profs = b.load_parallel_profiles(self.folder)
                csv_path = b.export_profiles_csv(self.folder, all_profs)
            except Exception:  # noqa: BLE001  CSV 同步失败不影响保存结果
                csv_path = ""
            refresh_profile_list(keep=name)
            if csv_path:
                self.report(f"并行配置已保存：{name}（{len(rows)} 条任务），已同步 CSV")
            else:
                self.report(f"并行配置已保存：{name}（{len(rows)} 条任务），CSV 同步失败")

        def do_load(name=None):
            name = name if name is not None else profile_name.get().strip()
            profs = b.load_parallel_profiles(self.folder)
            if name not in profs:
                messagebox.showinfo("载入配置", f"没有名为“{name}”的配置。", parent=window)
                return
            rows = clean_rows(profs[name].get("rows"))
            if not rows:
                messagebox.showinfo("载入配置", f"配置“{name}”里没有可用任务。", parent=window)
                return
            row_vars.clear()
            for line in list(rows_frame.winfo_children()):
                line.destroy()
            for r in rows:
                add_row((r["offset"], r["room"], r["slot"], r.get("cascade", True)))
            canvas.after_idle(canvas.yview_moveto, 0)
            p = profs[name].get("parallel")
            if isinstance(p, int) and 1 <= p <= limit:
                parallel.set(str(p))
            profile_name.set(name)
            self.report(f"已载入并行配置：{name}（{len(rows)} 条任务）")

        def do_delete():
            name = profile_name.get().strip()
            if not name or name not in b.load_parallel_profiles(self.folder):
                return
            if not messagebox.askokcancel("删除配置", f"确定删除配置“{name}”？", parent=window):
                return
            try:
                b.delete_parallel_profile(self.folder, name)
            except OSError as exc:
                messagebox.showerror("删除配置", f"删除失败：{exc}", parent=window)
                return
            refresh_profile_list()
            if active_name == name:
                active_name = ""
            self.report(f"已删除并行配置：{name}")

        def do_export_csv():
            """把当前所有命名方案导出为显式 CSV（可用 Excel/记事本编辑）。"""
            profs = b.load_parallel_profiles(self.folder)
            # 把界面上正在编辑、还没保存的内容也一并导出（用临时名避免覆盖）
            live_rows = collect_rows()
            if live_rows:
                live_name = profile_name.get().strip() or "当前编辑"
                profs = dict(profs)
                profs[live_name] = {"rows": live_rows, "parallel": current_parallel()}
            if not profs:
                messagebox.showinfo("导出CSV", "没有可导出的配置，请先保存至少一条方案。",
                                    parent=window)
                return
            try:
                path = b.export_profiles_csv(self.folder, profs)
            except OSError as exc:
                messagebox.showerror("导出CSV", f"导出失败：{exc}", parent=window)
                return
            self.report(f"已导出 CSV：{path}")
            messagebox.showinfo(
                "导出CSV",
                f"已导出到：\n{path}\n\n列：profile,parallel,date,room,slot,cascade\n"
                "date 用 0/1/2（今天/明天/后天），cascade 用 1/0。\n"
                "可直接用 Excel 编辑后，点“导入CSV”读回。",
                parent=window)

        def do_import_csv():
            """从 CSV 读回命名方案，与现有方案合并（同名覆盖）。"""
            import os
            import shutil
            path = filedialog.askopenfilename(
                parent=window, title="选择配置 CSV",
                initialfile=b.PROFILES_CSV_NAME,
                initialdir=str(self.folder),
                filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")])
            if not path:
                return
            try:
                # import_profiles_csv 按 folder 下的文件名读取；
                # 若选的是别处的文件，先拷进配置目录再读。
                name = os.path.basename(path)
                if os.path.dirname(os.path.abspath(path)) != os.path.abspath(str(self.folder)):
                    shutil.copyfile(path, str(self.folder / name))
                _, names = b.import_profiles_csv(self.folder, filename=name)
            except OSError as exc:
                messagebox.showerror("导入CSV", f"读取失败：{exc}", parent=window)
                return
            refresh_profile_list(keep=profile_name.get().strip())
            self.report(f"已从 CSV 导入方案：{', '.join(names) or '（无）'}")
            messagebox.showinfo(
                "导入CSV",
                f"已导入 {len(names)} 个方案：{', '.join(names) or '（无）'}\n"
                "可在下拉框选择后点“载入”查看。",
                parent=window)

        bar = ttk.Frame(panel)
        bar.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        ttk.Label(bar, text="配置方案").pack(side="left")
        profile_name = tk.StringVar(window)
        profile_box = ttk.Combobox(bar, textvariable=profile_name, width=18)
        profile_box.pack(side="left", padx=6)
        protect_combobox(profile_box, profile_name)
        ttk.Button(bar, text="保存配置", width=10, command=do_save).pack(side="left")
        ttk.Button(bar, text="载入", width=6,
                   command=lambda: do_load()).pack(side="left", padx=(6, 0))
        del_btn = ttk.Button(bar, text="删除", width=6, command=do_delete)
        del_btn.pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="刷新列表", width=8,
                   command=lambda: refresh_profile_list(keep=profile_name.get().strip())
                   ).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="导出CSV", width=9,
                   command=do_export_csv).pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="导入CSV", width=9,
                   command=do_import_csv).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="  打开为默认值；点「载入」读取已存方案，点「保存配置」写入",
                  foreground="gray").pack(side="left", padx=(10, 0))
        refresh_profile_list()

        def start():
            if self.busy:
                window.destroy()
                messagebox.showinfo("操作进行中", "请等当前操作结束后再启动并行预约。")
                return
            try:
                trigger = self.batch_trigger.get().strip()
                if len(trigger) == 5:
                    trigger += ":00"
                backup_slot = "" if self.backup_slot.get() == NO_BACKUP else self.backup_slot.get()
                search_order = SEARCH_ORDERS[self.search_order.get()]
                slot_order = SLOT_ORDERS[self.slot_order.get()]
                backup_rooms = BACKUP_ROOMS[self.backup_rooms.get()]
                all_slots = self.all_slots.get()
                plans = tuple(
                    b.Plan(room=NAMES[var_room.get()], slot=var_slot.get(),
                           offset=DAYS.index(var_offset.get()),
                           trigger=trigger, refresh=self.refresh.get(), direct_submit=self.direct_submit.get(),
                           backup_slot=backup_slot, all_slots=all_slots,
                           search_order=search_order, slot_order=slot_order,
                           backup_rooms=backup_rooms,
                           cascade=bool(var_cascade.get()))
                    for var_offset, var_room, var_slot, var_cascade in row_vars
                )
                batch = b.DirectBatch(plans, int(parallel.get()))
            except (ValueError, KeyError, b.BookingError) as exc:
                messagebox.showerror("检查并行预约设置", str(exc), parent=window)
                return
            due = plans[0].next_run(b.now())
            selections = "\n".join(plan.describe(plan.target(due)) for plan in plans)
            cascaded = [p for p in plans if p.cascade and len(p.cascade_groups) > 1]
            extra = ""
            if cascaded:
                names = "、".join(f"{b.ROOMS[p.cascade_groups[0][0]]}" for p in cascaded[:3])
                extra = (f"\n\n兜底：{names} 全部失败后，按主窗口的备选房间"
                         f"（{self.backup_rooms.get()}）、搜索顺序（{self.search_order.get()}）"
                         f"与时段（{'遍历其余时段：开' if self.all_slots.get() else '仅首选/备选时段'}）"
                         f"依次串行提交，直到订到。")
                if len(cascaded) > 3:
                    extra += f" 等 {len(cascaded)} 条任务。"
            if not messagebox.askokcancel(
                "启动每日并行预约",
                f"{due:%Y-%m-%d %H:%M:%S（UTC+8）}\n{selections}\n\n"
                f"到点{'直接提交' if plans[0].direct_submit else '查空位后提交'}，"
                f"并发上限 {batch.parallel}。{extra}", parent=window,
            ):
                return
            if self.busy or due < b.now():
                messagebox.showinfo("请重新确认", "当前有其他工作，或预定触发时间已过。", parent=window)
                return
            window.destroy()
            b.run_state_reset("batch", plans, due, batch.parallel)
            self.begin("并行定时预约", self.batch_worker, batch, due, live=True, plan=plans[0],
                       batch=batch)

        start_btn.configure(command=start)

        window.update_idletasks()
        canvas.configure(width=rows_frame.winfo_reqwidth())
        window.update_idletasks()
        req_w = window.winfo_reqwidth()
        req_h = window.winfo_reqheight()
        min_h = req_h - canvas.winfo_reqheight() + 70
        window.minsize(req_w, min_h)
        window.geometry(f"{req_w}x{max(min_h, min(req_h, window.winfo_screenheight() - 100))}")

    def batch_worker(self, batch, due):
        driver = batch.plans[0]
        prepared = []
        verified_page = None
        prepared_for = None
        dispatch = None

        def close_prepared():
            nonlocal dispatch
            if dispatch:
                dispatch.close()
                dispatch = None
            for _, portal, job in prepared:
                try:
                    if job:
                        job.claim.release()
                except b.sqlite3.Error:
                    self.report("未能清除本次尚未发送的防重记录，请查看预约记录。")
                finally:
                    portal.close()
            prepared.clear()
            self.run_id = None

        def send(item, gate):
            plan, portal, job = item
            try:
                target = plan.target(prepared_for)
                if job:
                    state, message = job.run(gate, portal.report)
                    if not gate.fired:
                        return state
                else:
                    gate.ready.wait()
                    if not gate.fired or self.stop.is_set():
                        return "skip"
                    if (b.now() - prepared_for).total_seconds() > b.GRACE:
                        return "skip"
                    state, message = b.execute(
                        portal, self.folder, plan, target, True, self.stop.is_set,
                        wait=self.stop.wait, report=portal.report,
                        candidate=b.Selection(plan.room, plan.slot),
                    )
                self.report(message)
                if plan.direct_booking and plan.cascade:
                    state, result_message = b.follow_direct_failure(
                        portal, self.folder, plan, target, verified_page, self.stop.is_set,
                        portal.report, (state, message),
                    )
                    if result_message != message:
                        portal.report(f"兜底结束：{result_message}")
                elif (state not in b.SETTLED_STATES and plan.cascade
                        and len(plan.cascade_groups) > 1 and not self.stop.is_set()):
                    c_state, c_msg, tried = b.run_cascade(
                        portal, self.folder, plan, target, verified_page, self.stop.is_set,
                        portal.report, due=prepared_for, limit=b.CASCADE_MAX_TARGETS,
                        budget=b.CASCADE_BUDGET_SECONDS,
                    )
                    portal.report(f"兜底结束：{c_state}。{c_msg}")
                    if c_state in b.SETTLED_STATES or tried:
                        state = c_state
                return state
            except (b.BookingError, OSError, b.sqlite3.Error) as exc:
                portal.report(f"操作中断（{type(exc).__name__}），请查看预约记录。")
                return "unknown"

        def prepare(timeout, trigger):
            nonlocal verified_page, prepared_for, dispatch
            close_prepared()
            self.run_id = uuid4().hex[:8]
            deadline = trigger - timedelta(seconds=0.5)
            verifier = None
            try:
                verifier = b.Portal(self.vault, stop=self.stop, report=self.report)
                verifier.warm_up(min(timeout, 12))
                remaining = (deadline - b.now()).total_seconds()
                if remaining <= 0:
                    return
                verified_page = None
                if any(plan.direct_booking for plan in batch.plans):
                    verified_page = verifier.page(b.now().date(), timeout=min(remaining, b.PAGE_TIMEOUT))
                    self.report_clock_offset(verifier)
                for plan in batch.plans:
                    if self.stop.is_set() or b.now() >= deadline:
                        break
                    portal = verifier if not prepared else b.Portal(
                        self.vault, verifier.cookies, stop=self.stop, save_session=False,
                        context=verifier.context,
                    )
                    portal.save_session = False
                    label = plan.describe(plan.target(trigger))

                    def log(message, *, detail=False, label=label):
                        self.report(f"{label} · {message}", detail=detail)

                    portal.report = log
                    try:
                        job, result = None, None
                        if plan.direct_booking:
                            portal.referer = verifier.referer
                            job, result = b.prepare_direct(portal, self.folder, plan, trigger, verified_page)
                    except Exception:
                        if portal is not verifier:
                            portal.close()
                        raise
                    if result is not None:
                        log(result[1])
                        if portal is not verifier:
                            portal.close()
                        continue
                    prepared.append((plan, portal, job))
                if not prepared:
                    return

                def warm(item, *, final=False):
                    _, portal, _ = item
                    remaining = (deadline - b.now()).total_seconds()
                    if remaining <= 0 or self.stop.is_set():
                        return False
                    try:
                        portal.warm_up(min(remaining, 12), check_idle=final)
                        return True
                    except (b.BookingError, OSError, b.http.client.HTTPException):
                        if final and not self.stop.is_set():
                            portal.report("预连接失败，本次未提交。")
                        return False

                first_wave = prepared[:batch.parallel]
                batch.run(warm, first_wave)
                if self.stop.wait(max(0, (trigger - b.now()).total_seconds()
                                      - b.FINAL_WARMUP_SECONDS)):
                    return
                ready = batch.run(lambda item: warm(item, final=True), first_wave)
                for item, connected in zip(first_wave, ready):
                    if not connected:
                        if item[2]:
                            item[2].claim.release()
                        item[1].close()
                        prepared.remove(item)
                if not prepared or self.stop.is_set():
                    return
                prepared_for = trigger
                self.report(f"并行预约已准备 {len(prepared)}/{len(batch.plans)} 条，并发上限 {batch.parallel}。")
                dispatch = b.ScheduledDispatch(send, prepared, batch.parallel)
            except (b.BookingError, OSError, b.http.client.HTTPException, b.sqlite3.Error) as exc:
                if not self.stop.is_set():
                    self.report(f"并行预约会话准备失败（{type(exc).__name__}）。")
                    if isinstance(exc, b.LoginError):
                        self.events.put(("auth", "请重新登录"))
            finally:
                if verifier and not any(portal is verifier for _, portal, _ in prepared):
                    verifier.close()
                if dispatch is None:
                    close_prepared()

        def action(day, submit):
            if not submit:
                try:
                    self.report("登录有效。" + self.probe(day))
                except b.LoginError as exc:
                    self.report(str(exc))
                    self.events.put(("auth", "请重新登录"))
                    self.events.put(("renew_at", None))
                    return "login"
                except b.RequestStopped:
                    return
                except (b.BookingError, OSError, b.http.client.HTTPException):
                    return "network"
                return
            if dispatch is None or driver.target(prepared_for) != day:
                self.report("本次并行预约没有可发送的预备任务。")
                close_prepared()
                return

            try:
                results = dispatch.fire()
                valid = [
                    portal for (_, portal, _), state in zip(prepared, results)
                    if state in ("success", "rejected", "blocked") and portal.session_updated_at is not None
                ]
                if valid:
                    latest = max(valid, key=lambda portal: portal.session_updated_at)
                    self.vault.save(latest.cookies)
                    self.report(latest.note)
                    self.events.put(("renew_at", b.now() + b.RENEW_INTERVAL))
                if "unknown" in results:
                    self.events.put(("auth", "有预约待核实，请查看我的预约"))
                self.report(f"并行预约结束：学校确认成功 {results.count('success')}/{len(batch.plans)} 条。")
                if any(state in ("success", "rejected", "blocked") for state in results):
                    return "authenticated"
            finally:
                close_prepared()

        try:
            if self.vault.path.exists() or self.connect_login():
                b.schedule(driver, self.stop, action, self.report, first_run=due, prepare=prepare,
                           discard=close_prepared)
        except (b.BookingError, OSError, b.sqlite3.Error) as exc:
            self.report(f"并行预约已结束。{str(exc) if isinstance(exc, b.BookingError) else '无法读写本机数据。'}")
        finally:
            close_prepared()
            self.events.put(("done", None))

    def begin(self, status, target, *args, live=False, plan=None, immediate_day=None, batch=None):
        self.busy, self.running, self.active = True, live, plan
        self.active_batch = batch
        self.immediate_day = immediate_day
        self.stop.clear()
        # 每次开始新的运行都清空“本次运行”去重表：取消/超时/失败后重来一定放行，
        # 只在同一次运行的并发/兜底路径里对完全相同目标去重。
        b.reset_dedupe()
        for widget, _ in self.inputs:
            widget.configure(state="disabled")
        self.cancel.configure(state="normal")
        self.state.set(status)
        if batch is not None:
            for widget in self.single_fields:
                widget.grid_remove()
            self.update_preview(b.now())
        if live and plan:
            self.report(f"已启动，每日 {plan.trigger} 按马来西亚时间执行。")
        threading.Thread(target=target, args=args, daemon=True).start()

    def login(self):
        if not self.busy:
            self.begin("等待学校登录", self.login_only)

    def login_only(self):
        try:
            self.run_id = uuid4().hex[:8]
            self.report("开始浏览器登录。")
            self.connect_login()
        except b.LoginError as exc:
            self.report(str(exc))
            self.events.put(("auth", "登录未完成"))
        finally:
            self.report("浏览器登录流程结束。")
            self.run_id = None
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
            portal = b.Portal(self.vault, cookies, stop=self.stop, report=self.report)
            try:
                self.report("已收到浏览器会话，正在向学校验证。")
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
        self.events.put(("renew_at", b.now() + b.RENEW_INTERVAL))
        return True

    def report_clock_offset(self, portal):
        if portal.clock_offset is not None:
            low, high = portal.clock_offset
            self.report(f"HTTP Date 估计服务端时钟偏差 {low:+.2f} 至 {high:+.2f} 秒。", detail=True)

    def probe(self, day):
        portal = b.Portal(self.vault, stop=self.stop, report=self.report)
        try:
            portal.page(day)
            self.events.put(("renew_at", b.now() + b.RENEW_INTERVAL))
            return portal.note
        finally:
            portal.close()

    def renew_idle(self):
        self.run_id = uuid4().hex[:8]
        self.report("自动续期开始，仅读取学校页面。")
        try:
            note = self.probe(b.now().date())
            self.report("登录有效。" + note)
            self.events.put(("auth", "已验证登录"))
        except b.RequestStopped:
            self.report("本次自动续期已停止。")
        except b.LoginError as exc:
            self.report(f"自动续期已暂停。{exc}")
            self.events.put(("auth", "请重新登录"))
            self.events.put(("renew_at", None))
        except (b.BookingError, OSError, b.http.client.HTTPException):
            self.report("本次自动续期未完成，将按计划重试。")
            self.events.put(("renew_retry", None))
        finally:
            self.run_id = None
            self.events.put(("done", None))

    def worker(self, plan, live, due, watch=False, immediate_day=None):
        prepared = None
        job = None
        dispatch = None
        direct_result = None

        def close_prepared():
            nonlocal prepared, job, dispatch, direct_result
            if dispatch:
                dispatch.close()
                dispatch = None
            if job:
                try:
                    job.claim.release()
                except b.sqlite3.Error:
                    self.report("未能清除本次尚未发送的防重记录，请查看预约记录。")
                job = None
            if prepared:
                prepared[0].close()
                prepared = None
            direct_result = None

        def prepare(timeout, trigger):
            nonlocal prepared, job, dispatch, direct_result
            close_prepared()
            deadline = trigger - timedelta(seconds=0.5)
            page = None
            try:
                portal = b.Portal(self.vault, stop=self.stop, report=self.report)
                prepared = (portal, trigger, None)
                portal.warm_up(min(timeout, 12))
                if plan.direct_booking:
                    self.report("正在提前验证会话，准备到点直订。")
                    remaining = (deadline - b.now()).total_seconds()
                    if remaining <= 0:
                        return
                    page = portal.page(b.now().date(), timeout=min(remaining, b.PAGE_TIMEOUT))
                    prepared = (portal, trigger, page)
                    self.report_clock_offset(portal)
                if self.stop.wait(max(0, (trigger - b.now()).total_seconds()
                                      - b.FINAL_WARMUP_SECONDS)):
                    return
                remaining = (deadline - b.now()).total_seconds()
                if remaining <= 0:
                    return
                portal.warm_up(remaining, check_idle=True)
                if not plan.direct_booking:
                    self.report("预约查询连接已准备。")
                    return
                job, direct_result = b.prepare_direct(
                    portal, self.folder, plan, trigger, page,
                )
                if job is not None:
                    self.run_id = uuid4().hex[:8]
                    self.report("直订会话和连接已准备，等待触发点。")
                    dispatch = b.ScheduledDispatch(
                        lambda item, gate: item.run(gate, self.report), (job,),
                    )
            except (b.BookingError, OSError, b.http.client.HTTPException, b.sqlite3.Error) as exc:
                close_prepared()
                if not self.stop.is_set():
                    if plan.direct_booking:
                        self.report("直订准备未完成。" + (str(exc) if isinstance(exc, b.LoginError) else ""))
                        if isinstance(exc, b.LoginError):
                            self.events.put(("auth", "请重新登录"))
                    else:
                        self.report("预连接未建立，到点后直接查询。")

        def report_result(portal, state, message, submit):
            self.report(message)
            if portal.note:
                self.report(portal.note)
                if state != "unknown":
                    self.events.put(("renew_at", b.now() + b.RENEW_INTERVAL))
            if state == "unknown":
                self.events.put(("auth", "结果待核实，请查看我的预约"))
            elif not submit:
                self.events.put(("auth", "已验证登录"))
            if state != "unknown" and portal.note:
                return "authenticated"

        def request(day, submit):
            nonlocal prepared
            portal = None
            try:
                if self.stop.is_set():
                    return
                if live and not submit:
                    note = self.probe(day)
                    if self.stop.is_set():
                        return
                    self.report("登录有效。" + note)
                    self.events.put(("auth", "已验证登录"))
                    return
                if submit:
                    source = "立即预约" if immediate_day is not None else "定时预约"
                    mode = "不查直订" if plan.direct_booking else "正在查空位"
                    self.report(f"{source}，{mode}  {plan.describe(day)}")
                else:
                    self.report(f"只读检查  {plan.describe(day)}")
                if submit and prepared:
                    portal, _, _ = prepared
                    prepared = None
                else:
                    portal = b.Portal(self.vault, stop=self.stop, report=self.report)
                if submit and plan.direct_booking:
                    state, message = b.submit_immediate(
                        portal, self.folder, plan, day, self.stop.is_set, self.report,
                    )
                else:
                    state, message = b.execute(
                        portal, self.folder, plan, day, submit, self.stop.is_set,
                        wait=self.stop.wait, report=self.report,
                    )
                return report_result(portal, state, message, submit)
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
            if submit and immediate_day is None and plan.direct_booking:
                try:
                    if dispatch and plan.target(prepared[1]) == day:
                        (state, message), = dispatch.fire()
                        if state == "rejected":
                            self.report(message)
                            state, message = b.follow_direct_failure(
                                prepared[0], self.folder, plan, day, prepared[2], self.stop.is_set,
                                self.report, (state, message),
                            )
                        return report_result(prepared[0], state, message, True)
                    if direct_result:
                        self.report(direct_result[1])
                    else:
                        self.report("未能提前准备直订，本次未提交。")
                finally:
                    close_prepared()
                    self.run_id = None
                return
            self.run_id = uuid4().hex[:8]
            task = "预约" if submit else "登录检查" if live else "只读查询"
            self.report(f"{task}开始 · 目标日期 {day}。")
            try:
                try:
                    return request(day, submit)
                except b.LoginError as exc:
                    self.report(str(exc))
                    if live and not submit:
                        self.report("自动续期已暂停，预约计划仍在等待触发。")
                        self.events.put(("auth", "请重新登录"))
                        self.events.put(("renew_at", None))
                        return "login"
                if not self.connect_login():
                    self.stop.set()
                    return
                if submit and immediate_day is None:
                    trigger_day = day - timedelta(days=plan.offset)
                    due_today = datetime.combine(trigger_day, time.fromisoformat(plan.trigger), b.MYT)
                    if (b.now() - due_today).total_seconds() > b.GRACE:
                        self.report("重新登录时已超过触发时间 5 分钟，本次跳过。")
                        return
                return request(day, submit)
            except b.LoginError as exc:
                self.report(str(exc))
                self.events.put(("auth", "登录未完成，可重新连接"))
                self.stop.set()
            finally:
                self.report("本次操作已停止。" if self.stop.is_set() else "本次操作结束。")
                self.run_id = None

        try:
            if watch:
                if self.vault.path.exists() or self.connect_login():
                    b.observe(self.stop, self.probe, self.report)
            elif immediate_day is not None:
                action(immediate_day, True)
            elif live:
                if not self.vault.path.exists() and not self.connect_login():
                    return
                b.schedule(plan, self.stop, action, self.report, first_run=due, prepare=prepare,
                           discard=close_prepared)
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
            close_prepared()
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

    def update_preview(self, current):
        if self.active_batch is not None:
            batch = self.active_batch
            due = batch.plans[0].next_run(current)
            self.preview.set(
                f"并行预约   ·   下次触发 {due:%m-%d  %H:%M:%S}（UTC+8）"
                f"   ·   {len(batch.plans)} 条任务   ·   并发上限 {batch.parallel}"
            )
            return
        try:
            plan = self.active or self.plan()
            if self.immediate_day is not None:
                self.preview.set(f"立即预约    →    {plan.describe(self.immediate_day)}")
            else:
                due = plan.next_run(current)
                label = "下次触发" if self.running else "计划预览"
                self.preview.set(
                    f"{label}   {due:%m-%d  %H:%M:%S}    →    {plan.describe(plan.target(due))}"
                )
        except (ValueError, KeyError, b.BookingError):
            self.preview.set("请检查房间、触发时间和预约时段。")

    def poll(self):
        current = b.now()
        self.clock.set(f"UTC+8   {current:%m-%d  %H:%M:%S}")
        self.update_preview(current)
        lines = []
        while not self.events.empty():
            kind, text = self.events.get_nowait()
            if kind in ("log", "detail"):
                lines.append(text + "\n")
                if kind == "log":
                    self.append(text)
            elif kind == "auth":
                self.auth.set(text)
            elif kind == "renew_at":
                self.renew_at = text
                self.renew_retried = False
            elif kind == "renew_retry":
                delay = b.RENEW_INTERVAL if self.renew_retried else b.RENEW_RETRY
                self.renew_at = b.now() + delay
                self.renew_retried = not self.renew_retried
                self.report(f"下次续期检查 {self.renew_at:%m-%d %H:%M}（UTC+8）。")
            elif kind == "done":
                b.run_state_reset("idle", (), None, 1)
                stopped = self.stop.is_set()
                self.busy = self.running = False
                self.active = None
                self.immediate_day = None
                if self.active_batch is not None:
                    self.active_batch = None
                    for widget in self.single_fields:
                        widget.grid()
                    self.update_preview(current)
                self.state.set("未启动")
                self.cancel.configure(state="disabled")
                for widget, state in self.inputs:
                    widget.configure(state=state)
                if stopped:
                    if self.auth.get() == "请在 Edge 完成登录":
                        self.update_auth()
                    self.report("已停止。")
                if self.closing:
                    break
        if lines:
            try:
                with self.logfile.open("a", encoding="utf-8") as log:
                    log.writelines(lines)
            except OSError:
                self.append("日志写入失败。")
        if self.closing and not self.busy:
            self.root.destroy()
            return
        if self.refresh.get() and self.vault.path.exists() and self.renew_at is not None:
            batch_dialog_open = self.batch_window and self.batch_window.winfo_exists()
            if not self.busy and not batch_dialog_open and current >= self.renew_at:
                self.renew_at = current + b.RENEW_INTERVAL
                self.begin("自动续期中", self.renew_idle)
            status = "预约期间随计划续期" if self.running else f"下次续期 {self.renew_at:%m-%d %H:%M}"
            self.renew_status.set(status)
        else:
            self.renew_status.set("")
        self.after_id = self.root.after(250, self.poll)


if __name__ == "__main__":
    import ctypes

    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    if "--self-test" in sys.argv:
        import tempfile
        import websocket

        assert callable(websocket.create_connection)

        root.withdraw()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            saved = b.Plan(room="15", refresh=True)
            (folder / "plan.json").write_text(json.dumps(asdict(saved)), encoding="utf-8")
            app = SimpleGUI(root, folder)
            app.vault.save({b.SESSION: "offline-test"})
            assert app.vault.load()[b.SESSION] == "offline-test"
            assert app.plan() == b.Plan(refresh=True) and len(NAMES) == 43
            app.load()
            assert app.plan() == saved
            app.backup_rooms.set("同类其他房间")
            app.all_slots.set(True)
            assert app.plan().backup_rooms == b.SAME_TYPE
            assert app.plan().all_slots and len(app.plan().room_groups) == 2
            app.run_id = "abcdef12"
            app.report("示例查询 W243。")
            app.report("检查备选 W245。", detail=True)
            app.poll()
            records = app.logfile.read_text(encoding="utf-8")
            assert "[abcdef12] [明细] 检查备选 W245。" in records
            assert "检查备选 W245" not in app.log.get("1.0", "end")
            app.show_history()
            assert app.history_window.winfo_exists()
            from unittest.mock import patch

            app.open_batch()
            assert app.batch_window.title() == "并行预约"
            panel, = app.batch_window.winfo_children()
            task_list, = panel.grid_slaves(row=2)
            canvas, = task_list.grid_slaves(column=0)
            add_task, = (
                widget for widget in panel.grid_slaves(row=4)[0].winfo_children()
                if isinstance(widget, ttk.Button)
            )
            for _ in range(16):
                add_task.invoke()
            root.update_idletasks()
            first, last = canvas.yview()
            assert first > 0 and last == 1
            canvas.yview_moveto(0)
            assert canvas.yview()[1] < 1
            startbar, = panel.grid_slaves(row=3)
            assert int(task_list.grid_info()["row"]) < int(startbar.grid_info()["row"])
            assert startbar.master is panel
            app.batch_trigger.set("06:30")
            assert app.trigger.get() == saved.trigger
            assert app.batch_trigger.get() == "06:30"
            app.batch_window.destroy()

            planned = b.Plan(trigger="06:30:00")
            batch = b.DirectBatch((planned,), 1)
            with patch("threading.Thread"):
                app.begin("并行定时预约", app.batch_worker, batch, planned.next_run(b.now()),
                          live=True, plan=planned, batch=batch)
            assert "并行预约" in app.preview.get() and "06:30:00" in app.preview.get()
            assert all(not widget.grid_info() for widget in app.single_fields)
            app.events.put(("done", None))
            app.poll()
            assert app.active_batch is None and "计划预览" in app.preview.get()
            assert all(widget.grid_info() for widget in app.single_fields)

            app.renew_at = b.now() - timedelta(seconds=1)
            with patch.object(app, "begin") as start:
                app.poll()
                start.assert_called_once_with("自动续期中", app.renew_idle)
            with patch.object(app, "probe", return_value="学校已下发会话 Cookie。") as probe:
                app.renew_idle()
                probe.assert_called_once_with(b.now().date())
            app.poll()
            assert app.renew_at > b.now() + timedelta(minutes=29)
            with patch.object(app, "probe", side_effect=b.LoginError("会话已失效。")):
                app.renew_idle()
            app.poll()
            assert app.renew_at is None and app.auth.get() == "请重新登录"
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
