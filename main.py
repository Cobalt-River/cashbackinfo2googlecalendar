"""
Скрипт для автоматической подстановки подходящих карт кэшбэка
в события Google Calendar.

Логика:
1. Читает cashback.json (твои карты с выбранными категориями на месяц).
2. Авторизуется в Google Calendar API через OAuth 2.0.
3. Берёт события текущего месяца из указанного календаря.
4. Для каждого события извлекает из описания:
   - название категории кэшбэка (текст до MCC-тега),
   - MCC-код (#5411) — опционально.
5. Поиск карт:
   - Если в описании есть текстовая категория — ищет карты с таким же
     названием категории на текущий месяц. Если указан MCC-тег,
     дополнительно сверяет его по mcc.json с категорией банка.
   - Если в описании **только** MCC-код (без текста категории) —
     определяет категорию по mcc.json и находит все подходящие карты.
   - Если нет ни категории, ни MCC — событие пропускается.
6. Добавляет (или обновляет) в описании события блок "💳 Кэшбэк:"
   с отсортированным по % списком карт.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]

# Русские названия месяцев (как в cashback.json)
MONTHS_RU = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]

MCC_TAG_PATTERN = re.compile(r"#(\d{4})(?!\d)")

# ---------------------------------------------------------------------------
# Загрузка конфига / данных
# ---------------------------------------------------------------------------

def load_json(path: str) -> dict | list:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_config(path: str = "config.json") -> dict:
    cfg = load_json(path)
    if not isinstance(cfg, dict):
        raise ValueError(f"{path} должен быть JSON-объектом")
    return cfg


# ---------------------------------------------------------------------------
# Обработка MCC кодов
# ---------------------------------------------------------------------------

def mcc_matches(mcc: int, codes: list[str]) -> bool:
    for code in codes:
        code = str(code).strip()
        if not code:
            continue
        if code == "*":
            return True
        if "-" in code:
            parts = code.split("-", 1)
            try:
                lo, hi = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if lo <= mcc <= hi:
                return True
        else:
            try:
                if int(code) == mcc:
                    return True
            except ValueError:
                continue
    return False


def find_card_mcc_codes(
    mcc_data: dict,
    bank_id: str,
    category_name: str,
) -> list[str] | None:
    bank_block = mcc_data.get(bank_id)
    if not bank_block:
        return None
    cats = bank_block.get("категории", {})
    cat = cats.get(category_name)
    if cat is None:
        return None
    codes = cat.get("MCC")
    if codes is None:
        return None
    return [str(c) for c in codes]


# ---------------------------------------------------------------------------
# Логика поиска подходящих карт
# ---------------------------------------------------------------------------

@dataclass
class MatchedCard:
    owner: str
    card_name: str
    category_name: str
    percentage: float
    emoji: str
    limit: str
    is_all_purchases: bool  # "Все покупки" — резервный вариант

    def format_line(self) -> str:
        limit_part = f" (лимит {self.limit})" if self.limit else ""
        return (
            f"• {self.card_name} ({self.owner}) — "
            f"{self.percentage:g}% {self.emoji} {self.category_name}{limit_part}"
        )


def find_cards_by_mcc(
    mcc_code: int,
    cashback: list[dict],
    month_name: str,
    year: str,
    mcc_data: dict,
) -> list[MatchedCard]:
    """Поиск карт по MCC-коду, когда в описании нет текстовой категории.

    Для каждой карты проверяет все её категории на текущий месяц
    и смотрит в mcc.json, подходит ли MCC-код для этой категории.
    """
    results: list[MatchedCard] = []

    for card in cashback:
        card_name = card.get("name", "") or card.get("bankId", "")
        owner = card.get("owner", "")

        for cat in card.get("categories", []):
            if not cat.get("isVisible", True):
                continue
            if cat.get("month") != month_name:
                continue
            if str(cat.get("year")) != str(year):
                continue

            cat_name = cat.get("name", "")
            percentage = float(cat.get("percentage") or 0)
            emoji = cat.get("emoji", "")
            limit = cat.get("limit", "") or ""

            # Проверяем MCC для этой категории в указанном банке
            bank_id = card.get("bankId", "")
            codes = find_card_mcc_codes(mcc_data, bank_id, cat_name)
            if codes is None or not mcc_matches(mcc_code, codes):
                continue

            results.append(
                MatchedCard(
                    owner=owner,
                    card_name=card_name,
                    category_name=cat_name,
                    percentage=percentage,
                    emoji=emoji,
                    limit=limit,
                    is_all_purchases=(cat_name == "Все покупки"),
                )
            )

    results.sort(key=lambda m: (m.is_all_purchases, -m.percentage))
    return results


def find_matching_cards(
    category: str,
    cashback: list[dict],
    month_name: str,
    year: str,
    mcc: int | None = None,
    mcc_data: dict | None = None,
) -> list[MatchedCard]:
    results: list[MatchedCard] = []

    for card in cashback:
        card_name = card.get("name", "") or card.get("bankId", "")
        owner = card.get("owner", "")

        for cat in card.get("categories", []):
            if not cat.get("isVisible", True):
                continue
            if cat.get("month") != month_name:
                continue
            if str(cat.get("year")) != str(year):
                continue

            cat_name = cat.get("name", "")
            if cat_name != category:
                continue

            percentage = float(cat.get("percentage") or 0)
            emoji = cat.get("emoji", "")
            limit = cat.get("limit", "") or ""

            if mcc is not None and mcc_data is not None:
                bank_id = card.get("bankId", "")
                codes = find_card_mcc_codes(mcc_data, bank_id, cat_name)
                if codes is None or not mcc_matches(mcc, codes):
                    continue

            results.append(
                MatchedCard(
                    owner=owner,
                    card_name=card_name,
                    category_name=cat_name,
                    percentage=percentage,
                    emoji=emoji,
                    limit=limit,
                    is_all_purchases=(cat_name == "Все покупки"),
                )
            )

    results.sort(key=lambda m: (m.is_all_purchases, -m.percentage))
    return results


# ---------------------------------------------------------------------------
# Google Calendar
# ---------------------------------------------------------------------------

def get_calendar_service(credentials_file: str, token_file: str):
    """Авторизация в Google Calendar API. При первом запуске
    откроет браузер для OAuth, далее использует token.json."""
    creds: Credentials | None = None

    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(credentials_file):
                raise FileNotFoundError(
                    f"Не найден {credentials_file}. Скачай его из Google Cloud "
                    f"Console (OAuth client ID, Desktop app)."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                credentials_file, SCOPES
            )
            creds = flow.run_local_server(port=0)
        with open(token_file, "w", encoding="utf-8") as f:
            f.write(creds.to_json())

    return build("calendar", "v3", credentials=creds)


def current_month_range() -> tuple[str, str, str, str]:
    """Возвращает (time_min_iso, time_max_iso, month_ru, year_str)
    для текущего месяца в локальной таймзоне."""
    now = datetime.now().astimezone()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)

    month_ru = MONTHS_RU[start.month - 1]
    year_str = str(start.year)

    # Google Calendar API ожидает RFC3339 с таймзоной.
    return (
        start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        month_ru,
        year_str,
    )


def fetch_events(service, calendar_id: str, time_min: str, time_max: str) -> list[dict]:
    events: list[dict] = []
    page_token = None
    while True:
        resp = service.events().list(
            calendarId=calendar_id,
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy="startTime",
            pageToken=page_token,
            maxResults=2500,
        ).execute()
        events.extend(resp.get("items", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return events


# ---------------------------------------------------------------------------
# Обновление описания события
# ---------------------------------------------------------------------------

def extract_category_from_description(description: str, marker: str) -> str | None:
    if not description:
        return None
    base = strip_existing_block(description, marker)
    clean = MCC_TAG_PATTERN.sub("", base).strip()
    return clean if clean else None


def extract_mcc_from_description(description: str, marker: str) -> int | None:
    if not description:
        return None
    base = strip_existing_block(description, marker)
    match = MCC_TAG_PATTERN.search(base)
    if not match:
        return None
    return int(match.group(1))


def build_cashback_block(cards: list[MatchedCard], marker: str) -> str:
    lines = [marker]
    if not cards:
        lines.append("• нет подходящих карт")
    else:
        for c in cards:
            lines.append(c.format_line())
    return "\n".join(lines)


# Регулярка для вырезания уже существующего блока кэшбэка из описания.
# Блок = строка с маркером + все подряд идущие строки, начинающиеся с "•" или "-".
def strip_existing_block(description: str, marker: str) -> str:
    if not description:
        return ""
    pattern = re.compile(
        rf"(?:\r?\n)*{re.escape(marker)}(?:\r?\n[ \t]*[•\-].*)*",
    )
    cleaned = pattern.sub("", description).rstrip()
    return cleaned


def merge_description(old_description: str, cashback_block: str) -> str:
    """Вставляет/обновляет блок кэшбэка в описании."""
    base = old_description or ""
    # Если в Calendar описание приходит как HTML (rarely), оставляем как есть —
    # Google отображает и plain-text корректно.
    if base.strip():
        return f"{base}\n\n{cashback_block}"
    return cashback_block


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    cfg = load_config()

    calendar_id = cfg["calendar_id"]
    if "ЗАМЕНИ" in calendar_id:
        print(
            "❌ В config.json не указан calendar_id. "
            "Открой config.json и вставь ID своего календаря.",
            file=sys.stderr,
        )
        return 1

    marker = cfg.get("cashback_block_marker", "💳 Кэшбэк:")
    min_percent = float(cfg.get("min_percentage", 0))

    cashback = load_json(cfg.get("cashback_file", "cashback.json"))
    mcc_data = load_json(cfg.get("mcc_file", "mcc.json"))

    if not isinstance(cashback, list):
        print("❌ cashback.json должен быть массивом карт", file=sys.stderr)
        return 1
    if not isinstance(mcc_data, dict):
        print("❌ mcc.json должен быть объектом", file=sys.stderr)
        return 1

    service = get_calendar_service(
        cfg.get("credentials_file", "credentials.json"),
        cfg.get("token_file", "token.json"),
    )

    time_min, time_max, month_ru, year_str = current_month_range()
    print(f"📅 Обрабатываю события за {month_ru} {year_str}")
    print(f"   ({time_min} — {time_max})")

    events = fetch_events(service, calendar_id, time_min, time_max)
    print(f"🔎 Найдено событий: {len(events)}")

    updated = 0
    skipped_no_category = 0
    skipped_no_match = 0

    for ev in events:
        title = ev.get("summary") or ""
        description = ev.get("description") or ""
        category = extract_category_from_description(description, marker)
        mcc_code = extract_mcc_from_description(description, marker)

        # Случай 1: в описании только MCC-код — ищем карты по нему
        if category is None and mcc_code is not None:
            cards = find_cards_by_mcc(
                mcc_code=mcc_code,
                cashback=cashback,
                month_name=month_ru,
                year=year_str,
                mcc_data=mcc_data,
            )
            cards = [c for c in cards if c.percentage >= min_percent]
            has_old_block = marker in description

            if not cards:
                skipped_no_match += 1
                if not has_old_block:
                    continue

            block = build_cashback_block(cards, marker)
            new_base = strip_existing_block(description, marker)
            new_desc = merge_description(new_base, block)

            if new_desc.strip() == description.strip():
                continue

            try:
                service.events().patch(
                    calendarId=calendar_id,
                    eventId=ev["id"],
                    body={"description": new_desc},
                ).execute()
                updated += 1
                print(f"✏️  «{title}» | MCC {mcc_code} → {len(cards)} карт(ы)")
            except HttpError as err:
                print(f"⚠️  Ошибка при обновлении {ev.get('id')}: {err}", file=sys.stderr)

        # Случай 2: есть текстовая категория — обычный поиск (с опциональной проверкой MCC)
        elif category is not None:
            cards = find_matching_cards(
                category=category,
                cashback=cashback,
                month_name=month_ru,
                year=year_str,
                mcc=mcc_code,
                mcc_data=mcc_data,
            )
            cards = [c for c in cards if c.percentage >= min_percent]

            has_old_block = marker in description

            if not cards:
                skipped_no_match += 1
                if not has_old_block:
                    continue

            block = build_cashback_block(cards, marker)
            new_base = strip_existing_block(description, marker)
            new_desc = merge_description(new_base, block)

            if new_desc.strip() == description.strip():
                continue

            try:
                service.events().patch(
                    calendarId=calendar_id,
                    eventId=ev["id"],
                    body={"description": new_desc},
                ).execute()
                updated += 1
                mcc_part = f" | MCC {mcc_code}" if mcc_code is not None else ""
                print(f"✏️  «{title}» | категория «{category}»{mcc_part} → {len(cards)} карт(ы)")
            except HttpError as err:
                print(f"⚠️  Ошибка при обновлении {ev.get('id')}: {err}", file=sys.stderr)

        # Случай 3: нет ни категории, ни MCC — пропускаем
        else:
            skipped_no_category += 1
            continue

    print(
        f"\n✅ Готово. Обновлено: {updated}, "
        f"без категории: {skipped_no_category}, "
        f"без подходящих карт: {skipped_no_match}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
