import base64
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
VK_VERSION = "5.199"

MOSCOW = ZoneInfo("Europe/Moscow")
STATE_PATH = Path("data/seen.json")

SOURCES = [
    "vyborgtv", "vyborgvk", "vvgazeta", "vyborgspb", "vyborgmuseum",
    "vyborg_group47", "vyborgint", "vbgregion", "vyborg_interesting", "gazeta.vyborg",
]

MAX_AGE_HOURS = 4
MAX_EXCERPT_CHARS = 600

STOP_WORDS = {
    "реклама", "erid", "инн", "промокод", "партнёр", "партнер",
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

session = requests.Session()
session.headers["User-Agent"] = "VyborgNewsAgent/3.0"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


# ---------- MCP helpers ----------

def _parse_mcp_response(resp):
    """MCP over Streamable HTTP может вернуть обычный JSON или SSE."""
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


def mcp_list_tools(url, token):
    data = mcp_post(url, token, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
    }, timeout=30)
    return data.get("result", {}).get("tools", [])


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


# ---------- Состояние ----------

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


# ---------- Время ----------

def next_publish_time(now):
    slots = (7, 10, 13, 16, 19)
    for hour in slots:
        slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot > now:
            return slot
    tomorrow = now + timedelta(days=1)
    return tomorrow.replace(hour=7, minute=0, second=0, microsecond=0)


# ---------- Debug ----------

def debug_mcp_tools():
    targets = [
        ("vposter", os.environ.get("VPOSTER_MCP_URL", "https://vposter.ru/api/mcp"), os.environ.get("VPOSTER_TOKEN")),
        ("vibe", os.environ.get("SPA_BASE_URL"), os.environ.get("SPA_ACCESS_TOKEN")),
    ]
    for name, url, token in targets:
        if not url or not token:
            print(f"[DEBUG] {name}: пропущено (нет URL или токена)")
            continue
        print(f"[DEBUG] {name} URL: {url}")
        try:
            tools = mcp_list_tools(url, token)
            print(f"[DEBUG] {name} tools: {len(tools)}")
            for t in tools:
                desc = (t.get("description") or "").replace("\n", " ")[:160]
                schema = json.dumps(t.get("inputSchema", {}), ensure_ascii=False)[:600]
                print(f"  - {t.get('name')}: {desc}")
                print(f"    schema: {schema}")
        except Exception as exc:
            print(f"[DEBUG] {name} error: {exc}", file=sys.stderr)


# ---------- Основной сценарий ----------

def main():
    vk_token = required_env("VK_READ_TOKEN")
    vposter_token = required_env("VPOSTER_TOKEN")
    group_id = required_env("TARGET_GROUP_ID")
    dry_run = os.environ.get("DRY_RUN", "true").lower() in {"1", "true", "yes"}

    # 1) Отладка: смотрим, какие инструменты доступны на MCP-серверах
    debug_mcp_tools()

    if dry_run:
        print("\nDRY_RUN=true — останавливаемся после отладки MCP.")
        # Всё равно покажем, что собралось бы из VK, чтобы проверить фильтр
        state = load_state()
        posts, _ = collect_posts(vk_token, set(state["seen"]))
        print(f"\n[DRY_RUN] Найдено постов: {len(posts)}")
        for p in posts[:3]:
            print(f"  - {p['created']:%H:%M} {p['text'][:120]}...")
        return

    state = load_state()
    known_keys = set(state["seen"])
    posts, errors = collect_posts(vk_token, known_keys)
    if not posts:
        print("Новых подходящих постов нет.")
        if errors:
            print(f"Ошибок источников: {len(errors)}")
        return

    print(f"Найдено постов-кандидатов: {len(posts)}")

    # 2) Выбор и переписывание через MCP Vibe.
    # Имена инструментов задаются через env, чтобы их можно было поправить
    # после просмотра вывода debug_mcp_tools().
    vibe_url = required_env("SPA_BASE_URL")
    vibe_token = required_env("SPA_ACCESS_TOKEN")

    # ВНИМАНИЕ: ниже предполагаемые имена инструментов.
    # После первого запуска посмотрите [DEBUG] vibe tools и поправьте env:
    #   VIBE_TEXT_TOOL   (по умолчанию "generate_content")
    #   VIBE_IMAGE_TOOL  (по умолчанию "generate_content")
    vibe_text_tool = os.environ.get("VIBE_TEXT_TOOL", "generate_content")
    vibe_image_tool = os.environ.get("VIBE_IMAGE_TOOL", "generate_content")

    numbered = "\n\n".join(f"[{i}] {p['text'][:600]}" for i, p in enumerate(posts))
    prompt = (
        "Ты — редактор новостей Выборга. Ниже список постов из местных пабликов.\n"
        "Выбери ОДИН самый важный и интересный пост (не реклама, не спам).\n"
        "Перепиши его в нейтральном новостном стиле на русском, 2–3 предложения, без эмодзи.\n"
        "Придумай короткий промпт на английском для генерации иллюстрации к этой новости.\n\n"
        f"Посты:\n{numbered}\n\n"
        "Верни строго JSON без markdown: "
        '{"selected_index": <int>, "rewritten_text": "<текст>", "image_prompt": "<prompt>"}'
    )

    text_result = mcp_call(vibe_url, vibe_token, vibe_text_tool, {
        "prompt": prompt,
        # ниже — типичные поля; если у инструмента другие имена, поправим после debug
        "model": os.environ.get("LLM_MODEL", "gpt-4o-mini"),
        "format": "text",
    }, timeout=120)
    print("[VIBE text result]", json.dumps(text_result, ensure_ascii=False)[:1500])

    # Пытаемся извлечь JSON из ответа (структура зависит от MCP-сервера)
    # Часто это result.content[0].text
    content = text_result.get("content")
    raw_text = ""
    if isinstance(content, list) and content:
        raw_text = content[0].get("text", "")
    elif isinstance(text_result, dict):
        raw_text = json.dumps(text_result, ensure_ascii=False)

    m = re.search(r"\{.*\}", raw_text, flags=re.S)
    if not m:
        raise RuntimeError("Не удалось найти JSON в ответе LLM: " + raw_text[:500])
    data = json.loads(m.group(0))

    selected_idx = int(data["selected_index"])
    selected_post = posts[selected_idx]
    message = data["rewritten_text"].strip()
    image_prompt = data["image_prompt"].strip()

    print(f"Выбрана новость: {selected_post['key']}")
    print(f"Текст:\n{message}")
    print(f"Промпт картинки: {image_prompt}")

    # 3) Генерация картинки через MCP Vibe
    image_result = mcp_call(vibe_url, vibe_token, vibe_image_tool, {
        "prompt": image_prompt,
        "model": os.environ.get("IMAGE_MODEL", "flux-schnell"),
        "type": "image",
    }, timeout=180)
    print("[VIBE image result]", json.dumps(image_result, ensure_ascii=False)[:1500])

    # Извлекаем URL или base64 из ответа
    image_bytes = None
    img_raw = ""
    if isinstance(image_result.get("content"), list) and image_result["content"]:
        img_raw = image_result["content"][0].get("text", "")
    else:
        img_raw = json.dumps(image_result, ensure_ascii=False)

    url_match = re.search(r"https?://\S+", img_raw)
    if url_match:
        img_resp = session.get(url_match.group(0), timeout=60)
        img_resp.raise_for_status()
        image_bytes = img_resp.content
    else:
        # может быть base64 внутри JSON
        b64_match = re.search(r'"b64_json"\s*:\s*"([^"]+)"', img_raw)
        if b64_match:
            image_bytes = base64.b64decode(b64_match.group(1))

    if not image_bytes:
        raise RuntimeError("Не удалось получить картинку из ответа MCP: " + img_raw[:500])

    # 4) Загрузка картинки в Vposter через MCP
    # Пробуем инструмент upload; если имя другое — поправить через env
    upload_tool = os.environ.get("VPOSTER_UPLOAD_TOOL", "uploads.uploadFile")
    upload_result = mcp_call(
        os.environ.get("VPOSTER_MCP_URL", "https://vposter.ru/api/mcp"),
        vposter_token,
        upload_tool,
        {
            "id_group": group_id,
            "type": "image",
            "filename": "news.png",
            "content_base64": base64.b64encode(image_bytes).decode("ascii"),
        },
        timeout=120,
    )
    print("[VPOSTER upload result]", json.dumps(upload_result, ensure_ascii=False)[:1500])

    # attachments_json должен быть в ответе; точное место зависит от MCP-обёртки
    attachments_json = None
    up_raw = ""
    if isinstance(upload_result.get("content"), list) and upload_result["content"]:
        up_raw = upload_result["content"][0].get("text", "")
    else:
        up_raw = json.dumps(upload_result, ensure_ascii=False)
    m2 = re.search(r'"attachments"\s*:\s*(\[.*?\])', up_raw, flags=re.S)
    if m2:
        attachments_json = json.loads(m2.group(1))

    # 5) Создание отложенного поста через MCP Vposter
    create_tool = os.environ.get("VPOSTER_CREATE_TOOL", "posts.create")
    publish_at = next_publish_time(datetime.now(MOSCOW))
    create_args = {
        "id_group": group_id,
        "type_social": "vk",
        "post_day": "oneraz",
        "date_post": publish_at.strftime("%Y-%m-%d %H:%M"),
        "name_autopost": "Новости Выборга — ИИ",
        "message": message,
    }
    if attachments_json:
        create_args["attachments_json"] = attachments_json

    create_result = mcp_call(
        os.environ.get("VPOSTER_MCP_URL", "https://vposter.ru/api/mcp"),
        vposter_token,
        create_tool,
        create_args,
        timeout=60,
    )
    print("[VPOSTER create result]", json.dumps(create_result, ensure_ascii=False)[:1500])

    state["seen"] = (state["seen"] + [selected_post["key"]])[-5000:]
    save_state(state)


if __name__ == "__main__":
    main()
