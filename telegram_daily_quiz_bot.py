#!/usr/bin/env python3
"""
ExamVeda: Gujarat Police Exam — Gujarati Daily Quiz & App Promotion Bot
Reads bilingual CSV question banks in this folder, extracts ONLY Gujarati
questions/options/explanations, auto-discovers all Telegram groups/channels
where the bot is added, and posts daily quiz polls + app promotion link.

Quick Start:
  1. Copy .env.example to .env and set TELEGRAM_BOT_TOKEN and PLAY_STORE_URL.
  2. Add your bot to your Telegram Groups / Channels.
     (Send any message or /start in each group so Telegram registers it, or
      list IDs in TELEGRAM_CHAT_IDS in .env.)
  3. Preview Gujarati questions locally without sending:
       python3 telegram_daily_quiz_bot.py --preview
  4. Discover & list all available groups:
       python3 telegram_daily_quiz_bot.py --sync-chats --list-chats
  5. Post today's Gujarati quiz + app promo link to ALL groups:
       python3 telegram_daily_quiz_bot.py --count 3
  6. Optional 24/7 listener mode (handles /start, /quiz, and daily schedule):
       python3 telegram_daily_quiz_bot.py --listen --daily-time 09:00 --count 3
"""

import argparse
import csv
import datetime
import glob
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "telegram_bot_state.json")
DEFAULT_ENV_PATH = os.path.join(BASE_DIR, ".env")
DEFAULT_PLAY_URL = "https://play.google.com/store/apps/details?id=com.examveda.gdconstable"

LETTER_TO_INDEX = {"A": 0, "B": 1, "C": 2, "D": 3}
GROUP_CHAT_TYPES = {"group", "supergroup", "channel"}


def load_dotenv(env_path: str = DEFAULT_ENV_PATH) -> None:
    """Load key=value pairs from .env if present (without overriding existing env vars)."""
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def load_state(state_path: str) -> dict:
    if not os.path.exists(state_path):
        return {
            "posted_ids": [],
            "chats": {},
            "last_update_id": 0,
            "last_daily_post_slots": [],
            "recent_topics": [],
        }
    with open(state_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("posted_ids", [])
    data.setdefault("chats", {})
    data.setdefault("last_update_id", 0)
    data.setdefault("last_daily_post_slots", [])
    data.setdefault("recent_topics", [])
    return data


def save_state(state_path: str, state: dict) -> None:
    tmp_path = state_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, state_path)


# ---------------------------------------------------------------------------
# Gujarati-only text extraction from bilingual CSVs
# ---------------------------------------------------------------------------

def clean_gujarati_topic(topic: str) -> str:
    text = (topic or "").strip()
    if " / " in text:
        text = text.split(" / ", 1)[0]
    return text.strip()


def clean_gujarati_question(question: str) -> str:
    text = (question or "").strip()
    # Split before English parenthetical block on a new line: "\n(English ...)"
    parts = re.split(r"\r?\n\s*\(", text, maxsplit=1)
    text = parts[0].strip()
    # Remove leading numeric tag like "[9037] "
    text = re.sub(r"^\[\d+\]\s*", "", text)
    return text.strip()


def clean_gujarati_option(option: str) -> str:
    text = (option or "").strip()
    if " / " in text:
        text = text.split(" / ", 1)[0]
    # Remove trailing English transliteration/translation in parentheses if present
    text = re.sub(r"\s*\([A-Za-z0-9\s\-'\".,!?/]+\)\s*$", "", text)
    return text.strip()


def clean_gujarati_explanation(explanation: str) -> str:
    text = (explanation or "").strip()
    parts = re.split(r"\r?\n\s*English\s*:", text, maxsplit=1, flags=re.IGNORECASE)
    text = parts[0].strip()
    text = re.sub(r"^ગુજરાતી\s*:\s*", "", text)
    return text.strip()


def load_gujarati_questions(csv_dir: str) -> list[dict]:
    """Load all eligible Gujarati-only questions from CSV files in csv_dir."""
    questions: list[dict] = []
    csv_files = sorted(glob.glob(os.path.join(csv_dir, "*.csv")))
    for path in csv_files:
        source_name = os.path.basename(path)
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for idx, row in enumerate(reader, 1):
                qid = (row.get("question_id") or f"{source_name}:{idx}").strip()
                ans = (row.get("answer") or "").strip().upper()
                if ans not in LETTER_TO_INDEX:
                    continue

                topic = clean_gujarati_topic(row.get("topic", ""))
                question = clean_gujarati_question(row.get("question", ""))
                options = [clean_gujarati_option(row.get(k, "")) for k in ("A", "B", "C", "D")]
                explanation = clean_gujarati_explanation(row.get("explanation", ""))

                poll_question = f"[{topic}] {question}" if topic else question
                if not question or any(not opt for opt in options):
                    continue
                # Telegram poll limits: question <= 300, option <= 100
                if len(poll_question) > 300 or any(len(opt) > 100 for opt in options):
                    continue

                questions.append({
                    "id": qid,
                    "source": source_name,
                    "topic": topic,
                    "question": question,
                    "poll_question": poll_question,
                    "options": options,
                    "correct_letter": ans,
                    "correct_index": LETTER_TO_INDEX[ans],
                    "explanation": explanation[:200],
                })
    return questions


def pick_daily_questions(all_questions: list[dict], count: int, state: dict) -> list[dict]:
    """Pick `count` questions from distinct sources and distinct topics, avoiding recent topics."""
    posted_set = set(state.get("posted_ids", []))
    available = [q for q in all_questions if q["id"] not in posted_set]
    if len(available) < count and all_questions:
        state["posted_ids"] = []
        available = list(all_questions)

    recent_topics = list(state.get("recent_topics", []))
    recent_set = set(recent_topics)

    random.shuffle(available)

    picked: list[dict] = []
    used_sources: set[str] = set()
    used_topics: set[str] = set()

    # Pass 1: Different source CSV AND different topic AND not in recent_topics
    for q in available:
        if len(picked) >= count:
            break
        if q["source"] not in used_sources and q["topic"] not in used_topics and q["topic"] not in recent_set:
            picked.append(q)
            used_sources.add(q["source"])
            used_topics.add(q["topic"])

    # Pass 2: Different source CSV AND different topic (allow recent_topics if needed)
    if len(picked) < count:
        for q in available:
            if len(picked) >= count:
                break
            if q["id"] not in {p["id"] for p in picked} and q["source"] not in used_sources and q["topic"] not in used_topics:
                picked.append(q)
                used_sources.add(q["source"])
                used_topics.add(q["topic"])

    # Pass 3: Different topic (even if same source CSV)
    if len(picked) < count:
        for q in available:
            if len(picked) >= count:
                break
            if q["id"] not in {p["id"] for p in picked} and q["topic"] not in used_topics:
                picked.append(q)
                used_topics.add(q["topic"])

    # Pass 4: Fallback if fewer than `count` topics remain
    if len(picked) < count:
        for q in available:
            if len(picked) >= count:
                break
            if q["id"] not in {p["id"] for p in picked}:
                picked.append(q)

    return picked


# ---------------------------------------------------------------------------
# Telegram Bot API helpers
# ---------------------------------------------------------------------------

def telegram_api(token: str, method: str, payload: dict | None = None, timeout: int = 30) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    while True:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if not result.get("ok"):
                    raise RuntimeError(f"Telegram API error on {method}: {result}")
                return result
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if e.code == 429:
                try:
                    retry_after = json.loads(body).get("parameters", {}).get("retry_after", 5)
                except Exception:
                    retry_after = 5
                time.sleep(float(retry_after) + 1.0)
                continue
            raise RuntimeError(f"HTTP {e.code} on {method}: {body}") from e


def register_chat(state: dict, chat: dict, active: bool = True) -> None:
    if not chat or "id" not in chat:
        return
    cid = str(chat["id"])
    chat_type = chat.get("type", "unknown")
    title = chat.get("title") or chat.get("username") or chat.get("first_name") or cid
    existing = state["chats"].get(cid, {})
    state["chats"][cid] = {
        "id": cid,
        "type": chat_type,
        "title": title,
        "username": chat.get("username", existing.get("username", "")),
        "active": active,
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }


def merge_env_chat_ids(state: dict) -> None:
    raw = os.environ.get("TELEGRAM_CHAT_IDS", "").strip()
    single = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    combined = ",".join(part for part in (raw, single) if part)
    for item in combined.split(","):
        cid = item.strip()
        if not cid:
            continue
        if cid not in state["chats"]:
            state["chats"][cid] = {
                "id": cid,
                "type": "channel" if cid.startswith("@") else "group",
                "title": cid,
                "username": cid.lstrip("@") if cid.startswith("@") else "",
                "active": True,
                "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }
        else:
            state["chats"][cid]["active"] = True


def sync_chats_from_updates(token: str, state: dict, poll_timeout: int = 0) -> list[dict]:
    """Fetch pending updates to discover all groups/channels and return raw updates."""
    offset = int(state.get("last_update_id", 0)) + 1
    res = telegram_api(
        token,
        "getUpdates",
        {
            "offset": offset,
            "timeout": poll_timeout,
            "allowed_updates": ["message", "edited_message", "channel_post", "my_chat_member"],
        },
        timeout=poll_timeout + 15,
    )
    updates = res.get("result", [])
    for upd in updates:
        uid = upd.get("update_id", 0)
        if uid > state.get("last_update_id", 0):
            state["last_update_id"] = uid

        # Track bot membership changes in groups/channels
        my_member = upd.get("my_chat_member")
        if my_member:
            chat = my_member.get("chat", {})
            new_status = my_member.get("new_chat_member", {}).get("status", "")
            is_active = new_status in ("member", "administrator", "creator")
            register_chat(state, chat, active=is_active)

        # Track any chat where a message or channel_post is seen
        for key in ("message", "edited_message", "channel_post"):
            msg = upd.get(key)
            if msg and "chat" in msg:
                register_chat(state, msg["chat"], active=True)

    return updates


def get_target_chats(state: dict, include_private: bool = False) -> list[dict]:
    merge_env_chat_ids(state)
    targets = []
    for info in state.get("chats", {}).values():
        if not info.get("active", True):
            continue
        ctype = info.get("type", "group")
        if include_private or ctype in GROUP_CHAT_TYPES or str(info["id"]).startswith("@"):
            targets.append(info)
    return targets


# ---------------------------------------------------------------------------
# Quiz & App Promotion Posting (100% Gujarati)
# ---------------------------------------------------------------------------

def build_promo_messages(count: int, play_url: str) -> tuple[str, str]:
    intro_text = (
        "🔥 *ExamVeda: ગુજરાત પોલીસ પરીક્ષા — દૈનિક ક્વિઝ*\n"
        f"આજના {count} મહત્વપૂર્ણ પ્રશ્નો ઉકેલો!\n"
        "સાચો જવાબ અને સમજૂતી જોવા માટે નીચેના વિકલ્પ પર ટૅપ કરો 👇"
    )
    outro_text = (
        "📲 *ગુજરાત પોલીસ કોન્સ્ટેબલ / PSI પરીક્ષાની સંપૂર્ણ તૈયારી માટે!*\n"
        "ગુજરાતી વ્યાકરણ, ગણિત અને રીઝનિંગના 3,800+ થી વધુ પ્રશ્નો, મોક ટેસ્ટ અને સમજૂતી સાથે પ્રેક્ટિસ કરો.\n\n"
        f"👉 ExamVeda એપ ડાઉનલોડ કરો: {play_url}"
    )
    return intro_text, outro_text


def post_quiz_to_chat(
    token: str,
    chat_id: str,
    questions: list[dict],
    play_url: str,
) -> None:
    intro_text, outro_text = build_promo_messages(len(questions), play_url)

    telegram_api(token, "sendMessage", {
        "chat_id": chat_id,
        "text": intro_text,
        "parse_mode": "Markdown",
    })
    time.sleep(0.4)

    promo_markup = {
        "inline_keyboard": [[{"text": "📲 ExamVeda એપ ડાઉનલોડ કરો", "url": play_url}]]
    }

    for q in questions:
        payload = {
            "chat_id": chat_id,
            "question": q["poll_question"],
            "options": q["options"],
            "type": "quiz",
            "correct_option_id": q["correct_index"],
            "is_anonymous": True,
            "reply_markup": promo_markup,
        }
        if q["explanation"]:
            payload["explanation"] = q["explanation"]
        telegram_api(token, "sendPoll", payload)
        time.sleep(0.5)

    telegram_api(token, "sendMessage", {
        "chat_id": chat_id,
        "text": outro_text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True,
        "reply_markup": promo_markup,
    })


def broadcast_quiz(
    token: str,
    state: dict,
    all_questions: list[dict],
    count: int,
    play_url: str,
    include_private: bool = False,
) -> tuple[int, int]:
    targets = get_target_chats(state, include_private=include_private)
    if not targets:
        print("No active groups/channels found. Add the bot to groups or set TELEGRAM_CHAT_IDS.")
        return 0, 0

    questions = pick_daily_questions(all_questions, count, state)
    if not questions:
        print("No eligible Gujarati questions found in CSVs.")
        return 0, 0

    sent_count = 0
    failed_count = 0
    for chat in targets:
        cid = chat["id"]
        title = chat.get("title", cid)
        try:
            post_quiz_to_chat(token, cid, questions, play_url)
            sent_count += 1
            print(f"[OK] Sent {len(questions)} Gujarati polls + promo to {title} ({cid})")
            time.sleep(1.0)
        except Exception as exc:
            failed_count += 1
            err_msg = str(exc)
            print(f"[FAIL] {title} ({cid}): {err_msg}")
            if any(s in err_msg.lower() for s in ("kicked", "chat not found", "bot is not a member", "forbidden")):
                if cid in state["chats"]:
                    state["chats"][cid]["active"] = False

    if sent_count > 0:
        posted = set(state.get("posted_ids", []))
        posted.update(q["id"] for q in questions)
        state["posted_ids"] = sorted(posted)
        recent = list(state.get("recent_topics", []))
        recent.extend(q["topic"] for q in questions if q.get("topic"))
        state["recent_topics"] = recent[-12:]

    return sent_count, failed_count


# ---------------------------------------------------------------------------
# Listener / Daemon Mode
# ---------------------------------------------------------------------------

def parse_daily_times(raw_times: str) -> list[str]:
    slots: list[str] = []
    for part in (raw_times or "").split(","):
        t = part.strip()
        if not t:
            continue
        if not re.match(r"^\d{1,2}:\d{2}$", t):
            raise ValueError(f"Invalid time format '{t}'. Expected HH:MM (e.g. 07:00,13:00,19:00).")
        hh, mm = map(int, t.split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"Invalid time value '{t}'.")
        slots.append(f"{hh:02d}:{mm:02d}")
    return sorted(set(slots))


def handle_listener(
    token: str,
    state_path: str,
    state: dict,
    all_questions: list[dict],
    count: int,
    play_url: str,
    daily_times: list[str],
    timezone_name: str,
    include_private: bool,
) -> None:
    tz = ZoneInfo(timezone_name)
    print("Bot listener started. Waiting for group updates & commands...")
    if daily_times:
        print(f"Daily auto-broadcast scheduled at {', '.join(daily_times)} ({timezone_name}) to all registered groups.")

    while True:
        try:
            updates = sync_chats_from_updates(token, state, poll_timeout=20)
            for upd in updates:
                msg = upd.get("message") or upd.get("channel_post")
                if not msg or "text" not in msg:
                    continue
                text = msg["text"].strip()
                cmd = text.split()[0].split("@")[0].lower()
                cid = str(msg["chat"]["id"])

                if cmd in ("/start", "/help"):
                    welcome = (
                        "🙏 *નમસ્તે! ExamVeda: ગુજરાત પોલીસ પરીક્ષા ક્વિઝ બોટમાં આપનું સ્વાગત છે.*\n\n"
                        "આ ગ્રુપ હવે દૈનિક ગુજરાતી ક્વિઝ (ગુજરાતી વ્યાકરણ, ગણિત, રીઝનિંગ) માટે રજીસ્ટર થઈ ગયું છે!\n\n"
                        "કમાન્ડ્સ:\n"
                        "• /quiz - અત્યારે જ નવી ગુજરાતી ક્વિઝ મેળવો\n"
                        "• /app - ExamVeda એપ ડાઉનલોડ લિંક\n"
                        "• /stats - બોટની માહિતી"
                    )
                    telegram_api(token, "sendMessage", {
                        "chat_id": cid,
                        "text": welcome,
                        "parse_mode": "Markdown",
                    })
                elif cmd == "/app":
                    _, outro = build_promo_messages(count, play_url)
                    telegram_api(token, "sendMessage", {
                        "chat_id": cid,
                        "text": outro,
                        "parse_mode": "Markdown",
                        "disable_web_page_preview": True,
                        "reply_markup": {
                            "inline_keyboard": [[{"text": "📲 ExamVeda એપ ડાઉનલોડ કરો", "url": play_url}]]
                        },
                    })
                elif cmd == "/quiz":
                    qs = pick_daily_questions(all_questions, count, state)
                    if qs:
                        post_quiz_to_chat(token, cid, qs, play_url)
                        posted = set(state.get("posted_ids", []))
                        posted.update(q["id"] for q in qs)
                        state["posted_ids"] = sorted(posted)
                elif cmd == "/stats":
                    active_groups = len(get_target_chats(state, include_private=include_private))
                    stats_msg = (
                        f"📊 *બોટ સ્ટેટસ*\n"
                        f"• કુલ ગુજરાતી પ્રશ્નો: {len(all_questions)}\n"
                        f"• પોસ્ટ થયેલા પ્રશ્નો: {len(state.get('posted_ids', []))}\n"
                        f"• જોડાયેલા ગ્રુપ્સ: {active_groups}"
                    )
                    telegram_api(token, "sendMessage", {
                        "chat_id": cid,
                        "text": stats_msg,
                        "parse_mode": "Markdown",
                    })

            # Check daily scheduled broadcast slots (fires within 5-min window of each HH:MM)
            if daily_times:
                now = datetime.datetime.now(tz)
                today_str = now.strftime("%Y-%m-%d")
                now_minutes = now.hour * 60 + now.minute
                posted_slots = set(state.get("last_daily_post_slots", []))

                for slot in daily_times:
                    slot_key = f"{today_str}@{slot}"
                    if slot_key in posted_slots:
                        continue
                    sh, sm = map(int, slot.split(":"))
                    slot_minutes = sh * 60 + sm
                    if 0 <= (now_minutes - slot_minutes) <= 5:
                        print(f"[{today_str} {now.strftime('%H:%M')} {timezone_name}] Running scheduled broadcast ({slot})...")
                        sent, _ = broadcast_quiz(token, state, all_questions, count, play_url, include_private)
                        if sent > 0:
                            posted_slots.add(slot_key)
                            # Keep only recent slots (last 30 entries)
                            state["last_daily_post_slots"] = sorted(posted_slots)[-30:]

            save_state(state_path, state)
        except KeyboardInterrupt:
            save_state(state_path, state)
            print("\nListener stopped.")
            break
        except Exception as exc:
            print(f"[WARN] Listener error: {exc}")
            time.sleep(5)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(description="Post Gujarati-only daily quiz polls & app promo to all Telegram groups.")
    parser.add_argument("--csv-dir", default=os.environ.get("CSV_DIR", BASE_DIR), help="Directory containing CSV question banks")
    parser.add_argument("--state-file", default=os.environ.get("BOT_STATE_FILE", DEFAULT_STATE_PATH), help="Path to state JSON file")
    parser.add_argument("--count", type=int, default=int(os.environ.get("QUIZ_COUNT", "3")), help="Number of polls per batch (default: 3)")
    parser.add_argument("--preview", action="store_true", help="Print Gujarati polls locally without sending to Telegram")
    parser.add_argument("--sync-chats", action="store_true", help="Sync available groups/channels from Telegram getUpdates")
    parser.add_argument("--list-chats", action="store_true", help="List all registered groups/channels and exit")
    parser.add_argument("--include-private", action="store_true", help="Also send to private user chats that messaged the bot")
    parser.add_argument("--listen", action="store_true", help="Run continuously to handle /quiz, /start and daily schedule")
    parser.add_argument("--daily-times", default=os.environ.get("DAILY_POST_TIMES", os.environ.get("DAILY_POST_TIME", "07:00,13:00,19:00")), help="Comma-separated HH:MM (24h) daily broadcast times in --listen mode (default: 07:00,13:00,19:00)")
    parser.add_argument("--timezone", default=os.environ.get("TIMEZONE", "Asia/Kolkata"), help="Timezone for --daily-times (default: Asia/Kolkata)")
    args = parser.parse_args()

    state = load_state(args.state_file)
    all_questions = load_gujarati_questions(args.csv_dir)
    play_url = os.environ.get("PLAY_STORE_URL", DEFAULT_PLAY_URL).strip() or DEFAULT_PLAY_URL

    if args.preview:
        questions = pick_daily_questions(all_questions, args.count, state)
        intro_text, outro_text = build_promo_messages(len(questions), play_url)
        print(f"Loaded {len(all_questions)} Gujarati questions from {args.csv_dir}\n")
        print("=== INTRO ===\n" + intro_text + "\n")
        for idx, q in enumerate(questions, 1):
            print(f"=== POLL {idx} [{q['source']}] (ID {q['id']}) ===")
            print("Q:", q["poll_question"])
            print("Options:", q["options"])
            print("Correct:", q["correct_letter"], "| Explanation:", q["explanation"])
            print()
        print("=== OUTRO (APP PROMO) ===\n" + outro_text)
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN is not set.\n"
            "Copy .env.example to .env in /mnt/d/ads and set TELEGRAM_BOT_TOKEN=..."
        )

    if args.sync_chats or not args.list_chats:
        try:
            sync_chats_from_updates(token, state, poll_timeout=0)
            save_state(args.state_file, state)
        except Exception as exc:
            print(f"[WARN] Could not sync updates: {exc}")

    if args.list_chats:
        targets = get_target_chats(state, include_private=args.include_private)
        print(f"Registered active chats ({len(targets)}):")
        for c in targets:
            print(f"  - {c['id']} | {c['type']} | {c['title']}")
        return

    if args.listen:
        daily_times = parse_daily_times(args.daily_times)
        handle_listener(
            token=token,
            state_path=args.state_file,
            state=state,
            all_questions=all_questions,
            count=args.count,
            play_url=play_url,
            daily_times=daily_times,
            timezone_name=args.timezone,
            include_private=args.include_private,
        )
        return

    sent, failed = broadcast_quiz(
        token=token,
        state=state,
        all_questions=all_questions,
        count=args.count,
        play_url=play_url,
        include_private=args.include_private,
    )
    save_state(args.state_file, state)
    print(f"Done. Sent to {sent} chat(s), failed {failed} chat(s).")


if __name__ == "__main__":
    main()
