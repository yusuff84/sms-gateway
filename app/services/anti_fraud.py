import re
import random
from typing import Dict, Any, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.sms_template import SmsTemplate

# Visually identical Cyrillic <-> Latin homoglyphs (look 100% identical in all fonts, but have different byte values)
HOMOGLYPHS = {
    'а': 'a', 'е': 'e', 'о': 'o', 'р': 'p', 'с': 'c', 'у': 'y', 'х': 'x',
    'А': 'A', 'В': 'B', 'Е': 'E', 'К': 'K', 'М': 'M', 'Н': 'H', 'О': 'O',
    'Р': 'P', 'С': 'C', 'Т': 'T', 'Х': 'X'
}


def parse_spintax(text: str) -> str:
    """
    Parses nested Spintax format: {option1|option2|{sub1|sub2}}
    Preserves variable placeholders like {code}, {service} that do not contain a pipe '|'.
    """
    pattern = re.compile(r"\{([^{}]+)\}")
    while True:
        match = None
        for m in pattern.finditer(text):
            if "|" in m.group(1):
                match = m
                break
        if not match:
            break
        options = match.group(1).split("|")
        selected = random.choice(options)
        text = text[:match.start()] + selected + text[match.end():]
    return text


_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def missing_template_variables(template_str: str, variables: Dict[str, Any]) -> list:
    """Variable placeholders ({service}, {code}...) used by a template but not provided (or empty)."""
    provided = {k.lower() for k, v in variables.items() if v is not None and str(v).strip() != ""}
    seen = []
    for name in _PLACEHOLDER_RE.findall(template_str):
        if name.lower() not in provided and name not in seen:
            seen.append(name)
    return seen


def template_variables(template_str: str) -> list:
    """Unique variable names used by a template, in order of appearance."""
    out = []
    for name in _PLACEHOLDER_RE.findall(template_str or ""):
        if name not in out:
            out.append(name)
    return out


def validate_template_text(text: str) -> Optional[str]:
    """Returns an error message (Russian) if the template cannot be rendered correctly, else None."""
    depth = 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return "Лишняя закрывающая скобка '}'"
    if depth != 0:
        return "Не закрыта фигурная скобка '{'"
    # Innermost {...} without '|' must be a variable name, otherwise it would be sent literally
    for m in re.finditer(r"\{([^{}]*)\}", text):
        inner = m.group(1)
        if "|" in inner:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", inner):
            return (f"'{{{inner}}}' — в фигурных скобках должна быть переменная латиницей (например {{service}}) "
                    f"или варианты через | (например {{Привет|Здравствуйте}})")
    return None


def apply_homoglyphs(text: str, rate: float = 0.30) -> str:
    """
    Randomly replaces eligible Cyrillic characters with visual Latin homoglyphs (e.g. 'В'->'B', 'а'->'a', 'о'->'o').
    The result looks 100% identical to the human eye, but changes the byte signature completely,
    preventing telecom carrier DPI anti-spam filters from matching known text templates.
    """
    if rate <= 0:
        return text

    res = []
    for ch in text:
        if ch in HOMOGLYPHS and random.random() < rate:
            res.append(HOMOGLYPHS[ch])
        else:
            res.append(ch)
    return "".join(res)


def render_template_string(
    template_str: str,
    variables: Dict[str, Any],
    add_noise: bool = False,
    use_homoglyphs: bool = True,
    homoglyph_rate: float = 0.30
) -> str:
    """
    1. Resolves Spintax {A|B|C}
    2. Protects variables/digits with placeholders
    3. Optionally substitutes Cyrillic characters with visually identical Latin homoglyphs
    4. Substitutes variables back
    5. Normalizes whitespace
    """
    # 1. Resolve Spintax
    resolved_spintax = parse_spintax(template_str)

    # 2. Protect variables with unique safe placeholders
    placeholders: Dict[str, Any] = {}
    protected_text = resolved_spintax

    for i, (key, value) in enumerate(variables.items()):
        token = f"__VAR_TOKEN_{i}__"
        placeholders[token] = str(value)
        # Replace {key} or {KEY}
        protected_text = re.sub(r"\{" + re.escape(key) + r"\}", token, protected_text, flags=re.IGNORECASE)

    # 3. Apply visual Latin homoglyphs to surrounding Russian words
    if use_homoglyphs and homoglyph_rate > 0:
        protected_text = apply_homoglyphs(protected_text, rate=homoglyph_rate)

    # 4. Restore variables exactly (digits in OTP code are untouched)
    rendered = protected_text
    for token, val in placeholders.items():
        rendered = rendered.replace(token, val)

    # 5. Clean up double spaces and normalize
    rendered = re.sub(r"[ \t]+", " ", rendered).strip()
    return rendered


async def get_random_template_for_category(
    db: AsyncSession,
    category: str = "auth",
    api_key_id: Optional[int] = None,
) -> Optional[SmsTemplate]:
    """
    Selects an active template from the given category.
    If the client (api_key_id) has its own active templates in this category, only those are used;
    otherwise the global templates. Other clients' templates are never used.
    Prioritizes templates with lower usage_count to balance rotation across templates.
    """
    candidates = []
    if api_key_id is not None:
        own = await db.execute(
            select(SmsTemplate)
            .where(SmsTemplate.category == category, SmsTemplate.is_active == True,
                   SmsTemplate.api_key_id == api_key_id)
            .order_by(SmsTemplate.usage_count.asc())
            .limit(10)
        )
        candidates = own.scalars().all()
    if not candidates:
        result = await db.execute(
            select(SmsTemplate)
            .where(SmsTemplate.category == category, SmsTemplate.is_active == True,
                   SmsTemplate.api_key_id.is_(None))
            .order_by(SmsTemplate.usage_count.asc())
            .limit(10)
        )
        candidates = result.scalars().all()
    if not candidates:
        return None

    selected = random.choice(candidates)
    selected.usage_count += 1
    await db.commit()
    return selected
