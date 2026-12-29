# XMUM Daily Booking

A Windows desktop scheduler for XMUM library rooms. Sign in through the university portal, check availability without submitting, and schedule a preferred room or room type with an optional fallback time slot.

![XMUM Daily Booking on Windows, showing an example plan and a read-only availability check](docs/windows-desktop.png)

*Windows interface with sample settings and a simulated activity log. The application interface is in Simplified Chinese.*

## Run on Windows

Use Windows 10 or 11 (x64), Python 3.12 with Tk, and Microsoft Edge. From the repository root, run:

```powershell
python -m pip install -r requirements.txt
python simple_gui_booking.py
```

1. Choose a room or room type, a preferred time slot, and an optional fallback. The date offset applies to the day the schedule fires in Malaysia time (UTC+8).
2. Select **仅检查，不提交** to preview the current availability for today plus the selected offset. When prompted, sign in and complete the CAPTCHA in the university page opened in Edge.
3. Select **启动每日预约** and confirm the first trigger and target date. Keep the application running and the computer awake and online. Select **停止** to stop the schedule.

Use your own account and follow the university's booking rules. Use [My Bookings](https://eservices.xmu.edu.my/space-booking/library-space-history) to verify an uncertain result or cancel a reservation.

## How it works

- **Browser sign-in.** The university page handles the password and CAPTCHA. The app receives the booking session after sign-in and uses Windows DPAPI to encrypt it under the current Windows user.
- **Availability and fallback.** The app checks the target day over HTTPS, verifies the booking button, and evaluates the preferred and fallback slots from the same page. It attempts to establish the connection just before the trigger. The runtime log records lookup and submission timings separately.
- **Duplicate protection.** SQLite records each attempt before it is submitted, keyed by account and target date. An ambiguous response or cancellation after submission keeps that record so the app can avoid a repeat submission.

## Test and build

The tests use simulated clocks, HTML, and HTTP responses. They cover scheduling, room selection, cancellation, and duplicate protection.

```powershell
python -B test_booking.py
python -m pip install pyinstaller
python -m PyInstaller --onefile --windowed --name XMUMDailyBooking --add-data 'rooms.json;.' simple_gui_booking.py
```

The standalone Windows build is written to `dist\XMUMDailyBooking.exe`.

Room-type and time-priority ideas were informed by [ViryaZheng/xmum-room-booking](https://github.com/ViryaZheng/xmum-room-booking).
