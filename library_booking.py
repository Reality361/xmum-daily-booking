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
import socket
import sqlite3
import ssl
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from pathlib import Path
from threading import Event, Thread
from time import monotonic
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
SLOTS = tuple(f"{h:02}:00-{h+2:02}:00" for h in range(9, 21, 2))
GRACE = 300
WARMUP_SECONDS = 5
PAGE_TIMEOUT = 85
SUBMIT_TIMEOUT = 75
MAX_RESPONSE = 4_000_000


class BookingError(Exception):
    """Safe, user-facing error. Do not include raw HTTP data or credentials."""


class LoginError(BookingError):
    pass


class RequestStopped(BookingError):
    pass


def now():
    return datetime.now(MYT)


@dataclass(frozen=True)
class Plan:
    room: str = "14"
    slot: str = "17:00-19:00"
    trigger: str = "00:00:00"
    offset: int = 2
    refresh: bool = False
    backup_slot: str = ""

    def __post_init__(self):
        if (self.room not in ROOMS and self.room not in ROOM_TYPES) or self.slot not in SLOTS:
            raise BookingError("请选择有效的房间和学校提供的时段。")
        if self.backup_slot != "" and (
            self.backup_slot not in SLOTS or self.backup_slot == self.slot
        ):
            raise BookingError("备选时段须与首选时段不同，也可以选择不设备选。")
        if type(self.offset) is not int or self.offset not in (0, 1, 2):
            raise BookingError("可预约范围为今天、明天或后天。")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d", self.trigger):
            raise BookingError("触发时间请按 24 小时制填写，如 00:00:00。")
        if self.offset == 0 and any(self.trigger >= slot[:5] + ":00" for slot in self.slots):
            raise BookingError("预约当天时，触发时间须早于所选时段的开始时间。")
        if type(self.refresh) is not bool:
            raise BookingError("登录检查设置无效。")

    def next_run(self, when):
        local = when.astimezone(MYT)
        run = datetime.fromisoformat(f"{local.date()}T{self.trigger}").replace(tzinfo=MYT)
        return run if run >= local else run + timedelta(days=1)

    def target(self, run: datetime) -> date:
        return run.astimezone(MYT).date() + timedelta(days=self.offset)

    def describe(self, day):
        room = ROOMS[self.room] if self.room in ROOMS else ROOM_TYPES[self.room][0] + "（任一间）"
        return f"{day}  ·  {room}  ·  {' → '.join(self.slots)}"

    @property
    def slots(self):
        return (self.slot, self.backup_slot) if self.backup_slot else (self.slot,)

    @property
    def room_ids(self):
        if self.room in ROOMS:
            return (self.room,)
        _, pattern = ROOM_TYPES[self.room]
        return tuple(room for room, name in ROOMS.items() if re.fullmatch(pattern, name))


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

    def choose(self, plan, day, after=""):
        if plan.room in ROOMS and not plan.backup_slot:
            return plan if plan.slot[:5] > after and self.available(plan, day) else None
        if self.buttons and not any(key[1] == str(day) for key in self.buttons):
            raise BookingError("网页没有返回目标日期，未提交。")
        room_ids = plan.room_ids
        for slot in plan.slots:
            start, end = slot.split("-")
            if start <= after:
                continue
            for room in room_ids:
                matches = self.buttons.get((room, str(day), start, end))
                if matches and self._enabled(room, matches):
                    return replace(plan, room=room, slot=slot, backup_slot="")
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
    def __init__(self, vault, cookies=None, stop=None, report=None):
        self.vault = vault
        self.cookies = vault.load() if cookies is None else cookies.copy()
        self.stop = stop
        self.report = report
        self.note = ""
        self.context = ssl.create_default_context()
        self.conn = self.new_connection()
        self.preconnected = False

    def new_connection(self):
        return http.client.HTTPSConnection(HOST, timeout=12, context=self.context)

    def close(self):
        if self.conn is not None:
            self.conn.close()

    def transfer(self, operation, timeout, on_sent=None):
        """Bound the whole network wait, including DNS. Only this caller may save state."""
        if self.stop is not None and self.stop.is_set():
            raise RequestStopped()
        conn = self.conn
        done, cancelled, sending = Event(), Event(), Event()
        result = []
        sockets = []

        def run():
            try:
                started = monotonic()
                if conn.sock is None:
                    conn.connect()
                sockets.append(conn.sock)
                if cancelled.is_set() or (self.stop is not None and self.stop.is_set()):
                    raise RequestStopped()
                value = operation(conn, monotonic() - started, sending)
                result.append((value, None))
            except Exception as exc:
                result.append((None, exc))
            finally:
                done.set()
                if cancelled.is_set():
                    conn.close()

        deadline = monotonic() + timeout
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
            stopped = self.stop is not None and self.stop.is_set()
            remaining = deadline - monotonic()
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

    def warm_up(self, timeout):
        self.transfer(lambda conn, elapsed, sending: None, timeout)
        self.preconnected = True

    def request(self, method, path, data=None, referer=None, timeout=PAGE_TIMEOUT):
        headers = {
            "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items()),
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) XMUMDailyBooking/3.2",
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
        def round_trip(conn, connect_time, sending):
            started = monotonic()
            conn.request(method, path, body=body, headers=headers)
            sending.set()
            resp = conn.getresponse()
            headers_at = monotonic()
            # Only successful responses can contain useful page or result data.
            raw = b""
            if 200 <= resp.status < 300:
                raw = resp.read(MAX_RESPONSE + 1)
            else:
                resp.close()
                conn.close()
            return (resp.status, resp.headers, raw, connect_time,
                    headers_at - started, monotonic() - headers_at)

        on_sent = None
        if method == "POST" and self.report:
            on_sent = lambda: self.report("预约请求已发出，正在等学校确认。")
        warmed = self.preconnected and method == "GET"
        self.preconnected = False
        started = monotonic()
        deadline = started + timeout
        try:
            response = self.transfer(round_trip, timeout, on_sent)
        except (http.client.RemoteDisconnected, ConnectionError):
            remaining = deadline - monotonic()
            if not warmed or remaining <= 0:
                raise
            self.close()
            self.conn = self.new_connection()
            response = self.transfer(round_trip, remaining)
        status, response_headers, raw, connect, headers_time, body_time = response
        if self.report:
            label = "查询空位" if method == "GET" else "提交响应"
            self.report(
                f"{label} {monotonic() - started:.2f} 秒"
                f"（建连 {connect:.2f}，等待响应头 {headers_time:.2f}，接收正文 {body_time:.2f}）。"
            )
        if len(raw) > MAX_RESPONSE:
            raise BookingError("响应过大，无法确认结果。")
        if response_headers.get("Content-Encoding", "").strip().lower() == "gzip" and raw:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as source:
                raw = source.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise BookingError("解压后的响应过大，无法确认结果。")
        self.note = apply_headers(self.cookies, response_headers, now())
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

    def submit(self, plan, day, page):
        start, end = plan.slot.split("-")
        data = {
            "_token": page.csrf,
            "bookingRoomId": plan.room,
            "bookingDate": str(day),
            "bookingStartTime": start,
            "bookingEndTime": end,
        }
        status, body = self.request("POST", BOOK, data, self.referer, timeout=SUBMIT_TIMEOUT)
        outcome = interpret(status, body)
        self.vault.save(self.cookies)
        return outcome


def execute(portal, folder, plan, day, live=False, stopped=lambda: False, clock=now, wait=None):
    """Require an available button and commit a durable claim before the POST."""
    if stopped():
        return "skip", "任务已停止，未提交。"
    page = portal.page(day)
    if stopped():
        return "skip", "任务已停止，未提交。"
    # A midnight request may still render yesterday's date. Retry only this GET.
    if live and wait and page.buttons and not any(k[1] == str(day) for k in page.buttons):
        if wait(2) or stopped():
            return "skip", "已停止，未提交。"
        page = portal.page(day)
        if stopped():
            return "skip", "任务已停止，未提交。"
    after = ""
    if live:
        stamp = clock().astimezone(MYT)
        days_ahead = (day - stamp.date()).days
        if days_ahead == 0:
            after = stamp.strftime("%H:%M")
        if not 0 <= days_ahead <= 2 or all(slot[:5] <= after for slot in plan.slots):
            return "skip", "所选时段已开始或超出开放日期，未提交。"
    selected = page.choose(plan, day, after)
    if not live:
        return "preview", "登录有效，" + (
            f"可预约 {selected.describe(day)}。" if selected else "所选方案无可用档。"
        ) + "仅检查，未提交。"
    if not selected:
        return "unavailable", "学校页面显示所选方案无可用档，已跳过。"
    if stopped():
        return "skip", "任务已停止，未提交。"
    key = (hashlib.sha256(page.user.strip().lower().encode()).hexdigest(), str(day))
    db = sqlite3.connect(folder / "history.sqlite3", timeout=1, isolation_level=None)
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempts (account TEXT, day TEXT, room TEXT, slot TEXT, state TEXT, PRIMARY KEY(account, day))"
        )
        try:
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?)",
                (*key, selected.room, selected.slot, "pending"),
            )
        except sqlite3.IntegrityError:
            return "duplicate", "此账户当天已有提交记录，已防止重复预约。请查看 My Bookings。"
        if stopped():
            db.execute("DELETE FROM attempts WHERE account=? AND day=?", key)
            return "skip", "任务已停止，未提交。"
        try:
            state, message = portal.submit(selected, day, page)
        except RequestStopped:
            state, message = "unknown", "已停止等待学校确认，请查看 My Bookings 核实结果。"
        except TimeoutError:
            state, message = (
                "unknown", "等待学校确认超时，请查看 My Bookings。"
            )
        except Exception:
            state, message = "unknown", "提交后未能确认结果，已禁止自动重发，请查看 My Bookings。"
        db.execute("UPDATE attempts SET state=? WHERE account=? AND day=?", (state, *key))
        return state, f"{selected.describe(day)}。{message}"
    finally:
        db.close()


def schedule(plan, stop, action, report, clock=now, first_run=None, prepare=None):
    """Daily wall-clock trigger, independent of computer timezone and DST."""
    due = first_run or plan.next_run(clock())
    refresh_at = clock()
    retried = False
    prepared = False
    while not stop.is_set():
        current = clock()
        left = (due - current).total_seconds()
        if left <= 0:
            if left >= -GRACE:
                action(plan.target(due), True)
            else:
                report("已错过触发点超过 5 分钟，跳过本次。")
            due = plan.next_run(max(clock(), due + timedelta(seconds=1)))
            refresh_at = clock() + timedelta(minutes=30)
            retried = False
            prepared = False
            continue
        if plan.refresh and current >= refresh_at and left > PAGE_TIMEOUT + WARMUP_SECONDS + 5:
            retry = action(current.date(), False) == "network" and not retried
            retried = retry
            if retry:
                report("网络暂时不可用，3 分钟后再只读检查一次。")
            refresh_at = clock() + timedelta(minutes=3 if retry else 30)
            continue
        if prepare and not prepared:
            if left <= WARMUP_SECONDS:
                prepared = True
                if left > 1:
                    prepare(left - 0.5)
                continue
            left -= WARMUP_SECONDS
        stop.wait(min(left, 10))
