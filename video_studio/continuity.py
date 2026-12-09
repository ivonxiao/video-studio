from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator
from .domain import StrictModel

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class VisibleAssets(StrictModel):
    characters: list[Label] = Field(max_length=30)
    settings: list[Label] = Field(min_length=1, max_length=20)
    props: list[Label] = Field(max_length=30)


class ApprovedReference(StrictModel):
    episode_id: UUID
    shot: int = Field(ge=0)
    kind: Literal["characters", "settings", "props"]
    name: Label
    time: float = Field(ge=0, allow_inf_nan=False)


class ShotReview(StrictModel):
    reference: ApprovedReference | None = None
    generation: UUID
    decision: Literal["approve", "rework"]
    assets: VisibleAssets | None = None
    correction: str = Field(default="", max_length=100)

    @model_validator(mode="after")
    def validate_decision(self):
        self.correction = self.correction.strip()
        if len(self.correction.encode("utf-16-le")) // 2 > 100:
            raise ValueError("返工说明最多 100 个字符")
        if self.decision == "approve" and not self.assets:
            raise ValueError("请确认人物、场景与道具")
        if self.decision == "rework" and not self.correction:
            raise ValueError("请描述需要修正的地方")
        return self
