"""
Составление промпта для генератора изображений по тексту новости.

ЗАЧЕМ ОТДЕЛЬНЫЙ ШАГ
-------------------
Подставлять текст новости в генератор напрямую бесполезно: модели
рисуют по визуальному описанию, а новость написана канцелярским языком
про процессуальные действия. На запрос «сотрудники ОМВД в рамках
профилактического мероприятия оказали содействие» генератор нарисует
что угодно.

Поэтому сцену сочиняет языковая модель (она у провайдера работает, в
отличие от генерации картинок): читает новость и описывает КАДР —
место, время суток, погоду, что происходит в этот момент.

ГРАНИЦЫ, КОТОРЫЕ НЕЛЬЗЯ НАРУШАТЬ
---------------------------------
Тема ведомственная, поэтому в промпте жёстко запрещено:

  * узнаваемые лица — это не фотография конкретных людей, и выдавать
    нарисованных людей за участников события нельзя;
  * точное воспроизведение формы, шевронов, гербов и номеров машин —
    официальная символика не должна подделываться;
  * текст и надписи на изображении — генераторы пишут бессмыслицу,
    а на ведомственной картинке это выглядит особенно скверно;
  * кровь, травмы, тела, оружие в действии — канал про добрые дела.

Сгенерированная картинка в любом случае помечается надписью
«Иллюстрация, сгенерировано ИИ» (см. pipeline/image_render.py).
"""
from __future__ import annotations

import hashlib
import re
from datetime import date

from config import settings
from logging_setup import get_logger
from pipeline.ai_client import AIProviderError, chat
from pipeline.ranking import is_prevention
from pipeline import shot_plan

logger = get_logger("image_prompt")

# Сколько текста новости отдаём модели: сцена берётся из первых абзацев,
# дальше обычно идут процессуальные подробности.
MAX_NEWS_CHARS = 1200

# Потолок длины промпта. Генераторы обрезают длинные описания, а лишние
# детали размывают кадр.
MAX_PROMPT_CHARS = 900

SYSTEM_PROMPT = """
Ты — художник-постановщик, который по новости придумывает ОДИН кадр
для иллюстрации к посту.

Верни описание кадра на АНГЛИЙСКОМ языке, одним абзацем, 40-70 слов.
Только описание сцены, без пояснений и без кавычек.

ГЛАВНОЕ ТРЕБОВАНИЕ — КАДР ИЗ ЭТОЙ НОВОСТИ, А НЕ ВООБЩЕ
Начни с того, что найди в тексте ОДИН конкретный предмет или место, по
которому новость узнаётся: буксировочный трос, полынью, детскую
варежку, домкрат, банкомат, школьный коридор, обгоревший наличник.
Этот предмет обязан быть в кадре и быть в нём главным. Описание,
которое подошло бы к любой другой новости, не годится.

В задании ниже дана отправная сцена. Это подсказка, а не приказ: если
в новости есть предмет точнее — бери его, а сцену подстрой под него.

ЗАПРЕЩЁННЫЕ ШТАМПЫ
Эти кадры уже были сотни раз, не предлагай их:
- двое сотрудников со спины идут по улице или по парку;
- патрульная машина с включёнными мигалками в три четверти;
- рукопожатие крупным планом в центре кадра;
- человек в форме, смотрящий вдаль;
- общий план отдела полиции с крыльцом и вывеской.
Людей в кадре может не быть вовсе — часто так сильнее.

ЧТО ОПИСЫВАТЬ
- Место действия из новости: двор, трасса, подъезд, берег реки, лесная
  тропа, рынок, школьный коридор, дежурная часть, кабинет, вокзал,
  автобусная остановка, гараж, кухня в квартире, больничный коридор.
- Время суток и погоду, если они понятны из текста.
- Что происходит в кадре: действие или след действия, а не портрет.
- Атмосферу: спокойная, рабочая, человечная.
- Русские реалии: панельные дома, «Лада», берёзы, зимняя слякоть.

КАК СНЯТО
Ракурс, оптика, свет, цвет, момент и присутствие людей заданы в
задании ниже. Следуй им, если они не противоречат новости; если
противоречат — следуй новости. Все шесть параметров должны быть
слышны в описании, иначе кадр выйдет таким же, как вчерашний.

ВРЕМЯ ГОДА
Назови его в описании прямо: снег, голые ветки, зелень, жёлтая листва.
Генератор без такого указания рисует лето.

ЧЕГО УЖЕ НЕ ДОЛЖНО БЫТЬ
Если в задании приведён список недавних кадров — ни один из них
повторять нельзя, даже другими словами.

ОБЯЗАТЕЛЬНЫЕ ОГРАНИЧЕНИЯ (нарушать нельзя)
- Люди только со спины, издалека или не в фокусе. Никаких узнаваемых
  лиц и портретов крупным планом.
- Форму не придумывай и не сокращай: как одеты сотрудники, сказано
  ниже в задании — повтори это описание своими словами целиком, вместе
  с нашивками. {insignia_rule}
- Если в задании сказано, что сотрудников в кадре нет, — не добавляй
  их и не описывай форму вовсе.
- Не описывай номера машин.
- Никакой крови, травм, тел, оружия в действии, огнестрельных ран.
- Не придумывай деталей, которых нет в новости.

СТИЛЬ
Документальная фотография, естественное освещение, спокойные цвета.

Если по новости кадр придумать невозможно (отчёт, статистика,
поздравление) — верни ровно одно слово: NONE
""".strip()

# Как описывать форму. Проверено живыми генерациями 10.11.2026:
# крой и цвет формы МВД генератор передаёт верно (тёмно-синий китель,
# фуражка с кокардой, погоны), а вот шеврон подделывает — надпись «МВД»
# на нём превращается в нечитаемый набор букв, а эмблема получается
# лишь похожей на настоящую. При просмотре в ленте это незаметно, при
# увеличении — сразу видно.
#
# Отдельная беда — спина. Генераторы обучены на снимках старого
# образца, где на спине куртки написано «ПОЛИЦИЯ»; действующий образец —
# «МВД РОССИИ». А если про нашивку не сказать вовсе, спина выходит
# пустой, чего на форменной куртке не бывает.
#
# Поэтому нашивки описываем всегда — как деталь кроя: прямоугольник в
# красной окантовке через всю спину, круглый шеврон на левом рукаве,
# погоны. Читаемость надписей на них — отдельный вопрос, им и
# управляет переключатель.
#
# По умолчанию форма узнаваемая, но символика не читается.
# Переключатель AI_IMAGE_SHOW_INSIGNIA=true разрешает генератору
# рисовать шевроны и кокарды крупно — со всеми их неточностями.
_INSIGNIA_RULE_OFF = (
    "Нашивки с формы не убирай — они на ней есть, — но опиши кадр так, "
    "чтобы надписи на них не читались: вид со спины, с расстояния или "
    "под углом."
)
_INSIGNIA_RULE_ON = (
    "Шеврон на рукаве, кокарду и нашивку на спине описывай так, как "
    "сказано в задании: на спине действующий образец «МВД РОССИИ», "
    "а не старый «ПОЛИЦИЯ»."
)

_SUFFIX_BASE = (
    "Documentary photography, natural light, muted colors, candid moment. "
    "No recognizable faces, no close-up portraits. "
    "No blood, no injuries, no weapons."
)
# Общая часть про символику: экипировку подставляет detect_unit,
# а вот знаки различия в любом случае остаются неразборчивыми.
# Если сотрудников в кадре быть не должно: предупреждение о схеме
# обмана иллюстрируется предметом, и человек в кителе там лишний.
_UNIT_NONE = (
    "No uniformed officers and no patrol cars in the frame at all — "
    "this is an object-led illustration."
)

# Зимой генератор всё равно норовит подставить зелёную траву: в
# обучающих данных уличных кадров летом на порядок больше. Поэтому
# зимний кадр отдельно запрещает зелень и требует снег.
_SUFFIX_WINTER = (
    " Winter scene: snow on the ground and on every horizontal surface, "
    "bare branches, people in heavy winter clothing, cold desaturated "
    "palette. No green grass, no foliage, no summer light."
)

_SUFFIX_SLUSH = (
    " Early winter: the first wet snow over dark ground, grey slush at "
    "the kerbs, bare branches, people already in winter coats. "
    "No green grass, no foliage, no summer light."
)

_SUFFIX_NO_INSIGNIA = (
    "Seen from behind or at a distance. The uniform is complete: "
    "shoulder boards, the round patch high on the left sleeve and the "
    "wide patch across the upper back are all in place — the back of a "
    "uniform jacket is never blank. At this distance the emblems and "
    "lettering stay small, soft and not legible. "
    "No readable text, no logos, no watermarks."
)
_SUFFIX_WITH_INSIGNIA = (
    "Peaked cap with cockade, shoulder boards, the round emblem patch "
    "high on the left sleeve, and the wide rectangular back patch "
    "between the shoulder blades lettered МВД РОССИИ in white on dark "
    "fabric with a red border — the current pattern, never the older "
    "ПОЛИЦИЯ back patch. No other lettering, no watermarks."
)

# --------------------------------------------------------------------------
# Разнообразие кадров
# --------------------------------------------------------------------------
#
# Ракурс, оптика, свет, цвет, момент, присутствие людей и сама сцена
# выбираются в pipeline/shot_plan.py: там же лежат сюжетные типы и
# память о последних кадрах, без которой соседние посты получали
# один и тот же замысел.


def wants_warning_frame(item) -> bool:
    """
    Новость-предупреждение иллюстрируется предметом, а не людьми.

    Категорию проставляет верификация (pipeline/verify.py), но она
    попадает в заметки модератора, а не в отдельное поле новости, и при
    повторной генерации картинки заметок может не оказаться. Поэтому
    проверяем три признака подряд.
    """
    notes = (getattr(item, "verification_notes", "") or "").lower()
    if "категория: предупреждение" in notes:
        return True
    tags = [str(t).lower() for t in (getattr(item, "tags", None) or [])]
    if any(t in ("мошенничество", "кибербезопасность", "профилактика")
           for t in tags):
        return True
    return is_prevention(item)


def prompt_suffix(unit_look: str | None = None, *,
                  with_officers: bool = True, winter: bool = False,
                  slush: bool = False) -> str:
    """
    Хвост, который добавляется к любому промпту: повторяет ключевые
    требования на языке генератора, потому что часть моделей следует
    финальным указаниям охотнее, чем середине описания.

    with_officers=False — предметный кадр без сотрудников: описывать
    форму в таком хвосте нельзя, иначе генератор всё равно втащит в
    кадр человека в кителе.
    """
    season = (_SUFFIX_WINTER if winter
              else _SUFFIX_SLUSH if slush else "")
    if not with_officers:
        return (f"{_SUFFIX_BASE} {_UNIT_NONE}{season} "
                "No readable text, no logos, no watermarks.")
    look = unit_look or _UNIT_DEFAULT
    tail = (_SUFFIX_WITH_INSIGNIA if settings.ai_image_show_insignia
            else _SUFFIX_NO_INSIGNIA)
    return f"{_SUFFIX_BASE} {look} {tail}{season}"


def system_prompt() -> str:
    rule = (_INSIGNIA_RULE_ON if settings.ai_image_show_insignia
            else _INSIGNIA_RULE_OFF)
    return SYSTEM_PROMPT.format(insignia_rule=rule)

# Запасного шаблона с фиксированной сценой здесь больше нет: когда
# модель недоступна, кадр собирается из того же набора ракурсов, что и
# обычный промпт (см. конец build_image_prompt). Прежний шаблон
# «улица, люди со спины» давал ровно тот однообразный кадр, от
# которого мы и уходим.

_NONE_RE = re.compile(r"^\s*none\s*$", re.IGNORECASE)


# --------------------------------------------------------------------------
# Форма по службам
# --------------------------------------------------------------------------
#
# «Тёмно-синяя форма» для всех подряд — неправда: инспектор ДПС без
# салатового жилета со светоотражающими полосами на снимке с дороги не
# похож на себя, а участковый в бронежилете похож на патрульного.
# Поэтому служба определяется по тексту новости, и генератору уходит
# описание именно её экипировки.
#
# Признаки взяты по открытым материалам пресс-служб МВД: у ДПС это
# салатовый жилет с широкими серыми светоотражающими полосами поверх
# тёмной куртки и патрульный автомобиль с сине-белой окраской, у ППС —
# тёмный бронежилет и рация, у участкового — повседневная форма с
# папкой, у кинолога — полевая форма и служебная собака.
#
# Знаки различия по-прежнему остаются вне фокуса: ведомственную
# символику генератор воспроизводит неточно (см. комментарий ниже).

_UNIT_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (
        ("дпс", "госавтоинспек", "автоинспек", "гибдд", "инспектор дорожн",
         "дорожно-патрульн", "на трассе", "на дороге остановил"),
        "ДПС",
        "Traffic police officers in dark navy uniform wearing "
        "high-visibility lime-yellow safety vests with wide grey "
        "reflective stripes over the jacket, peaked caps; the vest "
        "carries a dark lettered panel across the back between the "
        "reflective stripes; a white and blue patrol car with a blue "
        "light bar nearby.",
    ),
    (
        ("патрульно-постов", "ппс", "патрульный наряд", "наряд полиции",
         "патрулировани"),
        "ППС",
        "Patrol officers in dark navy uniform with dark protective vests "
        "over the jacket and a radio on the shoulder, peaked caps; the "
        "jacket has a round patch high on the left sleeve and a wide "
        "rectangular patch with a red border across the upper back, on "
        "foot in a city street.",
    ),
    (
        ("участков", "уполномоченный полиции"),
        "участковый",
        "A district police officer in everyday dark navy uniform — tunic "
        "or shirt with shoulder boards and a round patch on the left "
        "sleeve — peaked cap and a document folder, no tactical gear and "
        "no back patch, because the indoor uniform has none, at the "
        "entrance of a residential building.",
    ),
    (
        ("кинолог", "служебная собака", "служебной собаки", "овчарк"),
        "кинолог",
        "A police dog handler in dark navy field uniform — jacket with a "
        "round patch high on the left sleeve and a wide rectangular "
        "patch with a red border across the upper back, trousers tucked "
        "into boots — with a German shepherd on a lead.",
    ),
    (
        ("следовател", "уголовного розыска", "оперуполномоч", "сыщик"),
        "розыск",
        "Plain-clothes officers in dark civilian jackets, no uniform "
        "details visible.",
    ),
    (
        ("курсант", "вуз мвд", "института мвд", "университета мвд",
         "академии мвд", "слушател"),
        "курсанты",
        "Cadets of a police academy in dark navy dress uniform — "
        "single-breasted tunic with shoulder boards, white shirt and "
        "tie, a round patch on the left sleeve and no back patch, "
        "because the dress uniform has none — peaked caps, lined up "
        "outdoors in front of an institute building.",
    ),
)

# Если службу определить не удалось.
_UNIT_DEFAULT = (
    "Officers in dark navy blue Russian police uniform: peaked cap with "
    "cockade, shoulder boards, a round patch high on the left sleeve "
    "and, on the outdoor jacket or parka, a wide rectangular patch with "
    "a red border across the upper back."
)


def detect_unit(item) -> tuple[str | None, str]:
    """
    Служба из текста новости и описание её экипировки для генератора.

    Возвращает (название службы или None, описание на английском).
    """
    haystack = " ".join(
        part.lower() for part in
        (getattr(item, "title", ""), getattr(item, "raw_text", ""),
         getattr(item, "rewritten_text", "") or "")
        if part
    )
    for keywords, name, description in _UNIT_RULES:
        if any(word in haystack for word in keywords):
            return name, description
    return None, _UNIT_DEFAULT


# --------------------------------------------------------------------------
# Время года
# --------------------------------------------------------------------------
#
# Прежняя версия делила год на четыре равные части по месяцу и для
# всей страны разом. В итоге 30 ноября, когда снег лежит от Калининграда
# до Камчатки, генератор рисовал «autumn, yellow leaves»: на картинке
# золотая листва, в новости — гололёд и сугробы. А если даты у новости
# не было вовсе, месяц по умолчанию брался шестой, и зимняя новость
# иллюстрировалась летом.
#
# Теперь сезон считается по трём вещам, в порядке убывания надёжности:
#   1) сам текст новости — если в нём снег, мороз или гололёд, спорить
#      с ним незачем;
#   2) регион — в Мурманске и Якутии снег ложится в октябре, в
#      Краснодаре его может не быть и в январе;
#   3) месяц публикации, а если даты нет — сегодняшний.

# Север, Сибирь, Дальний Восток: устойчивый снег с октября по апрель.
_REGIONS_SNOWY = (
    "мурманск", "архангельск", "ненецк", "коми", "карели",
    "ямало", "ханты", "саха", "якут", "чукот", "магадан", "камчат",
    "красноярск", "иркутск", "забайкал", "бурят", "тыва", "хакас",
    "республика алтай", "алтайский край", "томск", "кемеров", "кузбас",
    "новосибирск", "омск", "тюмен", "свердлов", "челябинск", "курган",
    "сахалин", "амурск", "хабаровск", "еврейск", "пермск", "удмурт",
    "киров", "вологод", "костром",
)

# Юг: зима без устойчивого снежного покрова.
_REGIONS_MILD = (
    "краснодар", "крым", "севастопол", "ставропол", "адыге", "дагестан",
    "ингушет", "кабардино", "карачаево", "осети", "чеченск", "калмык",
    "астрахан", "ростовск", "донецк", "луганск", "запорожск", "херсонск",
)

# Слова ищем от начала корня: «жар» внутри «пожара» означает ровно
# обратное тому, что нужно, а «снег» в «снегопаде» — то же самое.
# Отсюда проверка на границу слова слева.
_SNOW_RE = re.compile(
    r"(?<![а-яё])("
    r"снег|снеж|сугроб|мороз|гололёд|гололед|гололедиц|метел|пург|буран|"
    r"снегопад|наледь|сосульк|зимн|замёрз|замерз|обледене|прорубь|"
    r"полынь|каток|отопительн|лыж|санк"
    r")", re.IGNORECASE)

_HEAT_RE = re.compile(
    r"(?<![а-яё])("
    r"жар|зной|купал|купани|пляж|загорал|сенокос|урожай|ягод|грибник|"
    r"грибам"
    r")", re.IGNORECASE)


def _climate(region: str | None) -> str:
    """Снежный север, мягкий юг или средняя полоса."""
    name = (region or "").lower()
    if any(word in name for word in _REGIONS_MILD):
        return "mild"
    if any(word in name for word in _REGIONS_SNOWY):
        return "snowy"
    return "middle"


# Что рисовать в каждом месяце для каждого пояса: (по-русски, по-английски).
_SEASONS: dict[str, tuple[str, str]] = {
    "deep_winter": ("зима, лежит снег, голые деревья",
                    "deep winter, snow lying on the ground and on roofs, "
                    "bare trees, people in winter coats"),
    "first_snow": ("первый снег, мокрый снег вперемешку с грязью",
                   "late autumn turning to winter, the first wet snow "
                   "over dark ground, slush at the kerbs"),
    "thaw": ("снег тает, грязная наледь и лужи",
             "thaw, dirty melting snow, puddles and bare patches of "
             "ground showing through"),
    "spring": ("ранняя весна, мокрый асфальт, первая зелень",
               "early spring, wet pavement, first green buds, no snow"),
    "summer": ("лето, зелёные деревья",
               "summer, green trees and dusty warm light"),
    "autumn": ("осень, жёлтая листва",
               "autumn, yellow leaves and damp grey air"),
    "cold_no_snow": ("бесснежная зима, серо, голые деревья",
                     "a snowless southern winter, bare trees, grey damp "
                     "air, no snow on the ground"),
}

_CALENDAR: dict[str, dict[int, str]] = {
    "snowy": {
        1: "deep_winter", 2: "deep_winter", 3: "deep_winter",
        4: "thaw", 5: "spring", 6: "summer", 7: "summer", 8: "summer",
        9: "autumn", 10: "first_snow", 11: "deep_winter",
        12: "deep_winter",
    },
    "middle": {
        1: "deep_winter", 2: "deep_winter", 3: "thaw", 4: "spring",
        5: "spring", 6: "summer", 7: "summer", 8: "summer",
        9: "autumn", 10: "autumn", 11: "first_snow", 12: "deep_winter",
    },
    "mild": {
        1: "cold_no_snow", 2: "cold_no_snow", 3: "spring", 4: "spring",
        5: "spring", 6: "summer", 7: "summer", 8: "summer",
        9: "autumn", 10: "autumn", 11: "autumn", 12: "cold_no_snow",
    },
}


def season_for(item) -> tuple[str, str]:
    """
    Время года для кадра: (описание по-русски, описание по-английски).

    Текст новости главнее календаря: сообщение о том, как инспекторы
    вытолкали машину из сугроба, иллюстрируется зимой даже в мае —
    новость могли опубликовать с запозданием.
    """
    haystack = " ".join(
        str(part).lower() for part in
        (getattr(item, "title", ""), getattr(item, "raw_text", ""))
        if part
    )
    if _SNOW_RE.search(haystack):
        return _SEASONS["deep_winter"]
    if _HEAT_RE.search(haystack):
        return _SEASONS["summer"]

    published = getattr(item, "published_at", None)
    month = getattr(published, "month", None) or date.today().month
    key = _CALENDAR[_climate(getattr(item, "region", None))][month]
    return _SEASONS[key]


def _is_snowy(season_en: str) -> bool:
    """Лежит ли в кадре снег — хоть первый, хоть тающий."""
    return "snow" in season_en and "no snow" not in season_en


def _deep_winter(season_en: str) -> bool:
    """Настоящая зима, а не первый снег и не слякоть."""
    return season_en.startswith("deep winter")


# --------------------------------------------------------------------------
# Память о недавних кадрах
# --------------------------------------------------------------------------
#
# Хеш от номера новости сам по себе не спасает от однообразия: два
# соседних поста спокойно вытягивают один и тот же ракурс, а через
# неделю он выпадает в третий раз. Поэтому последние выборы по каждой
# оси лежат в настройках бота и исключаются из розыгрыша.
#
# Сбой чтения или записи истории не должен ронять генерацию: без
# истории кадр просто выбирается как раньше.

SHOT_HISTORY_KEY = "image_shot_history"


def _load_history() -> dict:
    try:
        from storage import db
        value = db.get_config(settings.db_path, SHOT_HISTORY_KEY, {})
        return value if isinstance(value, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("История кадров недоступна (%s) — выбираю без неё.", exc)
        return {}


def _save_history(history: dict) -> None:
    try:
        from storage import db
        db.set_config(settings.db_path, SHOT_HISTORY_KEY, history)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Не удалось запомнить кадр (%s).", exc)


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = text.strip('"').strip("'").strip()
    if len(text) > MAX_PROMPT_CHARS:
        text = text[:MAX_PROMPT_CHARS].rsplit(" ", 1)[0]
    return text


def build_image_prompt(item, attempt: int = 0) -> str | None:
    """
    Описание кадра для генератора. None — если иллюстрировать нечего
    (отчёт, статистика) или модель недоступна и запасной вариант
    отключён настройкой.

    attempt увеличивается при повторной генерации той же новости:
    вместе с историей недавних кадров это даёт другой кадр, а не ту же
    картинку с другой случайностью.
    """
    source_text = (item.raw_text or item.title or "").strip()
    if not source_text:
        return None

    # Время года — по тексту новости, региону и дате (см. season_for).
    season_ru, season_en = season_for(item)

    # Предупреждение о мошенничестве иллюстрируется предметом, а не
    # людьми: сотрудников в такой новости обычно нет вовсе.
    warning = wants_warning_frame(item)

    # Экипировка зависит от службы: инспектор ДПС без
    # салатового жилета на снимке с дороги на себя не похож.
    unit, unit_look = detect_unit(item)
    suffix = prompt_suffix(unit_look, with_officers=not warning,
                           winter=_deep_winter(season_en),
                           slush=_is_snowy(season_en)
                           and not _deep_winter(season_en))

    history = _load_history()
    plan = shot_plan.build_plan(item, history,
                                winter=_is_snowy(season_en),
                                attempt=attempt,
                                force="prevention" if warning else None)
    if plan.indoor:
        # Кадр в помещении: зимний хвост с сугробами «на каждой
        # горизонтальной поверхности» внутри кухни не нужен.
        suffix = prompt_suffix(unit_look, with_officers=not warning)
    if warning:
        # Предупреждению положен предметный кадр без людей, какой бы
        # вариант ни выпал по оси присутствия.
        plan.presence_ru = "людей в кадре нет вовсе"
        plan.presence_en = "no people in frame at all"

    _save_history(shot_plan.remember(history, plan))

    if not settings.ai_configured:
        logger.info("Нет ключа AI — беру обобщённое описание кадра.")
        place_note = ("" if _is_snowy(season_en) or plan.indoor
                      else f", {season_en}")
        return (f"{plan.offline_en()} A Russian town{place_note}. "
                f"{suffix}")

    place = " · ".join(p for p in (getattr(item, "city", None),
                                   getattr(item, "region", None)) if p)
    dress = (
        "Сотрудников в кадре нет — это предметный кадр."
        if warning else f"Как одеты сотрудники: {unit_look}"
    )
    avoid = shot_plan.recent_scenes(history)
    avoid_block = ""
    if avoid:
        avoid_block = ("\nНедавно уже были такие кадры, не повторяй их:\n"
                       + "\n".join(f"- {line}" for line in avoid) + "\n")

    user_prompt = (
        f"Место события: {place or 'не указано'}\n"
        f"Время года (обязательно покажи это в кадре): {season_ru}\n"
        f"{plan.directive_ru()}\n"
        f"{dress}\n"
        f"{avoid_block}"
        f"\nНовость:\n{source_text[:MAX_NEWS_CHARS]}"
    )

    try:
        scene = chat(
            [
                {"role": "system", "content": system_prompt()},
                {"role": "user", "content": user_prompt},
            ],
            model=settings.ai_model,
            max_tokens=300,
            # Было 0.6 — при нём модель раз за разом выдавала один и тот
            # же кадр с двумя сотрудниками на улице. Ракурс теперь задан
            # заданием, и более высокая температура уже не уводит кадр
            # от новости, а только меняет детали.
            temperature=0.9,
            label="image_prompt",
        )
    except AIProviderError as exc:
        logger.warning("Не удалось сочинить кадр (%s) — беру обобщённый.", exc)
        place_note = ("" if _is_snowy(season_en) or plan.indoor
                      else f", {season_en}")
        return (f"{plan.offline_en()} A Russian town{place_note}. "
                f"{suffix}")

    scene = _clean(scene)

    if not scene or _NONE_RE.match(scene):
        logger.info("Модель решила, что иллюстрировать нечего — будет карточка.")
        return None

    # Время года отдельной фразой нужно только там, где хвост о нём
    # молчит: зимний и слякотный хвосты уже описывают снег сами.
    season_clause = ("" if _is_snowy(season_en) or plan.indoor
                     else f" {season_en}.")
    prompt = f"{scene} {plan.tail_en()}{season_clause} {suffix}"
    logger.info("Кадр (%s | %s | %s | %s): %s",
                plan.fingerprint["story"],
                "предупреждение" if warning else (unit or "служба не ясна"),
                plan.framing_ru[:24], plan.palette_ru[:20], scene[:110])
    return prompt
