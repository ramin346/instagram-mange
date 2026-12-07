import calendar
import getpass
import json
import logging
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeError,
    ClientNeedsUpgradeError,
    ClientThrottledError,
    DirectThreadNotFound,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorRequired,
    UnknownError,
)
from instagrapi.extractors import extract_story_v1


PERIODS = {6: "۶ ماه", 12: "۱ سال", 24: "۲ سال", 36: "۳ سال", 48: "۴ سال", 60: "۵ سال"}
STORY_PERIODS = (6, 12, 36, 60)
PAGE_SIZE = 8
UPDATE_EXIT = 75
LOGIN_TIMEOUT = 300


def cutoff_date(now, months):
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    return now.replace(year=year, month=month + 1,
                       day=min(now.day, calendar.monthrange(year, month + 1)[1]))


def now_utc():
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Candidate:
    thread_id: str
    title: str
    message_id: str
    timestamp: datetime


def inspect_thread(thread, cutoff):
    if not str(thread.id).isdigit() or not thread.messages or thread.pending or thread.shh_mode_enabled:
        return None
    if not thread.last_activity_at or thread.last_activity_at.astimezone(timezone.utc) > cutoff:
        return None
    if any(not m.timestamp or not m.id for m in thread.messages):
        return None
    latest = max(thread.messages, key=lambda message: message.timestamp)
    timestamp = latest.timestamp.astimezone(timezone.utc)
    if timestamp > cutoff:
        return None
    title = thread.thread_title or ", ".join(user.username for user in thread.users)
    title = " ".join(title.split())[:85] or "گفتگو"
    return Candidate(str(thread.id), title, str(latest.id), timestamp)


def scan(client, cutoff, professional, progress=None):
    candidates = {}
    examined = 0
    boxes = ("primary", "general") if professional else (None,)
    for box in boxes:
        cursor = None
        seen_cursors = set()
        while True:
            threads, cursor = client.direct_threads_chunk(box=box, thread_message_limit=10, cursor=cursor)
            for thread in threads:
                candidate = inspect_thread(thread, cutoff)
                if candidate:
                    candidates[candidate.thread_id] = candidate
            examined += len(threads)
            if progress:
                progress(examined, len(candidates))
            if not cursor:
                break
            if cursor in seen_cursors:
                raise RuntimeError("Repeated inbox cursor")
            seen_cursors.add(cursor)
            time.sleep(1)
    return sorted(candidates.values(), key=lambda item: (item.timestamp, item.thread_id))


def delete_selected(client, selected, cutoff, progress=None):
    deleted = skipped = 0
    uncertain = False
    for index, candidate in enumerate(selected, start=1):
        if progress:
            progress(index, len(selected), candidate, deleted, skipped)
        try:
            live = inspect_thread(client.direct_thread(int(candidate.thread_id), amount=10), cutoff)
        except DirectThreadNotFound:
            skipped += 1
            continue
        except Exception as error:
            logging.warning("Recheck stopped (%s)", type(error).__name__)
            break
        if not live or (live.thread_id, live.message_id, live.timestamp) != (
            candidate.thread_id, candidate.message_id, candidate.timestamp
        ):
            skipped += 1
            continue
        try:
            if not client.direct_thread_hide(int(candidate.thread_id)):
                uncertain = True
                break
        except Exception as error:
            logging.warning("Deletion stopped (%s)", type(error).__name__)
            uncertain = True
            break
        deleted += 1
        time.sleep(1)
    return deleted, skipped, len(selected) - deleted - skipped, uncertain


def iter_archived_stories(client):
    days = client.archive_story_days(include_memories=False)
    day_ids = list(dict.fromkeys(day.id for day in days if day.id and day.media_count > 0))
    batch_size = 10
    start = 0
    while start < len(day_ids):
        batch = day_ids[start:start + batch_size]
        data = client.with_default_data({
            "reel_ids": batch,
            "reason": "on_tap",
            "source": "archive",
            "batch_size": len(batch),
        })
        try:
            result = client.private_request("feed/reels_media_stream/", data=data)
        except UnknownError as error:
            status = getattr(client.last_response, "status_code", None)
            if type(error) is not UnknownError or status != 400 or len(batch) == 1:
                raise
            batch_size = 1
            time.sleep(1)
            continue

        for reel in client._archive_story_reels(result):
            for item in reel.get("items", []):
                yield extract_story_v1(item)
        start += len(batch)
        if start < len(day_ids):
            time.sleep(1)


def find_archived_stories(client, cutoff):
    owner = str(client.user_id)
    matches = {}
    for story in iter_archived_stories(client):
        pk = str(story.pk)
        if (not pk.isascii() or not pk.isdecimal() or str(story.user.pk) != owner
                or story.id != f"{pk}_{owner}" or not story.taken_at):
            continue
        posted = story.taken_at.astimezone(timezone.utc)
        if posted < cutoff:
            matches[story.id] = posted
    return sorted(matches.items(), key=lambda entry: (entry[1], entry[0]))


def delete_archived_stories(client, stories, progress):
    deleted = 0
    for index, (story_id, posted) in enumerate(stories, start=1):
        progress.show(
            f"در حال حذف استوری {index} از {len(stories)}\n"
            f"تاریخ انتشار: {posted:%Y-%m-%d} UTC | حذف‌شده: {deleted}",
            minimum_interval=5, wait=False,
        )
        try:
            if not client.story_delete(story_id):
                break
        except Exception as error:
            logging.warning("Archived story deletion stopped (%s)", type(error).__name__)
            break
        deleted += 1
        time.sleep(1)
    return deleted


def save_session(client, path, username):
    account = client.account_info()
    if account.username.casefold() != username.casefold():
        raise ValueError("Instagram account mismatch")
    temporary = path.with_suffix(".tmp")
    client.dump_settings(temporary)
    temporary.replace(path)


def login(path):
    if not sys.stdin.isatty():
        raise SystemExit("Run login in an interactive SSH terminal.")
    client = Client()
    if path.exists():
        client.load_settings(path)
    client.challenge_code_handler = lambda _username, choice: getpass.getpass(
        f"Instagram verification code ({choice.name}): "
    ).strip()
    username = input("Instagram username: ").strip()
    try:
        if "--session" in sys.argv:
            success = client.login_by_sessionid(getpass.getpass("Instagram sessionid: ").strip())
        else:
            password = getpass.getpass("Instagram password: ")
            try:
                success = client.login(username, password, relogin=path.exists())
            except TwoFactorRequired:
                code = getpass.getpass("Instagram two-factor or backup code: ").strip()
                success = bool(code) and client.login(username, password, verification_code=code)
        if not success:
            raise ValueError("Login failed")
        save_session(client, path, username)
    except ClientNeedsUpgradeError:
        raise SystemExit(
            "Instagram rejected this client's version (needs_upgrade). "
            "Sign in on instagram.com first, then see login --session in the README."
        ) from None
    except Exception as error:
        raise SystemExit(f"Login failed ({type(error).__name__}). Check approval in the Instagram app.") from None
    print(f"Session saved for @{username}.")


class Telegram:
    def __init__(self, token, owner):
        self.url = f"https://api.telegram.org/bot{token}/"
        self.owner = owner

    def call(self, method, **data):
        request = Request(self.url + method, json.dumps(data).encode(), {"Content-Type": "application/json"})
        with urlopen(request, timeout=40) as response:
            result = json.load(response)
        if not result.get("ok"):
            raise RuntimeError(f"Telegram {method} failed")
        return result["result"]

    def send(self, body, buttons=None):
        data = {"chat_id": self.owner, "text": body}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", **data)


def button(text, data):
    return {"text": text, "callback_data": data}


class ProgressMessage:
    def __init__(self, telegram, text="دارم صندوق دایرکت رو می‌خونم…"):
        self.telegram = telegram
        self.message_id = telegram.send(text)["message_id"]
        self.last_text = ""
        self.last_edit = None

    def show(self, text, *, minimum_interval, wait):
        if text == self.last_text:
            return True
        if self.last_edit is not None:
            delay = minimum_interval - (time.monotonic() - self.last_edit)
            if delay > 0:
                if not wait:
                    return
                time.sleep(delay)
        for attempt in range(2):
            try:
                self.telegram.call("editMessageText", chat_id=self.telegram.owner,
                                   message_id=self.message_id, text=text)
                self.last_text = text
                break
            except HTTPError as error:
                if error.code == 429 and attempt == 0:
                    try:
                        delay = json.load(error).get("parameters", {}).get("retry_after", 1)
                        time.sleep(max(1, int(delay)))
                        continue
                    except (ValueError, TypeError):
                        pass
                logging.warning("Progress edit failed (HTTP %s)", error.code)
                break
            except Exception as error:
                logging.warning("Progress edit failed (%s)", type(error).__name__)
                break
        self.last_edit = time.monotonic()
        return self.last_text == text

    def scan(self, examined, matches):
        self.show(f"در حال خواندن صندوق…\nبررسی‌شده: {examined} | واجد شرایط: {matches}",
                  minimum_interval=5, wait=False)

    def deletion(self, index, total, candidate, deleted, skipped):
        date = candidate.timestamp.strftime("%Y-%m-%d")
        self.show(f"در حال بررسی گفتگوی {index} از {total}\n{candidate.title}  ·  {date}\n"
                  f"حذف‌شده: {deleted} | ردشده: {skipped}",
                  minimum_interval=1, wait=True)


class Bot:
    def __init__(self, telegram, session):
        self.telegram = telegram
        self.session = session
        self.nonce = ""
        self.menu_nonce = ""
        self.archive_plan = None
        self.items = []
        self.selected = set()
        self.page = 0
        self.message_id = None
        self.confirming = False
        self.login_prompt_id = None
        self.login_deadline = 0
        self.login_username = None
        self.login_attempt = None

    def reset_login(self):
        self.login_prompt_id = None
        self.login_deadline = 0
        self.login_username = None
        self.login_attempt = None

    def prompt_login(self, text):
        prompt = self.telegram.call(
            "sendMessage", chat_id=self.telegram.owner, text=text,
            reply_markup={"force_reply": True},
        )
        self.login_prompt_id = prompt["message_id"]
        self.login_deadline = time.monotonic() + LOGIN_TIMEOUT

    def receive_login(self, message):
        value = message.get("text", "")
        if self.login_username is None:
            username = value.strip().removeprefix("@")
            if not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", username):
                self.prompt_login("در پاسخ به همین پیام، نام کاربری معتبر اینستاگرام رو بفرست.")
                return
            self.login_username = username
            self.prompt_login("در پاسخ به همین پیام، رمز اینستاگرام رو بفرست. پیام پس از دریافت حذف می‌شه.")
            return

        username = self.login_username
        attempt = self.login_attempt
        self.reset_login()
        try:
            self.telegram.call("deleteMessage", chat_id=self.telegram.owner, message_id=message["message_id"])
        except Exception as error:
            logging.warning("Could not remove login message (%s)", type(error).__name__)
            self.telegram.send("پیام ورود خودکار حذف نشد. خودت پیام رو پاک کن و با /login دوباره شروع کن.")
            return
        try:
            if attempt is None:
                client = Client()
                logged_in = client.login(username, value)
            else:
                client, password = attempt
                if not re.fullmatch(r"[0-9 -]{6,12}", value.strip()):
                    self.telegram.send("قالب کد معتبر نیست. با /login دوباره شروع کن.")
                    return
                logged_in = client.login(username, password, verification_code=value.strip())
            if not logged_in:
                raise ValueError("Login did not return a session")
            save_session(client, self.session, username)
        except TwoFactorRequired:
            if attempt is None:
                self.prompt_login("در پاسخ به همین پیام، کد تأیید اینستاگرام رو بفرست.")
                self.login_username = username
                self.login_attempt = (client, value)
            else:
                self.telegram.send("اینستاگرام کد رو نپذیرفت. با /login دوباره شروع کن.")
            return
        except ClientNeedsUpgradeError:
            self.telegram.send(
                "اینستاگرام نسخهٔ کلاینت ربات رو برای این درخواست قبول نکرد (needs_upgrade). "
                "خاموش کردن تأیید دومرحله‌ای این خطا رو رفع نمی‌کنه. "
                "در instagram.com وارد حساب شو و برای استفاده از نشست مرورگر، "
                "بخش login --session در راهنمای نصب رو ببین. "
                "https://github.com/ramin346/instagram-mange#نصب-روی-vps"
            )
            return
        except Exception as error:
            logging.warning("Instagram login failed (%s)", type(error).__name__)
            self.telegram.send(
                f"ورود اینستاگرام کامل نشد ({type(error).__name__}). "
                "اگر روی گوشی تأیید ورود اومده، در اپ اینستاگرام تأیید کن و دوباره /login بزن."
            )
            return
        self.telegram.send(f"نشست @{username} ذخیره شد.")
        self.menu()

    def menu(self):
        self.archive_plan = None
        self.nonce = ""
        self.menu_nonce = ""
        status_button = [button("تست اتصال", "status")]
        if not self.session.is_file():
            self.telegram.send("برای ورود به اینستاگرام /login رو بفرست.", [status_button])
            return
        self.menu_nonce = secrets.token_hex(8)
        self.telegram.send("دایرکت یا استوری‌های آرشیو رو انتخاب کن.", [
            [button("بررسی", f"mode:{self.menu_nonce}:review")],
            [button("بررسی و حذف درجا", f"mode:{self.menu_nonce}:instant")],
            [button("استوری‌های آرشیو", f"story:{self.menu_nonce}:menu")],
            status_button,
        ])

    def show_periods(self, mode):
        self.menu_nonce = secrets.token_hex(8)
        if mode == "instant":
            body = (
                "بررسی و حذف درجا\n"
                "با انتخاب بازه، گفتگوهای واجد شرایط بدون تأیید جداگانه از صندوقت حذف می‌شن."
            )
        else:
            body = "برای دیدن پیش‌نمایش، حداقل سن آخرین پیام رو انتخاب کن."
        keys = [button(label, f"age:{self.menu_nonce}:{mode}:{months}")
                for months, label in PERIODS.items()]
        self.telegram.send(body, [keys[:3], keys[3:],
                                  [button("برگشت", f"mode:{self.menu_nonce}:back")]])

    def story_menu(self):
        self.nonce = ""
        self.menu_nonce = ""
        self.archive_plan = None
        if self.login_prompt_id or not self.session.is_file():
            self.telegram.send("برای استفاده از آرشیو، اول با /login وارد اینستاگرام شو.")
            return
        self.menu_nonce = secrets.token_hex(8)
        keys = [button(PERIODS[months], f"story:{self.menu_nonce}:{months}")
                for months in STORY_PERIODS]
        self.telegram.send("استوری‌های آرشیو قدیمی‌تر از کدوم بازه رو بررسی کنم؟",
                           [keys[:2], keys[2:], [button("برگشت", f"mode:{self.menu_nonce}:back")]])

    def review_archive(self, months):
        self.menu_nonce = ""
        self.telegram.send("دارم تاریخ انتشار استوری‌های آرشیو رو بررسی می‌کنم…")
        client = self.instagram()
        cutoff = cutoff_date(now_utc(), months)
        try:
            stories = find_archived_stories(client, cutoff)
        except Exception as error:
            response = getattr(client, "last_response", None)
            request = getattr(response, "request", None)
            endpoint = getattr(request, "path_url", "").partition("?")[0].rstrip("/")
            if endpoint.endswith("/archive/reel/day_shells_paginated"):
                stage = "فهرست روزهای آرشیو"
                log_stage = "archive days"
            elif endpoint.endswith("/feed/reels_media_stream"):
                stage = "جزئیات استوری‌های آرشیو"
                log_stage = "archive stories"
            else:
                stage = "خواندن آرشیو"
                log_stage = "archive"
            details = [type(error).__name__]
            status = getattr(response, "status_code", None)
            if isinstance(status, int):
                details.append(f"HTTP {status}")
            payload = getattr(client, "last_json", None)
            code = getattr(error, "error_type", None)
            if not code and isinstance(payload, dict):
                code = payload.get("error_type")
            if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,47}", code):
                details.append(code)
            diagnostic = " | ".join(details)
            logging.warning("Instagram %s failed (%s)", log_stage, diagnostic)
            self.telegram.send(f"خواندن بخش «{stage}» ناموفق بود.\n{diagnostic}")
            return
        if not stories:
            self.telegram.send("استوری آرشیوشده‌ای قدیمی‌تر از این بازه پیدا نشد.")
            return
        self.archive_plan = (str(client.user_id), stories)
        self.menu_nonce = secrets.token_hex(8)
        self.telegram.send(
            f"{len(stories)} استوری آرشیوشده با تاریخ انتشار قبل از {cutoff:%Y-%m-%d %H:%M} UTC پیدا شد.\n"
            "اگر استوری در هایلایت هم باشه، حذف ممکنه روی هایلایت اثر بذاره.",
            [[button("تأیید حذف استوری‌ها", f"story:{self.menu_nonce}:delete")],
             [button("لغو", f"story:{self.menu_nonce}:cancel")]],
        )

    def confirm_archive_deletion(self):
        account_id, stories = self.archive_plan
        self.archive_plan = None
        self.menu_nonce = ""
        client = self.instagram()
        if str(client.user_id) != account_id:
            raise RuntimeError("Instagram account changed")
        progress = ProgressMessage(self.telegram, "دارم استوری‌های آرشیو تأییدشده رو حذف می‌کنم…")
        deleted = delete_archived_stories(client, stories, progress)
        remaining = len(stories) - deleted
        status = f"استوری آرشیو حذف‌شده: {deleted} | باقی‌مانده: {remaining}"
        if remaining:
            status += "\nنتیجهٔ آخرین درخواست مشخص نیست. قبل از تلاش دوباره آرشیو رو بررسی کن."
        if not progress.show(status, minimum_interval=1, wait=True):
            self.telegram.send(status)

    def finish_deletion(self, result, progress=None):
        deleted, skipped, remaining, uncertain = result
        status = f"حذف‌شده: {deleted} | ردشده: {skipped} | باقی‌مانده: {remaining}"
        if uncertain:
            status += "\nنتیجهٔ آخرین درخواست مشخص نیست. قبل از تلاش دوباره صندوق رو بررسی کن."
        elif remaining:
            status += "\nبررسی کامل نشد. برای ادامه دوباره صندوق رو بررسی کن."
        if not progress or not progress.show(status, minimum_interval=1, wait=True):
            self.telegram.send(status)

    def run_scan(self, mode, months):
        self.nonce = ""
        self.menu_nonce = ""
        if self.login_prompt_id or not self.session.is_file():
            self.telegram.send("اول ورود اینستاگرام رو کامل کن یا /cancel رو بفرست.")
            return
        progress = ProgressMessage(self.telegram)
        client = self.instagram()
        account = client.account_info()
        self.account_id = str(client.user_id)
        self.cutoff = cutoff_date(now_utc(), months)
        profile = client.last_json.get("user", {})
        professional = account.is_business or profile.get("account_type") in (2, 3, "2", "3")
        self.items = scan(client, self.cutoff, professional, progress.scan)
        if not self.items:
            status = "گفتگوی قابل حذف در این بازه پیدا نشد."
            if not progress.show(status, minimum_interval=1, wait=True):
                self.telegram.send(status)
            return
        if mode == "instant":
            result = delete_selected(client, self.items, self.cutoff, progress.deletion)
            self.finish_deletion(result, progress)
            return
        progress.show("خواندن صندوق کامل شد.", minimum_interval=1, wait=True)
        self.nonce = secrets.token_hex(8)
        self.selected = set(range(len(self.items)))
        self.page = 0
        self.message_id = None
        self.confirming = False
        self.preview()

    def instagram(self):
        client = Client()
        client.load_settings(self.session)
        if not client.user_id:
            raise RuntimeError("Instagram login required")
        return client

    def connection_status(self):
        if not self.session.is_file():
            self.telegram.send("⚪ روی این سرور نشست اینستاگرام ذخیره نشده. اول وارد حساب شو.")
            return
        try:
            client = self.instagram()
        except (OSError, ValueError, RuntimeError) as error:
            logging.warning("Instagram session could not be loaded (%s)", type(error).__name__)
            self.telegram.send("⚠️ نشست روی این سرور هست، ولی ربات نتونست بخونتش. دوباره وارد حساب شو.")
            return
        try:
            account = client.account_info()
            if str(account.pk) != str(client.user_id) or not account.username:
                raise ValueError("Instagram account identity mismatch")
        except LoginRequired:
            message = "🔴 اینستاگرام نشست ذخیره‌شده رو نپذیرفت. دوباره وارد حساب شو."
        except ChallengeError:
            message = "🟠 اینستاگرام برای این نشست تأیید می‌خواد. وضعیت ورود رو در اپ اینستاگرام بررسی کن."
        except (ClientThrottledError, PleaseWaitFewMinutes):
            message = "🟠 اینستاگرام فعلاً درخواست‌ها رو محدود کرده. کمی صبر کن و دوباره تست بزن."
        except ClientNeedsUpgradeError:
            message = "🟠 اینستاگرام نسخهٔ کلاینت ربات رو برای این درخواست قبول نکرد."
        except Exception as error:
            logging.warning("Instagram status check failed (%s)", type(error).__name__)
            message = f"🟠 اتصال به اینستاگرام تأیید نشد ({type(error).__name__})."
        else:
            message = f"🟢 اتصال به اینستاگرام تأیید شد. پیج فعال: @{account.username}"
        self.telegram.send(message)

    def preview(self):
        start = self.page * PAGE_SIZE
        rows = []
        for index, item in enumerate(self.items[start:start + PAGE_SIZE], start):
            marker = "✅" if index in self.selected else "⬜"
            date = item.timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d")
            rows.append([button(f"{marker} {date}  {item.title}", f"{self.nonce}:toggle:{index}")])
        pages = (len(self.items) + PAGE_SIZE - 1) // PAGE_SIZE
        navigation = []
        if self.page:
            navigation.append(button("صفحه قبل", f"{self.nonce}:prev"))
        if self.page + 1 < pages:
            navigation.append(button("صفحه بعد", f"{self.nonce}:next"))
        if navigation:
            rows.append(navigation)
        rows.append([button("مرور حذف", f"{self.nonce}:review"),
                     button("لغو", f"{self.nonce}:cancel")])
        self.render(
            f"{len(self.selected)} از {len(self.items)} گفتگو برای حذف انتخاب شده. "
            f"صفحه {self.page + 1} از {pages}.\n"
            f"آخرین پیام تا {self.cutoff:%Y-%m-%d %H:%M} UTC. برای تغییر انتخاب روی گفتگو بزن.",
            rows,
        )

    def render(self, body, rows):
        if self.message_id is None:
            self.message_id = self.telegram.send(body, rows)["message_id"]
            return
        self.telegram.call("editMessageText", chat_id=self.telegram.owner, message_id=self.message_id,
                           text=body, reply_markup={"inline_keyboard": rows})

    def callback(self, query):
        message = query.get("message", {})
        chat = message.get("chat", {})
        if query["from"]["id"] != self.telegram.owner or chat.get("type") != "private":
            return
        self.telegram.call("answerCallbackQuery", callback_query_id=query["id"])
        parts = query.get("data", "").split(":")
        if parts == ["status"]:
            self.connection_status()
            return
        if len(parts) >= 3 and self.menu_nonce and parts[1] == self.menu_nonce:
            if len(parts) == 3 and parts[0] == "story":
                action = parts[2]
                if action == "menu":
                    self.story_menu()
                elif action in map(str, STORY_PERIODS):
                    self.review_archive(int(action))
                elif action == "delete" and self.archive_plan:
                    self.confirm_archive_deletion()
                elif action == "cancel":
                    self.archive_plan = None
                    self.menu_nonce = ""
                    self.telegram.send("حذف استوری‌ها لغو شد.")
            elif len(parts) == 3 and parts[0] == "mode":
                if parts[2] == "back":
                    self.menu()
                elif parts[2] in ("review", "instant"):
                    self.show_periods(parts[2])
            elif (len(parts) == 4 and parts[0] == "age" and parts[2] in ("review", "instant")
                  and parts[3] in map(str, PERIODS)):
                self.run_scan(parts[2], int(parts[3]))
            return
        if not self.nonce or parts[0] != self.nonce or len(parts) < 2:
            return
        if message.get("message_id") != self.message_id:
            return
        action = parts[1]
        if action == "cancel":
            self.nonce = ""
            self.render("لغو شد.", [])
        elif self.confirming:
            if action == "back":
                self.confirming = False
                self.nonce = secrets.token_hex(8)
                self.preview()
            elif action == "delete":
                self.nonce = ""
                selected = [self.items[index] for index in sorted(self.selected)]
                self.render("در حال بررسی دوباره و حذف گفتگوهای تأییدشده…", [])
                client = self.instagram()
                if str(client.user_id) != self.account_id:
                    raise RuntimeError("Instagram account changed")
                self.finish_deletion(delete_selected(client, selected, self.cutoff))
        elif action == "toggle" and len(parts) == 3 and parts[2].isdigit():
            index = int(parts[2])
            start = self.page * PAGE_SIZE
            if start <= index < min(start + PAGE_SIZE, len(self.items)):
                self.selected.symmetric_difference_update({index})
                self.preview()
        elif action == "prev" and self.page:
            self.page -= 1
            self.preview()
        elif action == "next" and (self.page + 1) * PAGE_SIZE < len(self.items):
            self.page += 1
            self.preview()
        elif action == "review" and self.selected:
            self.confirming = True
            self.nonce = secrets.token_hex(8)
            self.render(f"کل {len(self.selected)} گفتگوی انتخاب‌شده از صندوق خودت حذف بشه؟", [
                [button("تأیید نهایی حذف", f"{self.nonce}:delete")],
                [button("برگشت", f"{self.nonce}:back"), button("لغو", f"{self.nonce}:cancel")],
            ])

    def handle(self, update):
        if "callback_query" in update:
            self.callback(update["callback_query"])
            return False
        message = update.get("message", {})
        if message.get("from", {}).get("id") != self.telegram.owner or message["chat"]["type"] != "private":
            return False
        if self.login_prompt_id and time.monotonic() >= self.login_deadline:
            self.reset_login()

        command = message.get("text", "").split("@", 1)[0].strip()
        reply_id = message.get("reply_to_message", {}).get("message_id")
        if command == "/status":
            self.connection_status()
        elif self.login_prompt_id and reply_id == self.login_prompt_id and command != "/cancel":
            self.receive_login(message)
        elif command == "/login":
            self.reset_login()
            self.nonce = ""
            self.menu_nonce = ""
            self.archive_plan = None
            self.prompt_login(
                "در پاسخ به همین پیام، نام کاربری اینستاگرام رو بفرست. "
                "چت ربات رمزگذاری سرتاسری نداره. برای ورود در ترمینال به‌جای ربات، /cancel رو بفرست."
            )
        elif command == "/cancel":
            self.reset_login()
            self.nonce = ""
            self.menu_nonce = ""
            self.archive_plan = None
            self.telegram.send("لغو شد.")
        elif command in ("/start", "/scan"):
            self.menu()
        elif command == "/stories":
            self.story_menu()
        elif command == "/update":
            self.reset_login()
            self.telegram.send("دارم نسخهٔ شاخهٔ تنظیم‌شده در گیت‌هاب رو بررسی می‌کنم…")
            return True
        return False

    def run(self, ready, previous_offset):
        offset = previous_offset
        while True:
            if self.login_prompt_id and time.monotonic() >= self.login_deadline:
                self.reset_login()
            try:
                updates = self.telegram.call("getUpdates", offset=offset, timeout=20,
                                             allowed_updates=["message", "callback_query"])
            except Exception as error:
                logging.warning("Telegram polling failed (%s)", type(error).__name__)
                time.sleep(5)
                continue
            if not ready.exists():
                ready.touch()
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    if self.handle(update):
                        # Acknowledge the update before the new process starts polling.
                        self.telegram.call("getUpdates", offset=offset, timeout=0, limit=1)
                        Path(os.environ["IG_OFFSET"]).write_text(str(offset), encoding="ascii")
                        return UPDATE_EXIT
                except Exception as error:
                    logging.warning("Request failed (%s)", type(error).__name__)
                    try:
                        self.telegram.send("درخواست کامل نشد. وضعیت نشست اینستاگرام و گزارش سرویس رو بررسی کن.")
                    except Exception:
                        logging.warning("Could not send request error")


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    state = Path(os.environ["IG_STATE"])
    session = state / "instagram.json"
    if sys.argv[1:2] == ["login"]:
        login(session)
        return 0
    telegram = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], int(os.environ["TELEGRAM_OWNER_ID"]))
    if sys.argv[1:2] == ["notice"]:
        telegram.send(sys.argv[2])
        return 0
    offset_path = Path(os.environ["IG_OFFSET"])
    offset = int(offset_path.read_text(encoding="ascii")) if offset_path.exists() else None
    return Bot(telegram, session).run(Path(os.environ["IG_READY"]), offset)


if __name__ == "__main__":
    sys.exit(main())
