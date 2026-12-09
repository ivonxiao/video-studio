"""Resolve visible story amounts before sending a localized design to a model."""
import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from unicodedata import normalize

import httpx
from babel import Locale, UnknownLocaleError
from babel.numbers import format_currency, get_currency_precision, get_territory_currencies, list_currencies
from pydantic import Field, field_validator

from .domain import StrictModel
from .render_services import ServiceFailure


SOURCE_MONEY_INSTRUCTIONS = (
    "For each original monetary amount legible on a prop or location, return source_money entries "
    "with amount as the full decimal number and currency as a confirmed ISO 4217 code. "
    "Leave it empty when a value or its currency is ambiguous. Keep the original amount and currency."
)
CURRENCY_NAMES = {
    "美元": "USD", "US$": "USD", "人民币": "CNY", "人民币元": "CNY", "元人民币": "CNY",
    "欧元": "EUR", "€": "EUR", "英镑": "GBP", "£": "GBP", "日元": "JPY", "港币": "HKD",
    "港元": "HKD", "HK$": "HKD", "台币": "TWD", "新台币": "TWD", "NT$": "TWD",
    "韩元": "KRW", "泰铢": "THB", "越南盾": "VND", "新加坡元": "SGD", "澳元": "AUD",
    "加元": "CAD", "印度卢比": "INR", "₹": "INR", "俄罗斯卢布": "RUB",
    "US dollar": "USD", "US dollars": "USD", "Japanese yen": "JPY", "pounds sterling": "GBP",
}
_CURRENCIES = list_currencies()
_NAMES = "|".join(re.escape(key) for key in sorted(CURRENCY_NAMES, key=len, reverse=True))
_CCY = rf"(?:{_NAMES}|(?<![A-Za-z])[A-Z]{{3}}(?![A-Za-z]))"
_NUMBER = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_SCALE = r"万亿|亿|万|billion\b|million\b|thousand\b"
_MARKED_AMOUNT = re.compile(
    rf"(?P<prefix>{_CCY})\s*(?P<first>{_NUMBER})(?:\s*(?P<first_scale>{_SCALE}))?(?:元)?"
    rf"|(?<![0-9A-Za-z.,])(?P<last>{_NUMBER})(?:\s*(?P<last_scale>{_SCALE}))?\s*(?P<suffix>{_CCY})"
)
_SCALES = {"万亿": 10**12, "亿": 10**8, "万": 10**4, "billion": 10**9, "million": 10**6, "thousand": 1000}


class SourceMoney(StrictModel):
    amount: Decimal = Field(ge=-10**18, le=10**18, max_digits=25)
    currency: str = Field(pattern=r"^[A-Z]{3}$")

    @field_validator("currency")
    @classmethod
    def known_currency(cls, code):
        if code not in _CURRENCIES:
            raise ValueError("不是可识别的币种代码")
        return code


def combine_source_money(*groups):
    return list({(row["currency"], Decimal(row["amount"])): row for group in groups for row in group}.values())


def marked_amounts(text):
    for match in _MARKED_AMOUNT.finditer(text):
        token = match["prefix"] or match["suffix"]
        code = CURRENCY_NAMES.get(token, token)
        if code in _CURRENCIES:
            digits = match["first"] or match["last"]
            scale = _SCALES.get(match["first_scale"] or match["last_scale"], 1)
            amount = Decimal(digits.replace(",", "")) * scale
            if abs(amount) <= 10**18:
                yield match, (code, amount)


def fetch_rate(source, target):
    try:
        response = httpx.get(f"https://api.frankfurter.dev/v2/rate/{source.lower()}/{target.lower()}", timeout=10)
        response.raise_for_status()
        row = response.json(parse_float=Decimal)
        rate = Decimal(str(row["rate"]))
        if (not rate.is_finite() or rate <= 0 or row["base"] != source or row["quote"] != target
                or date.fromisoformat(row["date"]) > date.today()):
            raise ValueError("Invalid rate response")
        return dict(rate=str(rate), date=row["date"], provider="Frankfurter")
    except (httpx.HTTPError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ServiceFailure(f"暂时无法取得 {source} 兑 {target} 的参考汇率，请稍后继续制作。") from exc


def reference_amounts(items):
    return [f"{item['name']}: " + ", ".join(f"{row['display']} ({row['target_currency']})" for row in item["currency_conversions"])
            for item in items if item.get("currency_conversions")]


def observed_amounts(asset,note):
    fields = [normalize("NFKC", value) for value in (note, asset.get("reason", ""), asset.get("name", ""))]
    amounts = {(row["currency"], Decimal(row["amount"])) for row in asset.get("source_money", [])}
    amounts.update(amount for field in fields for _, amount in marked_amounts(field))
    return amounts


def display_amount(amount,currency,locale):
    try:
        target_locale=Locale.parse(locale,sep="-")
    except (UnknownLocaleError,ValueError):
        target_locale="en"
    return format_currency(amount,currency,locale=target_locale)


def localize_visual_money(run, asset, note):
    target = next(iter(get_territory_currencies(run["country"])), None)
    amounts=observed_amounts(asset,note)
    foreign = sorted((source, amount) for source, amount in amounts if source != target)
    if not foreign:
        return note, target, []
    if not target:
        raise ServiceFailure(f"无法确定市场 {run['country']} 使用的货币，请核对目标地区。")
    rates = run.setdefault("currency_rates", {})
    decimals = Decimal(1).scaleb(-get_currency_precision(target))
    conversions = {}
    for source, amount in foreign:
        pair = f"{source}/{target}"
        if pair not in rates:
            rates[pair] = fetch_rate(source, target)
        rate = rates[pair]
        converted = (amount * Decimal(rate["rate"])).quantize(decimals, rounding=ROUND_HALF_UP)
        conversions[source, amount] = dict(
            source_currency=source, source_amount=format(amount, "f"), target_currency=target,
            target_amount=format(converted, "f"), display=display_amount(converted,target,run["locale"]),
            rate=rate["rate"], rate_date=rate["date"], provider=rate["provider"],
        )

    pieces = []
    cursor = 0
    normalized=normalize("NFKC",note)
    for match, amount in marked_amounts(normalized):
        if amount in conversions:
            pieces.extend((normalized[cursor:match.start()], conversions[amount]["display"]))
            cursor = match.end()
    localized = "".join([*pieces, normalized[cursor:]]) if pieces else note
    return localized, target, list(conversions.values())
