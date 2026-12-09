from typing import Annotated

from pydantic import StringConstraints, field_validator

from .domain import StrictModel


Direction = Annotated[str, StringConstraints(strip_whitespace=True, max_length=140)]


class ArtDirection(StrictModel):
    characters: Direction = ""
    settings: Direction = ""
    props: Direction = ""

    @field_validator("characters", "settings", "props")
    @classmethod
    def text_budget(cls, value):
        if len(value.encode("utf-16-le")) // 2 > 140:
            raise ValueError("每项设定最多 140 个字符")
        return value


def market_prompt(country: str, locale: str, direction: ArtDirection):
    lines = [
        f"Redraw this drama in {country} (ISO country), language {locale}.",
        "Recast each role as a distinct local character. Redesign face, hair and wardrobe. "
        "Keep age, relationships, acting and blocking.",
        "Redraw local interiors, streets and signs. Give props local "
        "equivalents. Keep plot clues, quantities, actions and shot timing.",
        "Use recurring designs for visible subjects:",
    ]
    for name, value in direction.model_dump().items():
        if value:
            lines.append(f"{name}: {value}")
    return "\n".join(lines)
