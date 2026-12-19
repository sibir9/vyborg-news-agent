import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

VK_API = "https://api.vk.com/method/wall.get"
VPOSTER_API = "https://vposter.ru/api/v3/method/posts.create"
VK_VERSION = "5.199"

MOSCOW = ZoneInfo("Europe/Moscow")
STATE_PATH = Path("data/seen.json")

# Получены из ссылок, присланных пользователем.
SOURCES = [
    "vyborgtv",
    "vyborgvk",
    "vvgazeta",
    "vyborgspb",
    "vyborgmuseum",
    "vyborg_group47",
    "vyborgint",
    "vbgregion",
    "vyborg_interesting",
    "gazeta.vyborg",
]

# Берём только новые записи не старше 4 часов.
MAX_AGE_HOURS = 4
MAX_ITEMS_IN_POST = 6
MAX_EXCERPT_CHARS = 420

# Безопасный список стоп-слов: только явные рекламные/спамовые маркеры.
# Общие слова (сегодня, погода, люди, деньги, утро и т.п.) намеренно исключены,
# чтобы не отсекать полезные новости.
STOP_WORDS = {
    # Явная реклама и маркировка
    "реклама", "erid", "инн", "промокод", "партнёр", "партнер",
    "партнёрская", "партнёрская программа", "партнерская",
    # Призывы к действию / подписка
    "подписывайтесь", "вступайте", "присоединяйся", "присоединяйтесь",
    "пишите в лс", "пиши в лс", "подробности в лс", "подробнее в лс",
    "писать в лс", "подробности в личку", "подробнее в личку",
    "писать в личку", "пишите в личку", "подробности в личные",
    "подробнее в личные", "писать в личные", "пишите в личные",
    "в лс", "л.с.", "личку", "личные сообщения",
    # Работа / заработок / займы
    "работа для вас", "ищу работу", "ищу вакансию", "без вложений",
    "выплаты ежедневно", "ежедневные выплаты", "успей заработать",
    "займ", "микрозайм", "кредит", "арбитраж", "удаленка", "удалённо",
    "удаленная", "удалённая", "предлагаю услуги",
    # Скидки / акции / бренды
    "скидки", "скидка", "акции", "акция", "бургер кинг", "бургеркинг",
    "теремок", "тинькофф", "яндекс", "алиэкспресс", "сбербанк", "сбер",
    # Сборы / пожертвования / реквизиты
    "пожертвования", "реквизиты", "qr", "сбор", "благотворительный",
    # Прочее спам-маркеры
    "заполнить анкету", "оставляй отклик", "анкету", "отвечаем каждому",
    "минут в день", "работаем для вас", "каждый понедельник",
    "каждую пятницу", "подпичики", "инфорг", "инфорги",
    "подробности в", "подробнее в", "пишите в", "пиши в",
}

session = requests.Session()
session.headers["User-Agent"] = "VyborgNewsAgent/1.0"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)

    if not STATE_PATH.exists():
        return {"seen": []}

    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data.get("seen"), list):
        raise RuntimeError("Некорректный формат data/seen.json")

    return data


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(STATE_PATH)


def get_wall_posts(domain, token):
    response = session.post(
        VK_API,
        data={
            "domain": domain,
            "count": 5,
            "v": VK_VERSION,
            "access_token": token,
        },
        timeout=25,
    )
    response.raise_for_status()

    payload = response.json()
    if "error" in payload:
        error = payload["error"]
        raise RuntimeError(
            f"VK {domain}: ошибка {error.get('error_code')}: "
            f"{error.get('error_msg')}"
        )

    return payload.get("response", {}).get("items", [])


def clean_text(text):
    # Убираем URL и простую разметку ссылок VK.
    text = re.sub(r"(?:https?://|vk\.ru/)\S+", "", text)
    text = re.sub(r"\[([^|\]]+)\|([^\]]+)\]", r"\2", text)
    return re.sub(r"\s+", " ", text).strip()


def is_spam(text):
    lowered = text.lower()
    for word in STOP_WORDS:
        # Для коротких слов и слов с символами ищем как подстроку,
        # для остальных — по границам слов.
        if len(word) <= 3 or any(ch in word for ch in "?@.:"):
            if word in lowered:
                return True
        else:
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered):
                return True
    return False


def collect_posts(token, known_keys):
    cutoff = datetime.now(MOSCOW) - timedelta(hours=MAX_AGE_HOURS)
    collected = []
    errors = []

    for domain in SOURCES:
        try:
            items = get_wall_posts(domain, token)

            for item in items:
                post_id = int(item.get("id", 0))
                owner_id = int(item.get("owner_id", 0))
                key = f"{owner_id}_{post_id}"

                if not post_id or key in known_keys:
                    continue

                created = datetime.fromtimestamp(
                    int(item.get("date", 0)),
                    tz=MOSCOW,
                )

                if created < cutoff:
                    continue

                text = clean_text(item.get("text", ""))
                if len(text) < 50:
                    continue

                if is_spam(text):
                    continue

                collected.append(
                    {
                        "key": key,
                        "source": domain,
                        "created": created,
                        "text": text,
                        "url": f"https://vk.com/wall{owner_id}_{post_id}",
                    }
                )

            time.sleep(0.35)

        except Exception as exc:
            errors.append(f"{domain}: {exc}")
            print(f"WARN: {domain}: {exc}", file=sys.stderr)

    if errors and not collected:
        print(
            "Не удалось получить новости. Состояние обработанных постов "
            "не изменено.",
            file=sys.stderr,
        )

    collected.sort(key=lambda post: post["created"], reverse=True)
    return collected, errors


def build_message(posts):
    lines = ["Новости Выборга и района — дайджест:\n"]

    for post in posts:
        excerpt = post["text"]
        if len(excerpt) > MAX_EXCERPT_CHARS:
            excerpt = excerpt[: MAX_EXCERPT_CHARS - 1].rsplit(" ", 1)[0] + "…"

        time_text = post["created"].strftime("%H:%M")
        lines.append(
            f"• {time_text}. {excerpt}\n"
            f"Источник: {post['url']}\n"
        )

    return "\n".join(lines).strip()


def next_publish_time(now):
    # Следующий слот по Москве: 07:00, 10:00, 13:00, 16:00 или 19:00.
    slots = (7, 10, 13, 16, 19)

    for hour in slots:
        slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot > now:
            return slot

    tomorrow = now + timedelta(days=1)
    return tomorrow.replace(hour=7, minute=0, second=0, microsecond=0)


def create_scheduled_post(message, token, group_id, publish_at):
    body = {
        "id_group": group_id,
        "type_social": "vk",
        "post_day": "oneraz",
        "date_post": publish_at.strftime("%Y-%m-%d %H:%M"),
        "name_autopost": "Новости Выборга — дайджест",
        "message": message,
    }

    response = session.post(
        VPOSTER_API,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=30,
    )
    response.raise_for_status()

    result = response.json()
    if result.get("error") or result.get("code") not in (None, "success"):
        raise RuntimeError(
            "Впостер не принял публикацию: "
            + json.dumps(result, ensure_ascii=False)[:1000]
        )

    return result


def main():
    vk_token = required_env("VK_READ_TOKEN")
    vposter_token = required_env("VPOSTER_TOKEN")
    group_id = required_env("TARGET_GROUP_ID")
    dry_run = os.environ.get("DRY_RUN", "true").lower() in {
        "1", "true", "yes"
    }

    state = load_state()
    known_keys = set(state["seen"])

    posts, errors = collect_posts(vk_token, known_keys)

    if not posts:
        print("Новых подходящих постов нет. Ничего не отправляю.")
        if errors:
            print(f"Ошибок источников: {len(errors)}")
        return

    batch = posts[:MAX_ITEMS_IN_POST]
    message = build_message(batch)
    publish_at = next_publish_time(datetime.now(MOSCOW))

    print(f"Найдено новых постов: {len(posts)}")
    print(f"В дайджест войдёт: {len(batch)}")
    print(f"Группа Впостера: {group_id}")
    print(f"Планируемое время по Москве: {publish_at:%Y-%m-%d %H:%M}")
    print("Предпросмотр текста:")
    print(message)

    if dry_run:
        print("\nDRY_RUN=true — публикация не отправлена.")
        return

    result = create_scheduled_post(
        message=message,
        token=vposter_token,
        group_id=group_id,
        publish_at=publish_at,
    )

    print("Впостер принял отложенную публикацию.")
    print(
        json.dumps(
            {
                "code": result.get("code"),
                "response": result.get("response"),
            },
            ensure_ascii=False,
        )[:2000]
    )

    state["seen"] = (state["seen"] + [post["key"] for post in batch])[-5000:]
    save_state(state)


if __name__ == "__main__":
    main()
