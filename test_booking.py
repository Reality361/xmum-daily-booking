"""Offline tests. No school connections or real credentials."""

from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs
import gzip
import os
from threading import Event, Thread
from time import monotonic
import library_booking as b

T = datetime(2026, 12, 22, tzinfo=b.MYT)
D = date(2026, 12, 24)
PLAN = b.Plan()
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
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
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

    def test_backup_uses_same_room_and_does_not_post_twice_after_timeout(self):
        backup = BUTTON.replace("17:00", "15:00").replace("19:00", "17:00")
        self.portal.page.return_value = b.Page(HEADER + BLOCKED + backup)
        self.portal.submit.side_effect = TimeoutError()
        plan = b.Plan(backup_slot="15:00-17:00")

        self.assertEqual(b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "unknown")
        selected, _, _ = self.portal.submit.call_args.args
        self.assertEqual((selected.room, selected.slot), ("14", "15:00-17:00"))
        self.portal.page.return_value = b.Page(HEADER + BUTTON)
        self.assertEqual(b.execute(self.portal, self.dir, plan, D, True, clock=lambda: T)[0], "duplicate")
        self.portal.submit.assert_called_once()

    def test_room_type_cannot_select_another_day(self):
        self.portal.page.return_value = b.Page(HEADER + BUTTON.replace("12-24", "12-25"))
        with self.assertRaisesRegex(b.BookingError, "没有返回目标日期"):
            b.execute(self.portal, self.dir, b.Plan(room="group"), D)
        self.portal.submit.assert_not_called()

    def test_login_form_detection(self):
        with self.assertRaisesRegex(b.LoginError, "学校返回了登录页"):
            b.Page('<form id="login-form"><input name="captcha"></form>')

    def test_duplicates(self):
        self.assertEqual(self.run_live(), "success")
        self.assertEqual(self.run_live(), "duplicate")
        self.portal.submit.assert_called_once()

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
        timer = StopClock(T - timedelta(seconds=8))
        seen = []

        def action(day, submit):
            seen.append((timer.t, day, submit))
            timer.done = True

        b.schedule(
            PLAN, timer, action, self.fail, timer.now,
            prepare=lambda budget: seen.append((timer.t, budget)),
        )
        self.assertEqual(seen, [(T - timedelta(seconds=5), 4.5), (T, D, True)])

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
