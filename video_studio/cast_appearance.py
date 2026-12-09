"""Broad source casting traits for preserving story continuity."""
from typing import Literal

from pydantic import ValidationInfo, field_validator

from .inventory_fields import InventoryFields


_ALIASES = {
    "life_stage":{"青少年":"少年","年轻人":"青年","中年人":"中年","老年":"年长","老年人":"年长"},
    "build":{"苗条":"纤细","瘦削":"清瘦","健硕":"健壮","壮实":"敦实","丰满":"丰腴"},
}
_GENDER = {
    "male": "male", "man": "male", "boy": "male", "男": "male", "男性": "male",
    "female": "female", "woman": "female", "girl": "female", "女": "female", "女性": "female",
}


class ScreenAppearance(InventoryFields):
    life_stage: Literal["儿童","少年","青年","中年","年长"] | None = None
    build: Literal["纤细","清瘦","匀称","健壮","敦实","丰腴"] | None = None
    presence: str | None = None
    gender: Literal["male","female"] | None = None

    @field_validator("gender",mode="before")
    @classmethod
    def normalize_gender(cls,value):
        return _GENDER.get(value.strip().casefold()) if isinstance(value,str) else None

    @field_validator("life_stage","build",mode="before")
    @classmethod
    def normalize_optional_label(cls,value,info:ValidationInfo):
        if isinstance(value,str):
            value=value.strip()
            value=_ALIASES[info.field_name].get(value,value)
        return value

    @field_validator("presence")
    @classmethod
    def trim_presence(cls,value):
        return (value.strip() or None) if value is not None else None


SOURCE_GUIDE = (
    "For a character, supply appearance.build from visible torso/limbs and appearance.presence for the "
    "overall on-screen casting impression as portrayed in this scene. Write presence as a short free-text "
    "phrase in Chinese. 清秀、明艳、英俊、质朴自然、硬朗、粗犷、憔悴、端庄 are examples. "
    "Use any more fitting evidence-based description. "
    "Record appearance.gender for the named fictional character as male or female when supported by "
    "the source appearance or clear story evidence about that character. Use null if uncertain. "
    "A gender-neutral role title, occupation, hairstyle or garment alone is insufficient evidence. "
    "Record appearance.life_stage only as a broad apparent casting age, without assigning an exact age. "
    "Use the Chinese enum labels for build and life_stage. Use null for unsupported observations. "
    "Leave appearance null for props and locations. A face-only shot "
    "does not establish build. Do not use weight estimates, health judgments, beauty scores or source facial "
    "anatomy. Do not infer traits from gender, job, social class, or the target market."
)


def combine_appearance(prior, observed):
    # A later close-up should not erase build established earlier in the episode.
    result=dict(prior or {})
    for key in ("build","presence","life_stage"):
        if not result.get(key):
            result[key]=observed.get(key)
    if not result.get("gender") and observed.get("gender"):
        result["gender"]=observed["gender"]
    return result
