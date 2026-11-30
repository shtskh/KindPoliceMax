"""
Бот «Мы Вам Доверяем» для мессенджера MAX.

Это самостоятельный бот: он сам собирает новости, сам их модерирует и
сам публикует в канал MAX.

ОСОБЕННОСТИ, ПРОДИКТОВАННЫЕ ВОЗМОЖНОСТЯМИ API MAX

  * Нет постоянной клавиатуры снизу экрана. В MAX кнопки бывают только
    inline — прикреплёнными к сообщению. Поэтому главное меню здесь не
    «всегда на экране», а сообщение с кнопками, которое открывается по
    /start, /menu и кнопкой «Меню» в конце каждого раздела.
  * Нет состояний FSM из aiogram, поэтому ожидание вопроса к помощнику
    хранится в простом словаре в памяти процесса. Потеря этого
    состояния при перезапуске некритична: человек просто нажмёт кнопку
    «Задать вопрос» заново.
  * Нет готового диспетчера — события разбираются вручную в одном
    цикле длинного опроса (poll_forever).

РАЗГРАНИЧЕНИЕ ДОСТУПА

Служебные функции (сбор, модерация, статистика, рассылка) доступны
только пользователям с ролью в таблице bot_users, а карточки на
модерацию уходят в закрытый чат MAX_MODERATOR_CHAT_ID. Обычный
пользователь не видит ни служебных команд, ни карточек модерации:
на такие команды бот ему отвечает отказом.
"""
from __future__ import annotations

import contextvars
import html
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from config import settings, validate_settings
from content.education import (
    ACADEMIES_ORDERED, ACADEMY_BY_KEY, KIND_SINGULAR, KIND_TITLES,
)
from content.help_content import (
    ABOUT_TEXT, DISCLAIMER, EDUCATION_FAQ, EDUCATION_INFO,
    EDUCATION_SELECTION, EDUCATION_SPECIALTIES, EDUCATION_STEPS,
    EMERGENCY_PHONES, SITUATION_BY_KEY, SITUATIONS, TRUST_PHONES,
    URUI_ADMISSION, URUI_ADMISSION_URL, URUI_FAQ,
)
from content.resources_seed import build_seed_resources, seed_counts
from logging_setup import setup_logging
from maxapi import (
    MaxBot, MaxUpdate, ascii_url, callback_button, link_button,
)
from paths import DATA_DIR, PROJECT_ROOT, resolve
from pipeline import assistant, image_pipeline
from pipeline.orchestrator import regenerate_image, run_collection_cycle
from pipeline.post_formatting import FOOTER_MARKER
from storage import db
from version import APP_VERSION, CHANGES
from storage.models import (
    BotUser, NewsStatus, PublicResource, ResourceCategory, UserRole,
)

logger = setup_logging(settings.log_level, settings.log_to_file)

bot: MaxBot | None = None

# Пользователи, от которых ждём текст вопроса к ИИ-помощнику.
_awaiting_question: set[int] = set()

# Сбор новостей идёт в отдельном потоке, чтобы не вешать опрос событий.
_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="work")
_collection_lock = threading.Lock()
# Когда начался текущий сбор — чтобы ответить «идёт N минут»,
# а не просто «занято».
_collection_started_at: float | None = None


# ==========================================================================
# Доступ
# ==========================================================================

_ROLE_ORDER = {UserRole.MODERATOR: 1, UserRole.ADMIN: 2}


def _role_allows(role: UserRole, minimum: UserRole) -> bool:
    return _ROLE_ORDER[role] >= _ROLE_ORDER[minimum]


def has_role(user_id: int | None, minimum: UserRole) -> bool:
    if user_id is None:
        return False
    user = db.get_user(settings.db_path, user_id)
    return user is not None and _role_allows(user.role, minimum)


def bootstrap_admins() -> None:
    """
    Возвращает роли, заданные переменными окружения.

    Роли хранятся в базе, а база на хостинге пересоздаётся при каждой
    пересборке контейнера. Администраторы восстанавливались всегда, а
    модераторы — нет: человеку выдавали права, через день контейнер
    пересобирался, и доступ пропадал. Теперь обе роли восстанавливаются
    одинаково.
    """
    for admin_id in settings.bot_admin_ids:
        existing = db.get_user(settings.db_path, admin_id)
        if existing is None or existing.role != UserRole.ADMIN:
            db.upsert_user(
                settings.db_path,
                BotUser(
                    telegram_id=admin_id,  # в MAX сюда пишется MAX user_id
                    role=UserRole.ADMIN,
                    username=existing.username if existing else None,
                    full_name=existing.full_name if existing else None,
                ),
            )
            logger.info("Администратор из MAX_ADMIN_IDS: %s", admin_id)

    for moderator_id in settings.bot_moderator_ids:
        if moderator_id in settings.bot_admin_ids:
            # Администратор и так всё может — понижать его нельзя.
            continue
        existing = db.get_user(settings.db_path, moderator_id)
        if existing is None or existing.role != UserRole.MODERATOR:
            db.upsert_user(
                settings.db_path,
                BotUser(
                    telegram_id=moderator_id,
                    role=UserRole.MODERATOR,
                    username=existing.username if existing else None,
                    full_name=existing.full_name if existing else None,
                ),
            )
            logger.info("Модератор из MAX_MODERATOR_IDS: %s", moderator_id)


def seed_public_resources(update_existing: bool = False) -> int:
    added = db.add_resources_bulk(
        settings.db_path, build_seed_resources(), update_existing=update_existing
    )
    if added:
        logger.info("В публичное меню добавлено источников: %d", added)
    return added


# ==========================================================================
# Отправка
# ==========================================================================

# Нажатие кнопки меню, на которое ещё не ответили. Ставится на время
# разбора нажатия — см. show_section().
#
# Текст сообщения в MAX заменяется ответом на само нажатие
# (POST /answers с полем message) — тем же способом, каким снимаются
# кнопки с карточки на модерации. Правка через PUT /messages здесь не
# срабатывала: бот честно пробовал переписать сообщение, получал отказ
# и отправлял ответ новым сообщением.
_pending_callback: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "pending_callback", default=None,
)


def reply(update: MaxUpdate, text: str, buttons=None, image_path=None,
          video_path=None) -> None:
    """
    Отвечает туда же, откуда пришло событие.

    В личной переписке у события может не быть chat_id — тогда отвечаем
    по user_id, иначе сообщение просто некуда адресовать.

    Ответ на кнопку меню заменяет собой то самое сообщение, в котором
    кнопку нажали. MAX не прокручивает переписку вниз сам: новый ответ
    уходил под видимую область, человек оставался смотреть на прежний
    текст и решал, что кнопка не сработала.
    """
    callback_id = _pending_callback.get()
    if callback_id and image_path is None and video_path is None:
        # Ответить на нажатие можно один раз: если обработчик отвечает
        # повторно, второй ответ уйдёт обычным сообщением, иначе он
        # стёр бы первый.
        _pending_callback.set(None)
        if bot.answer_callback(callback_id, text=text, buttons=buttons or []):
            return
        if update.message_id and bot.edit_message(
                update.message_id, text, buttons or []):
            return
        # Заменить текст не вышло — отвечаем как раньше, обычным
        # сообщением: лишняя строка лучше немого нажатия.

    if update.chat_id is not None:
        bot.send_message(chat_id=update.chat_id, text=text, buttons=buttons,
                         image_path=image_path, video_path=video_path)
    elif update.user_id is not None:
        bot.send_message(user_id=update.user_id, text=text, buttons=buttons,
                         image_path=image_path, video_path=video_path)


def _track(update: MaxUpdate) -> None:
    """Учитывает обычного пользователя. Сбой учёта не должен мешать ответу."""
    if update.user_id is None:
        return
    try:
        db.touch_audience_user(
            settings.db_path,
            telegram_id=update.user_id,
            username=update.username,
            full_name=update.user_name,
        )
    except Exception:
        logger.debug("Не удалось учесть пользователя", exc_info=True)


# ==========================================================================
# Оформление
# ==========================================================================

_MONTHS_RU = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)

_IMAGE_SOURCE_LABELS = {
    "original": "фото из источника",
    "generated": "сгенерировано ИИ",
    "card": "фирменная карточка",
    "none": "без изображения",
}


def _format_date_ru(value: datetime | None) -> str:
    if not value:
        return ""
    try:
        return f"{value.day} {_MONTHS_RU[value.month - 1]} {value.year}"
    except (IndexError, ValueError, AttributeError):
        return ""


def clean_text(text: str) -> str:
    """Убирает мусорные строки, переживавшие рерайт."""
    if not text:
        return ""

    bad_substrings = ("подписывайтесь", "подписаться", "изображение: original")
    bad_words = {"telegram:", "max:", "vk:", "vk.com", "t.me"}

    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        lower = line.lower()
        if any(fragment in lower for fragment in bad_substrings):
            continue
        if bad_words & set(lower.replace(",", " ").split()):
            continue
        if lower.startswith(("http://", "https://", "www.")):
            continue
        lines.append(line)

    return " ".join(" ".join(lines).split())


def build_post_text(item) -> str:
    """Текст, который уходит в канал MAX."""
    if not item.rewritten_text:
        return html.escape(clean_text(item.raw_text or item.title or ""))

    body_part, marker, footer_part = item.rewritten_text.partition(FOOTER_MARKER)
    body = clean_text(body_part)
    parts = [body] if body else []
    if footer_part:
        parts.append(marker + footer_part)
    return "\n\n".join(parts).strip()


def build_moderation_text(item) -> str:
    """Карточка для чата модераторов: пост плюс служебная справка."""
    lines = []

    place = " · ".join(p for p in (item.city, item.region) if p)
    header = []
    if place:
        header.append(f"📍 <b>{html.escape(place)}</b>")
    date_label = _format_date_ru(item.published_at)
    if date_label:
        header.append(f"🗓 {date_label}")
    if header:
        lines.append("   ".join(header))

    lines.append(build_post_text(item) or "<i>Текст новости пуст.</i>")

    footer = ["➖➖➖➖➖"]
    if item.video_path:
        footer.append("🎬 видео из источника")
    footer += [
              f"🖼 {_IMAGE_SOURCE_LABELS.get(item.image_source, item.image_source or 'нет')}",
              f"🔗 {html.escape(item.source_name or 'источник неизвестен')}"]
    if item.tags:
        footer.append("🏷 " + ", ".join(html.escape(t) for t in item.tags))
    if item.verification_notes:
        icon = "✅" if "доверенный" in item.verification_notes.lower() else "⚠️"
        footer.append(f"{icon} <i>{html.escape(item.verification_notes)}</i>")

    lines.append("\n".join(footer))
    return "\n\n".join(lines).strip()


# ==========================================================================
# Главное меню
# ==========================================================================

MENU_BUTTONS = [
    [callback_button("🆘 Что делать, если…", "m:sit"),
     callback_button("☎️ Телефоны", "m:ph")],
    [callback_button("💬 Задать вопрос", "m:ask"),
     callback_button("🏛 Источники МВД России", "m:res")],
    [callback_button("📰 Хорошие новости", "m:news"),
     callback_button("🎓 Учёба в МВД России", "m:edu")],
    [callback_button("📍 Мой регион", "m:reg"),
     callback_button("ℹ️ О проекте", "m:about")],
]

BACK_TO_MENU = [callback_button("⬅️ Меню", "m:home")]

GREETING = (
    "👮 <b>Мы Вам Доверяем</b>\n\n"
    "Здесь собраны истории о том, как сотрудники органов внутренних "
    "дел спасают людей, помогают гражданам и поддерживают их в "
    "трудной ситуации.\n\n"
    "<b>А ещё бот поможет разобраться:</b>\n"
    "🆘 памятки «что делать, если…» — кража, ДТП, мошенники, пропал человек\n"
    "☎️ телефоны экстренных служб\n"
    "💬 вопрос своими словами — подскажу, куда идти и какие у вас права\n"
    "🏛 официальные каналы МВД России по субъектам Российской Федерации\n"
    "🎓 поступление в образовательные организации МВД России\n\n"
    "Выберите раздел:"
)

PUBLIC_HELP = (
    "👮 <b>Что умеет бот</b>\n\n"
    "/menu — главное меню\n"
    "/situations — что делать, если…\n"
    "/phones — экстренные телефоны\n"
    "/ask — задать вопрос помощнику\n"
    "/resources — официальные источники МВД России\n"
    "/news — хорошие новости\n"
    "/education — учёба в МВД России\n"
    "/urui — поступление в УрЮИ МВД России\n"
    "/region — выбрать свой регион\n"
    "/about — о проекте\n"
    "/whoami — ваш идентификатор и роль\n\n"
    "Команды запоминать не нужно: напишите словом — <i>меню</i>, "
    "<i>телефоны</i>, <i>новости</i>, <i>поступление</i> — и бот "
    "откроет раздел.\n\n"
    "Можно просто написать вопрос обычными словами.\n\n"
    "🚨 Если случилось происшествие — звоните <b>102</b> или <b>112</b>."
)


def staff_help(role: UserRole) -> str:
    lines = [
        "🛠 <b>Служебные команды</b>\n",
        "/fetch — собрать и обработать свежие новости",
        "/pending — показать очередь модерации",
        "/stats — статистика работы бота",
        "/audience — статистика по пользователям",
        "/sources — проверить доступность источников с сервера",
        "/schedule_status — статус автосбора",
        "/chatid — идентификатор текущего чата",
        "/version — версия кода (проверить, свежая ли сборка)",
        "/screen — адрес витрины и её настройки",
    ]
    if role == UserRole.ADMIN:
        lines += [
            "",
            "<b>Администрирование</b>",
            "/diag — диагностика настроек",
            "/schedule_on, /schedule_off, /set_interval N",
            "/list_moderators — кто имеет доступ (там же кнопки назначить/снять)",
            "/add_moderator — выбрать из участников чата кнопками",
            "/clear → /clear_confirm — архивировать очередь",
            "/cleanup_images — удалить неиспользуемые картинки",
            "/assistant_log — последние вопросы к помощнику",
            "/broadcast текст — рассылка пользователям",
            "/add_resource, /list_resources, /remove_resource, /reseed",
            "/test_publish — тестовый пост в канал",
        ]
    return "\n".join(lines)


# ==========================================================================
# Разделы для обычных пользователей
# ==========================================================================

def show_menu(update: MaxUpdate) -> None:
    reply(update, GREETING, MENU_BUTTONS)


def show_phones(update: MaxUpdate) -> None:
    lines = ["☎️ <b>Экстренные службы</b>\n"]
    for phone in EMERGENCY_PHONES:
        lines.append(f"<b>{phone.number}</b> — {phone.title}")
        if phone.note:
            lines.append(f"    <i>{phone.note}</i>")

    lines.append("\n📞 <b>Телефоны доверия</b>\n")
    for phone in TRUST_PHONES:
        lines.append(f"<b>{phone.number}</b> — {phone.title}")
        if phone.note:
            lines.append(f"    <i>{phone.note}</i>")

    lines.append(
        "\n<i>Звонок на 112 проходит без денег на счёте, без SIM-карты "
        "и при заблокированном экране.</i>"
    )
    reply(update, "\n".join(lines),
          [[callback_button("🆘 Что делать, если…", "m:sit")], BACK_TO_MENU])


def situations_buttons() -> list[list[dict]]:
    rows = [[callback_button(s.button, f"s:{s.key}")] for s in SITUATIONS]
    rows.append([callback_button("☎️ Экстренные телефоны", "m:ph")])
    rows.append(BACK_TO_MENU)
    return rows


def show_situations(update: MaxUpdate) -> None:
    reply(update,
          "🆘 <b>Что делать, если…</b>\n\n"
          "Короткие памятки по типовым ситуациям — что делать по шагам "
          "и куда обращаться.\n\nВыберите ситуацию:",
          situations_buttons())


def show_situation(update: MaxUpdate, key: str) -> None:
    situation = SITUATION_BY_KEY.get(key)
    if situation is None:
        reply(update, "Раздел не найден.", [BACK_TO_MENU])
        return

    lines = [f"<b>{situation.title}</b>\n"]
    for index, step in enumerate(situation.steps, 1):
        lines.append(f"<b>{index}.</b> {step}")
    if situation.warning:
        lines.append(f"\n⚠️ <b>Важно.</b> {situation.warning}")
    if situation.phones:
        lines.append("\n☎️ " + " · ".join(f"<b>{p}</b>" for p in situation.phones))
    lines.append(f"\n{DISCLAIMER}")

    reply(update, "\n".join(lines), [
        [callback_button("💬 Задать свой вопрос", "m:ask")],
        [callback_button("⬅️ Все ситуации", "m:sit")],
        BACK_TO_MENU,
    ])


ASSISTANT_INTRO = (
    "💬 <b>Задайте вопрос</b>\n\n"
    "Помогу разобраться: куда обращаться, как подать заявление, "
    "какие у вас права, что делать в конкретной ситуации.\n\n"
    "Напишите вопрос обычными словами — например:\n"
    "<i>«У меня украли телефон, что делать?»</i>\n\n"
    "⚠️ Это <b>справочная информация, а не юридическая консультация</b>.\n"
    "🚨 Если опасность прямо сейчас — звоните <b>112</b> или <b>102</b>."
)


def start_ask(update: MaxUpdate) -> None:
    if not settings.assistant_enabled or not settings.ai_configured:
        reply(update,
              "Помощник сейчас отключён. Загляните в раздел "
              "«Что делать, если…» — там готовые памятки.",
              situations_buttons())
        return

    if update.user_id is not None:
        _awaiting_question.add(update.user_id)
    reply(update, ASSISTANT_INTRO, [
        [callback_button("✖️ Отмена", "m:home")],
    ])


def answer_question(update: MaxUpdate, question: str) -> None:
    user_id = update.user_id
    if user_id is None:
        return

    _awaiting_question.discard(user_id)
    allowed, remaining = assistant.check_rate_limit(user_id)
    if not allowed:
        reply(update,
              "Вы задали много вопросов за сутки — лимит исчерпан. "
              "Попробуйте завтра или загляните в «Что делать, если…».",
              [BACK_TO_MENU])
        return

    reply(update, "💭 Читаю вопрос…")
    result = assistant.ask_assistant(question, user_id)

    text = result.text
    if result.ok and not result.refused and remaining <= 5:
        text += f"\n\n<i>Осталось вопросов на сегодня: {remaining - 1}</i>"

    reply(update, text, [
        [callback_button("💬 Ещё вопрос", "m:ask")],
        [callback_button("🆘 Готовые памятки", "m:sit")],
        BACK_TO_MENU,
    ])


# -- справочник источников --------------------------------------------------

_CATEGORY_KEYS = {
    "max": ResourceCategory.MVD_MAX.value,
    "edu": ResourceCategory.INSTITUTE.value,
}
_CATEGORY_LABELS = {
    ResourceCategory.MVD_MAX.value: "🅼 МВД России в MAX",
    ResourceCategory.INSTITUTE.value: "🎓 Вузы МВД России",
}
REGIONS_PER_PAGE = 8


def show_resources_home(update: MaxUpdate) -> None:
    counts = db.count_resources(settings.db_path)
    total = sum(counts.values())
    # MAX первым: в этом мессенджере человеку полезнее местный канал MAX.
    rows = [
        [callback_button(_CATEGORY_LABELS[value], f"r:{key}:0")]
        for key, value in (("max", _CATEGORY_KEYS["max"]),
                           ("edu", _CATEGORY_KEYS["edu"]))
    ]
    rows.append(BACK_TO_MENU)
    reply(update,
          f"🏛 <b>Официальные источники</b>\n\n"
          f"В справочнике {total} проверенных ссылок.\n\nВыберите категорию:",
          rows)


def show_resource_category(update: MaxUpdate, key: str, page: int) -> None:
    category = _CATEGORY_KEYS.get(key)
    if not category:
        reply(update, "Неизвестная категория.", [BACK_TO_MENU])
        return

    regions = db.list_resource_regions(settings.db_path, category)
    federal = db.list_resources(settings.db_path, category=category, federal_only=True)

    rows: list[list[dict]] = [[link_button(f"⭐ {r.name}", r.url)] for r in federal[:6]]

    total_pages = max(1, (len(regions) + REGIONS_PER_PAGE - 1) // REGIONS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    for region in regions[page * REGIONS_PER_PAGE:(page + 1) * REGIONS_PER_PAGE]:
        rows.append([callback_button(f"📍 {region}",
                                     f"rr:{key}:{regions.index(region)}")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(callback_button("◀️", f"r:{key}:{page - 1}"))
        nav.append(callback_button(f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(callback_button("▶️", f"r:{key}:{page + 1}"))
        rows.append(nav)

    rows.append([callback_button("⬅️ Категории", "m:res")])

    # Про «федеральные источники кнопками выше» писали всегда, а у
    # вузов таких записей нет ни одной: у каждого вуза есть регион.
    # Получался экран, который обещает кнопки, которых на нём нет.
    caption = f"<b>{_CATEGORY_LABELS[category]}</b>\n\n"
    if federal and regions:
        caption += (f"Федеральные источники — кнопками выше.\n"
                    f"Ниже выберите регион ({len(regions)} доступно):")
    elif regions:
        caption += f"Выберите регион ({len(regions)} доступно):"
    else:
        caption += "Выберите источник:"
    if category == ResourceCategory.INSTITUTE.value:
        caption += ("\n\n<i>Нужен список всех вузов сразу — "
                    "в разделе «Учёба в МВД России».</i>")
        rows.append([callback_button("🎓 Все вузы списком", "m:edu")])
    reply(update, caption, rows)


def _resource_row(item) -> list[dict]:
    """
    Строка справочника: вуз ведёт в карточку, остальное — прямой ссылкой.

    Почему вуз не ссылкой. Адрес вуза лежит в базе, а база переживает
    пересборку образа: строка, добавленная прежней версией бота или
    руками через /add_resource, остаётся как есть и может указывать
    куда угодно. В разделе «Учёба в МВД России» адрес берётся из кода
    (content/education.py) и потому всегда верный — именно поэтому там
    ссылки открывались, а здесь нет.

    Теперь обе ветки сходятся в одной карточке: справочник показывает
    кнопку с тем же ключом вуза, карточка берёт адрес из кода. Заодно
    человек видит город и пояснение, а не упирается в ссылку.
    """
    key = item.id[4:] if item.id.startswith("edu_") else ""
    if key and key in ACADEMY_BY_KEY:
        return [callback_button(ACADEMY_BY_KEY[key].short, f"edu:v:{key}")]
    return [link_button(item.name, item.url)]


def show_resource_region(update: MaxUpdate, key: str, index: int) -> None:
    category = _CATEGORY_KEYS.get(key)
    if not category:
        return
    regions = db.list_resource_regions(settings.db_path, category)
    if not 0 <= index < len(regions):
        reply(update, "Регион не найден — откройте меню заново.", [BACK_TO_MENU])
        return

    region = regions[index]
    items = db.list_resources(settings.db_path, category=category, region=region)
    rows = [_resource_row(item) for item in items[:12]]
    rows.append([callback_button("⬅️ Назад", f"r:{key}:0")])
    reply(update,
          f"{_CATEGORY_LABELS[category]}\n📍 <b>{html.escape(region)}</b>", rows)


# -- учёба в МВД России -----------------------------------------------------

BACK_TO_EDU = [callback_button("⬅️ Учёба в МВД России", "m:edu")]

# Порядок групп на экране: сначала то, что чаще ищут абитуриенты.
_EDU_KINDS: tuple[str, ...] = ("университет", "академия", "институт",
                               "ДПО", "филиал")
_EDU_KIND_BY_INDEX = {str(i): kind for i, kind in enumerate(_EDU_KINDS)}
_EDU_KIND_ICON = {"университет": "🏛", "академия": "🎓", "институт": "📘",
                  "ДПО": "📈", "филиал": "📍"}


def _academies_of(kind: str) -> list:
    return [a for a in ACADEMIES_ORDERED if a.kind == kind]


def show_education(update: MaxUpdate) -> None:
    """Точка входа в раздел: группы вузов и справочные материалы."""
    rows = []
    for index, kind in enumerate(_EDU_KINDS):
        found = _academies_of(kind)
        if not found:
            continue
        rows.append([callback_button(
            f"{_EDU_KIND_ICON[kind]} {KIND_TITLES[kind]} — {len(found)}",
            f"edu:k:{index}")])
    rows += [
        [callback_button("📝 Как поступить: порядок действий", "edu:steps")],
        [callback_button("🩺 Отбор: ВВК, психология, физподготовка",
                         "edu:sel")],
        [callback_button("📚 Чему учат и сколько учиться", "edu:spec")],
        [callback_button("❓ Частые вопросы", "edu:faq")],
        [callback_button("📍 Вузы по регионам", "r:edu:0")],
        BACK_TO_MENU,
    ]
    reply(update, EDUCATION_INFO, rows)


def show_academy_kind(update: MaxUpdate, index: str) -> None:
    """Список вузов одной группы — кнопкой на каждый вуз."""
    kind = _EDU_KIND_BY_INDEX.get(index)
    if not kind:
        reply(update, "Такой группы нет — откройте раздел заново.",
              [BACK_TO_EDU, BACK_TO_MENU])
        return

    found = _academies_of(kind)
    lines = [f"{_EDU_KIND_ICON[kind]} <b>{html.escape(KIND_TITLES[kind])}</b>",
             ""]
    for academy in found:
        where = academy.city or academy.region
        lines.append(f"• {html.escape(academy.name)}"
                     + (f" — {html.escape(where)}" if where else ""))
    lines += ["", "Нажмите на вуз, чтобы открыть карточку с адресом сайта."]

    rows = [[callback_button(a.short, f"edu:v:{a.key}")] for a in found]
    rows += [BACK_TO_EDU, BACK_TO_MENU]
    reply(update, "\n".join(lines), rows)


def show_academy(update: MaxUpdate, key: str) -> None:
    """Карточка вуза: что это, где находится, куда идти за подробностями."""
    academy = ACADEMY_BY_KEY.get(key)
    if academy is None:
        reply(update, "Вуз не найден — откройте список заново.",
              [BACK_TO_EDU, BACK_TO_MENU])
        return

    # Город и субъект рядом: «Барнаул · Алтайский край». Для городов
    # федерального значения субъект повторять незачем, а у филиалов
    # города может не быть вовсе.
    parts = [p for p in (academy.city, academy.region) if p]
    if len(parts) == 2 and parts[0] == parts[1]:
        parts.pop()
    where = " · ".join(parts)
    text = (f"{_EDU_KIND_ICON[academy.kind]} <b>"
            f"{html.escape(academy.name)}</b>\n\n")
    if where:
        text += f"📍 {html.escape(where)}\n"
    text += f"🏷 {html.escape(KIND_SINGULAR[academy.kind])}\n"
    # Адрес ещё и текстом: кнопка открывает его сама, но если в
    # мессенджере не открылось, человеку есть что скопировать и
    # набрать руками. Показываем по-русски — так он и написан.
    text += f"🌐 {html.escape(academy.url.replace('https://', ''))}\n\n"
    text += ("Раздел для поступающих на сайтах вузов МВД России "
             "называется «Поступление» или «Абитуриенту» — там перечень "
             "специальностей этого года, предметы ЕГЭ и контакты "
             "приёмной комиссии.\n\n"
             "Направление на учёбу всё равно оформляется через кадровое "
             "подразделение территориального органа МВД России по месту "
             "жительства.")

    rows = []
    if academy.admission_url:
        rows.append([link_button("🌐 Поступление", academy.admission_url)])
    rows.append([link_button("🌐 Официальный сайт", academy.url)])
    if academy.key == "uryui":
        rows.append([callback_button("🏛 Подробно о поступлении в УрЮИ",
                                     "m:urui")])
    rows.append([callback_button("📝 Как поступить: порядок действий",
                                 "edu:steps")])
    index = str(_EDU_KINDS.index(academy.kind))
    rows.append([callback_button(f"⬅️ {KIND_TITLES[academy.kind]}",
                                 f"edu:k:{index}")])
    rows.append(BACK_TO_MENU)
    reply(update, text, rows)


def show_education_article(update: MaxUpdate, text: str) -> None:
    reply(update, text, [
        [callback_button("🎓 Список вузов", "edu:k:0")],
        BACK_TO_EDU,
        BACK_TO_MENU,
    ])


def show_urui(update: MaxUpdate) -> None:
    reply(update, URUI_ADMISSION, [
        [link_button("🌐 Сайт УрЮИ: «Поступление»", URUI_ADMISSION_URL)],
        [callback_button("❓ Частые вопросы об УрЮИ", "m:urui:faq")],
        [callback_button("🎓 Другие вузы МВД России", "edu:k:2")],
        BACK_TO_EDU,
        BACK_TO_MENU,
    ])


def show_urui_faq(update: MaxUpdate) -> None:
    reply(update, URUI_FAQ, [
        [link_button("🌐 Сайт УрЮИ: «Поступление»", URUI_ADMISSION_URL)],
        [callback_button("⬅️ Поступление в УрЮИ", "m:urui")],
        BACK_TO_EDU,
        BACK_TO_MENU,
    ])


# -- новости ---------------------------------------------------------------

def show_news(update: MaxUpdate) -> None:
    region = (db.get_audience_region(settings.db_path, update.user_id)
              if update.user_id else None)
    items = db.recent_published(settings.db_path, limit=5, region=region)
    fallback = False
    if not items and region:
        items = db.recent_published(settings.db_path, limit=5)
        fallback = True

    if not items:
        reply(update, "📰 Пока нет опубликованных новостей.", [BACK_TO_MENU])
        return

    header = "📰 <b>Последние хорошие новости</b>"
    if region and not fallback:
        header += f"\n<i>Ваш регион: {html.escape(region)}</i>"
    elif fallback:
        header += f"\n<i>По региону «{html.escape(region)}» постов пока нет</i>"
    reply(update, header)

    for item in items:
        place = " · ".join(p for p in (item.city, item.region) if p)
        text = (f"📍 <b>{html.escape(place)}</b>\n\n" if place else "") + build_post_text(item)
        image = (resolve(item.image_path)
                 if item.image_path and image_pipeline.image_exists(item.image_path)
                 else None)
        reply(update, text, image_path=image)
        time.sleep(0.3)

    reply(update, "Это всё за сегодня.", [BACK_TO_MENU])


# -- регион ----------------------------------------------------------------

def region_keyboard(page: int = 0) -> list[list[dict]]:
    regions = db.list_resource_regions(settings.db_path, ResourceCategory.MVD_MAX.value)
    total_pages = max(1, (len(regions) + REGIONS_PER_PAGE - 1) // REGIONS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    rows = [[callback_button(f"📍 {region}", f"g:{regions.index(region)}")]
            for region in regions[page * REGIONS_PER_PAGE:(page + 1) * REGIONS_PER_PAGE]]

    nav = []
    if page > 0:
        nav.append(callback_button("◀️", f"gp:{page - 1}"))
    nav.append(callback_button(f"{page + 1}/{total_pages}", "noop"))
    if page < total_pages - 1:
        nav.append(callback_button("▶️", f"gp:{page + 1}"))
    rows.append(nav)
    rows.append([callback_button("🗑 Сбросить регион", "gc")])
    rows.append(BACK_TO_MENU)
    return rows


def show_region_picker(update: MaxUpdate, page: int = 0) -> None:
    current = (db.get_audience_region(settings.db_path, update.user_id)
               if update.user_id else None)
    text = "📍 <b>Ваш регион</b>\n\n"
    if current:
        text += f"Сейчас выбран: <b>{html.escape(current)}</b>\n\n"
    text += ("Регион нужен, чтобы показывать каналы территориального органа МВД России по вашему субъекту "
             "и новости вашего края в первую очередь.\n\nВыберите регион:")
    reply(update, text, region_keyboard(page))


def set_region(update: MaxUpdate, index: int) -> None:
    regions = db.list_resource_regions(settings.db_path, ResourceCategory.MVD_MAX.value)
    if not 0 <= index < len(regions) or update.user_id is None:
        return
    region = regions[index]
    _track(update)
    db.set_audience_region(settings.db_path, update.user_id, region)

    rows: list[list[dict]] = []
    for category in (ResourceCategory.MVD_MAX.value,
                     ResourceCategory.INSTITUTE.value):
        prefix = {"mvd_max": "🅼", "institute": "🎓"}[category]
        for resource in db.list_resources(
            settings.db_path, category=category, region=region
        )[:4]:
            row = _resource_row(resource)
            button = row[0]
            button["text"] = f"{prefix} {button['text']}"
            rows.append(row)
    rows.append([callback_button("📍 Сменить регион", "gp:0")])
    rows.append(BACK_TO_MENU)

    reply(update, f"📍 <b>{html.escape(region)}</b>\n\n"
                  f"Официальные источники вашего региона:", rows)


# ==========================================================================
# Модерация
# ==========================================================================

def moderation_buttons(item_id: str) -> list[list[dict]]:
    return [
        [callback_button("✅ Опубликовать", f"a:{item_id}"),
         callback_button("❌ Отклонить", f"x:{item_id}")],
        # Две разные замены изображения. Прежде кнопка была одна и
        # называлась «Другая картинка», а на деле всегда собирала
        # фирменную карточку — попросить генератор нарисовать новый
        # кадр из чата было нельзя.
        [callback_button("🎨 Другая иллюстрация", f"ig:{item_id}"),
         callback_button("🔷 Фирменная карточка", f"ic:{item_id}")],
    ]


def send_to_moderators(item, chat_id: int | None = None) -> None:
    """
    Карточка уходит в закрытый чат модераторов — обычные пользователи
    бота её не видят.
    """
    target = chat_id or _moderator_chat_id()
    if target is None:
        logger.warning("MAX_MODERATOR_CHAT_ID не задан — некуда слать на модерацию.")
        return

    image = (resolve(item.image_path)
             if item.image_path and image_pipeline.image_exists(item.image_path)
             else None)
    video = (resolve(item.video_path)
             if item.video_path and image_pipeline.image_exists(item.video_path)
             else None)
    bot.send_message(chat_id=target, text=build_moderation_text(item),
                     buttons=moderation_buttons(item.id),
                     image_path=image, video_path=video)


def _moderator_chat_id() -> int | None:
    try:
        return int(settings.moderator_chat_id)
    except (TypeError, ValueError):
        return None


def _publish_chat_id() -> int | None:
    try:
        return int(settings.publish_chat_id)
    except (TypeError, ValueError):
        return None


def approve_item(update: MaxUpdate, item_id: str) -> str:
    item = db.get_by_id(settings.db_path, item_id)
    if item is None:
        return "Новость не найдена."

    target = _publish_chat_id()
    if target is None:
        return "MAX_PUBLISH_CHAT_ID не задан."

    # Атомарный захват: второй модератор (или повторное нажатие) не
    # опубликует тот же пост второй раз.
    if not db.claim_for_moderation(
        settings.db_path, item_id, NewsStatus.APPROVED, update.user_id
    ):
        current = db.get_by_id(settings.db_path, item_id)
        return f"Уже обработана (статус: {current.status.value if current else '?'})."

    image = (resolve(item.image_path)
             if item.image_path and image_pipeline.image_exists(item.image_path)
             else None)
    video = (resolve(item.video_path)
             if item.video_path and image_pipeline.image_exists(item.video_path)
             else None)
    sent = bot.send_message(chat_id=target, text=build_post_text(item),
                            image_path=image, video_path=video)

    if sent is None:
        # Возвращаем в очередь, иначе новость застрянет в статусе approved.
        db.update_status(settings.db_path, item_id, NewsStatus.PENDING_MODERATION)
        return "Не удалось опубликовать, новость вернулась в очередь."

    db.update_status(settings.db_path, item_id, NewsStatus.PUBLISHED)
    logger.info("Новость %s опубликована пользователем %s", item_id, update.user_id)
    return "Опубликовано"


# ==========================================================================
# Сбор новостей
# ==========================================================================

SCHEDULER_CONFIG_KEY = "scheduler"
MIN_INTERVAL_MINUTES = 10
# Как часто сообщать в чат модерации о ходе долгого сбора.
PROGRESS_INTERVAL_SECONDS = 120


def _get_scheduler_state() -> dict:
    # Значения по умолчанию берутся из переменных окружения: база на
    # хостинге обнуляется при пересборке, и без этого автосбор каждый
    # раз возвращался бы в выключенное состояние.
    return db.get_config(settings.db_path, SCHEDULER_CONFIG_KEY, default={
        "enabled": settings.auto_collect_enabled,
        "interval_minutes": settings.auto_collect_interval_minutes,
        "last_run_at": None,
    })


def _set_scheduler_state(state: dict) -> None:
    db.set_config(settings.db_path, SCHEDULER_CONFIG_KEY, state)


def _mark_scheduler_run() -> None:
    state = _get_scheduler_state()
    state["last_run_at"] = datetime.now(timezone.utc).isoformat()
    _set_scheduler_state(state)


def _schedule_status_text() -> str:
    """Состояние автосбора словами: когда был прошлый обход и через
    сколько ждать следующий. Строка с датой в ISO об этом молчала, а
    спрашивают именно это."""
    state = _get_scheduler_state()
    interval = state.get("interval_minutes",
                         settings.auto_collect_interval_minutes)
    enabled = bool(state.get("enabled"))

    last_run = state.get("last_run_at")
    when_last = "ещё не было"
    when_next = "при ближайшей проверке"
    if last_run:
        try:
            moment = datetime.fromisoformat(last_run)
            when_last = moment.astimezone().strftime("%d.%m в %H:%M")
            left = int(
                (timedelta(minutes=interval)
                 - (datetime.now(timezone.utc) - moment)).total_seconds() // 60
            )
            when_next = f"через {left} мин" if left > 0 else "вот-вот"
        except ValueError:
            when_last = last_run

    lines = [
        "🕒 <b>Автосбор</b>",
        "",
        f"Состояние: {'включён ✅' if enabled else 'выключен ⏸'}",
        f"Интервал: {interval} мин.",
        f"Последний обход: {when_last}",
    ]
    if enabled:
        lines.append(f"Следующий: {when_next}")
    else:
        lines += ["", "Включить: /schedule_on"]
    if _collection_lock.locked():
        lines += ["", "Прямо сейчас идёт сбор."]
    return "\n".join(lines)


def run_collection(notify_chat: int | None = None) -> None:
    """Сбор идёт в рабочем потоке, чтобы не останавливать опрос событий."""
    global _collection_started_at

    if not _collection_lock.acquire(blocking=False):
        if notify_chat:
            # Сколько уже идёт — важнее самого факта занятости: обход
            # 81 региональной ленты с догрузкой страниц занимает
            # минуты, и без этой цифры непонятно, работает бот или
            # завис, а повторные /fetch выглядят как «не отвечает».
            started = _collection_started_at
            if started:
                minutes = int((time.time() - started) // 60)
                how_long = (f"идёт {minutes} мин" if minutes
                            else "начался меньше минуты назад")
            else:
                how_long = "уже идёт"
            bot.send_message(
                chat_id=notify_chat,
                text=f"⏳ <b>Сбор {how_long}.</b>\n\n"
                     "Полный обход занимает несколько минут: лент МВД России "
                     "больше восьмидесяти, и для отобранных новостей "
                     "догружаются страницы. Результат придёт сюда сам, "
                     "повторять команду не нужно.")
        return

    _collection_started_at = time.time()
    try:
        _mark_scheduler_run()

        def deliver(item) -> None:
            """Новость уходит модераторам сразу, как только готова."""
            try:
                send_to_moderators(item)
            except Exception:
                logger.exception("Не удалось отправить новость %s", item.id)

        # Признаки жизни во время долгого обхода. Не чаще раза в две
        # минуты: цикл сообщает о прогрессе на каждой новости, и без
        # ограничения чат модерации превратился бы в ленту отчётов.
        last_ping = [time.time()]

        def heartbeat(text: str) -> None:
            if not notify_chat:
                return
            now = time.time()
            if now - last_ping[0] < PROGRESS_INTERVAL_SECONDS:
                return
            last_ping[0] = now
            try:
                bot.send_message(chat_id=notify_chat, text=f"⌛ {text}")
            except Exception:
                logger.debug("Не удалось отправить сообщение о ходе сбора")

        items, stats = run_collection_cycle(on_item=deliver, progress=heartbeat)

        if notify_chat:
            header = ("✅ <b>Сбор завершён</b>" if items
                      else "🔍 <b>Новых подходящих новостей не найдено</b>")
            bot.send_message(chat_id=notify_chat,
                             text=header + "\n\n" + "\n".join(stats.summary_lines()))
    except Exception as exc:
        logger.exception("Ошибка сбора новостей")
        if notify_chat:
            bot.send_message(chat_id=notify_chat,
                             text=f"❌ Ошибка сбора: {html.escape(str(exc))[:300]}")
    finally:
        _collection_started_at = None
        _collection_lock.release()


def scheduler_loop() -> None:
    """Фоновый поток: раз в минуту проверяет, не пора ли собирать."""
    while True:
        time.sleep(60)
        try:
            state = _get_scheduler_state()
            if not state.get("enabled"):
                continue

            interval = state.get("interval_minutes",
                                 settings.default_post_interval_minutes)
            last_run = state.get("last_run_at")
            due = True
            if last_run:
                try:
                    elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(last_run)
                    due = elapsed >= timedelta(minutes=interval)
                except ValueError:
                    due = True
            if not due or _collection_lock.locked():
                continue

            logger.info("Плановый автосбор...")
            run_collection(_moderator_chat_id())
        except Exception:
            logger.exception("Ошибка планового автосбора")


# ==========================================================================
# Команды
# ==========================================================================

def handle_command(update: MaxUpdate, command: str, args: str) -> None:
    user_id = update.user_id
    is_moderator = has_role(user_id, UserRole.MODERATOR)
    is_admin = has_role(user_id, UserRole.ADMIN)

    # --- публичные ---
    if command in ("start", "menu"):
        _awaiting_question.discard(user_id or 0)
        show_menu(update)
        if is_moderator:
            reply(update, staff_help(
                UserRole.ADMIN if is_admin else UserRole.MODERATOR))
        return
    if command == "help":
        reply(update, PUBLIC_HELP, [BACK_TO_MENU])
        if is_moderator:
            reply(update, staff_help(
                UserRole.ADMIN if is_admin else UserRole.MODERATOR))
        return
    if command == "situations":
        show_situations(update); return
    if command == "phones":
        show_phones(update); return
    if command == "resources":
        show_resources_home(update); return
    if command == "news":
        show_news(update); return
    if command == "education":
        show_education(update); return
    if command == "urui":
        show_urui(update); return
    if command == "region":
        show_region_picker(update); return
    if command == "about":
        reply(update, ABOUT_TEXT, [BACK_TO_MENU]); return
    if command == "ask":
        if args.strip():
            answer_question(update, args)
        else:
            start_ask(update)
        return
    if command == "whoami":
        user = db.get_user(settings.db_path, user_id) if user_id else None
        role = f"роль: <b>{user.role.value}</b>" if user else "роли нет"
        reply(update, f"🆔 Ваш ID в MAX: <code>{user_id}</code>\n{role}")
        return
    if command == "chatid":
        reply(update, f"🆔 ID этого чата: <code>{update.chat_id}</code>")
        return

    # --- служебные ---
    if not is_moderator:
        reply(update,
              "⛔ У вас нет доступа к этой команде.\n\n"
              f"🆔 Ваш ID в MAX: <code>{user_id}</code> — передайте "
              "его администратору, чтобы он выдал права.\n\n"
              "Доступные разделы — в меню.", [BACK_TO_MENU])
        return

    if command == "fetch":
        if _moderator_chat_id() is None:
            reply(update, "⚠️ MAX_MODERATOR_CHAT_ID не задан. Узнать id — /chatid")
            return
        reply(update, "⏳ Запускаю сбор новостей, это займёт несколько минут...")
        _worker.submit(run_collection, update.chat_id)
        return

    if command == "pending":
        items = db.get_by_status(settings.db_path, NewsStatus.PENDING_MODERATION)
        if not items:
            reply(update, "✨ Очередь пуста."); return
        reply(update, f"📋 В очереди {len(items)} новостей.")
        for item in items:
            send_to_moderators(item, chat_id=update.chat_id)
            time.sleep(0.4)
        return

    if command == "version":
        # Состояние витрины здесь не для красоты: если экран не
        # открывается, первым делом нужно знать, поднялась ли веб-часть
        # вообще — по логу это видно только при старте.
        if settings.web_enabled:
            web = (f"🖥 <b>Витрина:</b> включена, порт {settings.web_port}, "
                   "адрес /screen")
        else:
            web = "🖥 <b>Витрина:</b> выключена (WEB_ENABLED=false)"
        reply(update,
              f"🏷 <b>Версия кода:</b> {APP_VERSION}\n"
              f"{web}\n\n"
              "<b>Что в этой версии:</b>\n"
              + "\n".join(f"• {line}" for line in CHANGES)
              + "\n\n<i>Если версия старее ожидаемой — хостинг собрал "
                "не последний код, нужна пересборка.</i>")
        return

    if command == "screen":
        _cmd_screen(update); return

    if command == "sources":
        reply(update, "🔌 Проверяю источники, это займёт полминуты...")
        _worker.submit(_cmd_sources, update)
        return

    if command == "stats":
        _cmd_stats(update); return
    if command == "audience":
        _cmd_audience(update); return
    if command == "schedule_status":
        reply(update, _schedule_status_text())
        return

    if not is_admin:
        reply(update, "⛔ Эта команда доступна только администратору.")
        return

    _handle_admin_command(update, command, args)


def _handle_admin_command(update: MaxUpdate, command: str, args: str) -> None:
    if command == "diag":
        _cmd_diag(update); return

    if command == "schedule_on":
        state = _get_scheduler_state(); state["enabled"] = True
        _set_scheduler_state(state)
        reply(update, f"✅ Автосбор включён, интервал {state['interval_minutes']} мин.")
        return
    if command == "schedule_off":
        state = _get_scheduler_state(); state["enabled"] = False
        _set_scheduler_state(state)
        reply(update, "⏸ Автосбор выключен."); return
    if command == "set_interval":
        if not args.strip().isdigit():
            reply(update, "Использование: /set_interval 120"); return
        minutes = int(args.strip())
        if minutes < MIN_INTERVAL_MINUTES:
            reply(update, f"Минимум {MIN_INTERVAL_MINUTES} минут."); return
        state = _get_scheduler_state(); state["interval_minutes"] = minutes
        _set_scheduler_state(state)
        reply(update, f"✅ Интервал: {minutes} мин."); return

    if command == "add_moderator":
        _cmd_add_moderator(update, args); return

    if command == "remove_moderator":
        raw = args.strip()
        if not raw.isdigit():
            # Без аргумента показываем список с кнопками: номера
            # идентификаторов никто наизусть не помнит.
            _show_moderators(update, with_remove_buttons=True)
            return
        reply(update, _remove_moderator(update, int(raw))); return

    if command == "list_moderators":
        _show_moderators(update, with_remove_buttons=True); return

    if command == "clear":
        pending = db.get_by_status(settings.db_path, NewsStatus.PENDING_MODERATION)
        if not pending:
            reply(update, "🧹 Очередь уже пуста."); return
        reply(update, f"⚠️ В очереди {len(pending)} постов.\n\n"
                      f"Подтвердите: /clear_confirm")
        return
    if command == "clear_confirm":
        count = db.archive_all_pending(settings.db_path)
        reply(update, f"✅ Архивировано: {count}"); return

    if command == "cleanup_images":
        removed = image_pipeline.cleanup_orphan_images(
            db.all_image_paths(settings.db_path))
        reply(update, f"🧹 Удалено изображений: {removed}"); return

    if command == "assistant_log":
        entries = db.recent_assistant_questions(settings.db_path, limit=10)
        if not entries:
            reply(update, "Вопросов пока не было."); return
        for entry in entries:
            reply(update,
                  f"🕒 {entry['asked_at'][:16].replace('T', ' ')} · "
                  f"<code>{entry['telegram_id']}</code>\n\n"
                  f"<b>Вопрос:</b> {html.escape(entry['question'][:300])}\n\n"
                  f"<b>Ответ:</b> {(entry['answer'] or '—')[:1200]}")
            time.sleep(0.3)
        return

    if command == "broadcast":
        if not args.strip():
            reply(update, "Использование: /broadcast текст сообщения"); return
        _worker.submit(_do_broadcast, update, args.strip())
        return

    if command == "add_resource":
        _cmd_add_resource(update, args); return
    if command == "list_resources":
        items = db.list_resources(settings.db_path, category=args.strip() or None)
        if not items:
            reply(update, "Список пуст."); return
        lines = [f"<code>{i.id}</code> | {i.region or 'федеральный'}\n"
                 f"{html.escape(i.name)}\n{html.escape(i.url)}" for i in items]
        for start in range(0, len(lines), 10):
            reply(update, "\n\n".join(lines[start:start + 10]))
            time.sleep(0.3)
        return
    if command == "remove_resource":
        removed = db.remove_resource(settings.db_path, args.strip())
        reply(update, "✅ Удалено." if removed else "❔ Не найдено."); return
    if command == "reseed":
        added = seed_public_resources(update_existing=True)
        reply(update, f"✅ Справочник обновлён. Новых записей: {added}"); return

    if command == "test_publish":
        target = _publish_chat_id()
        if target is None:
            reply(update, "MAX_PUBLISH_CHAT_ID не задан."); return
        sent = bot.send_message(
            chat_id=target,
            text=args.strip() or "Проверка связи: бот «Мы Вам Доверяем».")
        reply(update, "✅ Отправлено в канал." if sent else "❌ Не отправилось.")
        return

    # Версия в ответе на опечатку — чтобы по одному сообщению было
    # видно, какая сборка крутится на сервере: «неизвестная команда»
    # у свежей команды означает именно устаревший деплой.
    reply(update, f"Неизвестная команда. Список — /help\n"
                  f"<i>Версия кода: {APP_VERSION}</i>")


# --------------------------------------------------------------------------
# Модераторы
# --------------------------------------------------------------------------
#
# В MAX человек не видит собственный числовой идентификатор, и сообщить
# его администратору не может. Поэтому основной способ назначения —
# кнопки со списком участников чата (GET /chats/{id}/members), а ввод
# ID оставлен как запасной вариант.

def _display_name(user: BotUser) -> str:
    if user.full_name:
        return user.full_name
    if user.username:
        return f"@{user.username}"
    # Роль могли выдать по ID или ботстрапом из MAX_ADMIN_IDS, когда имя
    # ещё не было известно. Оно появляется в таблице аудитории при первом
    # обращении человека к боту — берём оттуда, чтобы в списке не было
    # одних цифр.
    known = db.get_audience_name(settings.db_path, user.telegram_id)
    return known or f"ID {user.telegram_id}"


def _cmd_add_moderator(update: MaxUpdate, args: str) -> None:
    raw = args.strip().lstrip("@")

    if raw.isdigit():
        reply(update, _grant_moderator(update, int(raw)))
        return

    if update.chat_id is None or update.is_private:
        reply(update,
              "Назначать модераторов удобнее в чате модерации: там бот "
              "покажет участников кнопками.\n\n"
              "Из личной переписки можно указать ID: "
              "<code>/add_moderator 3959125</code>\n"
              "Свой ID человек узнаёт командой /whoami.")
        return

    members = bot.get_chat_members(update.chat_id)
    candidates = [
        m for m in members
        if not m.get("is_bot")
        and not has_role(m.get("user_id"), UserRole.MODERATOR)
    ]

    if not candidates:
        reply(update,
              "Все участники этого чата уже имеют доступ "
              "(или в чате только бот).", [BACK_TO_MENU])
        return

    rows = [
        [callback_button(
            f"➕ {m.get('name') or m.get('first_name') or m['user_id']}",
            f"mod:add:{m['user_id']}",
        )]
        for m in candidates[:20]
    ]
    reply(update,
          "👥 <b>Кого назначить модератором?</b>\n\n"
          "Модератор сможет запускать сбор новостей и публиковать посты.",
          rows)


def _grant_moderator(update: MaxUpdate, user_id: int, name: str | None = None) -> str:
    """Выдаёт роль модератора. Возвращает текст для ответа."""
    existing = db.get_user(settings.db_path, user_id)
    if existing and existing.role == UserRole.ADMIN:
        return "Это администратор — у него и так полный доступ."

    # Имя берём из чата или из того, что уже знаем о пользователе:
    # в списке «кто имеет доступ» голые цифры бесполезны.
    if name is None and update.chat_id is not None:
        for member in bot.get_chat_members(update.chat_id):
            if member.get("user_id") == user_id:
                name = member.get("name") or member.get("first_name")
                break

    db.upsert_user(settings.db_path, BotUser(
        telegram_id=user_id,
        role=UserRole.MODERATOR,
        full_name=name or (existing.full_name if existing else None),
        username=existing.username if existing else None,
        added_by=update.user_id,
    ))
    logger.info("Модератором назначен %s (%s)", user_id, name)
    if name is None and db.get_audience_name(settings.db_path, user_id) is None:
        # Роль выдана номеру, которого бот никогда не видел. Чаще
        # всего это опечатка или чужой идентификатор: человек будет
        # уверен, что доступ есть, а кнопки продолжат отказывать.
        return (f"⚠️ Роль выдана ID <code>{user_id}</code>, но человек с таким\n"
                "идентификатором ни разу не обращался к боту. Скорее всего\n"
                "ID неверный: пусть он напишет боту /whoami и пришлёт\n"
                "номер оттуда.")
    return f"✅ {name or user_id} назначен модератором."


def _remove_moderator(update: MaxUpdate, user_id: int) -> str:
    if user_id in settings.bot_admin_ids:
        return "⛔ Этот администратор задан в MAX_ADMIN_IDS — снимите его там."

    if user_id in settings.bot_moderator_ids:
        # Иначе роль «снялась бы» лишь до ближайшего перезапуска.
        return "⛔ Этот модератор задан в MAX_MODERATOR_IDS — снимите его там."

    if user_id == update.user_id:
        return "⛔ Нельзя снять роль с самого себя."

    existing = db.get_user(settings.db_path, user_id)
    if existing is None:
        return "У этого человека и так нет роли."

    db.remove_user(settings.db_path, user_id)
    logger.info("Роль снята с %s", user_id)
    return f"✅ Роль снята: {_display_name(existing)}"


def _show_moderators(update: MaxUpdate, with_remove_buttons: bool = False) -> None:
    users = db.list_users(settings.db_path)
    if not users:
        reply(update, "Список пуст. Назначить: /add_moderator")
        return

    lines = ["👥 <b>Доступ к боту</b>\n"]
    rows: list[list[dict]] = []

    for user in users:
        icon = "👑" if user.role == UserRole.ADMIN else "🛡"
        if user.telegram_id in settings.bot_admin_ids:
            fixed = " · из MAX_ADMIN_IDS"
        elif user.telegram_id in settings.bot_moderator_ids:
            fixed = " · из MAX_MODERATOR_IDS"
        else:
            fixed = " · только в базе"
        lines.append(
            f"{icon} {html.escape(_display_name(user))} — "
            f"<code>{user.telegram_id}</code>{fixed}"
        )
        # Снимать можно только модераторов: администратора из переменной
        # окружения кнопкой не убрать, и показывать такую кнопку нечестно.
        if (with_remove_buttons and user.role == UserRole.MODERATOR
                and user.telegram_id not in settings.bot_admin_ids
                and user.telegram_id not in settings.bot_moderator_ids):
            rows.append([callback_button(
                f"❌ Снять: {_display_name(user)[:24]}", f"mod:del:{user.telegram_id}"
            )])

    # Роли живут в базе, а база на хостинге пересоздаётся при
    # каждой пересборке. Пока модератор не вписан в переменную
    # окружения, его права исчезнут при ближайшем обновлении —
    # сказать об этом нужно сразу, а не ждать, пока человек
    # останется без доступа.
    only_db = [u for u in users
               if u.role == UserRole.MODERATOR
               and u.telegram_id not in settings.bot_moderator_ids
               and u.telegram_id not in settings.bot_admin_ids]
    if only_db:
        ids = ",".join(str(u.telegram_id) for u in only_db)
        lines.append(
            "\n⚠️ Права, выданные кнопкой, хранятся только в базе "
            "и пропадут при следующей пересборке бота. Чтобы они "
            "сохранялись, добавьте на хостинге переменную "
            f"<code>MAX_MODERATOR_IDS={ids}</code>"
        )

    rows.append([callback_button("➕ Добавить модератора", "mod:pick")])
    reply(update, "\n".join(lines), rows)


def _cmd_sources(update: MaxUpdate) -> None:
    """Проверка доступности источников с машины, где запущен бот."""
    from pipeline.source_check import check_sources, format_report

    try:
        reply(update, format_report(check_sources()))
    except Exception:
        logger.exception("Проверка источников не удалась")
        reply(update, "❌ Не удалось проверить источники, см. логи.")


def _cmd_stats(update: MaxUpdate) -> None:
    by_status = db.count_by_status(settings.db_path)
    rejects = db.count_reject_reasons(settings.db_path, days=30)
    labels = {
        "negative_marker": "негатив о сотруднике",
        "off_format": "не тот формат", "too_short": "короткий текст",
        "blood_drive": "донорская акция",
        "foreign_force": "чужое ведомство",
        "not_our_subject": "не про полицию России",
        "routine": "служебная рутина", "not_positive": "не позитивная",
        "not_authentic": "сомнительная достоверность",
        "archived": "архивировано вручную", "llm_or_legacy": "решение ИИ",
    }
    lines = [
        "📊 <b>Статистика</b>\n",
        f"⏳ На модерации: {by_status.get('pending_moderation', 0)}",
        f"📤 Опубликовано: {by_status.get('published', 0)}",
        f"📅 За 7 дней: {db.count_recent(settings.db_path, NewsStatus.PUBLISHED, 7)}",
        f"🚫 Отклонено: {by_status.get('rejected', 0)}",
    ]
    if rejects:
        lines.append("\n<b>Причины отказов за 30 дней</b>")
        lines += [f"   • {labels.get(k, k)}: {v}" for k, v in list(rejects.items())[:8]]
    audience = db.count_audience(settings.db_path)
    lines.append(f"\n👥 Пользователей: {audience['total']}, "
                 f"активны за неделю: {audience['active_week']}")
    reply(update, "\n".join(lines))


def _cmd_audience(update: MaxUpdate) -> None:
    stats = db.count_audience(settings.db_path)
    regions = db.top_audience_regions(settings.db_path, limit=8)
    lines = [
        "👥 <b>Аудитория бота</b>\n",
        f"Всего: <b>{stats['total']}</b>",
        f"Активны за 7 дней: <b>{stats['active_week']}</b>",
        f"Активны за 30 дней: <b>{stats['active_month']}</b>",
        f"Указали регион: {stats['with_region']}",
        f"Заблокировали бота: {stats['blocked']}",
        f"\n💬 Вопросов помощнику за 30 дней: "
        f"<b>{db.count_assistant_usage(settings.db_path, 30)}</b>",
    ]
    if regions:
        lines.append("\n<b>Популярные регионы</b>")
        lines += [f"   • {r} — {n}" for r, n in regions]
    reply(update, "\n".join(lines))


def _cmd_diag(update: MaxUpdate) -> None:
    from pipeline.image_render import CARD_RENDER_AVAILABLE

    missing = validate_settings()
    scheduler = _get_scheduler_state()
    lines = [
        "🔧 <b>Диагностика</b>\n",
        f"🏷 Версия кода: <b>{APP_VERSION}</b>\n",
        f"{'✅' if settings.max_bot_token else '❌'} Токен MAX",
        f"{'✅' if settings.moderator_chat_id else '❌'} Чат модераторов: "
        f"<code>{settings.moderator_chat_id or '—'}</code>",
        f"{'✅' if settings.publish_chat_id else '❌'} Канал публикации: "
        f"<code>{settings.publish_chat_id or '—'}</code>",
        f"{'✅' if settings.ai_configured else '❌'} AI Provider: "
        f"<code>{html.escape(settings.ai_base_url)}</code>",
        "",
        f"{'✅' if CARD_RENDER_AVAILABLE else '❌'} Рендер карточек (Pillow)",
        f"ℹ️ Удалённая генерация: {image_pipeline.generation_status()}",
        f"{'✅' if settings.assistant_enabled and settings.ai_configured else '❌'} "
        f"ИИ-помощник, лимит {settings.assistant_daily_limit}/сутки",
        "",
        f"🕒 Автосбор: {'включён' if scheduler.get('enabled') else 'выключен'}, "
        f"интервал {scheduler.get('interval_minutes')} мин.",
        f"📡 Источников: RSS {len(settings.rss_sources)}, "
        f"Telegram-каналов {len(settings.telegram_channels)}",
    ]
    # Где лежат данные — первое, что нужно знать после пересборки:
    # база внутри образа каждый раз начинается с нуля, и роли, очередь
    # и картинки опубликованных постов пропадают.
    if DATA_DIR == PROJECT_ROOT:
        storage_note = ("⚠️ Данные внутри проекта: пересборку образа "
                        "не переживут. Задайте <code>DATA_DIR</code>.")
    else:
        storage_note = (f"✅ Папка данных: <code>{html.escape(str(DATA_DIR))}</code>")
    lines += ["", "<b>Хранение</b>", storage_note,
              f"🗄 База: <code>{html.escape(settings.db_path)}</code>"]

    lines += ["", "<b>Роли из переменных окружения</b>"]
    if settings.bot_admin_ids or settings.bot_moderator_ids:
        pairs = ([("👑", uid) for uid in settings.bot_admin_ids]
                 + [("🛡", uid) for uid in settings.bot_moderator_ids])
        for icon, uid in pairs:
            # Если бот никогда не видел этот номер, роль выдана в
            # пустоту: именно так выглядит опечатка в переменной.
            seen = db.get_audience_name(settings.db_path, uid)
            mark = (html.escape(seen) if seen
                    else "⚠️ не обращался к боту, проверьте ID")
            lines.append(f"{icon} <code>{uid}</code> — {mark}")
    else:
        lines.append("⚠️ MAX_ADMIN_IDS и MAX_MODERATOR_IDS пусты")
    if missing:
        lines.append("\n⚠️ <b>Не задано:</b>")
        lines += [f"   • {html.escape(m)}" for m in missing]
    reply(update, "\n".join(lines))


def _cmd_add_resource(update: MaxUpdate, args: str) -> None:
    if "|" not in args:
        reply(update,
              "Использование:\n<code>/add_resource категория | Название | "
              "https://ссылка | Регион</code>\n\nКатегории: "
              + ", ".join(c.value for c in ResourceCategory))
        return
    fields = [p.strip() for p in args.split("|")]
    if len(fields) < 3 or not all(fields[:3]):
        reply(update, "Нужно минимум: категория | Название | Ссылка"); return

    category, name, url = fields[0], fields[1], fields[2]
    region = fields[3] if len(fields) > 3 and fields[3] else None
    if category not in {c.value for c in ResourceCategory}:
        reply(update, f"Неизвестная категория «{html.escape(category)}»."); return
    if not url.startswith(("http://", "https://")):
        reply(update, "Ссылка должна начинаться с http:// или https://"); return
    # Справочник ведёт людей только в MAX и на сайты ведомства.
    if "t.me/" in url or "telegram.me/" in url:
        reply(update, "Ссылки на Telegram в справочник не добавляются: "
                      "проект работает через MAX."); return

    # Кириллический адрес кодируем сразу при добавлении: иначе он
    # осядет в базе как есть и будет открываться не везде.
    url = ascii_url(url)

    db.add_resource(settings.db_path, PublicResource(
        id=uuid.uuid4().hex[:12], category=category, region=region,
        name=name, url=url, added_by=update.user_id))
    reply(update, f"✅ Добавлено: {html.escape(name)}")


def _do_broadcast(update: MaxUpdate, text: str) -> None:
    recipients = db.list_audience_ids(settings.db_path)
    if not recipients:
        reply(update, "Аудитория пуста."); return

    sent = failed = 0
    for user_id in recipients:
        if bot.send_message(user_id=user_id, text=text) is not None:
            sent += 1
        else:
            db.mark_audience_blocked(settings.db_path, user_id)
            failed += 1
        time.sleep(0.1)

    reply(update, f"📣 <b>Рассылка завершена</b>\n\n"
                  f"✅ Доставлено: {sent}\n⚠️ Не доставлено: {failed}")


# ==========================================================================
# Разбор событий
# ==========================================================================

def _cmd_screen(update: MaxUpdate) -> None:
    """
    Где открыть витрину и в каком она состоянии.

    Команды с таким именем раньше не было: /screen — это путь страницы,
    и в переписке бот отвечал «Неизвестная команда». Набрать её в чате
    естественно, поэтому бот отдаёт готовый адрес и настройки экрана.
    """
    if not settings.web_enabled:
        reply(update,
              "🖥 <b>Витрина выключена</b>\n\n"
              "Веб-часть не поднимается: <code>WEB_ENABLED=false</code>.",
              [BACK_TO_MENU])
        return
    if not settings.screen_enabled:
        reply(update,
              "🖥 <b>Витрина отключена</b>\n\n"
              "Страница закрыта настройкой "
              "<code>SCREEN_ENABLED=false</code>.",
              [BACK_TO_MENU])
        return

    lines = [
        "🖥 <b>Витрина</b>\n",
        f"Пост держится на экране: <b>{settings.screen_interval_seconds} с</b>",
        f"В обороте последних постов: <b>{settings.screen_items}</b>",
        f"Список обновляется каждые <b>{settings.screen_refresh_seconds} с</b>",
    ]

    buttons: list[list[dict]] = []
    url = settings.screen_url
    if url:
        lines.append(f"\nАдрес: {html.escape(url)}")
        buttons.append([link_button("🖥 Открыть витрину", url)])
    else:
        lines.append(
            "\nАдрес складывается из домена сервера и пути "
            f"<code>/screen</code> (порт {settings.web_port}). Чтобы бот "
            "показывал его целиком и давал кнопку, задайте переменную "
            "<code>WEB_PUBLIC_URL</code>."
        )

    lines.append(
        "\n<b>Настройка отдельного экрана</b> — параметрами в адресе, "
        "сервер трогать не нужно:\n"
        "<code>/screen?region=Свердловская область</code>\n"
        "<code>/screen?interval=120&amp;limit=10</code>"
    )
    lines.append(
        "\n<b>На самом экране:</b> F — во весь экран, стрелки — "
        "листать посты, пробел — пауза. Пульты телевизоров шлют те же "
        "коды стрелок."
    )

    buttons.append(BACK_TO_MENU)
    reply(update, "\n".join(lines), buttons)


def _show_decision(update: MaxUpdate, item_id: str, result: str) -> None:
    """
    Показать модератору, что кнопка сработала.

    Раньше единственным признаком было всплывающее уведомление от
    answer_callback. В MAX оно либо не показывается, либо исчезает
    мгновенно: карточка оставалась на месте вместе с кнопками, и
    отклонение выглядело так, будто ничего не произошло.

    Поэтому убираем кнопки у карточки — так видно, что решение
    принято, и повторно нажать уже нельзя. Если заменить сообщение не
    вышло (например, карточка со снимком), пишем отдельной строкой в
    чат: лучше лишняя строка, чем немое нажатие.
    """
    icons = {"Опубликовано": "✅", "Отклонено": "❌"}
    icon = icons.get(result, "ℹ️")
    who = db.get_audience_name(settings.db_path, update.user_id or 0) or ""
    line = f"{icon} <b>{html.escape(result)}</b>"
    if who:
        line += f" · {html.escape(who)}"

    item = db.get_by_id(settings.db_path, item_id)
    headline = ""
    if item:
        text = (item.rewritten_text or item.title or "").strip()
        if FOOTER_MARKER in text:
            text = text.split(FOOTER_MARKER, 1)[0]
        headline = _trim_plain(text, 300)

    full = line + ("\n\n" + headline if headline else "")

    replaced = False
    if update.callback_id:
        replaced = bot.answer_callback(
            update.callback_id, text=full, buttons=[]
        )
    if not replaced and update.chat_id:
        bot.send_message(chat_id=update.chat_id, text=full)


def _trim_plain(text: str, limit: int) -> str:
    """Текст без разметки и в пределах длины — для строки о решении."""
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


# Когда прав нет, всплывающего «Нет доступа» мало: ни нажавший, ни
# администратор не узнают, в чём дело. Идентификатор пользователя в MAX
# нигде не виден, поэтому его приходится угадывать — и права уходят не
# тому. Пишем идентификатор прямо в чат и даём кнопку назначения.
_NO_ACCESS_HINT: dict[tuple[int | None, int | None], float] = {}
_NO_ACCESS_HINT_INTERVAL = 600.0


def _report_no_access(update: MaxUpdate) -> None:
    """Сообщает в чат, кто нажал кнопку, с его настоящим ID."""
    if update.user_id is None:
        return
    key = (update.chat_id, update.user_id)
    now = time.monotonic()
    last = _NO_ACCESS_HINT.get(key)
    if last is not None and now - last < _NO_ACCESS_HINT_INTERVAL:
        return
    _NO_ACCESS_HINT[key] = now

    name = (update.user_name
            or db.get_audience_name(settings.db_path, update.user_id)
            or f"ID {update.user_id}")
    text = (
        f"⛔ У {html.escape(name)} нет прав модератора.\n\n"
        f"🆔 Настоящий ID в MAX: <code>{update.user_id}</code>\n\n"
        "Администратор выдаёт доступ кнопкой ниже или командой "
        f"<code>/add_moderator {update.user_id}</code>."
    )
    if update.chat_id is None:
        bot.send_message(user_id=update.user_id, text=text)
        return
    bot.send_message(
        chat_id=update.chat_id,
        text=text,
        buttons=[[callback_button(
            f"➕ Назначить модератором: {name[:20]}",
            f"mod:add:{update.user_id}",
        )]],
    )


def handle_callback(update: MaxUpdate) -> None:
    payload = update.payload or ""
    _track(update)

    def ack(notification: str | None = None) -> None:
        # Всплывающее уведомление разметку не понимает: теги в нём
        # видны как есть, поэтому показываем только текст.
        if notification:
            notification = _trim_plain(notification, 200)
        if update.callback_id:
            bot.answer_callback(update.callback_id, notification=notification)

    # --- модерация (только для модераторов) ---
    if payload[:2] in ("a:", "x:", "i:") or payload[:3] in ("ig:", "ic:"):
        if not has_role(update.user_id, UserRole.MODERATOR):
            ack("Нет доступа")
            _report_no_access(update)
            return

        action, _, item_id = payload.partition(":")
        if action == "a":
            result = approve_item(update, item_id)
            ack(result)
            _show_decision(update, item_id, result)
        elif action == "x":
            claimed = db.claim_for_moderation(
                settings.db_path, item_id, NewsStatus.REJECTED, update.user_id)
            result = "Отклонено" if claimed else "Уже обработана"
            ack(result)
            _show_decision(update, item_id, result)
        else:
            # «i:» — прежняя единственная кнопка. В чате ещё висят
            # карточки с ней, и нажатие должно работать по-старому.
            as_card = action in ("i", "ic")
            ack("Собираю карточку…" if as_card else "Рисую иллюстрацию…")
            item = db.get_by_id(settings.db_path, item_id)
            if item and item.status == NewsStatus.PENDING_MODERATION:
                updated = regenerate_image(item_id, force_card=as_card)
                if updated:
                    send_to_moderators(updated, chat_id=update.chat_id)
        return

    # --- управление модераторами (только админ) ---
    if payload.startswith("mod:"):
        if not has_role(update.user_id, UserRole.ADMIN):
            ack("Только для администратора")
            return

        action, _, value = payload[4:].partition(":")
        if action == "pick":
            ack()
            _cmd_add_moderator(update, "")
        elif action == "add" and value.isdigit():
            ack(_grant_moderator(update, int(value)))
            _show_moderators(update, with_remove_buttons=True)
        elif action == "del" and value.isdigit():
            ack(_remove_moderator(update, int(value)))
            _show_moderators(update, with_remove_buttons=True)
        else:
            ack()
        return

    # Здесь ack() не вызываем: на это нажатие ответит сам раздел,
    # заменив текст сообщения. Второй ответ на тот же callback MAX уже
    # не примет.
    show_section(update, payload)


def show_section(update: MaxUpdate, payload: str) -> None:
    """
    Открывает раздел меню прямо в том сообщении, где нажали кнопку.

    Нажатие запоминаем на время разбора: его подхватит reply() и
    ответит на него текстом раздела — MAX подставит этот текст вместо
    прежнего. Так переписка с ботом остаётся одной карточкой, которая
    меняется под пальцем, а не лентой, в которой нужно искать
    последний ответ.
    """
    _pending_callback.set(update.callback_id)
    try:
        _open_section(update, payload)
    finally:
        unanswered = _pending_callback.get()
        # Событие разобрано — дальше бот снова пишет обычными
        # сообщениями: рассылка, карточки на модерацию, ответы
        # помощника на вопрос, набранный руками.
        _pending_callback.set(None)
        if unanswered:
            # Раздел ничего не ответил (кнопка-заглушка, неизвестный
            # payload) — нажатие всё равно нужно закрыть, иначе в MAX
            # у человека остаётся висеть ожидание.
            bot.answer_callback(unanswered)


def _open_section(update: MaxUpdate, payload: str) -> None:
    # --- публичное меню ---
    if payload == "m:home":
        _awaiting_question.discard(update.user_id or 0)
        show_menu(update)
    elif payload == "m:sit":
        show_situations(update)
    elif payload == "m:ph":
        show_phones(update)
    elif payload == "m:ask":
        start_ask(update)
    elif payload == "m:res":
        show_resources_home(update)
    elif payload == "m:news":
        show_news(update)
    elif payload == "m:edu":
        show_education(update)
    elif payload == "m:urui":
        show_urui(update)
    elif payload == "m:urui:faq":
        show_urui_faq(update)
    elif payload == "edu:steps":
        show_education_article(update, EDUCATION_STEPS)
    elif payload == "edu:sel":
        show_education_article(update, EDUCATION_SELECTION)
    elif payload == "edu:spec":
        show_education_article(update, EDUCATION_SPECIALTIES)
    elif payload == "edu:faq":
        show_education_article(update, EDUCATION_FAQ)
    elif payload.startswith("edu:k:"):
        show_academy_kind(update, payload[6:])
    elif payload.startswith("edu:v:"):
        show_academy(update, payload[6:])
    elif payload == "m:reg":
        show_region_picker(update)
    elif payload == "m:about":
        reply(update, ABOUT_TEXT, [BACK_TO_MENU])
    elif payload.startswith("s:"):
        show_situation(update, payload[2:])
    elif payload.startswith("r:"):
        _, key, page = payload.split(":", 2)
        show_resource_category(update, key, int(page))
    elif payload.startswith("rr:"):
        _, key, index = payload.split(":", 2)
        show_resource_region(update, key, int(index))
    elif payload.startswith("gp:"):
        show_region_picker(update, int(payload[3:]))
    elif payload.startswith("g:"):
        set_region(update, int(payload[2:]))
    elif payload == "gc":
        if update.user_id:
            db.set_audience_region(settings.db_path, update.user_id, None)
        reply(update, "📍 Регион сброшен.", [BACK_TO_MENU])
    elif payload == "noop":
        pass
    else:
        logger.debug("Неизвестный payload: %s", payload)


# Названия разделов обычными словами.
#
# Команды на латинице помнить необязательно: человек пишет «меню» или
# «телефоны» — бот открывает раздел. Текст сверяем целиком, а не по
# вхождению: «что делать, если украли телефон» — это вопрос помощнику,
# а не кнопка «Телефоны».
#
# Знаки и значки при сверке отбрасываются, поэтому подпись кнопки,
# скопированная из переписки вместе со значком, тоже сработает.

_ALIAS_CLEAN_RE = re.compile(r"[^0-9a-zа-я ]+")


def _normalize_alias(text: str) -> str:
    """Приводит фразу к виду, в котором её можно искать в словаре."""
    text = text.lower().replace("ё", "е")
    return " ".join(_ALIAS_CLEAN_RE.sub(" ", text).split())


_PUBLIC_ALIASES_RAW: dict[str, tuple[str, ...]] = {
    "menu": ("меню", "главное меню", "в меню", "назад", "начать", "старт",
             "отмена", "menu", "start", "home", "cancel"),
    "help": ("помощь", "справка", "что умеешь", "что ты умеешь",
             "команды", "help"),
    "situations": ("что делать", "что делать если", "памятки", "памятка",
                   "ситуации", "инструкции", "все ситуации",
                   "готовые памятки", "situations"),
    "phones": ("телефоны", "телефон", "номера", "экстренные телефоны",
               "телефоны доверия", "телефон доверия", "phones"),
    "resources": ("источники", "официальные источники", "каналы",
                  "официальные каналы", "ресурсы", "справочник",
                  "источники мвд россии", "resources"),
    "news": ("новости", "хорошие новости", "лента", "news"),
    "education": ("учеба", "учеба в мвд", "учеба в мвд россии",
                  "образование", "поступление", "вузы", "вузы мвд",
                  "список вузов", "другие вузы мвд россии",
                  "куда поступать", "education"),
    "urui": ("урюи", "урюи мвд", "урюи мвд россии", "поступление в урюи",
             "урюи мвд россии поступление",
             "уральский юридический институт", "urui"),
    "region": ("регион", "мой регион", "выбрать регион", "region"),
    "about": ("о проекте", "про проект", "о боте", "про бота", "about"),
    "ask": ("задать вопрос", "задать свой вопрос", "еще вопрос",
            "вопрос", "спросить", "помощник", "ask"),
    "whoami": ("кто я", "мой id", "мой ид", "мой айди", "whoami"),
}

# Служебные слова работают только у сотрудников: иначе случайное
# «статистика» в переписке упиралось бы в «у вас нет доступа».
_STAFF_ALIASES_RAW: dict[str, tuple[str, ...]] = {
    "version": ("версия", "версия кода", "version"),
    "screen": ("витрина", "экран", "screen"),
    "pending": ("очередь", "очередь модерации", "pending"),
    "diag": ("диагностика", "diag"),
    "stats": ("статистика", "stats"),
    "audience": ("аудитория", "audience"),
    "chatid": ("id чата", "айди чата", "chatid"),
}


def _build_aliases(raw: dict[str, tuple[str, ...]]) -> dict[str, str]:
    return {_normalize_alias(word): command
            for command, words in raw.items() for word in words}


_PUBLIC_ALIASES = _build_aliases(_PUBLIC_ALIASES_RAW)
_STAFF_ALIASES = _build_aliases(_STAFF_ALIASES_RAW)


def _alias_command(text: str, *, staff: bool) -> str | None:
    """Команда, которую человек назвал словами, или None."""
    key = _normalize_alias(text)
    if not key or len(key) > 40:
        return None
    if staff and key in _STAFF_ALIASES:
        return _STAFF_ALIASES[key]
    return _PUBLIC_ALIASES.get(key)


_SMALLTALK = {
    "привет", "здравствуйте", "добрый день", "доброе утро", "добрый вечер",
    "спасибо", "благодарю", "спс", "пока", "ок", "окей", "хорошо",
    "понятно", "ясно", "да", "нет", "тест",
}


def handle_message(update: MaxUpdate) -> None:
    text = (update.text or "").strip()
    if not text:
        return

    _track(update)

    if text.startswith("/"):
        parts = text[1:].split(maxsplit=1)
        command = parts[0].split("@")[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        handle_command(update, command, args)
        return

    # В любом групповом чате бот отвечает ТОЛЬКО на команды.
    #
    # Раньше для чата модераторов было исключение — там он работал как в
    # личке и лез с ответами помощника в каждое обсуждение, мешая разбору
    # новостей. Обсуждение поста между кураторами — не вопрос к боту.
    # Нужен ответ помощника — пишите боту в личку или /ask <вопрос>.
    if not update.is_private:
        return

    # Название раздела словами равносильно команде. Проверяем это до
    # режима вопроса: человек, передумавший спрашивать, пишет «меню» —
    # и должен выйти в меню, а не отправить это слово помощнику.
    named = _alias_command(text, staff=has_role(update.user_id,
                                                UserRole.MODERATOR))
    if named:
        _awaiting_question.discard(update.user_id or 0)
        handle_command(update, named, "")
        return

    if update.user_id in _awaiting_question:
        answer_question(update, text)
        return

    if text.lower().strip(" .,!?…") in _SMALLTALK:
        reply(update, "Здравствуйте! Выберите раздел или просто напишите вопрос.",
              MENU_BUTTONS)
        return

    if len(text) < assistant.MIN_QUESTION_CHARS:
        reply(update, "Не понял вопрос. Выберите раздел или напишите подробнее.",
              MENU_BUTTONS)
        return

    if settings.assistant_enabled and settings.ai_configured:
        answer_question(update, text)
    else:
        reply(update, "Выберите раздел:", MENU_BUTTONS)


def handle_update(update: MaxUpdate) -> None:
    if update.type == "message_callback":
        handle_callback(update)
    elif update.type == "message_created":
        handle_message(update)
    elif update.type == "bot_started":
        _track(update)
        show_menu(update)
    elif update.type == "bot_added":
        logger.info("Бот добавлен в чат %s", update.chat_id)
        if update.chat_id is not None:
            bot.send_message(
                chat_id=update.chat_id,
                text=f"👮 Бот подключён.\nID этого чата: <code>{update.chat_id}</code>",
            )
    elif update.type in ("bot_stopped", "bot_removed"):
        if update.user_id:
            db.mark_audience_blocked(settings.db_path, update.user_id)
    else:
        logger.debug("Событие без обработчика: %s", update.type)


# ==========================================================================
# Запуск
# ==========================================================================

# Команды для меню MAX задаются вручную у @MasterBot (/commands) —
# API их менять не позволяет. Список для копирования:
#
#   menu - Главное меню
#   situations - Что делать, если…
#   phones - Экстренные телефоны
#   ask - Задать вопрос
#   resources - Официальные источники МВД
#   news - Хорошие новости
#   education - Учёба в МВД
#   urui - Поступление в УрЮИ МВД России
#   region - Выбрать свой регион
#   about - О проекте
#   help - Справка


def poll_forever() -> None:
    logger.info("Начинаю опрос событий MAX...")
    while True:
        try:
            for update in bot.get_updates(timeout=30):
                try:
                    handle_update(update)
                except Exception:
                    logger.exception("Ошибка обработки события %s", update.type)
        except KeyboardInterrupt:
            raise
        except Exception:
            logger.exception("Ошибка цикла опроса")
            time.sleep(5)


def main() -> None:
    global bot

    if not settings.max_bot_token:
        logger.error(
            "MAX_BOT_TOKEN не задан — бот не может запуститься.\n"
            "Скопируйте .env.example в .env и заполните значения."
        )
        sys.exit(1)

    validate_settings()
    db.init_db(settings.db_path)
    bootstrap_admins()
    seed_public_resources()

    bot = MaxBot(settings.max_bot_token)

    me = bot.get_me()
    logger.info("Бот MAX «%s» (@%s, id=%s) запущен. Версия кода: %s",
                me.get("name"), me.get("username"), me.get("user_id"), APP_VERSION)

    # Состояние автосбора в журнале при старте: иначе понять, работает
    # ли режим реального времени, можно только командой из мессенджера.
    _state = _get_scheduler_state()
    if _state.get("enabled"):
        logger.info("Автосбор включён, интервал %s мин.",
                    _state.get("interval_minutes"))
    else:
        logger.info("Автосбор выключен (/schedule_on или "
                    "AUTO_COLLECT_ENABLED=true).")

    threading.Thread(target=scheduler_loop, daemon=True,
                     name="scheduler").start()

    try:
        poll_forever()
    finally:
        from pipeline.ai_client import close_client
        close_client()
        _worker.shutdown(wait=False)
        logger.info("Бот остановлен.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Остановлено пользователем.")
