"""
Проверка сценариев MAX-бота без обращения к сети.

Вместо запуска длинного опроса подменяем клиент MAX записывающей
заглушкой и скармливаем боту самодельные события — такие же, какие
приходят при нажатии кнопки или отправке сообщения.

Так проверяется то, что юнит-тестами не поймать: доходит ли человек до
каждого раздела, не видит ли обычный пользователь служебных команд,
укладываются ли тексты в лимит MAX, валидна ли разметка.

Запуск:  python -m tests.test_max_flow
"""
from __future__ import annotations

import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# В названиях кнопок есть эмодзи, а консоль Windows по умолчанию
# работает в cp1251: без этого печать падает с UnicodeEncodeError
# и сценарий обрывается на середине, хотя сам бот исправен.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP_DB = os.path.join(tempfile.gettempdir(), "kindpolice_max_flow.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.unlink(_TMP_DB + suffix)
    except OSError:
        pass

os.environ["DB_PATH"] = _TMP_DB
os.environ["MAX_BOT_TOKEN"] = "test-token"
os.environ["MAX_MODERATOR_CHAT_ID"] = "999"
os.environ["MAX_PUBLISH_CHAT_ID"] = "888"
os.environ["LOG_TO_FILE"] = "false"
os.environ["LOG_LEVEL"] = "ERROR"
# Помощник не должен ходить в сеть: проверяем маршрутизацию, а не модель.
os.environ["AI_PROVIDER_API_KEY"] = ""

import max_bot  # noqa: E402
from config import settings  # noqa: E402
from content.help_content import SITUATIONS  # noqa: E402
from content.education import ACADEMY_BY_KEY  # noqa: E402
from content.resources_seed import build_seed_resources  # noqa: E402
from maxapi import MESSAGE_LIMIT, ascii_url, parse_update  # noqa: E402
from storage import db  # noqa: E402
from storage.models import BotUser, UserRole  # noqa: E402

_PASSED = 0
_FAILED = 0

USER_ID = 4242
CHAT_ID = 4242


def check(name: str, condition: bool, detail: str = "") -> None:
    global _PASSED, _FAILED
    if condition:
        _PASSED += 1
        print(f"  ok   {name}")
    else:
        _FAILED += 1
        print(f"  FAIL {name}" + (f" — {detail}" if detail else ""))


class RecordingBot:
    """Заглушка клиента MAX: ничего не шлёт, всё записывает."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.answers: list[dict] = []
        self.members: list[dict] = []

    def send_message(self, *, chat_id=None, user_id=None, text="",
                     buttons=None, image_path=None, video_path=None,
                     notify=True):
        self.sent.append({
            "chat_id": chat_id, "user_id": user_id, "text": text,
            "buttons": buttons or [], "image_path": image_path,
            "video_path": video_path,
        })
        return {"message": {"body": {"mid": "mid.test"}}}

    def edit_message(self, message_id, text="", buttons=None):
        # Замена текста на месте — для человека это тот же ответ бота,
        # поэтому она попадает в общую ленту self.sent. Отдельный
        # список self.edits нужен, чтобы отличить замену от нового
        # сообщения.
        record = {
            "chat_id": None, "user_id": None, "text": text,
            "buttons": buttons or [], "image_path": None,
            "video_path": None, "message_id": message_id,
        }
        self.sent.append(record)
        self.edits.append(record)
        return True

    def answer_callback(self, callback_id, *, notification=None,
                        text=None, buttons=None):
        self.answers.append({"callback_id": callback_id,
                             "notification": notification,
                             "text": text, "buttons": buttons})
        # Ответ с текстом заменяет сообщение, в котором нажали кнопку.
        # Для человека это тот же ответ бота, поэтому он попадает
        # в общую ленту self.sent и в список замен self.edits.
        if text is not None:
            record = {
                "chat_id": None, "user_id": None, "text": text,
                "buttons": buttons or [], "image_path": None,
                "video_path": None, "callback_id": callback_id,
            }
            self.sent.append(record)
            self.edits.append(record)
        return True

    def get_chat_members(self, chat_id, limit: int = 100) -> list[dict]:
        return self.members

    def get_chat(self, chat_id) -> dict:
        return {"chat_id": chat_id, "title": "Тестовый чат"}

    def clear(self) -> None:
        self.sent.clear()
        self.edits.clear()
        self.answers.clear()

    # -- выборки ------------------------------------------------------------

    @property
    def all_text(self) -> str:
        return "\n".join(m["text"] for m in self.sent)

    def payloads(self) -> list[str]:
        out = []
        for message in self.sent:
            for row in message["buttons"]:
                for button in row:
                    if button.get("payload"):
                        out.append(button["payload"])
        return out

    def buttons(self) -> list[list[dict]]:
        """Все ряды кнопок из ответов — вместе с кнопками-ссылками."""
        return [row for m in self.sent for row in m["buttons"]]

    def button_labels(self) -> list[str]:
        return [b.get("text", "") for m in self.sent
                for row in m["buttons"] for b in row]


recorder = RecordingBot()
max_bot.bot = recorder


def send_text(text: str, *, user_id: int = USER_ID, chat_type: str = "dialog"):
    recorder.clear()
    max_bot.handle_update(parse_update({
        "update_type": "message_created",
        "message": {
            "sender": {"user_id": user_id, "name": "Тест", "username": "tester"},
            "recipient": {"chat_id": CHAT_ID, "chat_type": chat_type},
            "body": {"mid": "mid.1", "text": text},
        },
    }))
    return recorder


def press(payload: str, *, user_id: int = USER_ID):
    recorder.clear()
    max_bot.handle_update(parse_update({
        "update_type": "message_callback",
        "callback": {"callback_id": "cb", "payload": payload,
                     "user": {"user_id": user_id, "name": "Тест"}},
        "message": {"recipient": {"chat_id": CHAT_ID, "chat_type": "dialog"},
                    "body": {"mid": "mid.2", "text": ""}},
    }))
    return recorder


# --------------------------------------------------------------------------

_ALLOWED_TAGS = {"b", "i", "u", "s", "a", "code", "pre"}
_TAG_RE = re.compile(r"</?([a-zA-Z0-9-]+)[^>]*>")


def html_is_valid(text: str) -> tuple[bool, str]:
    stack: list[str] = []
    for match in _TAG_RE.finditer(text):
        tag = match.group(1).lower()
        if tag not in _ALLOWED_TAGS:
            return False, f"недопустимый тег <{tag}>"
        if match.group(0).startswith("</"):
            if not stack or stack[-1] != tag:
                return False, f"непарный </{tag}>"
            stack.pop()
        else:
            stack.append(tag)
    return (not stack), (f"незакрытый <{stack[-1]}>" if stack else "")


def check_outgoing(label: str) -> None:
    for message in recorder.sent:
        text = message["text"]
        if len(text) > MESSAGE_LIMIT:
            check(f"{label}: лимит MAX", False, f"{len(text)} > {MESSAGE_LIMIT}")
            return
        ok, reason = html_is_valid(text)
        if not ok:
            check(f"{label}: валидный HTML", False, f"{reason} в «{text[:70]}…»")
            return
        for row in message["buttons"]:
            for button in row:
                if button.get("type") == "callback" and len(button["payload"]) > 64:
                    check(f"{label}: payload кнопки", False, button["payload"])
                    return
    check(f"{label}: разметка и лимиты в порядке", True)


# --------------------------------------------------------------------------
# Сценарии
# --------------------------------------------------------------------------

def scenario_public() -> None:
    print("\nОбычный пользователь")

    send_text("/start")
    check("бот ответил на /start", bool(recorder.sent))
    check("показано меню", "m:sit" in recorder.payloads())
    check("служебной справки НЕ видно", "/fetch" not in recorder.all_text)
    check_outgoing("/start")

    stats = db.count_audience(settings.db_path)
    check("пользователь учтён", stats["total"] >= 1)

    check("/start прислал новое сообщение", not recorder.edits)

    press("m:ph")
    check("телефоны: есть 112", "112" in recorder.all_text)
    check("телефоны: есть телефон доверия", "222-74-47" in recorder.all_text)
    check_outgoing("телефоны")

    # MAX не прокручивает переписку вниз сам: если ответ уходит новым
    # сообщением, человек продолжает смотреть на прежний текст и
    # решает, что кнопка не сработала. Поэтому раздел меню заменяет
    # собой то сообщение, в котором нажали кнопку.
    check("ответ на кнопку заменил сообщение", len(recorder.edits) == 1)
    check("заменено по тому же нажатию",
          bool(recorder.edits) and recorder.edits[0]["callback_id"] == "cb")
    check("нового сообщения при этом нет", len(recorder.sent) == 1)
    check("кнопки в заменённом сообщении остались",
          "m:home" in recorder.payloads())
    # На одно нажатие MAX принимает один ответ: если перед разделом
    # отправить пустое подтверждение, замена текста уже не пройдёт.
    check("на нажатие ответили ровно один раз", len(recorder.answers) == 1)
    check("пустого подтверждения перед ответом нет",
          bool(recorder.answers) and recorder.answers[0]["text"] is not None)

    press("m:sit")
    check("список ситуаций открылся", "Что делать" in recorder.all_text)
    check_outgoing("ситуации")

    for situation in SITUATIONS:
        press(f"s:{situation.key}")
        check(f"памятка: {situation.button}", situation.title in recorder.all_text)
        check_outgoing(f"памятка {situation.key}")

    press("m:edu")
    check("учёба: раздел открылся", "Учёба в МВД России" in recorder.all_text)
    check("учёба: группы вузов на экране",
          all(f"edu:k:{i}" in recorder.payloads() for i in range(5)))
    check("учёба: есть порядок поступления",
          "edu:steps" in recorder.payloads())
    check_outgoing("учёба в МВД России")

    # Раньше «Список вузов» открывал перечень РЕГИОНОВ, и самих вузов
    # на экране не было ни одного. Теперь на каждый вуз своя кнопка.
    seen_keys: set[str] = set()
    for group in range(5):
        press(f"edu:k:{group}")
        text = recorder.all_text
        check(f"группа {group}: заголовок", bool(text.strip()))
        for payload in recorder.payloads():
            if payload.startswith("edu:v:"):
                seen_keys.add(payload[6:])
        check_outgoing(f"группа вузов {group}")
    check("учёба: все вузы кнопками",
          seen_keys == set(ACADEMY_BY_KEY),
          f"не хватает {sorted(set(ACADEMY_BY_KEY) - seen_keys)[:3]}")

    for key, academy in ACADEMY_BY_KEY.items():
        press(f"edu:v:{key}")
        text = recorder.all_text
        urls = [b["url"] for row in recorder.buttons() for b in row
                if b.get("type") == "link"]
        check(f"карточка {key}: название", academy.name in text)
        check(f"карточка {key}: ссылка на сайт",
              any(u == ascii_url(academy.url) for u in urls), str(urls))
        check(f"карточка {key}: адрес в ASCII",
              all(u.isascii() for u in urls), str(urls))


    # Справочник «Источники → Вузы → регион» раньше давал прямую
    # ссылку из БАЗЫ, а раздел «Учёба» — адрес из кода. Отсюда и
    # жалоба: в одном месте сайт открывается, в другом нет. Теперь
    # обе ветки ведут в одну карточку.
    press("r:edu:0")
    region_payloads = [p for p in recorder.payloads() if p.startswith("rr:")]
    check("справочник вузов даёт регионы", bool(region_payloads))
    for payload in region_payloads[:4]:
        press(payload)
        cards = [p for p in recorder.payloads() if p.startswith("edu:v:")]
        links = [b for row in recorder.buttons() for b in row
                 if b.get("type") == "link"]
        check(f"{payload}: вуз ведёт в карточку", bool(cards))
        check(f"{payload}: прямых ссылок из базы не осталось", not links,
              str([b.get("url") for b in links]))
        check_outgoing(f"справочник вузов {payload}")

    # Тот же вуз из «Мой регион».
    press("g:0")
    check("«Мой регион»: вуз ведёт в карточку",
          any(p.startswith("edu:v:") for p in recorder.payloads()))
    check("«Мой регион»: канал MAX остаётся ссылкой",
          any(b.get("type") == "link" and "max.ru" in b.get("url", "")
              for row in recorder.buttons() for b in row))
    check_outgoing("мой регион")

    for payload, needle in (("edu:steps", "порядок действий"),
                            ("edu:sel", "Военно-врачебная комиссия"),
                            ("edu:spec", "Правоохранительная деятельность"),
                            ("edu:faq", "Частые вопросы")):
        press(payload)
        check(f"справка {payload}", needle in recorder.all_text)
        check_outgoing(f"справка {payload}")

    # Данные взяты с урюи.мвд.рф: предельный возраст, срок обращения,
    # телефон приёмной комиссии и минимальные баллы ЕГЭ. Если раздел
    # когда-нибудь перепишут, проверки покажут, что цифры пропали.
    press("m:urui")
    check("УрЮИ: предельный возраст", "25 лет" in recorder.all_text)
    check("УрЮИ: срок обращения", "1 апреля" in recorder.all_text)
    check("УрЮИ: телефон приёмной комиссии",
          "8 (958) 224-66-21" in recorder.all_text)
    check("УрЮИ: минимальные баллы ЕГЭ",
          "36" in recorder.all_text and "42" in recorder.all_text)
    check("УрЮИ: специальности", "40.05.01" in recorder.all_text)
    links = [b.get("url", "") for m in recorder.sent
             for row in m["buttons"] for b in row]
    check("УрЮИ: ссылка сразу на вкладку «Поступление»",
          any(url.endswith("/Postuplenie") for url in links), links)
    check("УрЮИ: есть частые вопросы", "m:urui:faq" in recorder.payloads())
    check_outgoing("поступление в УрЮИ")

    press("m:urui:faq")
    check("УрЮИ: про платное обучение", "платное" in recorder.all_text.lower())
    check("УрЮИ: про колледж", "колледж" in recorder.all_text.lower())
    check("УрЮИ: возврат к поступлению", "m:urui" in recorder.payloads())
    check_outgoing("частые вопросы УрЮИ")

    press("m:res")
    check("справочник открылся", "Официальные источники" in recorder.all_text)
    check_outgoing("справочник")

    for key in ("max", "tg", "edu"):
        press(f"r:{key}:0")
        check(f"категория {key}", bool(recorder.sent))
        check_outgoing(f"категория {key}")

    press("r:max:5")
    check("пагинация регионов", bool(recorder.sent))
    press("rr:max:0")
    check("регион открылся", bool(recorder.sent))
    press("rr:max:9999")
    check("некорректный индекс не роняет", True)

    press("m:reg")
    check("выбор региона", "регион" in recorder.all_text.lower())
    press("g:0")
    check("регион сохранён",
          db.get_audience_region(settings.db_path, USER_ID) is not None)
    check_outgoing("карточка региона")
    press("gc")
    check("регион сброшен",
          db.get_audience_region(settings.db_path, USER_ID) is None)

    press("m:news")
    check("новости отвечают", bool(recorder.sent))
    press("m:edu")
    check("учёба отвечает",
          "образовательны" in recorder.all_text.lower())
    press("m:about")
    check("о проекте отвечает", "проект" in recorder.all_text.lower())
    check_outgoing("о проекте")


def scenario_assistant_offline() -> None:
    print("\nПомощник без ключа AI")

    press("m:ask")
    check("помощник отвечает без ключа", bool(recorder.sent))
    check("предлагает памятки",
          "памятк" in recorder.all_text.lower() or "Что делать" in recorder.all_text)

    send_text("У меня украли телефон, что делать?")
    check("свободный текст обработан", bool(recorder.sent))
    check_outgoing("свободный текст")

    for greeting in ("привет", "Спасибо!"):
        send_text(greeting)
        check(f"«{greeting}» не уходит модели",
              "Здравствуйте" in recorder.all_text or "Выберите раздел" in recorder.all_text)


def scenario_word_commands() -> None:
    """Названия разделов словами — для тех, кто не знает, что писать."""
    print("\nКоманды обычными словами")

    # Ищем признак раздела либо в тексте, либо среди кнопок — смотря
    # что отличает раздел от соседних.
    for word, expected in (
        ("Меню", "m:sit"),
        ("меню", "m:sit"),
        ("  МЕНЮ!  ", "m:sit"),
        ("телефоны", "112"),
        ("Экстренные телефоны", "телефоны доверия"),
        ("новости", "новост"),
        ("поступление", "Учёба в МВД России"),
        ("урюи", "Уральский юридический институт"),
        ("что делать", "Выберите ситуацию"),
        ("о проекте", "О проекте"),
    ):
        send_text(word)
        shown = recorder.all_text + " " + " ".join(recorder.payloads())
        check(f"«{word}» открывает раздел", expected.lower() in shown.lower(),
              shown[:70])
        check_outgoing(f"слово «{word}»")

    # Подпись любой кнопки главного меню обязана работать как слово:
    # человек копирует её из переписки или набирает по памяти. Если
    # кнопку переименуют, проверка напомнит добавить новое слово.
    unknown = [b["text"] for row in max_bot.MENU_BUTTONS for b in row
               if max_bot._alias_command(b["text"], staff=False) is None]
    check("все подписи главного меню работают словами", not unknown, unknown)

    # Значок перед подписью кнопки не мешает: люди копируют её целиком.
    send_text("🆘 Что делать, если…")
    check("подпись кнопки со значком тоже работает",
          "s:" in " ".join(recorder.payloads()))

    # Главное ограничение: вопрос помощнику не должен превращаться
    # в команду только потому, что в нём есть слово «телефон».
    send_text("У меня украли телефон, что делать?")
    check("вопрос не подменяется разделом",
          "112" not in recorder.all_text, recorder.all_text[:70])

    send_text("как позвонить в полицию")
    check("длинная фраза уходит помощнику, а не в раздел",
          "Экстренные службы" not in recorder.all_text,
          recorder.all_text[:70])

    # Служебные слова обычному человеку не отвечают отказом: для него
    # это просто слово, а не команда.
    send_text("версия")
    check("служебное слово не упирается в отказ",
          "нет доступа" not in recorder.all_text.lower(),
          recorder.all_text[:70])

    # Передумал спрашивать — написал «меню» и вышел. Режим вопроса
    # выставляем руками: без ключа AI помощник в него не входит.
    max_bot._awaiting_question.add(USER_ID)
    send_text("меню")
    check("слово выводит из режима вопроса",
          USER_ID not in max_bot._awaiting_question)
    check("и открывает меню", "m:sit" in " ".join(recorder.payloads()))

    # В группах правило молчания сильнее: там бот слушает только команды.
    send_text("меню", chat_type="chat")
    check("в группе слово разделом не считается", not recorder.sent,
          recorder.all_text[:70])


def scenario_access() -> None:
    print("\nРазграничение доступа")

    for command in ("/fetch", "/diag", "/stats", "/audience", "/broadcast текст"):
        send_text(command)
        check(f"{command} закрыт для обычного пользователя",
              "нет доступа" in recorder.all_text.lower(),
              recorder.all_text[:60])
    check("в отказе назван ID пользователя", str(USER_ID) in recorder.all_text,
          recorder.all_text[:80])

    # Кнопки модерации тоже недоступны: нажатие от постороннего
    # не должно ничего публиковать.
    max_bot._NO_ACCESS_HINT.clear()
    press("a:00000000-0000-0000-0000-000000000000")
    check("кнопка «Опубликовать» закрыта для постороннего",
          any(a["notification"] == "Нет доступа" for a in recorder.answers))

    # Всплывающего уведомления мало: администратор должен увидеть в
    # чате настоящий ID нажавшего, иначе он угадывает его наугад.
    check("в чат пришёл ID нажавшего", str(USER_ID) in recorder.all_text,
          recorder.all_text[:80])
    check("есть кнопка назначения",
          f"mod:add:{USER_ID}" in recorder.payloads(), str(recorder.payloads()))
    check("ничего не опубликовано",
          all("Опубликовано" not in m["text"] for m in recorder.sent))

    # Повторные нажатия не должны засыпать чат одинаковыми подсказками.
    press("a:00000000-0000-0000-0000-000000000000")
    check("подсказка не повторяется", not recorder.sent, recorder.all_text[:60])
    max_bot._NO_ACCESS_HINT.clear()


def scenario_group_silence() -> None:
    """Бот не должен вмешиваться в переписку групповых чатов."""
    print("\nМолчание в группах")

    # Обычный текст в чате модераторов: бот обязан промолчать, иначе
    # ответы помощника мешают кураторам разбирать новости.
    send_text("а что думаете по этой новости?", chat_type="chat")
    check("в чате модераторов бот молчит на обычный текст", not recorder.sent,
          recorder.all_text[:70])

    send_text("привет", chat_type="chat")
    check("на приветствие в группе тоже молчит", not recorder.sent)

    # Но команды в группе работать должны.
    send_text("/chatid", chat_type="chat")
    check("команда в группе работает", "ID этого чата" in recorder.all_text)

    # В личке поведение прежнее.
    send_text("У меня украли телефон, что делать?")
    check("в личке бот по-прежнему отвечает", bool(recorder.sent))


def scenario_staff() -> None:
    print("\nМодератор и администратор")

    db.upsert_user(settings.db_path,
                   BotUser(telegram_id=USER_ID, role=UserRole.ADMIN, username="admin"))

    send_text("/start")
    check("сотрудник видит служебную справку", "/fetch" in recorder.all_text)
    check_outgoing("/start для админа")

    for command, expected in (
        ("/help", "/fetch"),
        ("/stats", "Статистика"),
        ("/audience", "Аудитория"),
        ("/diag", "Диагностика"),
        ("/schedule_status", "Автосбор"),
        ("/whoami", "Ваш ID"),
        ("/chatid", "ID этого чата"),
        ("/list_moderators", "Доступ к боту"),
        ("/pending", "Очередь пуста"),
        ("/list_resources institute", "edu_"),
        ("/add_moderator", "whoami"),  # в личке бот подсказывает, как узнать ID
        ("/broadcast", "Использование"),
        ("/clear", "Очередь уже пуста"),
    ):
        send_text(command)
        check(f"{command}", expected in recorder.all_text,
              recorder.all_text[:80])
        check_outgoing(command)

    # /screen — путь страницы витрины, и его естественно набрать в чате.
    # Раньше бот отвечал «Неизвестная команда»; теперь отдаёт адрес.
    send_text("/screen")
    check("/screen отвечает, а не ругается",
          "Неизвестная команда" not in recorder.all_text)
    check("/screen: показан интервал смены поста",
          str(settings.screen_interval_seconds) in recorder.all_text)
    check_outgoing("/screen")

    saved_url = settings.web_public_url_raw
    try:
        settings.web_public_url_raw = "example.org/"
        send_text("/screen")
        urls = [b.get("url", "") for m in recorder.sent
                for row in m["buttons"] for b in row]
        check("/screen: кнопка ведёт на витрину",
              "https://example.org/screen" in urls, urls)
        # Домен можно задать и вместе с путём — второй /screen лишний.
        settings.web_public_url_raw = "https://example.org/screen"
        send_text("/screen")
        urls = [b.get("url", "") for m in recorder.sent
                for row in m["buttons"] for b in row]
        check("/screen: путь в домене не удваивается",
              "https://example.org/screen" in urls, urls)
    finally:
        settings.web_public_url_raw = saved_url

    # После пересборки первым делом нужно знать, переживут ли её данные.
    send_text("/diag")
    check("/diag говорит, где лежат данные",
          "Хранение" in recorder.all_text, recorder.all_text[:70])
    check("/diag предупреждает о данных внутри проекта",
          "DATA_DIR" in recorder.all_text, recorder.all_text[:70])

    send_text("версия")
    check("служебное слово работает у сотрудника",
          "Версия кода" in recorder.all_text, recorder.all_text[:70])
    send_text("витрина")
    check("«витрина» открывает сведения об экране",
          "Витрина" in recorder.all_text, recorder.all_text[:70])

    send_text("/add_moderator 777")
    check("модератор назначен",
          db.get_user(settings.db_path, 777) is not None)
    send_text("/remove_moderator 777")
    check("модератор снят", db.get_user(settings.db_path, 777) is None)

    send_text("/несуществующая")
    check("неизвестная команда не роняет бота", bool(recorder.sent))


def scenario_moderators() -> None:
    """Назначение и снятие модераторов — целиком, включая обход доступа."""
    print("\nУправление модераторами")

    OUTSIDER, HELPER = 70001, 70002

    # Подменяем список участников чата: в тестах сети нет.
    recorder.members = [
        {"user_id": USER_ID, "name": "Админ", "is_bot": False, "is_admin": True},
        {"user_id": HELPER, "name": "Наиля", "is_bot": False},
        {"user_id": 999999, "name": "Бот", "is_bot": True},
    ]

    # --- посторонний не может ничего ---
    send_text("/list_moderators", user_id=OUTSIDER)
    check("посторонний не видит список", "нет доступа" in recorder.all_text.lower())

    press(f"mod:add:{OUTSIDER}", user_id=OUTSIDER)
    check("посторонний не назначит себя кнопкой",
          any(a["notification"] == "Только для администратора" for a in recorder.answers))
    check("роль не выдана",
          db.get_user(settings.db_path, OUTSIDER) is None)

    # --- админ видит список с кнопками ---
    send_text("/list_moderators")
    check("админ видит список", "Доступ к боту" in recorder.all_text)
    check("есть кнопка добавления", "mod:pick" in recorder.payloads())

    # --- выбор из участников чата ---
    send_text("/add_moderator", chat_type="chat")
    check("показаны участники чата", f"mod:add:{HELPER}" in recorder.payloads(),
          str(recorder.payloads()))
    check("бот не предлагается", "mod:add:999999" not in recorder.payloads())
    check("действующий админ не предлагается",
          f"mod:add:{USER_ID}" not in recorder.payloads())

    # --- назначение кнопкой ---
    press(f"mod:add:{HELPER}")
    helper = db.get_user(settings.db_path, HELPER)
    check("модератор назначен", helper is not None and helper.role == UserRole.MODERATOR)
    check("имя сохранено, а не голый ID",
          helper is not None and helper.full_name == "Наиля", str(helper))
    check("в списке видно имя", "Наиля" in recorder.all_text)

    # --- назначенный получает доступ ---
    send_text("/pending", user_id=HELPER)
    check("новый модератор получил доступ",
          "нет доступа" not in recorder.all_text.lower())

    # --- но не админский ---
    send_text("/broadcast привет", user_id=HELPER)
    check("модератор не может рассылку",
          "только администратору" in recorder.all_text.lower(),
          recorder.all_text[:70])

    # --- снятие кнопкой ---
    send_text("/list_moderators")
    check("появилась кнопка снятия", f"mod:del:{HELPER}" in recorder.payloads())
    press(f"mod:del:{HELPER}")
    check("роль снята", db.get_user(settings.db_path, HELPER) is None)

    # --- защита администраторов из переменной окружения ---
    db.upsert_user(settings.db_path,
                   BotUser(telegram_id=4242, role=UserRole.ADMIN, full_name="Защищённый"))
    settings.bot_admin_ids.append(4242)
    send_text("/remove_moderator 4242")
    check("админа из MAX_ADMIN_IDS не снять",
          "MAX_ADMIN_IDS" in recorder.all_text,
          recorder.all_text[:80])
    check("он остался на месте", db.get_user(settings.db_path, 4242) is not None)

    send_text("/list_moderators")
    check("кнопки снятия для него нет", "mod:del:4242" not in recorder.payloads())
    settings.bot_admin_ids.remove(4242)

    # --- нельзя снять себя ---
    send_text(f"/remove_moderator {USER_ID}")
    check("нельзя снять роль с себя", "самого себя" in recorder.all_text)

    # --- добавление по ID из личной переписки ---
    send_text("/add_moderator 70003")
    check("назначение по ID работает",
          db.get_user(settings.db_path, 70003) is not None)

    # --- мусор на входе не ломает ---
    send_text("/remove_moderator абвгд")
    check("нечисловой ID не роняет бота", bool(recorder.sent))
    send_text("/add_moderator")
    check("команда без аргументов в личке подсказывает",
          "ID" in recorder.all_text or "whoami" in recorder.all_text)
    press("mod:add:не_число")
    check("битый payload не роняет бота", True)


def scenario_moderation() -> None:
    print("\nМодерация новости")

    from datetime import datetime, timezone
    from storage.models import NewsItem, NewsStatus

    item = NewsItem(
        id="11111111-1111-1111-1111-111111111111",
        source_name="Telegram: @mediamvd",
        source_url="https://t.me/mediamvd/1",
        title="Заголовок",
        raw_text="Полицейские спасли ребёнка из горящего дома в Казани утром.",
        published_at=datetime.now(timezone.utc),
        status=NewsStatus.PENDING_MODERATION,
        region="Республика Татарстан", city="Казань",
        rewritten_text="Полицейские <b>спасли ребёнка</b> в <i>Казани</i>.",
    )
    db.save_item(settings.db_path, item)

    recorder.clear()
    max_bot.send_to_moderators(item)
    check("карточка ушла в чат модераторов",
          recorder.sent and recorder.sent[0]["chat_id"] == 999,
          str(recorder.sent[:1])[:120])
    check("на карточке четыре кнопки", len(recorder.payloads()) == 4,
          str(recorder.payloads()))
    check_outgoing("карточка модерации")

    # Замена изображения: две разные кнопки. Раньше была одна, с
    # подписью «Другая картинка», и она всегда собирала фирменную
    # карточку — попросить генератор нарисовать новый кадр прямо из
    # чата модерации было нельзя.
    payloads = recorder.payloads()
    check("кнопка иллюстрации отдельная", f"ig:{item.id}" in payloads, str(payloads))
    check("кнопка карточки отдельная", f"ic:{item.id}" in payloads, str(payloads))

    asked: list[tuple[str, bool]] = []
    original_regen = max_bot.regenerate_image
    max_bot.regenerate_image = (
        lambda item_id, force_card=True: asked.append((item_id, force_card)) and None
    )
    try:
        press(f"ig:{item.id}")
        press(f"ic:{item.id}")
        press(f"i:{item.id}")
    finally:
        max_bot.regenerate_image = original_regen

    check("«другая иллюстрация» просит генерацию",
          asked[:1] == [(item.id, False)], str(asked))
    check("«фирменная карточка» просит карточку",
          asked[1:2] == [(item.id, True)], str(asked))
    check("прежняя кнопка «i:» по-прежнему даёт карточку",
          asked[2:3] == [(item.id, True)], str(asked))

    press(f"a:{item.id}")
    published = [m for m in recorder.sent if m["chat_id"] == 888]
    check("пост ушёл в канал публикации", bool(published))
    check("в канал ушёл текст без служебной справки",
          published and "🖼" not in published[0]["text"])
    check("статус стал published",
          db.get_by_id(settings.db_path, item.id).status.value == "published")

    # Повторное нажатие не должно публиковать второй раз.
    recorder.clear()
    press(f"a:{item.id}")
    check("повторная публикация не произошла",
          not [m for m in recorder.sent if m["chat_id"] == 888])

    # --- отклонение должно быть видно ---
    #
    # Всплывающее уведомление в MAX либо не показывается, либо
    # исчезает мгновенно: карточка оставалась с кнопками, и нажатие
    # выглядело как «ничего не произошло».
    second = NewsItem(
        id="22222222-2222-2222-2222-222222222222",
        source_name="МВД: Республика Ингушетия",
        source_url="https://06.xn--b1aew.xn--p1ai/news/2",
        title="Инспекторы ДПС спасли девочку",
        raw_text="Инспекторы доставили ребёнка в больницу.",
        published_at=datetime.now(timezone.utc),
        status=NewsStatus.PENDING_MODERATION,
        region="Республика Ингушетия",
        rewritten_text="Инспекторы ДПС спасли <b>шестимесячную девочку</b>.",
    )
    db.save_item(settings.db_path, second)

    recorder.clear()
    press(f"x:{second.id}")

    stored = db.get_by_id(settings.db_path, second.id)
    check("новость отклонена", stored.status == NewsStatus.REJECTED,
          stored.status.value)

    answer = recorder.answers[-1] if recorder.answers else {}
    check("модератор видит результат",
          bool(answer.get("text")) and "Отклонено" in (answer.get("text") or ""),
          str(answer))
    check("кнопки с карточки убраны", answer.get("buttons") == [],
          str(answer.get("buttons")))
    check("в ответе виден текст новости",
          "девочку" in (answer.get("text") or "").lower(),
          str(answer.get("text"))[:120])
    # Выделение из самой новости в коротком отчёте ни к чему: жирным
    # там только слово «Отклонено».
    body = (answer.get("text") or "").split("\n\n", 1)[-1]
    check("текст новости в отчёте без разметки", "<" not in body, body[:120])


def scenario_polling() -> None:
    """
    Длинный опрос: таймаут — это «событий не было», а не авария.

    На сервере таймауты идут постоянно, и раньше каждый стоил боту
    около полутора минут: две повторные попытки с паузами плюс пауза
    после отказа. Всё это время бот не отвечал на команды.
    """
    import time as _time

    import requests

    import maxapi

    print()
    print("--- Опрос событий ---")

    client = maxapi.MaxBot("test-token")
    attempts = {"count": 0}

    def always_timeout(method, url, **kwargs):
        attempts["count"] += 1
        raise requests.Timeout("read timed out")

    client.session.request = always_timeout

    started = _time.monotonic()
    result = client.get_updates(timeout=30)
    spent = _time.monotonic() - started

    check("таймаут не роняет опрос", result == [])
    check("повторных попыток нет", attempts["count"] == 1,
          f"попыток: {attempts['count']}")
    # Без паузы следующий опрос начинается сразу: события, пришедшие
    # за это время, не ждут лишних секунд.
    check("бот не простаивает после таймаута", spent < 1.0,
          f"{spent:.2f} с")
    check("таймауты подряд считаются", client._idle_timeouts == 1)

    # Настоящая ошибка сети идёт другим путём: она не «нет событий»,
    # поэтому попадает в журнал как предупреждение и не засчитывается
    # в череду таймаутов, по которой судят о недоступности API.
    attempts["count"] = 0
    client._idle_timeouts = 7

    def always_broken(method, url, **kwargs):
        attempts["count"] += 1
        raise requests.ConnectionError("соединение разорвано")

    client.session.request = always_broken
    check("сетевая ошибка не роняет опрос", client.get_updates(timeout=30) == [])
    check("сетевая ошибка не считается таймаутом",
          client._idle_timeouts == 7, str(client._idle_timeouts))
    client._idle_timeouts = 0

    # Успешный ответ сбрасывает счётчик, иначе предупреждение о череде
    # таймаутов вылезало бы и при нормальной работе.
    def ok(method, url, **kwargs):
        class Response:
            status_code = 200

            @staticmethod
            def json():
                return {"marker": 5, "updates": []}

        return Response()

    client.session.request = ok
    client.get_updates(timeout=30)
    check("счётчик сбрасывается после ответа", client._idle_timeouts == 0)


def scenario_autocollect() -> None:
    """
    Режим реального времени: автосбор должен быть включён сразу после
    деплоя, если так сказано в переменных окружения. База на хостинге
    обнуляется при каждой пересборке, и состояние, выставленное
    командой, вместе с ней пропадает.
    """
    import max_bot
    from config import settings

    print()
    print("--- Автосбор ---")

    import shutil
    import tempfile

    saved_enabled = settings.auto_collect_enabled
    saved_interval = settings.auto_collect_interval_minutes
    saved_db = settings.db_path

    # Чистая база — это и есть состояние после пересборки на хостинге.
    workdir = tempfile.mkdtemp()
    settings.db_path = f"{workdir}/bot.db"
    db.init_db(settings.db_path)

    try:
        settings.auto_collect_enabled = True
        settings.auto_collect_interval_minutes = 45
        state = max_bot._get_scheduler_state()
        check("переменная включает автосбор без команды",
              state.get("enabled") is True)
        check("интервал берётся из переменной",
              state.get("interval_minutes") == 45, str(state))

        text = max_bot._schedule_status_text()
        check("статус говорит, что включён", "включён" in text)
        check("статус показывает интервал", "45 мин" in text, text[:80])

        # Отметка о запуске должна превращаться в «следующий через N».
        max_bot._mark_scheduler_run()
        text = max_bot._schedule_status_text()
        check("статус считает время до следующего обхода",
              "Следующий: через" in text, text.replace("\n", " | "))

        # Команда /schedule_off должна перебивать переменную.
        state = max_bot._get_scheduler_state()
        state["enabled"] = False
        max_bot._set_scheduler_state(state)
        check("команда сильнее переменной",
              max_bot._get_scheduler_state().get("enabled") is False)
        check("выключенный статус подсказывает команду",
              "/schedule_on" in max_bot._schedule_status_text())
    finally:
        settings.auto_collect_enabled = saved_enabled
        settings.auto_collect_interval_minutes = saved_interval
        settings.db_path = saved_db
        shutil.rmtree(workdir, ignore_errors=True)


def scenario_roles_persist() -> None:
    """
    Роли модераторов должны переживать пересборку контейнера.

    База на хостинге создаётся заново при каждом обновлении, и права,
    выданные кнопкой, жили до ближайшего деплоя — человек оставался
    без доступа через день. Переменная MAX_MODERATOR_IDS возвращает
    роль на старте, как у администраторов.
    """
    import shutil
    import tempfile

    import max_bot
    from config import settings
    from storage.models import UserRole

    print()
    print("--- Постоянные роли ---")

    saved_db = settings.db_path
    saved_mods = list(settings.bot_moderator_ids)
    saved_admins = list(settings.bot_admin_ids)
    workdir = tempfile.mkdtemp()
    settings.db_path = f"{workdir}/roles.db"
    settings.bot_admin_ids = [111]
    settings.bot_moderator_ids = [222, 333]
    db.init_db(settings.db_path)

    try:
        max_bot.bootstrap_admins()
        roles = {u.telegram_id: u.role for u in db.list_users(settings.db_path)}
        check("администратор восстановлен",
              roles.get(111) == UserRole.ADMIN, str(roles))
        check("модераторы восстановлены на чистой базе",
              roles.get(222) == UserRole.MODERATOR
              and roles.get(333) == UserRole.MODERATOR, str(roles))

        # Пересборка = чистая база. Роли должны вернуться сами.
        shutil.rmtree(workdir, ignore_errors=True)
        db.init_db(settings.db_path)
        check("после пересборки ролей нет",
              not db.list_users(settings.db_path))
        max_bot.bootstrap_admins()
        again = {u.telegram_id: u.role for u in db.list_users(settings.db_path)}
        check("роли вернулись после пересборки",
              again.get(222) == UserRole.MODERATOR, str(again))

        # Администратора нельзя понизить до модератора переменной.
        settings.bot_moderator_ids = [111]
        max_bot.bootstrap_admins()
        after = {u.telegram_id: u.role for u in db.list_users(settings.db_path)}
        check("администратор не понижается",
              after.get(111) == UserRole.ADMIN, str(after))

        # Кнопкой такую роль не снять: она вернулась бы при перезапуске.
        settings.bot_moderator_ids = [222]
        answer = max_bot._remove_moderator(
            type("U", (), {"user_id": 111})(), 222)
        check("снятие постоянной роли объясняется",
              "MAX_MODERATOR_IDS" in answer, answer)

        # Роль, выданная незнакомому номеру, — почти всегда опечатка в
        # идентификаторе. Молча соглашаться нельзя: человек будет
        # уверен, что доступ есть, а кнопки продолжат отказывать.
        recorder.members = []
        granted = max_bot._grant_moderator(
            type("U", (), {"user_id": 111, "chat_id": None})(), 777000111)
        check("назначение незнакомому ID предупреждает",
              "/whoami" in granted, granted)

        # Тот же номер, но человек уже обращался к боту: предупреждать
        # не о чем.
        db.touch_audience_user(settings.db_path, telegram_id=777000222,
                               full_name="Известный")
        granted = max_bot._grant_moderator(
            type("U", (), {"user_id": 111, "chat_id": None})(), 777000222)
        check("назначение известному ID без предупреждения",
              "/whoami" not in granted, granted)
    finally:
        settings.db_path = saved_db
        settings.bot_moderator_ids = saved_mods
        settings.bot_admin_ids = saved_admins
        shutil.rmtree(workdir, ignore_errors=True)


def main() -> int:
    db.init_db(settings.db_path)
    db.add_resources_bulk(settings.db_path, build_seed_resources())

    for scenario in (scenario_public, scenario_assistant_offline,
                     scenario_word_commands,
                     scenario_access, scenario_group_silence, scenario_staff,
                     scenario_moderators, scenario_moderation,
                     scenario_polling,
                     scenario_autocollect, scenario_roles_persist):
        try:
            scenario()
        except Exception:
            global _FAILED
            _FAILED += 1
            print(f"\n  ИСКЛЮЧЕНИЕ в {scenario.__name__}:")
            import traceback
            traceback.print_exc()

    print(f"\n{'=' * 60}")
    print(f"Пройдено: {_PASSED}   Провалено: {_FAILED}")
    print("=" * 60)
    return 1 if _FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
