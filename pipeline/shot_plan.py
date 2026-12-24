"""
Выбор кадра для иллюстрации: сюжет, ракурс, оптика, свет, цвет, момент.

ЗАЧЕМ ОТДЕЛЬНЫЙ МОДУЛЬ
----------------------
Первая версия выбирала ракурс и свет из двух списков по хешу новости.
Формально это давало сто сорок четыре сочетания, а на ленте всё равно
читалось как одно и то же: «идейно» кадры повторялись. Причин три.

1. Повторялся ЗАМЫСЕЛ, а не ракурс. Ракурс — это как снято, а зритель
   видит ЧТО снято. Про спасение на пожаре, про помощь на дороге и про
   найденного в лесу пенсионера модель предлагала одну и ту же сцену:
   двое в форме и машина с мигалками. Поэтому здесь появились сюжетные
   типы: текст новости разбирается на тип события, и у каждого свой
   набор конкретных сцен.

2. Осей было всего две. Теперь их шесть, и они независимы: сюжет,
   ракурс, оптика, свет, цвет, момент и присутствие людей. Сочетаний
   становится больше ста тысяч, и случайное совпадение двух соседних
   постов перестаёт быть заметным.

3. Выбор был чистой функцией от номера новости — и ничего не мешало
   трём постам подряд получить один ракурс. Теперь модуль помнит
   последние выборы по каждой оси и исключает их из розыгрыша, а
   список недавних сцен уходит языковой модели с указанием не
   повторяться.

ВОСПРОИЗВОДИМОСТЬ
-----------------
Выбор по-прежнему детерминированный: одна и та же новость при той же
истории даёт тот же план. Но после записи в историю повторная
генерация (кнопка «Другая иллюстрация») исключает только что
использованные варианты и честно даёт другой кадр — раньше она меняла
лишь случайность языковой модели.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Сюжетные типы
# --------------------------------------------------------------------------
#
# Признаки идут сверху вниз, берётся первое совпадение: наверху самые
# характерные события, внизу общие. Каждая сцена — это ЗАМЫСЕЛ кадра,
# а не ракурс: предмет, место и действие, по которым новость узнаётся.

# Сцена — это (описание по-русски, описание по-английски) и
# необязательный третий элемент "in" для кадров в помещении. Им нельзя
# давать уличную погоду: метель поверх снимка телефона на кухонном
# столе — явная нелепица, а раньше свет выбирался одинаково для всех.
StoryScenes = tuple[tuple, ...]


@dataclass(frozen=True)
class Story:
    key: str
    words: tuple[str, ...]
    title: str
    scenes: StoryScenes
    # Привязка приметы события к номеру сцены. Без неё хеш ставил к
    # новости про код из СМС кадр с дверным глазком: формально
    # разнообразно, по сути мимо. Проверяется первой, до розыгрыша;
    # порядок важен — берётся первое совпадение.
    hints: tuple[tuple[tuple[str, ...], int], ...] = ()


STORIES: tuple[Story, ...] = (
    Story("fire", (
        "пожар", "загорел", "возгоран", "задымлен", "горящ",
        "дым", "угарн", "плам", "огн",
    ), "пожар и спасение из огня", (
        ("обгоревший наличник и мокрый снег под окном",
         "A scorched window frame of a wooden house, melted snow and "
         "soot-black water pooled on the ground beneath it."),
        ("брошенные у калитки вещи, вынесенные из дома",
         "A pile of belongings hastily carried out to a garden gate — "
         "a quilt, a cardboard box, a child's boot."),
        ("пожарный рукав, уходящий в тёмный дверной проём",
         "A charged fire hose running across a yard and into a dark "
         "doorway, steam rising where it passes."),
        ("окно подъезда изнутри, в стекле отражается синий проблесковый",
         "Seen from inside a stairwell window, blue emergency light "
         "sweeping across the dusty glass.", "in"),
        ("следы множества ног по снегу от дома к дороге",
         "Many overlapping footprints in snow leading away from a house "
         "towards the road, no people in frame."),
        ("одеяло на плечах и кружка в руках, лица нет",
         "A blanket around someone's shoulders and a steaming enamel mug "
         "in their hands, cropped below the chin.", "in"),
    )),
    Story("water", (
        "утоп", "тонул", "тонущ", "полынь", "прорубь", "под лёд",
        "под лед", "на воде", "на реке", "рыбак", "лодк", "затон", "проруб",
    ), "спасение на воде и льду", (
        ("пролом во льду и брошенная рядом лестница",
         "A jagged hole in river ice with an aluminium ladder laid flat "
         "beside it, nobody in frame."),
        ("мокрые следы, ведущие от берега вверх по откосу",
         "Wet dragging marks and footprints leading up a frozen river "
         "bank, reeds frozen into the ice."),
        ("спасательный круг на снегу у кромки воды",
         "An orange lifebuoy lying on trampled snow at the water's "
         "edge, rope coiled beside it."),
        ("речной берег в тумане, вдалеке мелкие фигуры",
         "A misty river bank seen from far away, two tiny figures at "
         "the waterline, most of the frame empty water and fog."),
        ("удочка и ящик, оставленные на льду",
         "A fishing rod and a plastic tackle box abandoned on bare ice, "
         "tracks leading away."),
    )),
    Story("road", (
        "на дороге", "на трассе", "застря", "сугроб", "буксир", "кювет",
        "колес", "заглох", "обочин", "вытолка", "прикур",
        "снежный плен", "снежного плена", "снежном плену",
        "снежную ловушку", "снежной ловушке",
        "эвакуатор", "аккумулятор", "трос",
    ), "помощь на дороге", (
        ("заднее колесо в раскисшей колее, крупно",
         "Close-up of a rear wheel sunk in deep churned mud and slush, "
         "the car body out of focus above it."),
        ("домкрат и снятое колесо на обочине",
         "A jack and a removed wheel standing on a snowy verge beside "
         "an old sedan, tools laid out on a mat."),
        ("провода-прикуриватели между двумя открытыми капотами",
         "Jumper cables running between two open car bonnets in the "
         "cold, exhaust steaming."),
        ("вид из салона через лобовое: впереди занесённая дорога",
         "From inside a car through the windscreen: a snow-covered road "
         "ahead, wipers at the edge of frame."),
        ("буксировочный трос, натянутый над снегом",
         "A taut tow rope stretched low over snow between two vehicles, "
         "shot at ground level."),
        ("следы протектора, уходящие с дороги в поле",
         "Tyre tracks veering off a country road into a white field, "
         "shot from above."),
    )),
    Story("medical", (
        "больниц", "скорую", "скорой помощи", "роддом", "врач",
        "медицинск", "инсульт", "инфаркт", "приступ", "сознани",
        "задыха", "проглотил", "рожениц", "скорой",
        "срочная операц", "на операц", "перенёс операц",
        "перенесшему операц", "нужна операц",
    ), "довезти до врача", (
        ("приёмный покой ночью, свет из автоматических дверей",
         "A hospital entrance at night, light spilling from automatic "
         "doors onto wet asphalt, no people."),
        ("синий проблесковый отражается в мокром асфальте",
         "Blue emergency light smeared across wet asphalt in a long "
         "reflection, the vehicle itself out of frame."),
        ("детское автокресло, пустое, дверь машины открыта",
         "An empty child car seat with the car door open, a toy on the "
         "floor mat."),
        ("вид из машины: впереди расступается поток",
         "From inside a moving car: traffic ahead parting to the sides, "
         "motion blur at the edges."),
        ("стрелка часов в приёмном отделении",
         "A plain wall clock in a hospital corridor, hands near the "
         "hour, corridor empty and out of focus.", "in"),
    )),
    Story("missing", (
        "пропал", "пропав", "пропажа", "потеряв", "потерял", "заблуд",
        "разыск", "ушёл из дома",
        "ушел из дома", "не вернул", "нашли реб", "безвест", "грибник",
    ), "поиск пропавшего человека", (
        ("луч фонаря в ночном лесу, стволы в тумане",
         "A torch beam cutting through night forest, tree trunks "
         "catching the light, mist between them."),
        ("детская варежка на снегу у тропы",
         "A child's mitten lying on snow beside a path, the path "
         "trailing away out of focus."),
        ("просека на рассвете, следы по инею",
         "A forest ride at dawn, a single line of footprints across "
         "frosted grass."),
        ("распечатанная ориентировка на столбе",
         "A weathered printed notice stapled to a wooden pole at the "
         "edge of a village, text deliberately illegible."),
        ("окно дома, в котором горит свет, поздний вечер",
         "One lit window in a dark village house late in the evening, "
         "seen from the road."),
        ("велосипед, прислонённый к забору на краю деревни",
         "A bicycle leaning against a fence at the edge of a village, "
         "fields beyond."),
    )),
    Story("property", (
        "вернул владел", "вернул хозя", "вернули найден", "находк",
        "кошел", "утерян", "забытые вещи", "забытую сумку",
        "вернул документ", "вернули документ", "телефон верну",
    ), "возвращённая вещь", (
        ("кошелёк и рассыпанная мелочь на столе дежурной части",
         "A worn wallet and a few coins on a scuffed desk under a "
         "fluorescent lamp.", "in"),
        ("две пары рук над столом: вещь переходит владельцу",
         "Two pairs of hands over a desk at the moment an object passes "
         "between them, cropped at the wrists.", "in"),
        ("пакет с вещами и бирка на нём",
         "A sealed plastic property bag with a handwritten tag, lying "
         "on a counter.", "in"),
        ("забытая сумка на скамейке остановки",
         "A forgotten bag alone on a bus-stop bench, empty street "
         "behind it."),
    )),
    Story("prevention", (
        "мошенн", "аферист", "обман", "схем", "предупрежд", "вербовк",
        "безопасный счёт", "безопасный счет", "код из смс", "фишинг",
        "дроппер", "курьер", "банкомат", "накоплени", "лжесотрудник",
        "позвонили из банка", "перевела деньги", "перевёл деньги",
    ), "предупреждение о схеме обмана", (
        ("экран телефона с входящим вызовом, лица нет",
         "A smartphone held in a hand showing an incoming call from an "
         "unknown number, screen glow on the fingers, no face.", "in"),
        ("банковская карта и остывший чай на кухонном столе",
         "A bank card on a kitchen table beside a cold cup of tea, "
         "evening light through the window.", "in"),
        ("ноутбук в тёмной комнате, пустой стул рядом",
         "An open laptop in a dark room lit only by its screen, an "
         "empty chair pushed back beside it.", "in"),
        ("дверной глазок изнутри, тусклая прихожая",
         "The inside of a flat door with a peephole, dim hallway light, "
         "coats on a hook.", "in"),
        ("банкомат в освещённом вестибюле, человек со спины",
         "A cash machine in a lit bank lobby, one person seen from "
         "behind, far away.", "in"),
        ("плотный конверт с купюрами на столе",
         "A thick envelope of banknotes on a table next to a courier "
         "bag, overhead light.", "in"),
        ("панель домофона крупно, подъезд в сумерках",
         "An intercom panel large in the foreground, an apartment "
         "entrance at dusk behind it."),
        ("стопка платёжек и очки на кухонной клеёнке",
         "A stack of utility bills and reading glasses on an oilcloth "
         "kitchen table.", "in"),
    ), hints=(
        (("код из смс", "назвать код", "позвонил", "звонят", "трубк",
          "телефонн"), 0),
        (("реквизит", "банковск карт", "банковской карт",
          "безопасный счёт", "безопасный счет", "перевела", "перевёл",
          "перевел"), 1),
        (("ссылк", "фишинг", "сайт", "аккаунт", "пароль", "госуслуг",
          "авторизац", "вредоносн"), 2),
        (("дверь", "квартир", "пришли домой", "под видом сотрудника"), 3),
        (("банкомат", "сняла накоплени", "снял накоплени", "наличн"), 4),
        (("курьер", "конверт", "передать деньги", "передала деньги"), 5),
        (("подъезд", "домофон", "сосед"), 6),
        (("пенсионер", "пожил", "бабушк", "ветеран", "престарел"), 7),
    )),
    Story("children", (
        "школ", "ученик", "первоклассник", "урок", "детск сад",
        "подрост", "дети", "ребят", "класс",
    ), "дети, школа, занятия", (
        ("пустой школьный коридор с рядом крючков",
         "An empty school corridor with a row of coat hooks, winter "
         "light from a tall window.", "in"),
        ("светоотражатели, разложенные на парте",
         "Reflective keyring tags laid out in a row on a school desk, "
         "shot from directly above.", "in"),
        ("детские рисунки, приколотые к доске",
         "Children's drawings pinned to a classroom board, the nearest "
         "one sharp and the rest soft.", "in"),
        ("ряд ранцев у стены",
         "A row of small backpacks against a classroom wall, shot low.", "in"),
        ("зимний школьный двор от окна второго этажа",
         "A snowy school yard seen from a second-floor window, small "
         "figures far below."),
    )),
    Story("animals", (
        "собак", "кот", "кошк", "щен", "котён", "котен", "животн",
        "лошад", "птиц", "лебед",
    ), "животные", (
        ("следы лап и ботинок рядом на свежем снегу",
         "Paw prints and boot prints side by side in fresh snow, "
         "close-up at ground level."),
        ("миска и старое одеяло в углу дежурной части",
         "A water bowl and a folded old blanket in the corner of a duty "
         "room, radiator above.", "in"),
        ("переноска на заднем сиденье, дверь открыта",
         "A pet carrier on a car's back seat, the door open, snow on "
         "the sill."),
        ("собачий поводок, намотанный на руку, крупно",
         "A lead wound around a gloved hand, close-up, the animal out "
         "of frame."),
    )),
    Story("weather", (
        "метел", "снегопад", "мороз", "гололёд", "гололед", "буран",
        "непогод", "стихи", "подтопл", "паводок", "ураган",
    ), "непогода", (
        ("снег, летящий в свете фар",
         "Snow blowing horizontally through headlight beams on a dark "
         "road, nothing else visible."),
        ("занесённая дорожная табличка",
         "A road sign plastered with wind-driven snow, the lettering "
         "unreadable."),
        ("колонна машин, стоящая в поле, вид сверху",
         "A line of stopped vehicles on a country road seen from above, "
         "white fields all around."),
        ("иней на ресницах шапки-ушанки, лица не видно",
         "Rime frost on the fur of a winter hat, face not visible, very "
         "shallow depth of field."),
    )),
    Story("ceremony", (
        "наград", "благодар", "вручил", "поощрил", "грамот", "медал",
        "церемон", "колокольцев", "представил к",
    ), "благодарность и награда", (
        ("строгая папка с грамотой на столе",
         "A formal presentation folder lying closed on a polished "
         "table, a pen beside it.", "in"),
        ("пустой зал со стульями перед началом",
         "An empty assembly hall with rows of chairs before an event, "
         "flags out of focus at the back.", "in"),
        ("рукопожатие, кадрировано по локоть",
         "A handshake cropped at the elbows, dress uniform cuffs just "
         "visible.", "in"),
        ("медаль в раскрытой коробочке на тёмной ткани",
         "A medal in an open presentation box on dark cloth, single "
         "overhead light.", "in"),
    )),
    Story("duty", (
        "задержа", "раскры", "изъя", "пресек", "уголовн", "следств",
        "оперативн", "подозрева",
    ), "служебная работа", (
        ("стол дежурной части: журнал, рация, лампа",
         "A duty desk from above: a logbook, a two-way radio and a desk "
         "lamp, no people.", "in"),
        ("коридор отдела с рядом одинаковых дверей",
         "A long office corridor with a row of identical doors under "
         "fluorescent light.", "in"),
        ("окно кабинета ночью, свет настольной лампы",
         "An office window at night seen from outside, a desk lamp "
         "burning inside."),
        ("патрульная машина во дворе, вид сверху",
         "A patrol car parked in a snowy courtyard, shot from a "
         "third-floor window."),
    )),
)

# Если тип события определить не удалось.
GENERIC_SCENES: StoryScenes = (
    ("двор жилого дома зимним утром, следы на снегу",
     "A residential courtyard on a winter morning, fresh footprints "
     "across the snow, panel blocks behind."),
    ("деревенская улица, дым из труб",
     "A village street with smoke rising from chimneys, a single set of "
     "tracks down the middle."),
    ("автобусная остановка на краю города",
     "A bus shelter at the edge of town, timetable board frosted over."),
    ("подъезд панельного дома, крыльцо под снегом",
     "The entrance of a panel block, its steps under fresh snow, a "
     "handrail worn shiny."),
    ("рынок утром, пустые прилавки",
     "A market in the early morning, empty metal stalls, one trader far "
     "down the row."),
    ("поле у дороги, линия электропередачи",
     "A flat field beside a road with a line of pylons receding to the "
     "horizon."),
)


# --------------------------------------------------------------------------
# Оси кадра
# --------------------------------------------------------------------------

# Третий элемент "out" — ракурс только для улицы. Без этой пометки
# предметный кадр на кухонном столе получал «много неба», а снимок
# медали в коробочке — съёмку сквозь ветки.
FRAMING: tuple[tuple, ...] = (
    ("крупный план главного предмета, фон размыт",
     "Tight close-up of the key object, shallow depth of field."),
    ("общий план сверху, с высоты третьего этажа",
     "High angle from a third-floor window, wide establishing shot.", "out"),
    ("кадр через дверной проём или оконную раму",
     "Framed through a doorway or window frame, the frame dark in the "
     "foreground."),
    ("только руки и предмет, лиц нет",
     "Hands and an object only, cropped at the wrists, no faces."),
    ("силуэты против света, длинные тени",
     "Backlit silhouettes, long shadows, strong rim light."),
    ("низкая точка, камера у самой земли",
     "Very low camera angle, lens close to the ground."),
    ("отражение в стекле, зеркале или луже",
     "The scene seen as a reflection in glass, a mirror or a puddle."),
    ("со спины, человек уходит вглубь кадра",
     "From behind, the subject walking away into the depth of frame."),
    ("деталь на первом плане крупно, событие мелко сзади",
     "A foreground detail very large and sharp, the event small and "
     "distant behind it."),
    ("следы или колея, уходящие вглубь",
     "Tracks or ruts leading away into the depth of the frame.", "out"),
    ("строго сверху, предметы разложены на плоскости",
     "Straight down from directly above, objects laid out flat."),
    ("очень широкий план, фигуры мелко, много неба",
     "Very wide shot, figures small, a lot of sky and empty space.", "out"),
    ("сквозь ветки, забор или решётку",
     "Shot through bare branches, a fence or railings in the immediate "
     "foreground.", "out"),
    ("диагональ кадра, сильный наклон линий",
     "Strong diagonal composition, lines cutting corner to corner."),
    ("симметрия, объект ровно по центру",
     "Rigid symmetry, the subject exactly centred."),
    ("кадр поделён надвое: свет и тень",
     "The frame split in two by a hard edge of light and shadow."),
    ("через запотевшее или заиндевевшее стекло",
     "Through fogged or frost-covered glass, the texture sharp and the "
     "scene beyond soft."),
    ("из-за плеча, свидетель на первом плане не в фокусе",
     "Over the shoulder of an out-of-focus bystander in the foreground."),
    ("вид из салона машины через лобовое стекло",
     "From inside a car through the windscreen, dashboard in frame.", "out"),
    ("пустой первый план, действие у дальнего края",
     "An empty foreground filling most of the frame, the action at the "
     "far edge."),
    ("вертикальный кадр, высокая узкая композиция",
     "Tall narrow composition, strong verticals."),
    ("отражение в зеркале заднего вида",
     "Reflected in a car's rear-view or wing mirror, the mirror frame "
     "in shot.", "out"),
    ("повторяющийся ритм: столбы, окна, ступени",
     "A repeating rhythm of posts, windows or steps across the frame."),
    ("смазанное движение, длинная выдержка",
     "Slight motion blur from a long exposure, static parts sharp."),
)

LENS: tuple[tuple[str, str], ...] = (
    ("макро, предмет во весь кадр",
     "macro lens, the object filling the frame, millimetres of focus"),
    ("широкоугольник 24 мм, глубокое пространство",
     "24mm wide angle, deep space, slight edge distortion"),
    ("репортажные 35 мм, естественная перспектива",
     "35mm reportage lens, natural perspective"),
    ("портретные 85 мм, мягкое размытие фона",
     "85mm, compressed background melting into soft bokeh"),
    ("телевик 200 мм, сжатая перспектива, съёмка издалека",
     "200mm telephoto from far away, compressed planes, isolated "
     "subject"),
    ("сверхширокий 16 мм, близко и с искажением краёв",
     "16mm ultra-wide from very close, pronounced edge distortion"),
    ("50 мм, всё в фокусе, глубина резкости большая",
     "50mm stopped down, everything in focus front to back"),
    ("тилт-шифт: резкая полоса поперёк кадра",
     "tilt-shift, a single sharp band across an otherwise soft frame"),
)

LIGHT: tuple[tuple[str, str], ...] = (
    ("раннее утро, холодный свет",
     "cold early-morning light, long blue shadows"),
    ("пасмурный день, мягкий рассеянный свет",
     "overcast day, soft diffused light, no shadows"),
    ("вечер, уличные фонари",
     "evening, warm street lamps against a deep blue sky"),
    ("ясный день, резкие тени",
     "clear day, hard sunlight and sharp shadows"),
    ("сумерки, синий час, светящиеся окна",
     "blue hour, lit windows against dark blue air"),
    ("ночь, мокрый асфальт, отражения огней",
     "night, wet asphalt, reflections of lights on the road"),
    ("серое утро, низкие облака, плоский свет",
     "grey morning, low cloud, flat shadowless light"),
    ("косое солнце в конце дня, тёплые пятна на стенах",
     "low late-day sun, warm patches on the walls"),
    ("свет из одного окна, остальное в тени",
     "a single window as the only light source, the rest falling away "
     "into shadow"),
    ("люминесцентный свет коридора, зеленоватый",
     "flat fluorescent corridor light with a faint green cast"),
)

WINTER_LIGHT: tuple[tuple[str, str], ...] = (
    ("идёт снег, крупные хлопья в воздухе",
     "snow falling, large flakes visible in the air, everything softened"),
    ("мороз, пар в воздухе, иней на поверхностях",
     "hard frost, breath and exhaust steaming, rime on every surface"),
    ("низкое зимнее солнце, длинные синие тени на снегу",
     "low winter sun, long blue shadows across the snow"),
    ("ранние зимние сумерки, жёлтые окна над снегом",
     "early winter dusk, yellow windows and lamps over the snow"),
    ("пасмурный зимний день, белое небо сливается со снегом",
     "overcast winter day, white sky merging with the snow, almost no "
     "shadows"),
    ("ночь, снег в свете фар",
     "night, falling snow lit by headlights"),
    ("оттепель, мокрый снег блестит",
     "thaw, wet snow glistening, everything dripping"),
    ("метель, видимость несколько метров",
     "blizzard, visibility down to a few metres, shapes dissolving"),
)

# Свет для кадров в помещении: уличная погода внутрь не проникает.
INDOOR_LIGHT: tuple[tuple[str, str], ...] = (
    ("настольная лампа, остальное в полутьме",
     "a desk lamp as the only source, the rest of the room in half-dark"),
    ("дневной свет из окна сбоку",
     "daylight from a window to one side, soft falloff across the room"),
    ("люминесцентный потолочный свет, зеленоватый",
     "flat fluorescent ceiling light with a faint green cast"),
    ("свет экрана снизу на руки",
     "screen light from below on hands and surfaces"),
    ("тёплая лампа накаливания, жёлтый круг на столе",
     "a warm incandescent bulb throwing a yellow pool on the table"),
    ("окно за спиной, предмет в контровом свете",
     "a window behind the subject, the object rimmed in backlight"),
    ("сумерки в комнате, свет не включали",
     "dusk indoors, the lamps not yet switched on"),
    ("яркий верхний свет, жёсткие короткие тени",
     "hard overhead light, short sharp shadows on the surface"),
)

PALETTE: tuple[tuple[str, str], ...] = (
    ("приглушённый сине-серый",
     "muted blue-grey palette, desaturated"),
    ("тёплый янтарный на холодном фоне",
     "warm amber accents against a cold background"),
    ("выцветший, почти монохром",
     "washed-out, nearly monochrome, a single colour surviving"),
    ("контрастный, глубокие тени",
     "high contrast, deep crushed shadows, bright highlights"),
    ("пастельный, светлый и мягкий",
     "pale pastel palette, soft and high-key"),
    ("землистый: хаки, охра, мокрый асфальт",
     "earthy palette of khaki, ochre and wet asphalt"),
    ("холодный с одним красным пятном",
     "cold palette broken by one small red accent"),
    ("тёплый ламповый свет в холодной комнате",
     "warm tungsten light inside a cold-toned room"),
)

MOMENT: tuple[tuple[str, str], ...] = (
    ("за мгновение до действия",
     "the instant before anything happens, held tension"),
    ("в середине действия, движение не остановлено",
     "mid-action, movement not frozen"),
    ("сразу после: всё закончилось минуту назад",
     "immediately after, everything finished a minute ago"),
    ("спустя время: остались только следы",
     "much later, only traces of the event remain"),
    ("тихая пауза посреди происходящего",
     "a quiet pause in the middle of events"),
    ("самое начало: только подъехали, ещё ничего не ясно",
     "the very beginning, people have just arrived, nothing resolved"),
    ("на исходе: собирают вещи, расходятся",
     "winding down, equipment being packed up, people dispersing"),
    ("следующее утро на том же месте",
     "the next morning at the same place, everything ordinary again"),
)

PRESENCE: tuple[tuple[str, str], ...] = (
    ("людей в кадре нет вовсе",
     "no people in frame at all"),
    ("одна фигура далеко, мелко",
     "a single distant figure, small in frame"),
    ("только руки, лиц нет",
     "hands only, no faces"),
    ("двое со спины на среднем плане",
     "two people from behind at medium distance"),
    ("фигуры не в фокусе на заднем плане",
     "figures out of focus in the background"),
    ("видна только тень человека",
     "only a person's shadow visible, the person outside the frame"),
    ("часть фигуры у края кадра, обрезана",
     "part of a figure at the very edge of frame, cropped by it"),
    ("небольшая группа вдалеке, лиц не разобрать",
     "a small group far off, faces not readable at this distance"),
)


# --------------------------------------------------------------------------
# Розыгрыш с памятью
# --------------------------------------------------------------------------

# Сколько последних выборов по оси исключаем. Половина списка — предел:
# иначе при коротком наборе исключать становится нечего.
# Половины набора не хватало: при пяти вариантах значение возвращалось
# через два поста. Оставляем свободными два варианта — выбор между ними
# делает хеш, а остальные ждут своей очереди.
def _avoid_depth(size: int) -> int:
    return max(0, size - 2)


# Сколько последних сцен считаем занятыми. История сцен общая на все
# сюжеты, поэтому окно задаётся в постах, а не в долях набора: двадцать
# постов — это примерно двое суток ленты.
SCENE_WINDOW = 20


def _digest(parts: str) -> int:
    return int(hashlib.sha1(parts.encode("utf-8")).hexdigest()[:8], 16)


def _choose(variants: tuple, seed: str, salt: str, used: list[str],
            depth: int | None = None):
    """
    Детерминированный выбор, обходящий недавно использованные варианты.

    Берём позицию по хешу и дальше идём по кругу до первого варианта,
    которого нет в хвосте истории. Если свободных не осталось —
    возвращаем тот, что выпал: лучше повтор, чем отсутствие кадра.

    depth — сколько последних записей истории считать «занятыми». По
    умолчанию половина набора: для осей, у которых набор один на все
    новости, этого хватает. Для сцен глубину задаёт вызывающий код:
    там история общая, а набор свой у каждого сюжета, и половины
    набора не хватает — сцена дорожной помощи возвращалась через
    десять постов, потому что в хвосте истории лежали чужие сюжеты.
    """
    if not variants:
        return None
    window = _avoid_depth(len(variants)) if depth is None else depth
    recent = set(used[-window:]) if used and window else set()
    start = _digest(salt + seed) % len(variants)
    for step in range(len(variants)):
        candidate = variants[(start + step) % len(variants)]
        if candidate[0] not in recent:
            return candidate
    return variants[start]


def _haystack(item) -> str:
    return " ".join(
        str(part).lower() for part in
        (getattr(item, "title", ""), getattr(item, "raw_text", ""))
        if part
    )


def _hinted_scene(item, story: Story | None):
    """Сцена, прямо привязанная к примете события, если она есть."""
    if story is None or not story.hints:
        return None
    text = _haystack(item)
    for words, index in story.hints:
        if any(word in text for word in words):
            return story.scenes[index]
    return None


def detect_story(item) -> Story | None:
    """Тип события по тексту новости."""
    text = _haystack(item)
    for story in STORIES:
        if any(word in text for word in story.words):
            return story
    return None


@dataclass
class ShotPlan:
    """Готовый план кадра: по-русски для модели, по-английски в промпт."""

    story: str
    scene_ru: str
    scene_en: str
    framing_ru: str
    framing_en: str
    lens_ru: str
    lens_en: str
    light_ru: str
    light_en: str
    palette_ru: str
    palette_en: str
    moment_ru: str
    moment_en: str
    presence_ru: str
    presence_en: str
    indoor: bool = False
    fingerprint: dict = field(default_factory=dict)

    def directive_ru(self) -> str:
        """Задание художнику-постановщику."""
        return (
            f"Тип события: {self.story}\n"
            f"Отправная сцена (можно и нужно уточнить по новости): "
            f"{self.scene_ru}\n"
            f"Ракурс и композиция: {self.framing_ru}\n"
            f"Оптика: {self.lens_ru}\n"
            f"Свет: {self.light_ru}\n"
            f"Цвет: {self.palette_ru}\n"
            f"Момент: {self.moment_ru}\n"
            f"Люди в кадре: {self.presence_ru}"
        )

    def tail_en(self) -> str:
        """
        Хвост для генератора: оси, которые он действительно рисует.

        Момента здесь нет намеренно. «За мгновение до действия» —
        указание художнику, как выбрать содержание кадра; генератор
        изображений такую фразу не отрабатывает, а место в промпте
        занимает, и из-за длины обрезается описание формы в конце.
        """
        return (f"{self.framing_en} {self.lens_en}. {self.light_en}. "
                f"{self.palette_en}.")

    def offline_en(self) -> str:
        """
        Кадр без языковой модели — из тех же осей, но без ракурса.

        Ракурс и сцена вместе противоречат друг другу: сцена «вид из
        салона через лобовое» и ракурс «строго сверху» в одном промпте
        дают кашу. Языковая модель их примиряет, а здесь мирить
        некому — поэтому точку съёмки задаёт сама сцена.
        """
        return (f"{self.scene_en} {self.lens_en}. {self.light_en}. "
                f"{self.palette_en}.")


def build_plan(item, history: dict | None = None, *, winter: bool = False,
               attempt: int = 0, force: str | None = None) -> ShotPlan:
    """
    Собирает план кадра по новости и истории последних кадров.

    history — словарь «ось → список недавних ключей», какой возвращает
    storage.db.get_config. Ничего не записывает: запись делает
    вызывающий код, когда кадр действительно ушёл в генерацию.
    """
    history = history or {}
    seed = str(getattr(item, "id", "") or getattr(item, "source_url", "")
               or getattr(item, "title", "") or "")
    if attempt:
        seed = f"{seed}#{attempt}"

    # force важнее ключевых слов: категорию новости проставляет
    # проверка фактов, и она знает про пост больше, чем словарь. Без
    # этого разбор схемы обмана, где попалось слово «операциях» (по
    # банковским счетам), уходил в медицинский набор сцен.
    story = None
    if force:
        story = next((s for s in STORIES if s.key == force), None)
    if story is None:
        story = detect_story(item)
    scenes = story.scenes if story else GENERIC_SCENES
    story_key = story.key if story else "generic"
    story_title = story.title if story else "обычный день города"

    scene = _hinted_scene(item, story)
    if scene is not None:
        recent = set(history.get("scene", [])[-SCENE_WINDOW:])
        if scene[0] in recent:
            # Примета указала на кадр, который только что был. Точность
            # важна, но не ценой второго такого же поста подряд.
            scene = None
    if scene is None:
        scene = _choose(scenes, seed, "scene" + story_key,
                        history.get("scene", []), depth=SCENE_WINDOW)
    indoor = len(scene) > 2 and scene[2] == "in"
    framings = (tuple(f for f in FRAMING if len(f) < 3) if indoor
                else FRAMING)
    framing = _choose(framings, seed, "frame", history.get("framing", []))
    lens = _choose(LENS, seed, "lens", history.get("lens", []))
    lights = INDOOR_LIGHT if indoor else (WINTER_LIGHT if winter else LIGHT)
    light = _choose(lights, seed, "light", history.get("light", []))
    palette = _choose(PALETTE, seed, "palette", history.get("palette", []))
    moment = _choose(MOMENT, seed, "moment", history.get("moment", []))
    presence = _choose(PRESENCE, seed, "presence",
                       history.get("presence", []))

    return ShotPlan(
        story=story_title,
        scene_ru=scene[0], scene_en=scene[1],
        framing_ru=framing[0], framing_en=framing[1],
        lens_ru=lens[0], lens_en=lens[1],
        light_ru=light[0], light_en=light[1],
        palette_ru=palette[0], palette_en=palette[1],
        moment_ru=moment[0], moment_en=moment[1],
        presence_ru=presence[0], presence_en=presence[1],
        indoor=indoor,
        fingerprint={
            "story": story_key,
            "scene": scene[0],
            "framing": framing[0],
            "lens": lens[0],
            "light": light[0],
            "palette": palette[0],
            "moment": moment[0],
            "presence": presence[0],
        },
    )


# Сколько выборов по каждой оси храним. Берём с запасом: исключается
# только половина набора, остальное нужно, чтобы видеть повторы.
HISTORY_LIMIT = 40


def remember(history: dict | None, plan: ShotPlan) -> dict:
    """Дописывает план в историю и подрезает её до предела."""
    history = dict(history or {})
    for axis, value in plan.fingerprint.items():
        row = list(history.get(axis, []))
        row.append(value)
        history[axis] = row[-HISTORY_LIMIT:]
    return history


def recent_scenes(history: dict | None, limit: int = 10) -> list[str]:
    """Последние сцены — чтобы передать модели список «уже было»."""
    if not history:
        return []
    seen, out = set(), []
    for scene in reversed(list(history.get("scene", []))):
        if scene not in seen:
            seen.add(scene)
            out.append(scene)
        if len(out) >= limit:
            break
    return out


def combinations(winter: bool = False) -> int:
    """Сколько всего сочетаний даёт набор — для диагностики."""
    scenes = sum(len(s.scenes) for s in STORIES) + len(GENERIC_SCENES)
    lights = len(WINTER_LIGHT) if winter else len(LIGHT)
    return (scenes * len(FRAMING) * len(LENS) * lights * len(PALETTE)
            * len(MOMENT) * len(PRESENCE))
