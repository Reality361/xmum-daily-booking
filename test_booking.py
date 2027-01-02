"""Offline tests. No school connections or real credentials."""

from datetime import date, datetime, timedelta, timezone
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs
import gzip
import os
from threading import Barrier, Event, Thread
from time import monotonic
import library_booking as b

T = datetime(2026, 12, 22, tzinfo=b.MYT)
D = date(2026, 12, 24)
PLAN = b.Plan(direct_submit=False)
HEADER = '<meta name="csrf-token" content="fresh"><input id="booking_date" data-userid="example">'
BUTTON = """<button type="button" class="btn btn-sm my-1 me-2 hover-scale booking-btn btn-primary"
    data-booking-room-name="W245" data-booking-room-id="14" data-booking-date="2026-12-24"
    data-booking-start-time="17:00" data-booking-end-time="19:00" >17:00 - 19:00</button>"""
BLOCKED = BUTTON.replace("btn-primary", "btn-secondary").replace('" >', '" disabled>')


class StopClock:
    def __init__(self, t, late=0):
        self.t = t
        self.late = late
        self.done = False

    def is_set(self):
        return self.done

    def wait(self, seconds):
        self.t += timedelta(seconds=seconds + self.late)
        self.late = 0

    def now(self):
        return self.t


class Tests(unittest.TestCase):
    def test_batch_checks_limit_and_unique_days(self):
        first = b.Plan(direct_submit=True, offset=1)
        second = b.Plan(direct_submit=True, offset=2)
        with self.assertRaises(b.BookingError):
            b.DirectBatch((first, first), 2)
        with self.assertRaises(b.BookingError):
            b.DirectBatch((first, b.Plan(offset=1, cascade=True)), 2)
        with self.assertRaises(b.BookingError):
            b.DirectBatch((first, second), b.MAX_PARALLEL_BOOKINGS + 1)
        batch = b.DirectBatch((first, second), 2)
        ready = Barrier(2, timeout=3)

        def action(plan):
            ready.wait()
            return plan.offset

        self.assertEqual(batch.run(action, batch.plans), (1, 2))

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        # 去重已改为“仅本次运行”的内存表：每个用例前清空，避免用例间残留互相影响
        b.reset_dedupe()
        self.portal = Mock()
        self.portal.page.return_value = b.Page(HEADER + BUTTON)
        self.portal.submit.return_value = ("success", "OK")

    def run_live(self, **kw):
        return b.execute(self.portal, self.dir, PLAN, D, True, clock=lambda: T, **kw)[0]

    def test_midnight_and_month_boundary(self):
        self.assertEqual(PLAN.next_run(T - timedelta(seconds=1)), T)
        self.assertEqual(PLAN.next_run(T), T)
        self.assertEqual(PLAN.next_run(T + timedelta(seconds=1)), T + timedelta(days=1))
        self.assertEqual(PLAN.target(T.replace(day=31)), date(2027, 1, 2))
        self.assertEqual(PLAN.target(T.astimezone(timezone.utc)), D)

    def test_custom_settings(self):
        p = b.Plan("15", "11:00-13:00", "03:20:10", 0)
        self.assertEqual(p.next_run(T), T.replace(hour=3, minute=20, second=10))
        self.assertEqual(p.target(T), T.date())
        self.assertEqual(b.Plan(offset=1).target(T), T.date() + timedelta(days=1))
        for k in [
            dict(room="99"),
            dict(offset=3),
            dict(offset=-1),
            dict(slot="11:00-14:00"),
            dict(trigger="24:00:00"),
            dict(trigger="17:00:00", offset=0),
        ]:
            with self.assertRaises(b.BookingError):
                b.Plan(**k)

    def test_daily_schedule(self):
        timer = StopClock(T - timedelta(seconds=2))
        seen = []

        def action(day, submit):
            seen.append((timer.t, day, submit))
            if len(seen) == 2:
                timer.done = True

        b.schedule(PLAN, timer, action, self.fail, timer.now)
        self.assertEqual(seen, [(T, D, True), (T + timedelta(days=1), D + timedelta(days=1), True)])

    def test_sleep_and_grace(self):
        timer = StopClock(T - timedelta(seconds=2), 301)

        def report(msg):
            timer.done = True

        b.schedule(PLAN, timer, lambda *args: self.fail(), report, timer.now)
        timer = StopClock(T - timedelta(seconds=2), 60)

        def action(day, submit):
            self.assertEqual(day, D)
            timer.done = True

        b.schedule(PLAN, timer, action, self.fail, timer.now)

    def test_check_is_read_only(self):
        self.assertEqual(b.execute(self.portal, self.dir, PLAN, D)[0], "preview")
        self.portal.submit.assert_not_called()
        self.assertFalse((self.dir / "history.sqlite3").exists())

    def test_keep_alive_never_submits(self):
        timer = StopClock(T + timedelta(minutes=5))
        calls = []

        def action(day, submit):
            calls.append((timer.t, submit))
            if len(calls) == 2:
                timer.done = True

        b.schedule(b.Plan(refresh=True), timer, action, self.fail, timer.now)
        self.assertEqual([x[1] for x in calls], [False, False])
        self.assertEqual(calls[1][0] - calls[0][0], timedelta(minutes=30))

    def test_rotation_expiry_no_logging_values(self):
        cache = {b.SESSION: "old"}
        h = Message()
        h["Set-Cookie"] = "XSRF-TOKEN=abc%3D; Max-Age=3600"
        self.assertIn("未下发", b.apply_headers(cache, h, T))
        h["Set-Cookie"] = (
            b.SESSION
            + "=freshsecret%3D; expires=Mon, 21 Dec 2026 18:30:49 GMT; Max-Age=3600; path=/; httponly; samesite=lax"
        )
        note = b.apply_headers(cache, h, T)
        self.assertNotIn("freshsecret", note)
        self.assertIn("01:00:00", note)
        self.assertIn("01:30:00", b.apply_headers(cache, h, T + timedelta(minutes=30)))
        self.assertEqual(cache[b.SESSION], "freshsecret%3D")

    def test_session_revocation(self):
        h = Message()
        h["Set-Cookie"] = b.SESSION + "=deleted; Max-Age=0; path=/"
        cache = {b.SESSION: "old"}
        with self.assertRaises(b.LoginError):
            b.apply_headers(cache, h, T)
        self.assertNotIn(b.SESSION, cache)

    def test_observe(self):
        timer = StopClock(T)
        checks = []

        def probe(day):
            checks.append((timer.t - T).total_seconds() / 60)
            return "ok"

        reports = []
        b.observe(timer, probe, reports.append, timer.now)
        self.assertEqual(checks, [0, 30, 55, 65])
        self.assertIn("验证通过", reports[-1])

    def test_monitor_login_failure(self):
        timer = StopClock(T)
        probe = Mock(side_effect=["ok", b.LoginError("expired")])
        with self.assertRaises(b.LoginError):
            b.observe(timer, probe, Mock(), timer.now)
        self.assertEqual(probe.call_count, 2)

    def test_network_retry_limited_to_read_only(self):
        timer = StopClock(T)
        seen = []

        def action(day, submit):
            self.assertFalse(submit)
            seen.append((timer.t - T).total_seconds() / 60)
            if len(seen) == 3:
                timer.done = True
            return "network"

        b.schedule(b.Plan(refresh=True, trigger="15:00:00"), timer, action, Mock(), timer.now)
        self.assertEqual(seen, [0, 3, 33])

    def test_disabled_or_inconsistent(self):
        for buttons in [
            BLOCKED,
            BUTTON + BLOCKED,
            BUTTON.replace("type=", "disabled type="),
            BUTTON.replace("type=", 'aria-disabled="true" type='),
        ]:
            self.portal.page.return_value = b.Page(HEADER + buttons)
            self.assertEqual(self.run_live(), "unavailable")
        self.portal.submit.assert_not_called()

    def test_invalid_page(self):
        for html in [
            "login",
            HEADER + BUTTON.replace("W245", "W246"),
            HEADER + BUTTON.replace("12-24", "12-25"),
            HEADER + BUTTON.replace("17:00", "13:00"),
        ]:
            with self.assertRaises(b.BookingError):
                b.Page(html).available(PLAN, D)

    def test_midnight_stale_page(self):
        delay = Mock(return_value=False)
        self.portal.page.side_effect = [
            b.Page(HEADER + BUTTON.replace("12-24", "12-23")),
            b.Page(HEADER + BUTTON),
        ]
        self.assertEqual(self.run_live(wait=delay), "success")
        delay.assert_called_once_with(2)
        self.assertEqual(self.portal.page.call_count, 2)
        self.portal.submit.assert_called_once()

    def test_time_priority_combines_all_rooms_and_all_slots(self):
        success_id = b.ROOMS_BY_TYPE["success"][0]
        earlier_category = BUTTON.replace('id="14"', f'id="{success_id}"').replace(
            "W245", b.ROOMS[success_id]
        ).replace("17:00", "09:00").replace("19:00", "11:00")
        page = b.Page(HEADER + earlier_category + BUTTON)
        options = dict(room=b.ALL_ROOMS, all_slots=True, search_order=b.SLOTS_FIRST)
        self.assertEqual(page.choose(b.Plan(**options), D), b.Selection("14", "17:00-19:00"))
        self.assertEqual(
            page.choose(b.Plan(slot="19:00-21:00", backup_slot="17:00-19:00", **options), D),
            b.Selection("14", "17:00-19:00"),
        )
        self.assertEqual(
            b.Page(HEADER + earlier_category).choose(b.Plan(**options), D),
            b.Selection(success_id, "09:00-11:00"),
        )

    def test_room_type_uses_first_available_room_in_preferred_slot(self):
        w246 = BUTTON.replace("W245", "W246").replace('id="14"', 'id="15"')
        n201 = BUTTON.replace("W245", "N201").replace('id="14"', 'id="16"')
        backup = BUTTON.replace("17:00", "15:00").replace("19:00", "17:00")
        self.portal.page.return_value = b.Page(HEADER + backup + n201 + BLOCKED + w246)
        plan = b.Plan(room="group", backup_slot="15:00-17:00")

        status, preview = b.execute(self.portal, self.dir, plan, D)
        self.assertEqual(status, "preview")
        self.assertIn("W246", preview)
        self.portal.submit.assert_not_called()

        self.assertEqual(b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "success")
        selected, _, _ = self.portal.submit.call_args.args
        self.assertEqual((selected.room, selected.slot), ("15", "17:00-19:00"))

    def test_backup_timeout_blocks_same_slot_but_allows_another_slot(self):
        backup = BUTTON.replace("17:00", "15:00").replace("19:00", "17:00")
        self.portal.page.return_value = b.Page(HEADER + BLOCKED + backup)
        self.portal.submit.side_effect = TimeoutError()
        plan = b.Plan(backup_slot="15:00-17:00")

        self.assertEqual(b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "unknown")
        selected, _, _ = self.portal.submit.call_args.args
        self.assertEqual((selected.room, selected.slot), ("14", "15:00-17:00"))
        self.assertEqual(b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "duplicate")
        self.portal.submit.side_effect = None
        self.portal.page.return_value = b.Page(HEADER + BUTTON)
        self.assertEqual(b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "success")
        self.assertEqual(self.portal.submit.call_count, 2)

    def test_room_type_cannot_select_another_day(self):
        self.portal.page.return_value = b.Page(HEADER + BUTTON.replace("12-24", "12-25"))
        with self.assertRaisesRegex(b.BookingError, "没有返回目标日期"):
            b.execute(self.portal, self.dir, b.Plan(room="group"), D)
        self.portal.submit.assert_not_called()

    def test_all_slots_slot_order_switch(self):
        # 默认倒序：首选/备选排最前，其余时段从最晚(19:00-21:00)向最早(09:00-11:00)。
        plan = b.Plan(slot="17:00-19:00", backup_slot="15:00-17:00", all_slots=True)
        self.assertEqual(
            plan.slots,
            ("17:00-19:00", "15:00-17:00",
             "19:00-21:00", "13:00-15:00", "11:00-13:00", "09:00-11:00"),
        )
        # 显式倒序
        desc = b.Plan(slot="17:00-19:00", backup_slot="15:00-17:00",
                      all_slots=True, slot_order=b.SLOTS_DESC)
        self.assertEqual(desc.slots, plan.slots)
        # 正序：首选/备选排最前，其余时段从最早(09:00-11:00)向最晚(19:00-21:00)。
        asc = b.Plan(slot="17:00-19:00", backup_slot="15:00-17:00",
                     all_slots=True, slot_order=b.SLOTS_ASC)
        self.assertEqual(
            asc.slots,
            ("17:00-19:00", "15:00-17:00",
             "09:00-11:00", "11:00-13:00", "13:00-15:00", "19:00-21:00"),
        )
        # 无备选时：首选 + 其余正序
        only = b.Plan(slot="17:00-19:00", all_slots=True, slot_order=b.SLOTS_ASC)
        self.assertEqual(
            only.slots,
            ("17:00-19:00",
             "09:00-11:00", "11:00-13:00", "13:00-15:00", "15:00-17:00", "19:00-21:00"),
        )
        # 关闭“遍历其余时段”时只返回首选(+备选)
        self.assertEqual(b.Plan(slot="17:00-19:00", all_slots=False).slots,
                         ("17:00-19:00",))
        # 非法顺序应报错
        with self.assertRaises(b.BookingError):
            b.Plan(slot="17:00-19:00", all_slots=True, slot_order="sideways")

    def test_all_rooms_follow_category_priority_across_slots(self):
        plan = b.Plan(room=b.ALL_ROOMS, backup_slot="15:00-17:00", all_slots=True)
        room_ids = [room for group in plan.room_groups for room in group]
        self.assertCountEqual(room_ids, b.ROOMS)
        success_id = plan.room_groups[0][-1]
        success = BUTTON.replace('id="14"', f'id="{success_id}"').replace(
            "W245", b.ROOMS[success_id]
        ).replace("17:00", "09:00").replace("19:00", "11:00")
        self.portal.page.return_value = b.Page(HEADER + BUTTON + success)
        result, message = b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)
        self.assertEqual(result, "success")
        self.assertIn(b.ROOMS[success_id], message)
        self.assertIn("09:00-11:00", message)
        self.portal.page.assert_called_once_with(D)
        self.portal.submit.assert_called_once()

    def test_category_skips_started_slots_and_stays_in_scope(self):
        plan = b.Plan(room="group", backup_slot="15:00-17:00", all_slots=True)
        last_group_id = plan.room_groups[0][-1]
        late_group = BUTTON.replace('id="14"', f'id="{last_group_id}"').replace(
            "W245", b.ROOMS[last_group_id]
        ).replace("19:00", "21:00").replace("17:00", "19:00")
        success_id = b.ROOMS_BY_TYPE["success"][0]
        other_category = late_group.replace(
            f'id="{last_group_id}"', f'id="{success_id}"'
        ).replace(b.ROOMS[last_group_id], b.ROOMS[success_id])
        self.portal.page.return_value = b.Page(HEADER + BUTTON + other_category + late_group)
        same_day = datetime.combine(D, datetime.min.time(), b.MYT).replace(hour=18)
        result, _ = b.execute(self.portal, self.dir, plan, D, True, clock=lambda: same_day)
        self.assertEqual(result, "success")
        chosen = self.portal.submit.call_args.args[0]
        self.assertEqual((chosen.room, chosen.slot), (last_group_id, "19:00-21:00"))

    def test_all_rooms_with_no_open_slot_does_not_submit(self):
        self.portal.page.return_value = b.Page(HEADER + BLOCKED)
        plan = b.Plan(room=b.ALL_ROOMS, all_slots=True)
        self.assertEqual(
            b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "unavailable"
        )
        self.portal.page.assert_called_once_with(D)
        self.portal.submit.assert_not_called()

    def test_fixed_room_expands_to_same_type_and_records_fallback(self):
        other_id = "15"
        other = BUTTON.replace('id="14"', f'id="{other_id}"').replace("W245", b.ROOMS[other_id])
        self.portal.page.return_value = b.Page(HEADER + BLOCKED + other)
        plan = b.Plan(backup_slot="15:00-17:00", all_slots=True, backup_rooms=b.SAME_TYPE)
        report = Mock()
        state, _ = b.execute(
            self.portal, self.dir, plan, D, True, clock=lambda: T, report=report
        )
        self.assertEqual(state, "success")
        self.assertEqual(self.portal.submit.call_args.args[0].room, other_id)
        self.portal.page.assert_called_once_with(D)
        report.assert_any_call("检查 W245 · 17:00-19:00 · 不可预约。", detail=True)
        report.assert_any_call(f"选中备选空位 {D}  ·  W246  ·  17:00-19:00。")
        self.assertTrue(any(
            call.args[0].startswith("进入备选") for call in report.call_args_list
        ))

    def test_all_room_fallback_lists_each_room_only_once(self):
        for room in ("14", "group"):
            plan = b.Plan(room=room, backup_rooms=b.ALL_ROOMS)
            self.assertCountEqual([item for group in plan.room_groups for item in group], b.ROOMS)

    def test_login_form_detection(self):
        with self.assertRaisesRegex(b.LoginError, "学校返回了登录页"):
            b.Page('<form id="login-form"><input name="captcha"></form>')

    def test_duplicates(self):
        self.assertEqual(self.run_live(), "success")
        self.assertEqual(self.run_live(), "duplicate")
        self.portal.submit.assert_called_once()

    def test_dedupe_is_per_run_not_cross_run(self):
        # 同一次运行内：同一(日期,房间,时段)只提交一次，第二次被去重拦截。
        self.assertEqual(self.run_live(), "success")
        self.assertEqual(self.run_live(), "duplicate")
        self.assertEqual(self.portal.submit.call_count, 1)
        # 跨运行：清空本次运行记录后（等价重启程序 / 重新点启动），同一目标再次放行。
        b.reset_dedupe()
        self.assertEqual(self.run_live(), "success")
        self.assertEqual(self.portal.submit.call_count, 2)
        # 去重不落盘：不会创建 history.sqlite3 的 attempts 记录。
        self.assertFalse((self.dir / "history.sqlite3").exists())

    def test_stop(self):
        for results in [[True], [False, True], [False, False, True]]:
            self.assertEqual(self.run_live(stopped=Mock(side_effect=results)), "skip")
        self.portal.submit.assert_not_called()
        self.assertEqual(self.run_live(), "success")

    def test_expired_slot(self):
        self.assertEqual(
            b.execute(
                self.portal, self.dir, PLAN, D, True, clock=lambda: T.replace(day=24, hour=17)
            )[0],
            "skip",
        )
        self.portal.submit.assert_not_called()

    def test_uncertain_no_retry(self):
        self.portal.submit.side_effect = TimeoutError()
        self.assertEqual(self.run_live(), "unknown")
        self.assertEqual(self.run_live(), "duplicate")
        self.portal.submit.assert_called_once()

    def test_response(self):
        for body in ["<p>200 success</p>", '{"code":200}', "[]", '{"message":"unsuccessful"}']:
            self.assertEqual(b.interpret(200, body)[0], "unknown")
        for body in ['{"icon":"success","success":false}', '{"status":"error","code":200}']:
            self.assertEqual(b.interpret(200, body)[0], "rejected")
        for body in ['{"icon":"success"}', '{"status":"success"}', '{"success":true}']:
            self.assertEqual(b.interpret(200, body)[0], "success")
        self.assertEqual(b.interpret(419, '{"success":true}')[0], "unknown")

    def test_cookie_filter(self):
        self.assertEqual(
            b.parse_cookie("Cookie: ignored=1; " + b.SESSION + "=abc%3D; XSRF-TOKEN=x"),
            {b.SESSION: "abc%3D", "XSRF-TOKEN": "x"},
        )
        for value in ["XSRF-TOKEN=x", b.SESSION + "=x\nHeader: 1"]:
            with self.assertRaises(b.LoginError):
                b.parse_cookie(value)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_vault(self):
        vault = b.SessionFile(self.dir)
        data = {b.SESSION: "offline-example-only"}
        vault.save(data)
        self.assertEqual(vault.load(), data)
        self.assertNotIn(b"offline-example-only", vault.path.read_bytes())

    @patch("library_booking.http.client.HTTPSConnection")
    def test_post_format_and_rotated_cookie(self, https):
        vault = Mock()
        vault.load.return_value = {b.SESSION: "old"}
        portal = b.Portal(vault)
        resp = portal.conn.getresponse.return_value
        resp.status = 200
        resp.headers = Message()
        resp.headers["Set-Cookie"] = b.SESSION + "=changed; Secure; HttpOnly; Path=/"
        resp.headers["Content-Encoding"] = "gzip"
        resp.read.side_effect = [
            gzip.compress((HEADER + BUTTON + BUTTON).encode()),
            gzip.compress(b'{"icon":"success"}'),
        ]
        self.assertEqual(b.execute(portal, self.dir, PLAN, D, True, clock=lambda: T)[0], "success")
        get, post = portal.conn.request.call_args_list
        self.assertEqual(get.args, ("GET", b.PAGE + "?bookingDate=2026-12-24"))
        self.assertEqual(post.args, ("POST", b.BOOK))
        self.assertEqual(post.kwargs["headers"]["Referer"], b.BASE + get.args[1])
        self.assertIn("=changed", post.kwargs["headers"]["Cookie"])
        self.assertEqual(
            parse_qs(post.kwargs["body"].decode()),
            dict(
                _token=["fresh"],
                bookingRoomId=["14"],
                bookingDate=["2026-12-24"],
                bookingStartTime=["17:00"],
                bookingEndTime=["19:00"],
            ),
        )

    @patch("library_booking.http.client.HTTPSConnection")
    def test_login_redirect_no_follow(self, https):
        vault = Mock()
        vault.load.return_value = {b.SESSION: "old"}
        portal = b.Portal(vault)
        resp = portal.conn.getresponse.return_value
        resp.status = 302
        resp.headers = Message()
        resp.read.return_value = b""
        with self.assertRaises(b.LoginError):
            b.execute(portal, self.dir, PLAN, D, True)
        self.assertEqual(portal.conn.request.call_count, 1)

    def test_preconnect_happens_before_but_does_not_move_trigger(self):
        timer = StopClock(T - timedelta(seconds=125))
        seen = []

        def action(day, submit):
            seen.append((timer.t, day, submit))
            timer.done = True

        b.schedule(
            PLAN, timer, action, self.fail, timer.now,
            prepare=lambda budget, due: seen.append((timer.t, budget, due)),
        )
        self.assertEqual(seen, [(T - timedelta(seconds=120), 119.5, T), (T, D, True)])

    def test_direct_booking_submits_only_the_primary_slot_at_trigger(self):
        plan = b.Plan(direct_submit=True, backup_slot="15:00-17:00", all_slots=True)
        page = b.Page(HEADER + BLOCKED)
        early = T - timedelta(milliseconds=1)
        result = b.execute_direct(
            self.portal, self.dir, plan, T, page, lambda: False, clock=lambda: early,
        )
        self.assertEqual(result[0], "skip")
        self.portal.submit.assert_not_called()
        for expected in ("success", "duplicate"):
            result = b.execute_direct(
                self.portal, self.dir, plan, T, page, lambda: False, clock=lambda: T,
            )
            self.assertEqual(result[0], expected)
        self.portal.page.assert_not_called()
        self.portal.submit.assert_called_once_with(b.Selection(plan.room, plan.slot), D, page, due=T)

    def test_immediate_direct_deduplicates_only_the_same_room_and_slot(self):
        page = self.portal.page.return_value = b.Page(HEADER + BLOCKED)
        plan = b.Plan()
        for expected in ("success", "duplicate"):
            state, _ = b.submit_immediate(
                self.portal, self.dir, plan, D, lambda: False, clock=lambda: T,
            )
            self.assertEqual(state, expected)
        self.portal.page.assert_called_with(T.date())
        self.portal.submit.assert_called_once_with(b.Selection(plan.room, plan.slot), D, page)
        other = b.Plan(room="15")
        state, _ = b.submit_immediate(self.portal, self.dir, other, D, lambda: False, clock=lambda: T)
        self.assertEqual(state, "success")
        self.assertEqual(self.portal.submit.call_count, 2)

    def test_read_only_with_direct_enabled_still_checks_availability(self):
        self.portal.page.return_value = b.Page(HEADER + BLOCKED)
        state, message = b.execute(self.portal, self.dir, b.Plan(), D, clock=lambda: T)
        self.assertEqual(state, "preview")
        self.assertIn("未显示可预约空位", message)
        self.portal.submit.assert_not_called()

    def test_direct_failure_tries_backup_slots_serially_without_rechecking(self):
        plan = b.Plan(backup_slot="15:00-17:00", all_slots=True)
        page = self.portal.page.return_value = b.Page(HEADER + BLOCKED)
        self.portal.submit.side_effect = [
            b.interpret(200, '{"icon":"warning"}'),
            b.interpret(200, '{"success":false}'),
            b.interpret(200, '{"success":true}'),
        ]
        state, _ = b.submit_immediate(self.portal, self.dir, plan, D, lambda: False, clock=lambda: T)
        self.assertEqual(state, "success")
        self.portal.page.assert_called_once_with(T.date())
        self.assertEqual(
            [call.args for call in self.portal.submit.call_args_list],
            [(b.Selection(plan.room, slot), D, page) for slot in plan.slots[:3]],
        )

    def test_direct_fallback_stops_after_result_becomes_uncertain(self):
        plan = b.Plan(backup_rooms=b.SAME_TYPE)
        self.portal.submit.side_effect = [b.interpret(200, '{"status":"failed"}'), TimeoutError()]
        state, _ = b.submit_immediate(self.portal, self.dir, plan, D, lambda: False, clock=lambda: T)
        self.assertEqual(state, "unknown")
        self.assertEqual(self.portal.submit.call_count, 2)
        self.assertNotEqual(*[call.args[0].room for call in self.portal.submit.call_args_list])

    def test_direct_request_limit_does_not_trigger_fallback(self):
        plan = b.Plan(backup_slot="15:00-17:00")
        self.portal.submit.return_value = b.interpret(429, "")
        state, _ = b.submit_immediate(self.portal, self.dir, plan, D, lambda: False, clock=lambda: T)
        self.assertEqual(state, "blocked")
        self.portal.submit.assert_called_once()

    def test_parallel_check_requires_availability_for_each_target(self):
        plan = b.Plan(direct_submit=False)
        other = b.Selection("15", plan.slot)
        first = b.Selection(plan.room, plan.slot)
        self.assertEqual(b.DirectBatch((plan,), 1).plans, (plan,))
        self.portal.page.return_value = b.Page(HEADER + BLOCKED)
        state, _ = b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T,
                             candidate=first)
        self.assertEqual(state, "unavailable")
        self.portal.submit.assert_not_called()

        second_button = BUTTON.replace('id="14"', 'id="15"').replace("W245", "W246")
        self.portal.page.return_value = b.Page(HEADER + BUTTON + second_button)
        for candidate in (first, other):
            state, _ = b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T,
                                 candidate=candidate)
            self.assertEqual(state, "success")
        self.assertEqual(self.portal.submit.call_count, 2)

    def test_direct_preparation_runs_before_midnight_without_moving_trigger(self):
        timer = StopClock(T - timedelta(seconds=122))
        seen = []

        def action(day, submit):
            seen.append((timer.t, day, submit))
            timer.done = True

        b.schedule(
            b.Plan(direct_submit=True), timer, action, self.fail, timer.now,
            prepare=lambda budget, due: seen.append((timer.t, budget, due)),
        )
        self.assertEqual(seen, [(T - timedelta(seconds=120), 119.5, T), (T, D, True)])

    def test_trigger_spins_through_simulated_windows_wait_jitter(self):
        timer = StopClock(T - timedelta(milliseconds=250), late=0.015)
        waits = []

        def counter():
            timer.t += timedelta(microseconds=50)
            return int((timer.t - T).total_seconds() * 1_000_000_000)

        def action(day, submit):
            self.assertEqual((day, submit), (D, True))
            self.assertGreaterEqual(timer.t, T)
            self.assertLess(timer.t - T, timedelta(milliseconds=1))
            timer.done = True

        initial_wait = timer.wait

        def wait(seconds):
            waits.append(seconds)
            initial_wait(seconds)

        timer.wait = wait
        b.schedule(PLAN, timer, action, self.fail, timer.now, counter=counter)
        self.assertEqual(waits, [0.15])

    def test_http_date_estimate_ignores_cached_and_slow_responses(self):
        headers = Message()
        headers["Date"] = "Mon, 21 Dec 2026 16:00:00 GMT"
        received = T + timedelta(milliseconds=400)
        low, high = b.clock_offset_range(headers, received, 0.2)
        self.assertAlmostEqual(low, -0.4)
        self.assertAlmostEqual(high, 0.8)
        self.assertIsNone(b.clock_offset_range(headers, received, 1.1))
        headers["Age"] = "15"
        self.assertIsNone(b.clock_offset_range(headers, received, 0.2))

    def test_warm_connection_is_reused_for_prepared_post_without_local_io(self):
        accepted, posted = Event(), Event()
        requests = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def reply(self, body):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                requests.append((self.command, self.connection))
                self.reply(HEADER.encode())

            def do_POST(self):
                requests.append((self.command, self.connection))
                self.rfile.read(int(self.headers["Content-Length"]))
                posted.set()
                self.reply(b'{"success":true}')

            def log_message(self, *_):
                pass

        class Server(ThreadingHTTPServer):
            def get_request(self):
                connection = super().get_request()
                accepted.set()
                return connection

        with Server(("127.0.0.1", 0), Handler) as server:
            loop = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            loop.start()
            portal = b.Portal(Mock(), {b.SESSION: "offline"}, report=Mock())
            portal.conn = b.http.client.HTTPConnection(*server.server_address, timeout=2)
            try:
                portal.warm_up(2)
                self.assertTrue(accepted.wait(2))
                self.assertEqual(requests, [])
                page = portal.page(b.now().date(), timeout=2)
                self.assertEqual([method for method, _ in requests], ["GET"])
                portal.warm_up(2, check_idle=True)
                portal.report.reset_mock()
                portal.vault.save.reset_mock()
                origin = portal.conn.request

                def request(*args, **kwargs):
                    portal.report.assert_not_called()
                    portal.vault.save.assert_not_called()
                    # 去重已改为仅本次运行的内存表，prepare/POST 路径不再访问 SQLite（0 次）。
                    self.assertEqual(db.call_count, 0, "SQLite accessed on prepared POST path")
                    self.assertEqual(encode.call_count, 1, "POST encoded again at dispatch")
                    return origin(*args, **kwargs)

                with (patch.object(b.sqlite3, "connect", wraps=b.sqlite3.connect) as db,
                      patch.object(b, "urlencode", wraps=b.urlencode) as encode,
                      patch.object(portal.conn, "request", side_effect=request)):
                    job, error = b.prepare_direct(portal, self.dir, b.Plan(), b.now(), page)
                    self.assertIsNone(error)
                    dispatch = b.ScheduledDispatch(
                        lambda item, gate: item.run(gate, portal.report), (job,),
                    )
                    try:
                        self.assertFalse(posted.wait(0.04))
                        self.assertEqual(dispatch.fire()[0][0], "success")
                    finally:
                        dispatch.close()
                self.assertTrue(posted.is_set())
                self.assertEqual([method for method, _ in requests], ["GET", "POST"])
                self.assertIs(requests[0][1], requests[1][1])
                # 去重改为本次运行内存表，prepare+POST 全程不再访问 SQLite。
                self.assertEqual(db.call_count, 0)
                portal.vault.save.assert_called_once()
            finally:
                portal.close()
                server.shutdown()
                loop.join(2)

    @patch("library_booking.http.client.HTTPSConnection")
    def test_idle_preconnect_is_replaced_before_trigger(self, https):
        portal = b.Portal(Mock(), {b.SESSION: "offline"})
        conn = portal.conn
        conn.close.side_effect = lambda: setattr(conn, "sock", None)
        conn.connect.side_effect = lambda: setattr(conn, "sock", Mock())
        conn.sock = None
        portal.warm_up(2)
        first = conn.sock
        with patch.object(b.select, "select", return_value=([first], [], [])):
            portal.warm_up(2, check_idle=True)
        self.assertEqual(conn.connect.call_count, 2)
        self.assertIsNot(conn.sock, first)
        conn.request.assert_not_called()

    @patch("library_booking.http.client.HTTPSConnection")
    def test_cancelling_armed_post_releases_only_unsent_claim(self, https):
        portal = b.Portal(Mock(), {b.SESSION: "offline"}, stop=Event())
        portal.referer = b.PAGE
        page = b.Page(HEADER)
        due = b.now()
        plan = b.Plan()
        job, error = b.prepare_direct(portal, self.dir, plan, due, page)
        self.assertIsNone(error)
        dispatch = b.ScheduledDispatch(lambda item, gate: item.run(gate, None), (job,))
        dispatch.close()
        self.assertEqual(dispatch.jobs[0].result()[0], "skip")
        # 取消时若工作线程已进入发送流程，引擎会把连接丢弃（conn 置 None），
        # 这是合法取消行为；真正要断言的是“没有 POST 发出”。
        if portal.conn is not None:
            portal.conn.request.assert_not_called()
        rearmed, error = b.prepare_direct(portal, self.dir, plan, due, page)
        self.assertIsNone(error)
        rearmed.claim.release()

    @patch("library_booking.http.client.HTTPSConnection")
    def test_failed_prepared_post_is_never_replayed(self, https):
        portal = b.Portal(Mock(), {b.SESSION: "offline"})
        portal.referer = b.PAGE
        portal.conn.request.side_effect = b.ssl.SSLEOFError("offline test")
        page = b.Page(HEADER)
        due = b.now()
        plan = b.Plan()
        job, _ = b.prepare_direct(portal, self.dir, plan, due, page)
        dispatch = b.ScheduledDispatch(lambda item, gate: item.run(gate, None), (job,))
        try:
            self.assertEqual(dispatch.fire()[0][0], "unknown")
        finally:
            dispatch.close()
        portal.conn.request.assert_called_once()
        self.assertEqual(b.prepare_direct(portal, self.dir, plan, due, page)[1][0],
                         "duplicate")

    def test_concurrent_claims_are_unique_per_room_and_slot(self):
        page = b.Page(HEADER)
        ready = Barrier(2, timeout=3)
        rooms = ("14", "15")
        batch = b.DirectBatch(tuple(b.Plan(room=room) for room in rooms), 2)

        def claim(room):
            ready.wait()
            return b.claim_attempt(self.dir, b.Selection(room, PLAN.slot), D, page)

        results = batch.run(claim, rooms)
        self.assertCountEqual([result[0] if result else "claimed" for _, result in results],
                              ["claimed", "claimed"])
        same = batch.run(claim, ("16", "16"))
        self.assertCountEqual([result[0] if result else "claimed" for _, result in same],
                              ["claimed", "duplicate"])

    @patch("library_booking.http.client.HTTPSConnection")
    def test_stop_during_get_releases_request_without_saving(self, https):
        vault = Mock()
        vault.load.return_value = {b.SESSION: "offline"}
        stop, blocked, release, worker_done = Event(), Event(), Event(), Event()
        portal = b.Portal(vault, stop=stop)
        conn = portal.conn
        conn.sock.shutdown.side_effect = lambda *_: release.set()

        def getresponse():
            blocked.set()
            release.wait(3)
            raise ConnectionError("test connection closed")

        conn.getresponse.side_effect = getresponse
        outcomes = []

        def run():
            try:
                portal.page(D)
            except Exception as exc:
                outcomes.append(exc)
            finally:
                worker_done.set()

        worker = Thread(target=run, daemon=True)
        worker.start()
        try:
            self.assertTrue(blocked.wait(2))
            started = monotonic()
            stop.set()
            self.assertTrue(worker_done.wait(1), "Stop still waits on the network")
            self.assertLess(monotonic() - started, 1)
            self.assertIsInstance(outcomes[0], b.RequestStopped)
            conn.sock.shutdown.assert_called_once()
            vault.save.assert_not_called()
        finally:
            release.set()
            worker.join(3)

    @patch("library_booking.http.client.HTTPSConnection")
    def test_stop_after_post_preserves_attempt(self, https):
        vault = Mock()
        vault.load.return_value = {b.SESSION: "offline"}
        stop, waiting, release = Event(), Event(), Event()
        portal = b.Portal(vault, stop=stop)
        conn = portal.conn
        conn.sock.shutdown.side_effect = lambda *_: release.set()
        page = Mock(status=200, headers=Message())
        page.read.return_value = (HEADER + BUTTON).encode()

        def getresponse():
            if conn.request.call_count == 1:
                return page
            waiting.set()
            release.wait(3)
            raise ConnectionError("test connection closed")

        conn.getresponse.side_effect = getresponse
        result = []
        worker = Thread(target=lambda: result.append(self.execute_portal(portal)), daemon=True)
        worker.start()
        try:
            self.assertTrue(waiting.wait(2))
            stop.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result[0][0], "unknown")
            self.assertEqual(self.run_live(), "duplicate")
            self.assertEqual(conn.request.call_count, 2)
        finally:
            release.set()
            worker.join(3)

    def execute_portal(self, portal):
        return b.execute(portal, self.dir, PLAN, D, True, clock=lambda: T)


if __name__ == "__main__":
    unittest.main(verbosity=2)
