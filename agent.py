import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

VK_API = "https://api.vk.com/method/wall.get"
VK_VERSION = "5.199"

MOSCOW = ZoneInfo("Europe/Moscow")
STATE_PATH = Path("data/seen.json")

SOURCES = [
    "vyborgtv", "vyborgvk", "vvgazeta", "vyborgspb", "vyborgmuseum",
    "vyborg_group47", "vyborgint", "my_city_viborg", "vyborg_interesting", "-219877253", "vsem.besplatno", "viborg_i_rayon", "viiborg", "gazeta.vyborg",
]

MAX_AGE_HOURS = 24
MAX_CANDIDATES = 10

SLOTS = ((7, 0), (9, 0), (11, 0), (12, 0), (13, 0), (14, 0), (15,38),(19, 0))
SLOT_WINDOW_MINUTES = 15

STOP_WORDS = {
    "реклама","бпла","ракетной","ракетная","erid", "инн", "промокод", "партнёр", "партнер",
    "партнёрская", "партнёрская программа", "партнерская",
    "подписывайтесь", "вступайте", "присоединяйся", "присоединяйтесь",
    "пишите в лс", "пиши в лс", "подробности в лс", "подробнее в лс",
    "писать в лс", "подробности в личку", "подробнее в личку",
    "писать в личку", "пишите в личку", "подробности в личные",
    "подробнее в личные", "писать в личные", "пишите в личные",
    "в лс", "л.с.", "личку", "личные сообщения",
    "работа для вас", "ищу работу", "ищу вакансию", "без вложений",
    "выплаты ежедневно", "ежедневные выплаты", "успей заработать",
    "займ", "микрозайм", "кредит", "арбитраж", "удаленка", "удалённо",
    "удаленная", "удалённая", "предлагаю услуги",
    "скидки", "скидка", "акции", "акция", "бургер кинг", "бургеркинг",
    "теремок", "тинькофф", "яндекс", "алиэкспресс", "сбербанк", "сбер",
    "пожертвования", "реквизиты", "qr", "сбор", "благотворительный",
    "заполнить анкету", "оставляй отклик", "анкету", "отвечаем каждому",
    "минут в день", "работаем для вас", "каждый понедельник",
    "каждую пятницу", "подпичики", "инфорг", "инфорги",
    "подробности в", "подробнее в", "пишите в", "пиши в",
}

# ---------- Чувствительные темы: не идут в LLM и не получают картинку ----------

SENSITIVE_WORDS = {
    "политик", "выборы", "митинг", "протест", "война", "сво", "украин",
    "дтп", "авария", "погиб", "убийств", "пожар", "взрыв", "теракт",
    "суд", "приговор", "уголовн", "розыск", "мошенник",
    "криминал", "ограблен", "нападен", "труп", "конфликт",
}

NO_IMAGE_WORDS = {
    "дтп", "авария", "парк", "аварии", "аварий", "столкновение", "наезд",
    "пострадал", "пострадали", "пострадавших", "погиб", "погибли",
    "погибших", "травм", "травмы", "скорая", "госавтоинспекция", "гибдд",
    "пожар", "возгорание", "взрыв", "чп", "происшествие",
    "убийство", "нападение", "ограбление", "кража", "мошенник",
    "розыск", "пропал", "пропала", "пропали",
    "суд", "приговор", "осудил", "уголовное",
}

LOCATION_RE = re.compile(
    r"(?<!\w)(?:ул\.?|улица|улице|улицу|улицы|"
    r"пер\.?|переулок|переулке|переулка|"
    r"пл\.?|площадь|площади|площадью|"
    r"пр-т|пр\.?|проспект|проспекте|проспекта|"
    r"ш\.?|шоссе|"
    r"наб\.?|набережная|набережной|"
    r"бул\.?|бульвар|бульваре|"
    r"проезд|тупик|аллея|аллее|"
    r"д\.\s*\d+|дом\s+\d+|корп\.?\s*\d+|к\.\s*\d+)"
    r"(?!\w)",
    flags=re.IGNORECASE,
)

NAME_RE = re.compile(
    r"(?<![.!?]\s)(?<!\w)[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}(?:\s+[А-ЯЁ][а-яё]{2,})?"
)

NAME_ALLOWLIST = {
    "Выборг", "Выборгский", "Ленинградский", "Санкт-Петербург",
    "Петербург", "Россия", "Российская", "Федерация",
    "День", "Новый", "Год", "Великая", "Отечественная",
    "Красная", "Площадь", "Улица", "Проспект", "Набережная",
}

STYLE_SUFFIX = (
    " Photorealistic photograph, natural lighting, documentary style, realistic, high detail. "
    "No cartoon, no illustration, no drawing, no painting, no 3D render, no anime. "
    "No text, no letters, no numbers, no logos, no watermarks."
)

session = requests.Session()
session.headers["User-Agent"] = "VyborgNewsAgent/9.2"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


def should_skip_image(text):
    lowered = text.lower()

    for word in NO_IMAGE_WORDS:
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered):
            return True, f"тема: {word}"

    m = LOCATION_RE.search(text)
    if m:
        return True, f"локация: {m.group(0)}"

    for m in NAME_RE.finditer(text):
        phrase = m.group(0)
        words = phrase.split()
        if any(w in NAME_ALLOWLIST for w in words):
            continue
        if all(len(w) >= 3 for w in words):
            return True, f"имя: {phrase}"

    return False, ""


def is_sensitive(text):
    lowered = text.lower()
    for w in SENSITIVE_WORDS:
        if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", lowered):
            return True
    return False


# ---------- MCP ----------

def _parse_mcp_response(resp):
    text = resp.text
    if text.lstrip().startswith("{"):
        return resp.json()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    return json.loads(payload)
                except json.JSONDecodeError:
                    continue
    raise RuntimeError(f"Не удалось распарсить MCP-ответ: {text[:500]}")


def mcp_post(url, token, payload, timeout=60):
    resp = session.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json=payload,
        timeout=timeout,
    )
    resp.raise_for_status()
    return _parse_mcp_response(resp)


def mcp_call(url, token, tool_name, arguments, timeout=120):
    data = mcp_post(url, token, {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }, timeout=timeout)
    if "error" in data:
        raise RuntimeError(f"MCP error ({tool_name}): {data['error']}")
    return data.get("result", {})


def mcp_text(result):
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list) and content:
            return content[0].get("text", "")
        if "structuredContent" in result:
            return json.dumps(result["structuredContent"], ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


# ---------- Состояние ----------

def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        return {"seen": [], "topics": []}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data.get("seen"), list):
        raise RuntimeError("Некорректный формат data/seen.json")
    if "topics" not in data or not isinstance(data["topics"], list):
        data["topics"] = []
    return data


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(STATE_PATH)


# ---------- VK ----------

def get_wall_posts(domain, token):
    response = session.post(
        VK_API,
        data={"domain": domain, "count": 5, "v": VK_VERSION, "access_token": token},
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    if "error" in payload:
        error = payload["error"]
        raise RuntimeError(f"VK {domain}: ошибка {error.get('error_code')}: {error.get('error_msg')}")
    return payload.get("response", {}).get("items", [])


def clean_text(text):
    text = re.sub(r"(?:https?://|vk\.ru/)\S+", "", text)
    text = re.sub(r"\[([^|\]]+)\|([^\]]+)\]", r"\2", text)
    return re.sub(r"\s+", " ", text).strip()


def is_spam(text):
    if "?" in text:
        return True
    lowered = text.lower()
    for word in STOP_WORDS:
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

                created = datetime.fromtimestamp(int(item.get("date", 0)), tz=MOSCOW)
                if created < cutoff:
                    continue

                text = clean_text(item.get("text", ""))
                if len(text) < 50 or is_spam(text):
                    continue

                collected.append({
                    "key": key,
                    "source": domain,
                    "created": created,
                    "text": text,
                    "url": f"https://vk.com/wall{owner_id}_{post_id}",
                })
            time.sleep(0.35)
        except Exception as exc:
            errors.append(f"{domain}: {exc}")
            print(f"WARN: {domain}: {exc}", file=sys.stderr)

    collected.sort(key=lambda post: post["created"], reverse=True)
    return collected, errors


def prefilter_sensitive(posts):
    result = []
    for p in posts:
        if is_sensitive(p["text"]):
            print(f"Prefilter: пропущен чувствительный пост {p['key']}")
            continue
        result.append(p)
    return result


def cluster_posts(posts, threshold=0.35):
    """Грубая кластеризация по пересечению слов (Jaccard)."""
    clusters = []
    for post in posts:
        words = set(re.findall(r"[а-яёa-z]{4,}", post["text"].lower()))
        placed = False
        for cluster in clusters:
            c_words = cluster["words"]
            if not words or not c_words:
                continue
            jaccard = len(words & c_words) / len(words | c_words)
            if jaccard >= threshold:
                cluster["posts"].append(post)
                cluster["words"] |= words
                placed = True
                break
        if not placed:
            clusters.append({"words": words, "posts": [post]})
    return [c["posts"][0] for c in clusters]


# ---------- Время ----------

def slot_key(dt):
    return f"{dt:%Y-%m-%d}_{dt.hour:02d}:{dt.minute:02d}"


def current_slot(now):
    for hour, minute in SLOTS:
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot <= now <= slot + timedelta(minutes=SLOT_WINDOW_MINUTES):
            return slot
    return None


def next_publish_time(now):
    for hour, minute in SLOTS:
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot > now:
            return slot
    tomorrow = now + timedelta(days=1)
    return tomorrow.replace(hour=SLOTS[0][0], minute=SLOTS[0][1], second=0, microsecond=0)


# ---------- Vibe ----------

def is_vibe_error(raw):
    return '"status":"error"' in raw or '"status": "error"' in raw


def vibe_generate_text(vibe_url, vibe_token, model, prompt, max_tokens=1024):
    args = {
        "type": "text",
        "model": model,
        "prompt": prompt,
        "max_tokens": max_tokens,
        "idempotency_key": str(uuid.uuid4()),
    }

    est = mcp_call(vibe_url, vibe_token, "estimate_generation", {
        "type": "text", "model": model, "prompt": prompt,
    }, timeout=60)
    print(f"[VIBE estimate text] {mcp_text(est)[:500]}")

    gen = mcp_call(vibe_url, vibe_token, "generate_content", args, timeout=120)
    gen_text = mcp_text(gen)
    print(f"[VIBE generate_content text] {gen_text[:500]}")

    try:
        data = json.loads(gen_text)
        for key in ("text", "content", "result", "output"):
            if isinstance(data.get(key), str):
                return data[key]
        if isinstance(data.get("data"), dict):
            for key in ("text", "content", "result", "output"):
                if isinstance(data["data"].get(key), str):
                    return data["data"][key]
        return gen_text
    except json.JSONDecodeError:
        return gen_text


def vibe_generate_text_retry(vibe_url, vibe_token, model, prompt, max_tokens=1024, attempts=3):
    last_raw = ""
    for i in range(attempts):
        try:
            last_raw = vibe_generate_text(vibe_url, vibe_token, model, prompt, max_tokens=max_tokens)
        except requests.exceptions.ReadTimeout:
            print(f"[VIBE text retry {i+1}/{attempts}] timeout, пауза 15 сек...")
            time.sleep(15)
            continue

        if not is_vibe_error(last_raw):
            return last_raw

        if "generation_failed" in last_raw:
            print(f"[VIBE text retry {i+1}/{attempts}] generation_failed, пауза 20 сек...")
            time.sleep(20)
            continue

        print(f"[VIBE text] неретраибельная ошибка: {last_raw[:200]}")
        return last_raw

    return last_raw


def vibe_generate_image(vibe_url, vibe_token, model, prompt, params=None, poll_timeout=300):
    args = {
        "type": "image",
        "model": model,
        "prompt": prompt,
        "idempotency_key": str(uuid.uuid4()),
    }
    if params:
        args["params"] = params

    est = mcp_call(vibe_url, vibe_token, "estimate_generation", {
        "type": "image", "model": model, "prompt": prompt, "params": params or {},
    }, timeout=60)
    print(f"[VIBE estimate image] {mcp_text(est)[:500]}")

    for attempt in range(2):
        try:
            gen = mcp_call(vibe_url, vibe_token, "generate_content", args, timeout=90)
            break
        except requests.exceptions.ReadTimeout:
            print(f"[VIBE generate_content image] timeout, попытка {attempt + 1}/2")
            if attempt == 1:
                raise
            time.sleep(10)
    gen_text = mcp_text(gen)
    print(f"[VIBE generate_content image] {gen_text[:500]}")

    if is_vibe_error(gen_text):
        raise RuntimeError(f"Vibe API вернул ошибку при генерации картинки: {gen_text[:500]}")

    gen_id = None
    m = re.search(r'"generation_id"\s*:\s*(\d+)', gen_text)
    if m:
        gen_id = int(m.group(1))
    if not gen_id:
        m = re.search(r'"id"\s*:\s*(\d+)', gen_text)
        if m:
            gen_id = int(m.group(1))
    if not gen_id:
        raise RuntimeError(f"Не удалось найти generation_id: {gen_text[:500]}")

    deadline = time.time() + poll_timeout
    while time.time() < deadline:
        try:
            status = mcp_call(vibe_url, vibe_token, "get_generation_status", {"id": gen_id}, timeout=90)
        except requests.exceptions.ReadTimeout:
            print(f"[VIBE status {gen_id}] timeout, повтор через 12 сек")
            time.sleep(12)
            continue
        except Exception as exc:
            print(f"[VIBE status {gen_id}] ошибка: {exc}", file=sys.stderr)
            time.sleep(12)
            continue

        status_text = mcp_text(status)
        print(f"[VIBE status {gen_id}] {status_text[:400]}")
        if '"status"' in status_text and '"processing"' not in status_text and '"queued"' not in status_text:
            return status_text
        time.sleep(12)
    raise RuntimeError(f"Генерация {gen_id} не завершилась за {poll_timeout} сек")


# ---------- Дедупликация инфоповодов ----------

def parse_json_block(raw):
    """Извлекает JSON из ответа модели, снимая markdown-обёртки."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    m = re.search(r"\{.*\}", cleaned, flags=re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def extract_topic_fingerprint(vibe_url, vibe_token, text_model, message):
    prompt = (
        "Ты — редактор. Дан новостной текст. Верни строго JSON без markdown:\n"
        '{"title": "<краткое название инфоповода, 5-10 слов>", '
        '"entities": ["<сущность1>", "<сущность2>", "..."]}\n'
        "Сущности — имена собственные, названия мест, организаций, событий, "
        "которые идентифицируют именно этот инфоповод. Не включай общие слова.\n\n"
        f"Текст:\n{message}"
    )
    raw = vibe_generate_text_retry(vibe_url, vibe_token, text_model, prompt, max_tokens=256, attempts=2)
    if is_vibe_error(raw):
        print(f"[fingerprint] модель вернула ошибку: {raw[:200]}")
        return {"title": message[:80], "entities": []}
    data = parse_json_block(raw)
    if not isinstance(data, dict):
        return {"title": message[:80], "entities": []}
    return {
        "title": str(data.get("title", ""))[:120],
        "entities": [str(e) for e in data.get("entities", []) if e][:10],
    }


def is_topic_duplicate(new_title, new_entities, topics, lookback_days=14):
    cutoff = datetime.now(MOSCOW) - timedelta(days=lookback_days)
    new_entities_lower = {e.lower() for e in new_entities}
    new_title_lower = new_title.lower()

    for t in topics:
        try:
            t_date = datetime.strptime(t.get("date", ""), "%Y-%m-%d").replace(tzinfo=MOSCOW)
        except ValueError:
            continue
        if t_date < cutoff:
            continue

        old_entities_lower = {e.lower() for e in t.get("entities", [])}
        if old_entities_lower and new_entities_lower:
            overlap = new_entities_lower & old_entities_lower
            if len(overlap) >= 2 or (len(overlap) / max(1, len(new_entities_lower)) >= 0.5):
                print(f"Дубль темы: пересечение {overlap} с '{t.get('title')}'")
                return True

        old_words = set(re.findall(r"[а-яёa-z]{4,}", t.get("title", "").lower()))
        new_words = set(re.findall(r"[а-яёa-z]{4,}", new_title_lower))
        if old_words and new_words:
            jaccard = len(old_words & new_words) / len(old_words | new_words)
            if jaccard >= 0.6:
                print(f"Дубль темы по названию (Jaccard={jaccard:.2f}): '{t.get('title')}'")
                return True

    return False


# ---------- Выбор и переписывание (разделённые запросы) ----------

def select_post_index(vibe_url, vibe_token, text_model, posts):
    """Запрос 1: только выбор номера поста."""
    numbered = "\n".join(f"[{i}] {p['text'][:300]}" for i, p in enumerate(posts))
    prompt = (
        "Выбери один нейтральный информативный пост из списка. "
        "Не выбирай: политику, происшествия, криминал, рекламу, спам.\n\n"
        f"{numbered}\n\n"
        "Верни только номер поста (одно число)."
    )
    raw = vibe_generate_text_retry(vibe_url, vibe_token, text_model, prompt, max_tokens=16, attempts=3)

    if is_vibe_error(raw):
        return None, raw

    m = re.search(r"\b(\d+)\b", raw)
    if not m:
        return None, raw

    idx = int(m.group(1))
    if idx < 0 or idx >= len(posts):
        return None, raw
    return idx, raw


def rewrite_post(vibe_url, vibe_token, text_model, post_text):
    """Запрос 2: только переписывание выбранного поста."""
    prompt = (
        "Перепиши этот текст в нейтральном новостном стиле на русском, "
        "2–3 предложения, без эмодзи. Разбей на 2–3 абзаца через пустую строку.\n\n"
        f"{post_text[:800]}\n\n"
        "Верни только текст, без пояснений и markdown."
    )
    raw = vibe_generate_text_retry(vibe_url, vibe_token, text_model, prompt, max_tokens=512, attempts=3)
    if is_vibe_error(raw):
        return None, raw
    text = raw.strip().strip('"').strip()
    if not text:
        return None, raw
    return text, raw


def generate_image_prompt(vibe_url, vibe_token, text_model, message):
    """Запрос 3: только сюжет для картинки, без стилевых требований."""
    prompt = (
        "Придумай короткий промпт на английском для фотореалистичной иллюстрации к новости. "
        "Опиши сюжет: что на картинке, кто, где, какое время суток. "
        "Не добавляй стилевых требований — они будут добавлены отдельно.\n\n"
        f"Новость:\n{message}\n\n"
        "Верни только промпт на английском, без пояснений."
    )
    raw = vibe_generate_text_retry(vibe_url, vibe_token, text_model, prompt, max_tokens=256, attempts=3)
    if is_vibe_error(raw):
        return None, raw
    prompt_en = raw.strip().strip('"').strip()
    if not prompt_en:
        return None, raw
    return prompt_en, raw


# ---------- Создание поста с обходом занятых слотов ----------

def create_post_with_fallback(vposter_url, vposter_token, group_id, message, attachments_json=None, max_attempts=5):
    """Пробует создать пост на ближайшие слоты, пропуская занятые (409)."""
    now = datetime.now(MOSCOW)
    tried = set()
    for _ in range(max_attempts):
        publish_at = next_publish_time(now)
        slot_str = publish_at.strftime("%Y-%m-%d %H:%M")
        if slot_str in tried:
            break
        tried.add(slot_str)

        create_args = {
            "id_group": group_id,
            "type_social": "vk",
            "post_day": "oneraz",
            "date_post": slot_str,
            "name_autopost": "Новости Выборга — ИИ",
            "message": message,
        }
        if attachments_json:
            create_args["attachments_json"] = attachments_json

        try:
            create = mcp_call(vposter_url, vposter_token, "posts_create", create_args, timeout=60)
            create_text = mcp_text(create)
            print(f"[VPOSTER create] {create_text[:1000]}")
            if '"error"' in create_text and "409" in create_text:
                print(f"Слот {slot_str} занят (409), пробуем следующий...")
                now = publish_at
                continue
            return create_text
        except Exception as exc:
            print(f"[VPOSTER create] ошибка на слоте {slot_str}: {exc}", file=sys.stderr)
            now = publish_at
            continue

    raise RuntimeError("Не удалось создать пост ни на один из ближайших слотов")


# ---------- Основной сценарий ----------

def main():
    vk_token = required_env("VK_READ_TOKEN")
    vposter_token = required_env("VPOSTER_TOKEN")
    vposter_url = os.environ.get("VPOSTER_MCP_URL", "https://vposter.ru/api/mcp")
    group_id = required_env("TARGET_GROUP_ID")
    vibe_url = required_env("SPA_BASE_URL")
    vibe_token = required_env("SPA_ACCESS_TOKEN")
    dry_run = os.environ.get("DRY_RUN", "true").lower() in {"1", "true", "yes"}

    text_model = os.environ.get("VIBE_TEXT_MODEL", "39e/aliceai-llm").strip()
    image_model = os.environ.get("VIBE_IMAGE_MODEL", "gpt-image-2.5-flare").strip()
    image_ref_url = os.environ.get("VIBE_IMAGE_REF_URL", "").strip()

    now = datetime.now(MOSCOW)
    slot = current_slot(now)
    if not slot:
        print(f"Не слот публикации ({now:%H:%M}). Выходим.")
        return

    state = load_state()
    if state.get("last_slot") == slot_key(slot):
        print(f"Слот {slot_key(slot)} уже отработан. Выходим.")
        return

    known_keys = set(state["seen"])
    posts, errors = collect_posts(vk_token, known_keys)
    if not posts:
        print("Новых подходящих постов нет.")
        if errors:
            print(f"Ошибок источников: {len(errors)}")
        return

    print(f"Найдено постов-кандидатов: {len(posts)}")

    posts = prefilter_sensitive(posts)
    print(f"После prefilter: {len(posts)}")

    if not posts:
        print("После prefilter не осталось постов. Пропускаем слот.")
        state["last_slot"] = slot_key(slot)
        save_state(state)
        return

    posts = cluster_posts(posts)
    print(f"После кластеризации: {len(posts)} уникальных инфоповодов")

    posts = posts[:MAX_CANDIDATES]
    print(f"Лимит кандидатов: {len(posts)}")

    # 1) Выбор поста (отдельный запрос)
    selected_idx, raw_select = select_post_index(vibe_url, vibe_token, text_model, posts)
    if selected_idx is None:
        print(f"Не удалось выбрать пост. Ответ: {raw_select[:300]}")
        state["last_slot"] = slot_key(slot)
        save_state(state)
        return

    selected_post = posts[selected_idx]
    print(f"Выбрана новость: {selected_post['key']}")

    # 2) Переписывание (отдельный запрос)
    message, raw_rewrite = rewrite_post(vibe_url, vibe_token, text_model, selected_post["text"])
    if not message:
        print(f"Не удалось переписать текст. Ответ: {raw_rewrite[:300]}")
        state["last_slot"] = slot_key(slot)
        save_state(state)
        return

    print(f"Текст:\n{message}")

    # --- проверка на дубль инфоповода ---
    fingerprint = extract_topic_fingerprint(vibe_url, vibe_token, text_model, message)
    print(f"Отпечаток темы: {fingerprint}")

    if is_topic_duplicate(fingerprint["title"], fingerprint["entities"], state.get("topics", [])):
        print("Инфоповод уже публиковался за последние 14 дней — пропускаем слот.")
        state["last_slot"] = slot_key(slot)
        save_state(state)
        return

    # 3) Промпт для картинки (отдельный запрос)
    skip_image, skip_reason = should_skip_image(message)
    image_prompt = ""
    if skip_image:
        print(f"Картинка не генерируется: {skip_reason}")
    else:
        prompt_en, raw_img_prompt = generate_image_prompt(vibe_url, vibe_token, text_model, message)
        if prompt_en:
            image_prompt = prompt_en + STYLE_SUFFIX
            print(f"Промпт картинки: {image_prompt}")
        else:
            print(f"Не удалось сгенерировать промпт картинки: {raw_img_prompt[:200]}")
            print("Публикуем без картинки.")

    if dry_run:
        print("\nDRY_RUN=true — генерация картинки и публикация не выполняются.")
        return

    # 4) Генерация картинки (только если разрешено)
    image_url = None
    if image_prompt:
        image_params = {
            "aspect_ratio": "16:9",
        }
        if image_ref_url:
            image_params["image_input"] = [image_ref_url]

        try:
            img_raw = vibe_generate_image(
                vibe_url, vibe_token, image_model, image_prompt,
                params=image_params,
                poll_timeout=300,
            )
        except Exception as exc:
            print(f"Ошибка генерации картинки: {exc}", file=sys.stderr)
            print("Публикуем без картинки.")
            img_raw = ""

        if img_raw:
            m_url = re.search(r'"display_url"\s*:\s*"([^"]+)"', img_raw)
            if m_url:
                image_url = m_url.group(1)
                print(f"Картинка: {image_url}")
            else:
                print("Нет display_url в ответе генерации картинки — публикуем без картинки.")
    else:
        print("Публикуем без картинки.")

    # 5) Загрузка картинки в Vposter
    attachments_json = None
    if image_url:
        up = mcp_call(vposter_url, vposter_token, "uploads_upload_file_by_url", {
            "file_url": image_url,
            "id_group": group_id,
            "type": "image",
        }, timeout=180)
        up_text = mcp_text(up)
        print("[VPOSTER upload]", up_text[:1000])

        m_att = re.search(r'"attach(?:e)?ments"\s*:\s*(\[.*?\])', up_text, flags=re.S)
        if m_att:
            attachments_json = json.loads(m_att.group(1))

    # 6) Создание отложенного поста на ближайший свободный слот
    create_text = create_post_with_fallback(
        vposter_url, vposter_token, group_id, message, attachments_json
    )

    state["seen"] = (state["seen"] + [selected_post["key"]])[-5000:]
    state.setdefault("topics", []).append({
        "date": datetime.now(MOSCOW).strftime("%Y-%m-%d"),
        "slot": slot_key(slot),
        "title": fingerprint["title"],
        "entities": fingerprint["entities"],
        "key": selected_post["key"],
    })
    state["topics"] = state["topics"][-200:]
    state["last_slot"] = slot_key(slot)
    save_state(state)


if __name__ == "__main__":
    main()
