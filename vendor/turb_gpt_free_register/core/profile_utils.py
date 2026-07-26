# -*- coding: utf-8 -*-
"""注册资料生成工具。"""

from __future__ import annotations

import random
import re
from datetime import date, timedelta


_COMMON_FIRST_NAMES = (
    "James", "John", "Michael", "David", "Daniel", "Christopher", "Matthew",
    "Andrew", "Ryan", "William", "Robert", "Joseph", "Thomas", "Anthony",
    "Jennifer", "Jessica", "Sarah", "Emily", "Amanda", "Ashley", "Elizabeth",
    "Samantha", "Lauren", "Rachel", "Megan", "Rebecca", "Nicole", "Stephanie",
)
_COMMON_LAST_NAMES = (
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Miller", "Davis",
    "Wilson", "Anderson", "Taylor", "Thomas", "Moore", "Martin", "Jackson",
    "Thompson", "White", "Harris", "Clark", "Lewis", "Walker", "Hall",
)


def display_name_from_email(email: str) -> str:
    """Build a natural-looking alphabetic display name from the mailbox local part."""
    local = str(email or "").split("@", 1)[0]
    local = re.sub(r"\d+$", "", local)
    local = re.sub(r"[^A-Za-z]+", " ", local).strip()
    words: list[str] = []
    for chunk in local.split():
        words.extend(re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+", chunk))
    words = [word.title() for word in words if 2 <= len(word) <= 24]
    if len(words) >= 2:
        return f"{words[0]} {words[1]}"
    if len(words) == 1 and len(words[0]) >= 3:
        return f"{words[0]} {random.choice(_COMMON_LAST_NAMES)}"
    return f"{random.choice(_COMMON_FIRST_NAMES)} {random.choice(_COMMON_LAST_NAMES)}"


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
    birthday = oldest + timedelta(days=random.randint(0, span_days))
    return birthday.isoformat()
