"""
Памятка-иллюстрация к посту о мошенничестве.

ЗАЧЕМ
-----
К разбору схемы обмана генератор рисовал фотографию, и это выходило
плохо даже когда кадр был «про телефон»: пост о звонках от лжесилови-
ков в Луганской Народной Республике вышел с заснеженной дорогой через
лобовое стекло. Фотография к такому посту в лучшем случае ничего не
добавляет, а в худшем сбивает с толку.

Поэтому у профилактических постов своя иллюстрация — памятка:
заголовок схемы, два-три признака, по которым её узнают, и два-три
действия. Она всегда по теме, читается с телефона в ленте и несёт то,
ради чего пост и публикуется.

КАК УСТРОЕНО
------------
Рисуется тем же набором средств, что и фирменная карточка новости
(pipeline/image_render.py): тот же синий градиент, тот же золотой
кант, тот же щит и те же шрифты из assets/fonts. Отличается
композиция: вместо сплошного текста — два блока списком.

Содержание даёт языковая модель (pipeline/memo_text.py). Если модели
нет или она ответила мусором, берётся памятка по ключевым признакам
схемы — общая, но верная.
"""
from __future__ import annotations

import hashlib

from logging_setup import get_logger
from paths import IMAGES_DIR, ensure_dirs
from pipeline.image_render import (
    CARD_RENDER_AVAILABLE, COLOR_ACCENT, COLOR_BADGE_TEXT, COLOR_BG_BOTTOM,
    COLOR_BG_TOP, COLOR_TEXT, COLOR_TEXT_MUTED, _add_glow, _load_font,
    _vertical_gradient, _wrap_text, shield_icon,
)

logger = get_logger("memo_render")

if CARD_RENDER_AVAILABLE:
    from PIL import Image, ImageDraw

# Памятка выше карточки: в неё помещаются два списка, и в ленте
# вертикальный кадр занимает больше экрана.
MEMO_WIDTH = 1080
MEMO_HEIGHT = 1350
MARGIN = 84

COLOR_PANEL = (18, 41, 82)
COLOR_DANGER = (226, 92, 86)
COLOR_SAFE = (104, 196, 134)


def _panel(draw, box, color, radius: int = 28) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=color)


def _bullet_block(draw, x: int, y: int, width: int, title: str,
                  items: list[str], marker_color, *,
                  title_size: int = 34, body_size: int = 36,
                  dry: bool = False) -> int:
    """
    Блок «заголовок + список». Возвращает нижнюю границу.

    dry=True только считает высоту, ничего не рисуя: по этим числам
    подбирается кегль, при котором памятка влезает над подвалом.
    """
    title_font = _load_font(True, title_size)
    body_font = _load_font(False, body_size)

    if not dry:
        draw.rectangle([x, y, x + 56, y + 6], fill=marker_color)
        draw.text((x, y + 22), title.upper(), font=title_font,
                  fill=marker_color)
    cursor = y + 22 + title_size + 26

    for item in items:
        lines = _wrap_text(item, body_font, width - 56, draw)
        if not dry:
            dot_y = cursor + body_size // 2 - 5
            draw.ellipse([x + 8, dot_y, x + 8 + 12, dot_y + 12],
                         fill=marker_color)
        for line in lines:
            if not dry:
                draw.text((x + 46, cursor), line, font=body_font,
                          fill=COLOR_TEXT)
            cursor += body_size + 10
        cursor += 14
    return cursor


# Подвал занимает нижнюю часть карточки; текст блоков обязан
# закончиться выше, иначе последний пункт уезжает под плашку.
FOOTER_TOP = MEMO_HEIGHT - 196


def _fit_body(draw, top: int, width: int, signs: list[str],
              actions: list[str]) -> tuple[int, list[str], list[str], int]:
    """
    Подбирает кегль списков, при котором всё помещается над подвалом.

    Сначала уменьшаем буквы, и только если и на самом мелком кегле
    текст не влезает — убираем по последнему пункту. Лучше показать
    два признака целиком, чем три обрезанных.
    """
    limit = FOOTER_TOP - 28
    for keep in (3, 2):
        trimmed_signs = signs[:keep]
        trimmed_actions = actions[:keep]
        for size in range(36, 25, -2):
            cursor = top
            if trimmed_signs:
                cursor = _bullet_block(draw, MARGIN, cursor, width,
                                       "как узнать", trimmed_signs,
                                       COLOR_DANGER, body_size=size,
                                       dry=True) + 16
            if trimmed_actions:
                cursor = _bullet_block(draw, MARGIN, cursor, width,
                                       "что делать", trimmed_actions,
                                       COLOR_SAFE, body_size=size,
                                       dry=True)
            if cursor <= limit:
                # Остаток высоты раздаём в зазор между блоками: перенос
                # строк ступенчатый, и на мелком кегле внизу иначе
                # остаётся пустая четверть карточки.
                gap = max(16, min(90, (limit - cursor) // 2 + 16))
                return size, trimmed_signs, trimmed_actions, gap
    return 26, signs[:2], actions[:2], 16


def _fit_title(draw, text: str, width: int, max_lines: int = 3):
    """Подбирает кегль заголовка так, чтобы он уложился в строки."""
    for size in range(60, 33, -3):
        font = _load_font(True, size)
        lines = _wrap_text(text, font, width, draw)
        if len(lines) <= max_lines:
            return font, lines, size
    font = _load_font(True, 34)
    lines = _wrap_text(text, font, width, draw)[:max_lines]
    return font, lines, 34


def render_memo(title: str, signs: list[str], actions: list[str], *,
                footer: str = "Положите трубку и перезвоните сами "
                              "по официальному номеру",
                output_path=None) -> str | None:
    """
    Рисует памятку и возвращает путь к файлу.

    None — если Pillow недоступен или рисование не удалось: пост
    важнее оформления, вызывающий код обязан уметь жить без картинки.
    """
    if not CARD_RENDER_AVAILABLE:
        return None

    title = (title or "").strip()
    signs = [s.strip() for s in (signs or []) if s and s.strip()][:3]
    actions = [a.strip() for a in (actions or []) if a and a.strip()][:3]
    if not title or not (signs or actions):
        logger.warning("Памятку рисовать не из чего.")
        return None

    try:
        ensure_dirs()
        canvas = _vertical_gradient(MEMO_WIDTH, MEMO_HEIGHT,
                                    COLOR_BG_TOP, COLOR_BG_BOTTOM)
        _add_glow(canvas, (MEMO_WIDTH - 140, 200), 540, (58, 110, 190), 110)
        _add_glow(canvas, (100, MEMO_HEIGHT - 160), 440, (16, 40, 82), 100)

        canvas = canvas.convert("RGBA")
        canvas.alpha_composite(
            shield_icon(560, (255, 255, 255), alpha=18, stroke=0.024,
                        inner=False),
            (MEMO_WIDTH - 130 - 280, MEMO_HEIGHT - 250 - 280),
        )
        canvas = canvas.convert("RGB")
        draw = ImageDraw.Draw(canvas)

        draw.rectangle([0, 0, MEMO_WIDTH, 10], fill=COLOR_ACCENT)

        # Шапка: щит, название канала и ярлык «памятка».
        canvas = canvas.convert("RGBA")
        canvas.alpha_composite(shield_icon(54, COLOR_ACCENT),
                               (MARGIN - 6, MARGIN - 18))
        canvas = canvas.convert("RGB")
        draw = ImageDraw.Draw(canvas)
        draw.text((MARGIN + 66, MARGIN - 6), "МЫ ВАМ ДОВЕРЯЕМ",
                  font=_load_font(True, 32), fill=COLOR_ACCENT)

        label_font = _load_font(True, 30)
        label = "ПАМЯТКА"
        label_w = draw.textlength(label, font=label_font)
        _panel(draw, [MEMO_WIDTH - MARGIN - label_w - 44, MARGIN - 14,
                      MEMO_WIDTH - MARGIN, MARGIN + 38],
               COLOR_ACCENT, radius=26)
        draw.text((MEMO_WIDTH - MARGIN - label_w - 22, MARGIN - 8), label,
                  font=label_font, fill=COLOR_BADGE_TEXT)

        # Заголовок схемы.
        width = MEMO_WIDTH - 2 * MARGIN
        title_font, title_lines, title_size = _fit_title(draw, title, width)
        cursor = MARGIN + 92
        for line in title_lines:
            draw.text((MARGIN, cursor), line, font=title_font,
                      fill=COLOR_TEXT)
            cursor += title_size + 12

        cursor += 18
        draw.rectangle([MARGIN, cursor, MARGIN + 110, cursor + 5],
                       fill=COLOR_ACCENT)
        cursor += 44

        # Два блока: признаки и действия. Кегль — такой, чтобы всё
        # уместилось над подвалом.
        body_size, signs, actions, gap = _fit_body(draw, cursor, width,
                                                   signs, actions)
        if signs:
            cursor = _bullet_block(draw, MARGIN, cursor, width,
                                   "как узнать", signs, COLOR_DANGER,
                                   body_size=body_size)
            cursor += gap
        if actions:
            cursor = _bullet_block(draw, MARGIN, cursor, width,
                                   "что делать", actions, COLOR_SAFE,
                                   body_size=body_size)

        # Подвал: короткое правило и телефоны.
        footer_top = FOOTER_TOP
        _panel(draw, [MARGIN - 24, footer_top, MEMO_WIDTH - MARGIN + 24,
                      MEMO_HEIGHT - 70], COLOR_PANEL)
        phones_font = _load_font(True, 54)
        phones = "102 · 112"
        phones_w = draw.textlength(phones, font=phones_font)
        draw.text((MEMO_WIDTH - MARGIN - phones_w, footer_top + 48), phones,
                  font=phones_font, fill=COLOR_ACCENT)

        # Ширину текста считаем от телефонов: без этого строка
        # наползала на «102 · 112».
        footer_font = _load_font(False, 28)
        text_width = MEMO_WIDTH - 2 * MARGIN - phones_w - 48
        lines = _wrap_text(footer, footer_font, text_width, draw)[:3]
        text_y = footer_top + 50 - (len(lines) - 1) * 18
        for line in lines:
            draw.text((MARGIN, text_y), line, font=footer_font,
                      fill=COLOR_TEXT_MUTED)
            text_y += 36

        if output_path is None:
            digest = hashlib.sha1(
                (title + "|".join(signs + actions)).encode("utf-8")
            ).hexdigest()[:12]
            output_path = IMAGES_DIR / f"memo_{digest}.jpg"

        canvas.save(output_path, "JPEG", quality=92, optimize=True)
        logger.info("Памятка нарисована: %s", output_path)
        return str(output_path)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось нарисовать памятку")
        return None
