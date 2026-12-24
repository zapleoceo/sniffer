"""Роль суммы: за что эти деньги, если не за сам предмет объявления.

«За год в обслуживание вложено 23,5 млн, продаю за 59» — обе суммы настоящие, но цена
только одна. Мотоцикл за 59 млн попал в подбор «до 30 млн» именно так: расход на
обслуживание был меньше цены, а из равных по пометке берётся наименьшая (карточка 806414,
24.12.2026).

Правило одно для всех ролей: сумму называет слово, которое ею УПРАВЛЯЕТ, — стоит в той же
смысловой части строки и вплотную (через пару слов и предлог). Слово далеко от суммы или
само по себе описывает предмет («свежий ремонт 12 млн/мес», «с багажником 23 млн»), и
сумма остаётся ценой. Сборы (залог, вода, интернет) отсеивает `price_facts` словарём
`price_vocab`; здесь — роли, после которых сумма похожа на цену сильнее всего.

Роль не выбрасывает сумму, а помечает: `prices` её ценой не возьмёт, но уборка накопленного
(`worker/price_roles.py`) по ней докажет, что цена в базе — чужая сумма.
"""

from __future__ import annotations

import re

SPEND = "spend"  # потрачено на ремонт и обслуживание
NEW_PRICE = "new_price"  # сколько стоит новый или за сколько покупали
OLD_PRICE = "old_price"  # прежняя цена до снижения
DISCOUNT = "discount"  # на сколько снизили, а не до чего
INSTALMENT = "instalment"  # взнос или платёж рассрочки
ACCESSORY = "accessory"  # цена шлема или багажника, а не предмета
INCOME = "income"  # сколько предмет приносил в аренде
BOT_SUM = "bot_sum"  # слагаемое шапки «23,5 + 59 = 82,5», которую сложил бот
BOT_AREA = "bot_area"  # шапка бота прочла площадь деньгами: «32 м2» → «32 200 000 ₫»
BOT_ECHO = "bot_echo"  # шапка бота повторила сумму, чья роль известна из текста
BOT_ODD = "bot_odd"  # шапка бота назвала не ту сумму, что сам текст называет ценой

# Слово между управляющим словом и суммой. Глагол сделки, отрицание и «цена» рвут связь:
# «ремонт не нужен, отдам за 15» — это цена.
_WORD = (
    r"(?:\s+(?!(?:отда|прода|уступ|не|нет|нужен|цен|sell|sale|asking|bán|còn)\w*)"
    r"[^\W\d_]+)"
)
_ABOUT = (
    r"(?:\s*(?:около|примерно|порядка|почти|более|больше|свыше|где-то|about|around|over|"
    r"nearly|almost|khoảng|gần|hơn)(?!\w))?"
)
_END = rf"\s*[:—–=-]*{_ABOUT}\s*[~≈]?\s*$"


def _before(words: str, gap: int) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w)(?:{words})(?!\w){_WORD}{{0,{gap}}}{_END}", re.IGNORECASE)


_REPAIR = (
    r"ремонт\w*|(?-i:ТО)|обслуживани\w*|запчаст\w*|repairs?|maintenance|servic\w+|"
    r"sửa(?:\s+chữa)?|bảo\s+dưỡng|bảo\s+trì|phụ\s+tùng"
)
_EXTRA = (
    r"шлем\w*|кофр\w*|багажник\w*|сигнализаци\w*|держател\w*|резин[аыу]|шин[аыу]|покрышк\w*|"
    r"аккумулятор\w*|акб|аксессуар\w*|helmets?|top\s?box|luggage\s+rack|battery|tyres?|tires?|"
    r"phone\s+holder|accessories|mũ\s+bảo\s+hiểm|ắc\s?quy|lốp|phụ\s+kiện"
)
_COSTS = r"стоил\w*|стоит|стоимостью|ценой|за|costs?|worth|trị\s+giá|hết"

_BEFORE = (
    (
        SPEND,
        _before(
            r"влож[её]н[оыа]?|вложи\w*|инвестиро\w*|потра[чт]\w*|затра[чт]\w*|израсход\w*|"
            r"расходы|расходов|ушло|spent|invested|put\s+into|đã\s+đầu\s+tư|đã\s+chi|chi\s+phí|"
            r"tốn|(?:làm|độ|sửa|thay)\s+hết",
            6,
        ),
    ),
    (
        SPEND,
        _before(
            r"(?:стоимост\w*|цен\w|cost\s+of|price\s+of|giá|tiền)\s+"
            r"(?:ремонта|обслуживания|запчастей|repairs?|maintenance|servic\w+|parts|"
            r"sửa(?:\s+chữa)?|bảo\s+dưỡng|bảo\s+trì|phụ\s+tùng)",
            2,
        ),
    ),
    (SPEND, _before(rf"(?:{_REPAIR}){_WORD}{{0,2}}\s*(?::|на|{_COSTS})", 0)),
    (
        NEW_PRICE,
        _before(
            r"(?:нов(?:ый|ая|ое|ого|ой)|new(?:\s+(?:one|bike))?)"
            rf"{_WORD}{{0,2}}\s+(?:стоит|стоил\w*|стоят|обойд\w*|costs?|is|sells\s+for|"
            r"retails\s+(?:at|for))",
            1,
        ),
    ),
    (
        NEW_PRICE,
        _before(
            r"(?:цен\w|стоимост\w*|price|cost)\s+(?:of\s+)?(?:an?\s+)?(?:нов(?:ого|ой)|new)|"
            r"в\s+салоне|у\s+дилера|brand\s+new\s+price|retail(?:\s+price)?|msrp|"
            r"giá\s+(?:hãng|đại\s+lý|xe\s+mới)|mua\s+(?:xe\s+)?mới",
            3,
        ),
    ),
    (
        NEW_PRICE,
        _before(
            r"покупал\w*|купил\w*|куплен\w*|брал\w*|приобр[её]л\w*|приобрет[её]н\w*|"
            r"обош[её]?л\w*|bought|purchased|paid|mua\s+(?:lúc|hồi|về)",
            5,
        ),
    ),
    (
        INSTALMENT,
        _before(
            r"рассрочк\w*|взнос\w*|кредит\w*|instal?lments?|down\s*payment|"
            r"trả\s+(?:góp|trước)|(?:đưa|thanh\s+toán)\s+trước",
            2,
        ),
    ),
    (
        DISCOUNT,
        _before(
            r"giảm(?:\s+mạnh)?(?:\s+giá)?|bớt|скину\w*|(?:сниз|сниж|упал|подешев)\w*(?:\s+цен\w*)?\s+на|"
            r"(?:reduced|lowered|dropped)\s+by",
            0,
        ),
    ),
    (
        INCOME,
        _before(
            r"сдавал\w*|приносил\w*|приносит|доход\w*|income|cash\s*flow|rented\s+out|"
            r"thu\s+nhập|dòng\s+tiền",
            3,
        ),
    ),
)
_ACCESSORY_BEFORE = _before(rf"(?:{_EXTRA}){_WORD}{{0,2}}\s*(?::|{_COSTS})", 0)
# «+ 2 шлема за 15 млн», «кофр и шлем за 15 млн»: вещь отдают вместе с предметом, и сумма
# после неё — цена всего.
_BUNDLED = re.compile(r"(?:\d|\+|&|(?<!\w)(?:и|and|plus|плюс|комплекте))\s*$", re.IGNORECASE)
# «По старой цене 8,5 млн», «за ту же цену, что и брал: 4,8» — слово о прошлом, а сумма
# сегодняшняя.
_SAME_PRICE = re.compile(
    r"(?<!\w)(?:т[оу]й?\s+же\s+цен\w|так(?:ая|ую|ой)\s+же\s+цен\w|same\s+price)(?!\w)",
    re.IGNORECASE,
)
_FEATURE = re.compile(
    r"(?<!\w)(?:(?:без|с|со|после|with|without|no|after|không|включая|including)"
    r"\s+(?:[^\W\d_]+\s+)?|по\s+|at\s+the\s+)$",
    re.IGNORECASE,
)
_OLD_BEFORE = _before(
    r"(?:стар|прежн|прошл|первоначальн|изначальн)\w+\s+цен\w*|цен\w\s+(?:была|раньше)|"
    r"раньше|ранее|был[аои]?|вместо|(?:сниз|сниж|упал|опуст|скин|уступ)\w*(?:\s+цен\w*)?\s+с|"
    r"(?:old|previous|original)\s+price|was|previously|originally|instead\s+of|"
    r"(?:reduced|dropped|down|lowered)\s+from|"
    r"giá(?:\s+bán)?\s+(?:cũ|ban\s+đầu)|trước\s+đây|thay\s+vì|"
    r"(?:giảm|hạ)(?:\s+giá)?\s+từ",
    1,
)
# «Снизил с 59 до 57 млн»: «до» здесь называет новую цену, а не потолок запроса.
_REDUCED = re.compile(
    r"(?<!\w)(?:сниз|сниж|упал|опуст|скин|уступ|reduc|drop|lower|giảm|hạ)", re.IGNORECASE
)

_AFTER_LEAD = r"^\s*(?:[—–-]\s*)?"
_AFTER = (
    (
        SPEND,
        re.compile(
            rf"{_AFTER_LEAD}(?:уже\s+|было\s+)?"
            r"(?:влож[её]н[оыа]?(?!\w)|вложи\w*|потра[чт]\w*|ушло|израсход\w*|"
            r"(?:на|в|за)\s+(?:[^\W\d_]+\s+)?(?:ремонт|обслуживани|запчаст|тюнинг)|spent|invested|"
            r"(?:on|for|in|into)\s+(?:[^\W\d_]+\s+)?(?:repairs?|maintenance|servic|upgrades?)|"
            r"(?:để|tiền|cho)\s+(?:sửa|bảo\s+dưỡng|bảo\s+trì|phụ\s+tùng))",
            re.IGNORECASE,
        ),
    ),
    (
        INSTALMENT,
        re.compile(
            rf"{_AFTER_LEAD}(?:(?:первый|первоначальный|ежемесячный)\s+)?"
            r"(?:взнос|down\s*payment|first\s+payment|trả\s+trước)",
            re.IGNORECASE,
        ),
    ),
    (
        ACCESSORY,
        re.compile(rf"^\s*(?:за|for|cho)\s+(?:[^\W\d_]+\s+)?(?:{_EXTRA})(?!\w)", re.IGNORECASE),
    ),
)
# Сумма со сроком («12 млн/мес») — ставка: расходом, ценой нового или шлема она не бывает.
_NEVER_PERIODIC = frozenset({SPEND, NEW_PRICE, ACCESSORY})

# Шапка бота-агрегатора складывает ВСЕ суммы поста: «💰 23 500 000 ₫ + 59 000 000 ₫ =
# 82 500 000 ₫». Какое слагаемое — цена, шапка не знает, а площадь «65 м²» в ней бывает
# «65 200 000 ₫»; цену доказывает только сам текст поста.
_BOT_MONEY = r"\d[\d .,]*\s*₫"
BOT_SUM_RE = re.compile(rf"^\s*💰\s*{_BOT_MONEY}(?:\s*\+\s*{_BOT_MONEY})+\s*=")
BOT_HEADER_RE = re.compile(
    rf"^\s*💰\s*{_BOT_MONEY}(?:\s*/\s*мес)?(?:\s*📉\s*{_BOT_MONEY})?[\s\u2800\u200b]*$"
)
# Бот читает «32 м2» как «32 млн 2»: в шапке стоит 32 200 000 ₫, а «93,4m2» даёт 93 600 000 ₫.
_AREA_RE = re.compile(r"(?<![\d.,])(\d{1,4}(?:[.,]\d{1,2})?)\s*[мm]\s?[2²](?!\d)", re.IGNORECASE)


def areas_as_money(text: str) -> set[int]:
    """Суммы, которые бот-агрегатор выводит из площадей этого текста."""
    areas = (float(match.group(1).replace(",", ".")) for match in _AREA_RE.finditer(text))
    return {round(area * 1_000_000) + 200_000 for area in areas}


def is_reduced_to(before: str) -> bool:
    """«Снижена до …»: дальше стоит новая цена, а не потолок."""
    return _REDUCED.search(before) is not None


def role_of(
    segment: str, own: str, post: str, *, labelled: bool, periodic: bool, second: bool
) -> str | None:
    """Роль суммы или `None`, если ничто не мешает ей быть ценой.

    `segment` — смысловая часть строки до суммы; `own` — её хвост от последней метки цены
    («вложено много, цена 15 млн» → «цена »): слова до метки относятся не к сумме, а к
    рассказу. `second` — сумма читается вторым концом записи «с 59 до 57 млн», и слова
    перед записью говорят о первом.
    """
    if _SAME_PRICE.search(segment):
        return None
    if not second and _governed(segment, ((OLD_PRICE, _OLD_BEFORE),)) is not None:
        return OLD_PRICE
    found = _governed(own, _BEFORE)
    if found is None:
        extra = _ACCESSORY_BEFORE.search(own)
        if extra is not None and not (
            _FEATURE.search(own[: extra.start()]) or _BUNDLED.search(own[: extra.start()])
        ):
            found = ACCESSORY
    if found is None and not labelled:
        # Метке «Цена:» верим больше, чем словам после суммы.
        found = next((role for role, pattern in _AFTER if pattern.match(post)), None)
    return None if periodic and found in _NEVER_PERIODIC else found


def _governed(own: str, table: tuple[tuple[str, re.Pattern[str]], ...]) -> str | None:
    for role, pattern in table:
        match = pattern.search(own)
        if match is not None and _FEATURE.search(own[: match.start()]) is None:
            return role
    return None
