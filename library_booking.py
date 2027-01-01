"""XMUM daily booking engine. The only write request is Portal.submit()."""

from __future__ import annotations

import ctypes as ct
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import select
import socket
import sqlite3
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from itertools import product
from pathlib import Path
from threading import Event, Thread
from time import monotonic, perf_counter, perf_counter_ns
from urllib.parse import urlencode

HOST = "eservices.xmu.edu.my"
BASE = "https://" + HOST
PAGE = "/space-booking/library-space-booking"
BOOK = "/space-booking/book-library-room"
HISTORY = BASE + "/space-booking/library-space-history"
SESSION = "xiamen_university_malaysia_e_services_portal_session"
KEYS = (SESSION, "XSRF-TOKEN", "device_token")
MYT = timezone(timedelta(hours=8), "MYT")
ROOMS = json.loads(Path(__file__).with_name("rooms.json").read_text(encoding="utf-8"))
ROOM_TYPES = {
    "silent": ("静音自习室", r"N[0-9]+"),
    "study": ("学习室", r"S[0-9]+"),
    "group": ("小组讨论室", r"[EW][0-9]+"),
    "success": ("Student Success Room", r"Student Success Room [0-9]+"),
}
ROOM_PRIORITY = ("success", "group", "silent", "study")
ALL_ROOMS = "all"
SAME_TYPE = "same_type"
ROOMS_FIRST = "room_first"
SLOTS_FIRST = "slot_first"
ROOMS_BY_TYPE = {
    kind: tuple(room for room, name in ROOMS.items() if re.fullmatch(pattern, name))
    for kind, (_, pattern) in ROOM_TYPES.items()
}
SLOTS = tuple(f"{h:02}:00-{h+2:02}:00" for h in range(9, 21, 2))
GRACE = 300
WARMUP_SECONDS = 120
FINAL_WARMUP_SECONDS = 5
TRIGGER_SPIN_SECONDS = 0.1
MAX_PARALLEL_BOOKINGS = 5
PAGE_TIMEOUT = 85
SUBMIT_TIMEOUT = 75
MAX_RESPONSE = 4_000_000
# 兜底（并行全部失败后换房换时段串行重试）的防护：
# 单个任务最多尝试的目标数、最长耗时，避免串行队列长到错过学校开放窗口
CASCADE_MAX_TARGETS = 12
CASCADE_BUDGET_SECONDS = 20 * 60
RENEW_INTERVAL = timedelta(minutes=30)
RENEW_RETRY = timedelta(minutes=3)


class BookingError(Exception):
    """Safe, user-facing error. Do not include raw HTTP data or credentials."""


class LoginError(BookingError):
    pass


class RequestStopped(BookingError):
    pass


class SubmissionWindowClosed(BookingError):
    pass


def now():
    return datetime.now(MYT)


def wait_for_trigger(due, stop, clock, counter):
    """Use a monotonic deadline for the final fraction of a second."""
    while not stop.is_set():
        left = (due - clock()).total_seconds()
        if left <= 0:
            return True
        if left > TRIGGER_SPIN_SECONDS:
            stop.wait(min(left - TRIGGER_SPIN_SECONDS, 10))
            continue
        deadline = counter() + round(left * 1_000_000_000)
        while counter() < deadline:
            if stop.is_set():
                return False
        # Check wall time again in case Windows moved the clock backwards.
    return False


def clock_offset_range(headers, received, elapsed):
    """Estimate the HTTP clock offset, allowing for Date rounding and network delay."""
    if not 0 <= elapsed <= 1 or headers.get("Age", "0").strip() != "0":
        return None
    try:
        server = parsedate_to_datetime(headers["Date"])
        low = (server - received).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return low, low + 1 + elapsed


class TriggerGate:
    def __init__(self):
        self.ready = Event()
        self.fired = False

    def fire(self):
        self.fired = True
        self.ready.set()

    def cancel(self):
        self.ready.set()


class ScheduledDispatch:
    """Start workers before the trigger and release the prepared requests together."""

    def __init__(self, send, inputs, parallel=1):
        self.gate = TriggerGate()
        self.pool = ThreadPoolExecutor(max_workers=parallel)
        try:
            self.jobs = tuple(self.pool.submit(send, item, self.gate) for item in inputs)
        except BaseException:
            self.close()
            raise

    def fire(self):
        self.gate.fire()
        return tuple(job.result() for job in self.jobs)

    def close(self):
        self.gate.cancel()
        self.pool.shutdown()


@dataclass(frozen=True)
class Selection:
    room: str
    slot: str

    def describe(self, day):
        return f"{day}  ·  {ROOMS[self.room]}  ·  {self.slot}"


@dataclass(frozen=True)
class Plan:
    room: str = "14"
    slot: str = "17:00-19:00"
    trigger: str = "00:00:00"
    offset: int = 2
    refresh: bool = False
    backup_slot: str = ""
    all_slots: bool = False
    search_order: str = ROOMS_FIRST
    backup_rooms: str = ""
    direct_submit: bool = True
    cascade: bool = False

    def __post_init__(self):
        if (
            self.room not in ROOMS and self.room not in ROOM_TYPES and self.room != ALL_ROOMS
        ) or self.slot not in SLOTS:
            raise BookingError("请选择有效的房间和学校提供的时段。")
        if self.backup_slot != "" and (
            self.backup_slot not in SLOTS or self.backup_slot == self.slot
        ):
            raise BookingError("备选时段须与首选时段不同，也可以选择不设备选。")
        if type(self.offset) is not int or self.offset not in (0, 1, 2):
            raise BookingError("可预约范围为今天、明天或后天。")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d", self.trigger):
            raise BookingError("触发时间请按 24 小时制填写，如 00:00:00。")
        if type(self.all_slots) is not bool:
            raise BookingError("遍历其他时段的设置无效。")
        if self.search_order not in (ROOMS_FIRST, SLOTS_FIRST):
            raise BookingError("请选择房间优先或时段优先。")
        if self.backup_rooms not in ("", SAME_TYPE, ALL_ROOMS):
            raise BookingError("备选房间范围无效。")
        if self.offset == 0 and all(self.trigger >= slot[:5] + ":00" for slot in self.slots):
            raise BookingError("预约当天时，至少要有一个时段在触发时间之后开始。")
        if type(self.refresh) is not bool:
            raise BookingError("登录检查设置无效。")
        if type(self.direct_submit) is not bool:
            raise BookingError("快速提交设置无效。")
        if type(self.cascade) is not bool:
            raise BookingError("并行失败后备选的设置无效。")

    @property
    def direct_booking(self):
        return self.direct_submit and self.room in ROOMS

    def next_run(self, when):
        local = when.astimezone(MYT)
        run = datetime.fromisoformat(f"{local.date()}T{self.trigger}").replace(tzinfo=MYT)
        return run if run >= local else run + timedelta(days=1)

    def target(self, run: datetime) -> date:
        return run.astimezone(MYT).date() + timedelta(days=self.offset)

    def describe(self, day):
        if self.room == ALL_ROOMS:
            priority = "时段优先" if self.search_order == SLOTS_FIRST else "房间优先"
            room = f"所有房间（{priority}）"
        elif self.room in ROOMS:
            room = ROOMS[self.room]
        else:
            room = ROOM_TYPES[self.room][0] + "（任一间）"
        if self.room != ALL_ROOMS:
            if self.backup_rooms == ALL_ROOMS:
                room += " → 所有其他房间"
            elif self.room in ROOMS and self.backup_rooms == SAME_TYPE:
                room += " → 同类其他房间"
        slots = " → ".join(self.preferred_slots)
        if self.all_slots:
            slots += " → 其余时段"
        text = f"{day}  ·  {room}  ·  {slots}"
        if self.cascade and len(self.cascade_groups) > 1:
            text += "  ·  失败后备选兜底"
        return text

    @property
    def preferred_slots(self):
        return (self.slot, self.backup_slot) if self.backup_slot else (self.slot,)

    @property
    def slots(self):
        preferred = self.preferred_slots
        if self.all_slots:
            return preferred + tuple(slot for slot in SLOTS if slot not in preferred)
        return preferred

    @property
    def room_groups(self):
        if self.room == ALL_ROOMS:
            return tuple(ROOMS_BY_TYPE[kind] for kind in ROOM_PRIORITY)
        primary = (self.room,) if self.room in ROOMS else ROOMS_BY_TYPE[self.room]
        if not self.backup_rooms:
            return (primary,)
        groups = (ROOMS_BY_TYPE[kind] for kind in ROOM_PRIORITY)
        if self.backup_rooms == SAME_TYPE:
            groups = (rooms for rooms in groups if self.room in rooms)
        others = tuple(tuple(room for room in rooms if room not in primary) for rooms in groups)
        return (primary, *(rooms for rooms in others if rooms))

    def eligible_slots(self, after):
        return tuple(slot for slot in self.slots if slot[:5] > after)

    @property
    def fallback_slots(self):
        """主任务全部失败后，兜底提交要遍历的时段。

        与单次预约一致：先首选/备选时段，开启“遍历其余时段”后再排其余时段。
        """
        return self.slots

    @property
    def cascade_groups(self):
        """兜底阶段要遍历的房间组：主任务房间打头，其后接备选房间范围。

        主任务是指定房间且未设备选房间范围时，只剩它自己（无房可换）。
        """
        groups = self.room_groups
        if len(groups) > 1:
            return groups
        primary = groups[0]
        if not self.backup_rooms:
            return (primary,)
        pools = (ROOMS_BY_TYPE[kind] for kind in ROOM_PRIORITY)
        if self.backup_rooms == SAME_TYPE:
            pools = (rooms for rooms in pools if self.room in rooms)
        others = tuple(tuple(r for r in rooms if r not in primary) for rooms in pools)
        return (primary, *(rooms for rooms in others if rooms))

    def cascade_targets(self, after="", limit=0):
        """按“搜索顺序 + 时段顺序”展开兜底目标，已开始的时段自动跳过。

        同一房间只会出现一次（跨时段去重），共用一个并发名额；
        limit>0 时截断，避免串行队列过长错过开放窗口。
        """
        groups = self.cascade_groups
        slots = tuple(s for s in self.fallback_slots if not after or s[:5] > after)
        seen = set()
        count = 0
        if self.search_order == SLOTS_FIRST:
            # 时段在外、房间组在内：每个时段按“主房间组 → 其他组”各取一间未试房间
            for slot in slots:
                for rooms in groups:
                    for room in rooms:
                        if room in seen:
                            continue
                        seen.add(room)
                        yield room, slot
                        count += 1
                        if limit and count >= limit:
                            return
                        break
        else:
            for rooms, slot in product(groups, slots):
                for room in rooms:
                    if room in seen:
                        continue
                    seen.add(room)
                    yield room, slot
                    count += 1
                    if limit and count >= limit:
                        return


def parse_cookie(raw):
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    if "\n" in raw or "\r" in raw:
        raise LoginError("只需复制请求头中 Cookie 一行的值。")
    result = {}
    for part in raw.split(";"):
        key, _, value = part.strip().partition("=")
        if key in KEYS and re.fullmatch(r"[\x21-\x7e]{1,8192}", value):
            result[key] = value
    if not result.get(SESSION):
        raise LoginError("未找到学校登录会话。请重新登录，再复制预约页面请求的 Cookie。")
    return result


def dpapi(data, decrypt=False):
    """Use current user's Windows DPAPI without a machine-wide key."""

    class Blob(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("ptr", ct.c_void_p)]

    buf = ct.create_string_buffer(data)
    src, dst = Blob(len(data), ct.addressof(buf)), Blob()
    fn = ct.windll.crypt32.CryptUnprotectData if decrypt else ct.windll.crypt32.CryptProtectData
    if not fn(ct.byref(src), None, None, None, None, 1, ct.byref(dst)):
        raise LoginError("Windows 无法读写登录信息。请在当前账户下重新导入 Cookie。")
    try:
        return ct.string_at(dst.ptr, dst.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(dst.ptr))


def atomic(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


PARALLEL_PROFILES_FILE = "parallel_profiles.json"


def load_parallel_profiles(folder, legacy_file="parallel.json"):
    """命名并行方案：{名称: {rows, parallel}}。

    纯显式存储：命名方案只来自 parallel_profiles.json。
    旧 parallel.json 不再被自动注入为“上次使用”（legacy_file 参数仅为兼容签名保留）。
    """
    folder = Path(folder)
    profiles = {}
    try:
        data = json.loads((folder / PARALLEL_PROFILES_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            profiles = {str(k): v for k, v in data.items()
                        if isinstance(v, dict) and isinstance(v.get("rows"), list)}
    except (OSError, ValueError):
        pass
    return profiles


def _write_profiles(folder, profiles):
    path = Path(folder) / PARALLEL_PROFILES_FILE
    if profiles:
        atomic(path, json.dumps(profiles, ensure_ascii=False, indent=2).encode("utf-8"))
    else:
        path.unlink(missing_ok=True)


def save_parallel_profile(folder, name, rows, parallel, legacy_file="parallel.json"):
    profiles = load_parallel_profiles(folder, legacy_file)
    profiles[name] = {"rows": rows, "parallel": parallel}
    _write_profiles(folder, profiles)
    return profiles


def delete_parallel_profile(folder, name, legacy_file="parallel.json"):
    profiles = load_parallel_profiles(folder, legacy_file)
    profiles.pop(name, None)
    _write_profiles(folder, profiles)
    return profiles


# --- 配置的显式 CSV 存储（可用 Excel / 记事本直接查看编辑）---
# 列: profile, parallel, date, room, slot, cascade
# 每个任务一行；同一方案的多行重复 profile 与 parallel，导入时按 profile 分组。
PROFILES_CSV_NAME = "parallel_profiles.csv"
CSV_COLUMNS = ["profile", "parallel", "date", "room", "slot", "cascade"]


def export_profiles_csv(folder, profiles, filename=PROFILES_CSV_NAME):
    """把命名方案写成显式 CSV，返回写入的绝对路径。"""
    import csv
    folder = Path(folder)
    path = folder / filename
    buf = __import__("io").StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for name, cfg in profiles.items():
        if not isinstance(cfg, dict):
            continue
        rows = cfg.get("rows") or []
        parallel = cfg.get("parallel") if isinstance(cfg.get("parallel"), int) else ""
        if not rows:
            writer.writerow([name, parallel, "", "", "", ""])
        for r in rows:
            if not isinstance(r, dict):
                continue
            writer.writerow([
                name, parallel,
                r.get("offset", ""), r.get("room", ""),
                r.get("slot", ""),
                1 if r.get("cascade", True) else 0,
            ])
    atomic(path, buf.getvalue().encode("utf-8-sig"))  # BOM 便于 Excel 正确识别中文
    return str(path)


def import_profiles_csv(folder, filename=PROFILES_CSV_NAME, merge=True):
    """从 CSV 读回命名方案。merge=True 时与现有方案合并（同名覆盖），
    返回 (profiles, 读入的方案名列表)。"""
    import csv
    folder = Path(folder)
    path = folder / filename
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(__import__("io").StringIO(text))
    grouped = {}
    order = []
    for row in reader:
        if not row:
            continue
        name = (row.get("profile") or "").strip()
        if not name:
            continue
        offset_raw = (row.get("date") or "").strip()
        room = (row.get("room") or "").strip()
        slot = (row.get("slot") or "").strip()
        cascade_raw = (row.get("cascade") or "").strip()
        # date 列兼容数字 offset 或“今天/明天/后天”文案
        if offset_raw.isdigit():
            offset = int(offset_raw)
        else:
            offset = {"今天": 0, "明天": 1, "后天": 2}.get(offset_raw, 0)
        cascade = cascade_raw not in ("0", "false", "False", "")
        if name not in grouped:
            grouped[name] = {"rows": [], "parallel": None}
            order.append(name)
        if room and slot:  # 空任务行（只有方案名）不入库
            grouped[name]["rows"].append(
                {"offset": offset, "room": room, "slot": slot, "cascade": cascade})
        p_raw = (row.get("parallel") or "").strip()
        if p_raw.isdigit() and grouped[name]["parallel"] is None:
            grouped[name]["parallel"] = int(p_raw)
    profiles = load_parallel_profiles(folder) if merge else {}
    for name in order:
        if grouped[name]["rows"]:
            cfg = {"rows": grouped[name]["rows"]}
            if isinstance(grouped[name]["parallel"], int):
                cfg["parallel"] = grouped[name]["parallel"]
            profiles[name] = cfg
    _write_profiles(folder, profiles)
    return profiles, order


class SessionFile:
    def __init__(self, folder):
        self.path = folder / "login.dat"

    def save(self, cookies):
        raw = "; ".join(f"{k}={v}" for k, v in cookies.items() if k in KEYS)
        parse_cookie(raw)
        atomic(self.path, dpapi(raw.encode("ascii")))

    def load(self):
        if not self.path.exists():
            raise LoginError("本机尚未保存学校登录会话。")
        return parse_cookie(dpapi(self.path.read_bytes(), True).decode("ascii"))


class Page(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.csrf = self.user = ""
        self.buttons = {}
        self.login_form = False
        self.feed(body)
        self.close()
        if self.login_form:
            raise LoginError("学校返回了登录页，需要重新登录。")
        if not self.user or not self.csrf:
            raise LoginError("未识别已登录的预约页。请检查登录状态或页面是否改版。")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and a.get("id") == "login-form":
            self.login_form = True
        elif tag == "meta" and a.get("name") == "csrf-token":
            self.csrf = a.get("content") or ""
        elif tag == "input" and a.get("id") == "booking_date":
            self.user = a.get("data-userid") or ""
        elif tag == "button" and "data-booking-room-id" in a:
            key = tuple(
                a.get("data-booking-" + k) for k in ("room-id", "date", "start-time", "end-time")
            )
            css = (a.get("class") or "").split()
            enabled = (
                "booking-btn" in css
                and "disabled" not in a
                and "disabled" not in css
                and a.get("aria-disabled") != "true"
                and "btn-secondary" not in css
            )
            self.buttons.setdefault(key, []).append((a.get("data-booking-room-name"), enabled))

    def available(self, plan, day):
        key = (plan.room, str(day), *plan.slot.split("-"))
        matches = self.buttons.get(key, [])
        if not matches:
            raise BookingError("网页没有返回对应日期、房间和时段，未提交。")
        return self._enabled(plan.room, matches)

    @staticmethod
    def _enabled(room, matches):
        if any(name != ROOMS[room] for name, _ in matches):
            raise BookingError("网页房间名称和编号不一致，未提交。")
        return all(enabled for _, enabled in matches)

    def choose(self, plan, day, after="", report=None):
        groups = plan.room_groups
        fixed = groups == ((plan.room,),) and plan.room in ROOMS and len(plan.slots) == 1
        date_key = str(day)
        key = (plan.room, date_key, *plan.slot.split("-"))
        if fixed and plan.slot[:5] > after and key not in self.buttons:
            if report:
                report(f"检查 {ROOMS[plan.room]} · {plan.slot} · 页面没有此档。", detail=True)
            raise BookingError("网页没有返回对应日期、房间和时段，未提交。")
        if self.buttons and not any(key[1] == date_key for key in self.buttons):
            raise BookingError("网页没有返回目标日期，未提交。")
        slots = plan.eligible_slots(after)
        if plan.search_order == SLOTS_FIRST:
            candidates = ((rooms, slot) for slot, rooms in product(slots, groups))
        else:
            candidates = product(groups, slots)
        for index, (rooms, slot) in enumerate(candidates):
            if index and report:
                scope = ROOMS[rooms[0]] if len(rooms) == 1 else f"{len(rooms)} 间房"
                report(f"进入备选：{scope} · {slot}。", detail=True)
            start, end = slot.split("-")
            for room in rooms:
                matches = self.buttons.get((room, date_key, start, end))
                enabled = bool(matches) and self._enabled(room, matches)
                if report:
                    result = "可预约" if enabled else "不可预约" if matches else "页面没有此档"
                    report(f"检查 {ROOMS[room]} · {slot} · {result}。", detail=True)
                if enabled:
                    return Selection(room, slot)
        return None


def interpret(status, body):
    if status in (301, 302, 303, 307, 308, 401, 419):
        return "unknown", f"HTTP {status}，请核对 My Bookings 并重新登录。"
    if status in (403, 409, 422, 429):
        return "rejected", f"学校拒绝请求（HTTP {status}），请到网站查看限制。"
    uncertain = ("unknown", f"HTTP {status}，预约结果未确认。请查看 My Bookings。")
    if not 200 <= status < 300:
        return uncertain
    try:
        obj = json.loads(body)
    except ValueError:
        return uncertain
    if not isinstance(obj, dict):
        return uncertain
    states = [
        str(obj[k]).lower().strip() for k in ("icon", "status", "success", "code") if k in obj
    ]
    if (
        obj.get("errors")
        or obj.get("error")
        or any(
            v in ("error", "failed", "fail", "failure", "false", "warning", "denied", "0")
            or (v.isdecimal() and int(v) >= 400)
            for v in states
        )
    ):
        return "rejected", "学校返回失败或警告，请在预约网站核对当日记录和可用性。"
    if (
        obj.get("success") is True
        or str(obj.get("status")).lower() == "success"
        or str(obj.get("icon")).lower() == "success"
    ):
        return "success", "学校返回预约成功。"
    return uncertain


def apply_headers(cookies, headers, received):
    """Process only known cookies. Report lifetime, never cookie contents."""
    note = "本次未下发会话 Cookie，无法确认延期。"
    for line in headers.get_all("Set-Cookie", []):
        parsed = SimpleCookie()
        parsed.load(line)
        for key in KEYS:
            if key not in parsed:
                continue
            item = parsed[key]
            expires = None
            try:
                if item["max-age"]:
                    expires = received + timedelta(seconds=int(item["max-age"]))
                elif item["expires"]:
                    expires = parsedate_to_datetime(item["expires"]).astimezone(MYT)
            except (ValueError, TypeError, OverflowError):
                pass
            if not item.value or (expires is not None and expires <= received):
                cookies.pop(key, None)
                if key == SESSION:
                    raise LoginError("学校已清除会话，请重新登录。")
                continue
            cookies[key] = item.value
            if key == SESSION:
                note = "学校已下发会话 Cookie，" + (
                    f"预计到期 {expires.astimezone(MYT):%m-%d %H:%M:%S}（UTC+8）。"
                    if expires
                    else "未标明有效期。"
                )
    return note


def observe(stop, probe, report, clock=now):
    """Read-only, no booking method. Check beyond the observed one-hour lifetime."""
    start = clock()
    report("开始 65 分钟只读验证。请保持联网，不会提交预约。")
    for minutes in (0, 30, 55, 65):
        when = start + timedelta(minutes=minutes)
        while not stop.is_set():
            left = (when - clock()).total_seconds()
            if left <= 0:
                break
            stop.wait(min(10, left))
        if stop.is_set():
            return
        if clock() - when > timedelta(minutes=3):
            raise BookingError("错过检查时间，本次验证未完成。")
        note = probe(clock().date())
        if stop.is_set():
            return
        report(f"第 {minutes} 分钟登录有效。{note}")
    report("验证通过：65 分钟后仍可访问预约页。验证已结束，未启动每日预约。")


class Portal:
    def __init__(self, vault, cookies=None, stop=None, report=None, save_session=True, context=None):
        self.vault = vault
        self.cookies = vault.load() if cookies is None else cookies.copy()
        self.stop = stop
        self.report = report
        self.save_session = save_session
        self.note = ""
        self.session_updated_at = None
        self.context = context if context is not None else ssl.create_default_context()
        self.conn = self.new_connection()
        self.preconnected = False
        self.clock_offset = None

    def new_connection(self):
        return http.client.HTTPSConnection(HOST, timeout=12, context=self.context)

    def close(self):
        if self.conn is not None:
            self.conn.close()

    def transfer(self, operation, timeout, on_sent=None, gate=None):
        """Bound the whole network wait, including DNS. Only this caller may save state."""
        if self.stop is not None and self.stop.is_set():
            raise RequestStopped()
        if gate is not None and gate.ready.is_set() and not gate.fired:
            raise RequestStopped()
        if self.conn is None:
            self.conn = self.new_connection()
        conn = self.conn
        done, cancelled, sending = Event(), Event(), Event()
        result = []
        sockets = []

        def run():
            try:
                started = perf_counter()
                if conn.sock is None:
                    conn.connect()
                sockets.append(conn.sock)
                connect_time = perf_counter() - started
                if gate is not None:
                    while not gate.ready.wait(0.05):
                        if cancelled.is_set():
                            raise RequestStopped()
                    if not gate.fired:
                        raise RequestStopped()
                if cancelled.is_set() or (self.stop is not None and self.stop.is_set()):
                    raise RequestStopped()
                value = operation(conn, connect_time, sending)
                result.append((value, None))
            except Exception as exc:
                result.append((None, exc))
            finally:
                done.set()
                if cancelled.is_set():
                    conn.close()

        deadline = monotonic() + timeout if gate is None or gate.fired else None
        Thread(target=run, daemon=True).start()
        while True:
            if on_sent and sending.is_set():
                on_sent()
                on_sent = None
            if done.is_set():
                value, error = result[0]
                if error is not None:
                    raise error
                return value
            stopped = ((self.stop is not None and self.stop.is_set())
                       or (gate is not None and gate.ready.is_set() and not gate.fired))
            if deadline is None and gate.fired:
                deadline = monotonic() + timeout
            remaining = deadline - monotonic() if deadline is not None else 0.05
            if stopped or remaining <= 0:
                cancelled.set()
                self.conn = None
                # getresponse() can detach the socket from conn, so keep its original reference.
                if sockets:
                    try:
                        sockets[0].shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                if done.is_set():
                    conn.close()
                if stopped:
                    raise RequestStopped()
                raise TimeoutError(f"request exceeded {timeout:g}s")
            done.wait(min(remaining, 0.05))

    def warm_up(self, timeout, *, check_idle=False):
        if check_idle and self.conn is not None and self.conn.sock is not None:
            readable, _, failed = select.select([self.conn.sock], [], [self.conn.sock], 0)
            if readable or failed:
                self.close()
        self.transfer(lambda conn, elapsed, sending: None, timeout)
        sock = self.conn.sock
        if isinstance(sock, socket.socket):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                    sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15_000, 3_000))
                elif hasattr(socket, "TCP_KEEPIDLE"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
            except OSError:
                pass
        self.preconnected = True

    def request(self, method, path, data=None, referer=None, timeout=PAGE_TIMEOUT, due=None):
        send = self.prepare_request(method, path, data, referer, timeout, due)
        return send()

    def prepare_request(self, method, path, data=None, referer=None, timeout=PAGE_TIMEOUT,
                        due=None, expires=None):
        headers = {
            "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items()),
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) XMUMSuperFastBook/3.8",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Encoding": "gzip",
            "Cache-Control": "no-cache",
        }
        body = None
        if data is not None:
            headers.update(
                {
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Origin": BASE,
                    "Referer": BASE + referer,
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "*/*",
                }
            )
            body = urlencode(data).encode("ascii")
        return lambda gate=None: self.exchange(method, path, headers, body, timeout, due, expires, gate)

    def exchange(self, method, path, headers, body, timeout, due, expires, gate):
        sent_at = None

        def round_trip(conn, connect_time, sending):
            nonlocal sent_at
            if expires is not None and not due <= now() < expires:
                raise SubmissionWindowClosed()
            started = perf_counter()
            conn.request(method, path, body=body, headers=headers)
            sent_at = now()
            sending.set()
            resp = conn.getresponse()
            headers_at = perf_counter()
            received_at = now()
            # Only successful responses can contain useful page or result data.
            raw = b""
            if 200 <= resp.status < 300:
                raw = resp.read(MAX_RESPONSE + 1)
            else:
                resp.close()
                conn.close()
            return (resp.status, resp.headers, raw, connect_time,
                    headers_at - started, perf_counter() - headers_at, received_at)

        on_sent = None
        if method == "POST" and self.report:
            def on_sent():
                stamp = sent_at.strftime("%H:%M:%S.%f")[:-3]
                delay = f"，相对触发点 {(sent_at - due).total_seconds() * 1000:+.1f} 毫秒" if due else ""
                self.report(f"预约请求已发出（本机 {stamp}{delay}），正在等学校确认。")
        warmed = self.preconnected and method == "GET"
        self.preconnected = False
        started = monotonic()
        deadline = started + timeout
        try:
            response = self.transfer(round_trip, timeout, on_sent, gate)
        except (http.client.RemoteDisconnected, ConnectionError, ssl.SSLEOFError):
            remaining = deadline - monotonic()
            if not warmed or remaining <= 0:
                if method == "POST":
                    self.close()
                raise
            if self.report:
                self.report("预连接已断开，重新建立连接并查询。")
            self.close()
            self.conn = self.new_connection()
            response = self.transfer(round_trip, remaining)
        status, response_headers, raw, connect, headers_time, body_time, received = response
        if self.report:
            label = "查询空位" if method == "GET" else "提交响应"
            self.report(
                f"{label} {connect + headers_time + body_time:.3f} 秒，HTTP {status}"
                f"（建连 {connect:.3f}，等待响应头 {headers_time:.3f}，接收正文 {body_time:.3f}）。"
            )
        if method == "GET":
            self.clock_offset = clock_offset_range(response_headers, received, headers_time)
        if len(raw) > MAX_RESPONSE:
            raise BookingError("响应过大，无法确认结果。")
        if response_headers.get("Content-Encoding", "").strip().lower() == "gzip" and raw:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as source:
                raw = source.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise BookingError("解压后的响应过大，无法确认结果。")
        self.note = apply_headers(self.cookies, response_headers, received)
        self.session_updated_at = received if self.note.startswith("学校已下发会话 Cookie") else None
        return status, raw.decode("utf-8", errors="replace")

    def page(self, day, timeout=PAGE_TIMEOUT):
        self.referer = PAGE + "?bookingDate=" + str(day)
        status, body = self.request("GET", self.referer, timeout=timeout)
        if status in (301, 302, 303, 307, 308, 401, 419):
            raise LoginError(f"登录可能过期（HTTP {status}），需要重新登录。")
        if status != 200:
            raise BookingError(f"读取预约页失败（HTTP {status}），未提交。")
        page = Page(body)
        if self.stop is not None and self.stop.is_set():
            raise RequestStopped()
        self.vault.save(self.cookies)
        return page

    def submit(self, plan, day, page, *, due=None):
        return self.prepare_submit(plan, day, page, due=due)()

    def prepare_submit(self, plan, day, page, *, due=None, expires=None):
        start, end = plan.slot.split("-")
        data = {
            "_token": page.csrf,
            "bookingRoomId": plan.room,
            "bookingDate": str(day),
            "bookingStartTime": start,
            "bookingEndTime": end,
        }
        send = self.prepare_request("POST", BOOK, data, self.referer, SUBMIT_TIMEOUT, due, expires)

        def submit(gate=None):
            status, body = send(gate)
            outcome = interpret(status, body)
            if self.save_session:
                self.vault.save(self.cookies)
            return outcome

        return submit


def execute(portal, folder, plan, day, live=False, stopped=lambda: False, clock=now, wait=None,
            report=None):
    """Require an available button and commit a durable claim before the POST."""
    if stopped():
        return "skip", "任务已停止，未提交。"
    page = portal.page(day)
    if stopped():
        return "skip", "任务已停止，未提交。"
    # A midnight request may still render yesterday's date. Retry only this GET.
    if live and wait and page.buttons and not any(k[1] == str(day) for k in page.buttons):
        if report:
            report(f"学校页面尚未显示目标日 {day}，2 秒后重新读取。")
        if wait(2) or stopped():
            return "skip", "已停止，未提交。"
        page = portal.page(day)
        if stopped():
            return "skip", "任务已停止，未提交。"
    stamp = clock().astimezone(MYT)
    days_ahead = (day - stamp.date()).days
    after = stamp.strftime("%H:%M") if days_ahead == 0 else ""
    slots = plan.eligible_slots(after)
    if live and (not 0 <= days_ahead <= 2 or not slots):
        return "skip", "所选时段已开始或超出开放日期，未提交。"
    rooms = sum(map(len, plan.room_groups))
    room_label = ROOMS[plan.room] if rooms == 1 and plan.room in ROOMS else f"{rooms} 间房"
    times = "、".join(slots) or "无尚未开始的时段"
    if report:
        order = "时段优先" if plan.search_order == SLOTS_FIRST else "房间优先"
        report(f"开始筛选 {room_label} · {times} · {order}。")
        for slot in plan.slots:
            if slot not in slots:
                report(f"跳过已开始时段 {slot}。", detail=True)
        if len(plan.room_groups) > 1 and plan.room != ALL_ROOMS:
            report("已启用备选房间，按所选搜索顺序扩大范围。")
    selected = page.choose(plan, day, after, report=report)
    if not selected:
        scope = f"已按计划检查 {room_label}（{times}），学校页面未显示可预约空位。"
    elif report:
        primary = selected.room in plan.room_groups[0] and selected.slot == plan.slot
        label = "选中空位" if primary else "选中备选空位"
        report(f"{label} {selected.describe(day)}。")
    if not live:
        return "preview", "登录有效，" + (
            f"可预约 {selected.describe(day)}。" if selected else scope
        ) + "仅检查，未提交。"
    if not selected:
        return "unavailable", scope + "未提交。"
    return submit_once(portal, folder, selected, day, page, stopped, report, daily_once=True)


def execute_direct(portal, folder, plan, due, page, stopped, report=None, clock=now,
                   daily_once=False):
    """Submit one explicitly selected slot using an already authenticated session."""
    stamp = clock().astimezone(MYT)
    elapsed = (stamp - due).total_seconds()
    if not 0 <= elapsed <= GRACE or page is None or not plan.direct_booking:
        return "skip", "快速提交条件未满足，未发送预约请求。"
    day = plan.target(due)
    days_ahead = (day - stamp.date()).days
    if not 0 <= days_ahead <= 2 or (days_ahead == 0 and stamp.strftime("%H:%M") >= plan.slot[:5]):
        return "skip", "首选时段已开始或超出开放日期，未提交。"
    return submit_once(portal, folder, Selection(plan.room, plan.slot), day, page, stopped, report,
                       due, daily_once=daily_once)


def prepare_direct(portal, folder, plan, due, page, daily_once=False):
    """Build and reserve the primary POST before the release time."""
    if page is None or not plan.direct_booking:
        return None, ("skip", "快速提交条件未满足，未发送预约请求。")
    day = plan.target(due)
    selected = Selection(plan.room, plan.slot)
    expires = due + timedelta(seconds=GRACE)
    if plan.offset == 0:
        starts = datetime.fromisoformat(f"{day}T{selected.slot[:5]}").replace(tzinfo=MYT)
        if due >= starts:
            return None, ("skip", "首选时段已开始，未提交。")
        expires = min(expires, starts)
    send = portal.prepare_submit(selected, day, page, due=due, expires=expires)
    claim, result = claim_attempt(folder, selected, day, page, daily_once)
    if claim is None:
        return None, result
    return PreparedSubmission(claim, send, due, expires, portal.stop), None


# 视为“已订到”的结果：不必再兜底；其余（unavailable/failed/skip/unknown 等）继续换房换时段
SETTLED_STATES = frozenset({"success", "rejected", "duplicate"})


def run_cascade(portal, folder, plan, day, page, stopped, report, due=None, limit=0,
                budget=0):
    """主任务全部失败后，按备选房间 + 遍历时段的顺序依次兜底提交，直到订到为止。

    与单次预约失败后的行为一致：同样的备选房间范围、同样的遍历其余时段、
    同样的搜索顺序与防重复记录。串行执行，避免同一账号并发抢同一空位。
    返回 (最终状态, 说明, 已尝试的 [(房间, 时段, 状态), ...])。
    """
    tried = []
    if stopped():
        return "skip", "任务已停止，未兜底提交。", tried
    stamp = (due or now()).astimezone(MYT)
    after = stamp.strftime("%H:%M") if day == stamp.date() else ""
    targets = list(plan.cascade_targets(after))
    if not targets:
        return "skip", "兜底时段均已开始，无可用目标。", tried
    if limit and limit > 0:
        targets = targets[:limit]
    if report:
        report(f"主任务未订到，开始兜底：按{len(targets)}个目标依次尝试备选房间与时段。")
        if budget and len(targets) * SUBMIT_TIMEOUT > budget:
            report(f"提示：兜底为串行提交，{len(targets)}个目标最多约需"
                   f"{len(targets)*SUBMIT_TIMEOUT//60}分钟，可能超过学校开放窗口，"
                   f"建议在并行面板少开几条兜底任务。")
    deadline_at = (due or now()) + timedelta(seconds=budget) if budget and budget > 0 else None
    for room, slot in targets:
        if stopped():
            return "skip", "任务已停止，未继续兜底提交。", tried
        if deadline_at and now() > deadline_at:
            return "unavailable", f"兜底达到时间上限，已试 {len(tried)} 个目标，仍未订到。", tried
        state, message = submit_once(
            portal, folder, Selection(room, slot), day, page, stopped, report, due
        )
        tried.append((room, slot, state))
        if report:
            report(f"兜底 {ROOMS[room]} · {slot} → {state}。", detail=True)
        if state in SETTLED_STATES:
            return state, message, tried
    return "unavailable", f"兜底已试完 {len(tried)} 个房间时段组合，仍未订到。", tried


def submit_once(portal, folder, selected, day, page, stopped, report, due=None,
                daily_once=False):
    if stopped():
        return "skip", "任务已停止，未提交。"
    claim, result = claim_attempt(folder, selected, day, page, daily_once)
    if claim is None:
        return result
    if stopped():
        claim.release()
        return "skip", "任务已停止，未提交。"
    if due is None:
        send = lambda: portal.submit(selected, day, page)
    else:
        send = lambda: portal.submit(selected, day, page, due=due)
    return finish_attempt(claim, send, report)


@dataclass
class AttemptClaim:
    path: Path
    key: tuple
    selected: Selection
    day: date
    active: bool = True

    def release(self):
        if self.active:
            self.write(
                "DELETE FROM attempts WHERE account=? AND day=? AND room=? AND slot=? "
                "AND state='pending'", self.key,
            )

    def finish(self, state):
        self.write(
            "UPDATE attempts SET state=? WHERE account=? AND day=? AND room=? AND slot=?",
            (state, *self.key),
        )

    def write(self, sql, values):
        # Once a send is possible, an update error must leave the durable claim in place.
        self.active = False
        db = sqlite3.connect(self.path, timeout=1, isolation_level=None)
        try:
            db.execute(sql, values)
        finally:
            db.close()


@dataclass
class PreparedSubmission:
    claim: AttemptClaim
    send: Callable
    due: datetime
    expires: datetime
    stop: Event | None

    def run(self, gate, report):
        # Queued jobs may start after the window closes or after the user stops.
        if self.stop is not None and self.stop.is_set():
            self.claim.release()
            return "skip", "任务已停止，未提交。"
        if gate.fired and now() >= self.expires:
            self.claim.release()
            return "skip", "已超出本次直订的提交时间，未提交。"
        return finish_attempt(self.claim, lambda: self.send(gate), report, gate)


def claim_attempt(folder, selected, day, page, daily_once):
    account = hashlib.sha256(page.user.strip().lower().encode()).hexdigest()
    key = (account, str(day), selected.room, selected.slot)
    path = folder / "history.sqlite3"
    db = sqlite3.connect(path, timeout=1, isolation_level=None)
    try:
        # The daily guard and the insert must observe the same transaction.
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempts (account TEXT, day TEXT, room TEXT, slot TEXT, state TEXT, PRIMARY KEY(account, day, room, slot))"
        )
        _migrate_attempts_table(db)
        if daily_once:
            row = db.execute(
                "SELECT state FROM attempts WHERE account=? AND day=? LIMIT 1",
                (account, str(day)),
            ).fetchone()
            if row is not None:
                db.commit()
                return None, ("duplicate", "此账户当天已有提交记录，已防止重复预约。请查看 My Bookings。")
        try:
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?)",
                (*key, "pending"),
            )
        except sqlite3.IntegrityError:
            db.commit()
            return None, ("duplicate", "此账户当天该房间时段已有提交记录，已防止重复预约。请查看 My Bookings。")
        db.commit()
        return AttemptClaim(path, key, selected, day), None
    finally:
        db.close()


def finish_attempt(claim, send, report, gate=None):
    try:
        state, message = send()
    except SubmissionWindowClosed:
        claim.release()
        return "skip", "已超出本次直订的提交时间，未提交。"
    except RequestStopped:
        state, message = "unknown", "已停止等待学校确认，请查看 My Bookings 核实结果。"
    except TimeoutError:
        state, message = "unknown", "等待学校确认超时，请查看 My Bookings。"
    except Exception:
        state, message = "unknown", "提交后未能确认结果，已禁止自动重发，请查看 My Bookings。"
    if gate is not None and not gate.fired:
        claim.release()
        return "skip", "已取消尚未放行的预约，未提交。"
    claim.finish(state)
    if report:
        report("已保存本次提交状态。", detail=True)
    return state, f"{claim.selected.describe(claim.day)}。{message}"


def _migrate_attempts_table(db):
    """旧版本主键为 (account, day)，一天仅允许一条。重建为 (account, day, room, slot)
    以兼容同一日期并行提交多条任务，同时保留历史记录。"""
    pk_cols = [row for row in db.execute("PRAGMA table_info(attempts)") if row[5] > 0]
    if len(pk_cols) == 2:
        db.execute("ALTER TABLE attempts RENAME TO attempts_old")
        db.execute(
            "CREATE TABLE attempts (account TEXT, day TEXT, room TEXT, slot TEXT, state TEXT, "
            "PRIMARY KEY(account, day, room, slot))"
        )
        db.execute(
            "INSERT OR IGNORE INTO attempts SELECT account, day, room, slot, state FROM attempts_old"
        )
        db.execute("DROP TABLE attempts_old")


@dataclass(frozen=True)
class DirectBatch:
    plans: tuple[Plan, ...]
    parallel: int

    def __post_init__(self):
        if type(self.parallel) is not int or not 1 <= self.parallel <= MAX_PARALLEL_BOOKINGS:
            raise BookingError(f"并发上限须为 1 至 {MAX_PARALLEL_BOOKINGS}。")
        if not self.plans or not all(plan.direct_booking for plan in self.plans):
            raise BookingError("请至少选择一条任务，每条须指定具体房间和时段。")
        # 允许同一目标日期安排多条任务（不同房间/时段并行提交），
        # 仅禁止“日期+房间+时段”完全相同的重复任务。
        if len({(plan.offset, plan.room, plan.slot) for plan in self.plans}) != len(self.plans):
            raise BookingError("存在完全相同的预约任务（同一日期、房间、时段），请去重。")
        if len({plan.trigger for plan in self.plans}) != 1:
            raise BookingError("批量任务须使用同一触发时间。")

    def run(self, action, inputs):
        with ThreadPoolExecutor(max_workers=self.parallel) as pool:
            return tuple(pool.map(action, inputs))


def schedule(plan, stop, action, report, clock=now, first_run=None, prepare=None,
             counter=None, discard=None):
    """Daily wall-clock trigger, independent of computer timezone and DST."""
    due = first_run or plan.next_run(clock())
    refresh_at = clock()
    retried = False
    prepared = False
    renewal_paused = False
    lead = WARMUP_SECONDS
    if counter is None and clock is now:
        counter = perf_counter_ns
    while not stop.is_set():
        current = clock()
        left = (due - current).total_seconds()
        if left <= 0:
            if left >= -GRACE:
                if stop.is_set():
                    return
                if action(plan.target(due), True) == "authenticated":
                    renewal_paused = False
            else:
                if discard:
                    discard()
                report("已错过触发点超过 5 分钟，跳过本次。")
            due = plan.next_run(max(clock(), due + timedelta(seconds=1)))
            refresh_at = clock() + RENEW_INTERVAL
            retried = False
            prepared = False
            run_state_phase("waiting")
            continue
        if (plan.refresh and not renewal_paused and current >= refresh_at
                and left > PAGE_TIMEOUT + lead + 5):
            run_state_phase("checking")
            status = action(current.date(), False)
            run_state_phase("waiting")
            renewal_paused = status == "login"
            retry = status == "network" and not retried
            retried = retry
            if retry:
                report("网络暂时不可用，3 分钟后再只读检查一次。")
            refresh_at = clock() + (RENEW_RETRY if retry else RENEW_INTERVAL)
            continue
        if prepare and not prepared:
            if left <= lead:
                prepared = True
                if left > 1:
                    run_state_phase("preparing")
                    prepare(left - 0.5, due)
                continue
            left -= lead
            stop.wait(min(left, 10))
        elif counter is None:
            stop.wait(min(left, 10))
        elif left > TRIGGER_SPIN_SECONDS:
            stop.wait(min(left - TRIGGER_SPIN_SECONDS, 10))
        elif not wait_for_trigger(due, stop, clock, counter):
            return


# --------------------------------------------------------------------------
# 运行状态快照：供界面“预约状态”窗口统一查看（单条 / 并行通用），只读，不影响调度
# --------------------------------------------------------------------------
RUN_STATE = {"phase": "idle", "due": None, "updated": None, "tasks": []}
_state_lock = __import__("threading").Lock()


def _stamp(when=None):
    return (when or now()).strftime("%H:%M:%S")


def describe_run(plan, day):
    """一条计划的可读描述（跳過去重逻辑，纯展示）。"""
    try:
        return plan.describe(day)
    except Exception:
        return f"{plan.room} · {plan.slot}"


def run_state_reset(kind, plans, due, parallel=1):
    """启动调度时登记任务清单。kind: 'single' | 'batch' | 'idle'（idle 表示清空回到未启动）。"""
    with _state_lock:
        RUN_STATE["kind"] = kind
        RUN_STATE["phase"] = "idle" if kind == "idle" else "waiting"
        RUN_STATE["due"] = due
        RUN_STATE["updated"] = now()
        RUN_STATE["parallel"] = parallel
        RUN_STATE["tasks"] = [
            {"room": p.room, "slot": p.slot, "offset": p.offset,
             "label": describe_run(p, (due or now()).astimezone(MYT).date() + timedelta(days=p.offset)),
             "state": "waiting", "detail": "", "at": ""}
            for p in plans
        ]
    return RUN_STATE


def run_state_phase(phase):
    """已停用实时阶段更新：为避免在提交热路径上加任何开销（锁/时间戳），
    阶段不再逐次写入。仅保留 run_state_reset 在启动/调度时登记一次配置，
    供界面“预约配置”窗口只读查看。保留此函数以兼容调用点，直接返回。"""
    return RUN_STATE


def run_state_task(room, slot, state, detail="", day=None):
    """已停用实时逐任务状态更新：提交路径不做任何状态写入，保证请求发送最快。
    任务清单以 run_state_reset 登记的配置为准（state 恒为 waiting/已配置）。
    保留此函数以兼容调用点，直接返回。"""
    return RUN_STATE


def run_state_snapshot():
    with _state_lock:
        tasks = [dict(t) for t in (RUN_STATE.get("tasks") or [])]
        data = {"kind": RUN_STATE.get("kind", "idle"), "phase": RUN_STATE.get("phase", "idle"),
                "due": RUN_STATE.get("due"), "updated": RUN_STATE.get("updated"),
                "parallel": RUN_STATE.get("parallel", 1), "tasks": tasks}
    phase = data["phase"]
    if phase == "idle":
        data["phase_text"] = "未启动"
    elif phase == "waiting":
        data["phase_text"] = "等待触发"
    elif phase == "preparing":
        data["phase_text"] = "准备会话"
    elif phase == "submitting":
        data["phase_text"] = "提交中"
    elif phase == "checking":
        data["phase_text"] = "只读检查"
    else:
        data["phase_text"] = phase
    return data
