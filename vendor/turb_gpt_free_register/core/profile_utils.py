# -*- coding: utf-8 -*-
"""注册资料生成工具。"""

from __future__ import annotations

import re
import secrets
from datetime import date, timedelta


_COMMON_FIRST_NAMES = (
    "James", "John", "Michael", "David", "Daniel", "Christopher", "Matthew",
    "Andrew", "Ryan", "William", "Robert", "Joseph", "Thomas", "Anthony",
    "Benjamin", "Samuel", "Alexander", "Nicholas", "Jonathan", "Nathan",
    "Caleb", "Ethan", "Lucas", "Henry", "Jack", "Oliver", "Owen", "Adam",
    "Evan", "Aaron", "Isaac", "Noah", "Liam", "Gabriel", "Julian", "Leo",
    "Jennifer", "Jessica", "Sarah", "Emily", "Amanda", "Ashley", "Elizabeth",
    "Samantha", "Lauren", "Rachel", "Megan", "Rebecca", "Nicole", "Stephanie",
    "Hannah", "Olivia", "Emma", "Sophia", "Grace", "Chloe", "Natalie",
    "Victoria", "Julia", "Leah", "Anna", "Claire", "Lily", "Zoe", "Maya",
    "Evelyn", "Audrey", "Caroline", "Lucy", "Naomi", "Alice", "Elena", "Ruby",
)
_COMMON_LAST_NAMES = (
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Miller", "Davis",
    "Wilson", "Anderson", "Taylor", "Thomas", "Moore", "Martin", "Jackson",
    "Thompson", "White", "Harris", "Clark", "Lewis", "Walker", "Hall",
    "Adams", "Baker", "Campbell", "Carter", "Collins", "Cook", "Cooper",
    "Edwards", "Evans", "Foster", "Garcia", "Green", "Hill", "Hughes", "King",
    "Lee", "Mitchell", "Morgan", "Morris", "Murphy", "Nelson", "Parker",
    "Phillips", "Reed", "Richardson", "Roberts", "Robinson", "Rogers", "Russell",
    "Scott", "Stewart", "Turner", "Ward", "Watson", "Wood", "Wright", "Young",
    "Bailey", "Bennett", "Brooks", "Bryant", "Coleman", "Fisher", "Flores",
    "Ford", "Gray", "Griffin", "Howard", "Kelly", "Long", "Perry", "Price",
    "Ross", "Sanders", "Simmons", "Sullivan", "Wells", "West",
)

_FIRST_NAME_KEYS = {value.casefold() for value in _COMMON_FIRST_NAMES}
_LAST_NAME_KEYS = {value.casefold() for value in _COMMON_LAST_NAMES}


def generate_random_display_name() -> str:
    """Generate a natural two-part display name from curated common names."""
    return f"{secrets.choice(_COMMON_FIRST_NAMES)} {secrets.choice(_COMMON_LAST_NAMES)}"


def display_name_from_email(email: str) -> str:
    """Reuse a clearly name-like mailbox local part, otherwise generate a natural name."""
    local = str(email or "").split("@", 1)[0]
    local = re.sub(r"\d+$", "", local)
    local = re.sub(r"[^A-Za-z]+", " ", local).strip()
    words: list[str] = []
    for chunk in local.split():
        words.extend(re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+", chunk))
    words = [word.title() for word in words if 2 <= len(word) <= 24]
    if (
        len(words) >= 2
        and words[0].casefold() in _FIRST_NAME_KEYS
        and words[1].casefold() in _LAST_NAME_KEYS
    ):
        return f"{words[0]} {words[1]}"
    if len(words) == 1 and words[0].casefold() in _FIRST_NAME_KEYS:
        return f"{words[0]} {secrets.choice(_COMMON_LAST_NAMES)}"
    return generate_random_display_name()


def _shift_year_safe(day: date, years: int) -> date:
    """按年偏移日期；遇到 2 月 29 日且目标年非闰年时回退到 2 月 28 日。"""
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, month=2, day=28)


def generate_random_birthday(min_age: int = 18, max_age: int = 65) -> str:
    """
    生成年龄在 [min_age, max_age] 闭区间内的随机生日，格式 YYYY-MM-DD。

    例如默认会在“今天满 65 岁”到“今天满 18 岁”之间随机取一天。
    """
    if min_age < 0 or max_age < min_age:
        raise ValueError(f"年龄范围无效: min_age={min_age}, max_age={max_age}")

    today = date.today()
    oldest = _shift_year_safe(today, -max_age)
    youngest = _shift_year_safe(today, -min_age)
    span_days = (youngest - oldest).days
    birthday = oldest + timedelta(days=secrets.randbelow(span_days + 1))
    return birthday.isoformat()
