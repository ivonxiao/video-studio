"""Saved connection choices for image, video, and transcription services."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field, SecretStr, StringConstraints, model_validator

from .domain import StrictModel
from .media_usage import MediaKind, MediaPrice
from .render_services import MediaProfile
from .video_models import MODELS, VideoFamily, VideoProtocol

class PresetConnection(StrictModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    base_url: Annotated[str, StringConstraints(max_length=2048), AfterValidator(MediaProfile.valid_base)]
    api_key: SecretStr | None = None
    image_provider: Literal["seedream", "gpt-image"] | None = None
    video_protocol: VideoProtocol | None = None

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_h3_motion_mode(cls, values):
        if isinstance(values,dict) and "h3_motion_mode" in values:
            return {key:value for key,value in values.items() if key!="h3_motion_mode"}
        return values


class PresetSave(StrictModel):
    kind: MediaKind
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    family: VideoFamily | None = None
    id: UUID | None = None
    expected_model_key: str | None = Field(default=None,pattern=r"^[0-9a-f]{64}$")
    connection: PresetConnection
    price: MediaPrice | None = None
    clear_price: bool = False

    @model_validator(mode="after")
    def match_family(self):
        if (self.kind == "video") != (self.family is not None):
            raise ValueError("请为视频配置选择模型系列")
        if self.price and not self.price.supports(self.kind):
            raise ValueError("当前模型不支持这个计费单位")
        if self.price is not None and self.clear_price:
            raise ValueError("请先选择保存或清空单价")
        if (self.kind == "image") != (self.connection.image_provider is not None):
            raise ValueError("请为图片配置选择接口类型")
        protocol=self.connection.video_protocol
        if protocol=="h3-comfyui" and self.family=="minimax-h3":
            return self
        if protocol and (self.kind!="video" or protocol not in {"ark","openrouter",MODELS[self.family].connection}):
            raise ValueError("接口协议与模型系列不匹配")
        return self

    def connection_profile(self):
        connection=self.connection
        if self.kind=="video":
            model=MODELS[self.family]
            route=model.connection
            fields={"video_family":self.family,model.field:connection.model,route+"_base":connection.base_url}
            fields[model.protocol_field]=connection.video_protocol or (None if route=="video" else route)
            return MediaProfile(**fields)
        if self.kind=="image":
            if connection.image_provider=="seedream":
                return MediaProfile(image_provider="seedream",seedream_model=connection.model,ark_base=connection.base_url)
            return MediaProfile(image_provider="gpt-image",gpt_image_model=connection.model,openai_base=connection.base_url)
        return MediaProfile(speech_model=connection.model,speech_base=connection.base_url)


def snapshot(profile, kind, family=None):
    if kind == "video":
        route = MODELS[family]
        current = profile.model_copy(update={"video_family": family})
        fields = {"video_family": family, route.field: current.video_model(),
                  route.connection + "_base": current.video_url()}
        if (protocol:=getattr(current,route.protocol_field)) is not None:
            fields[route.protocol_field]=protocol
        return fields, current.video_service()
    if kind == "image":
        service = "ark" if profile.image_provider == "seedream" else "openai"
        model_field = "seedream_model" if service == "ark" else "gpt_image_model"
        return {"image_provider": profile.image_provider, model_field: profile.image_model(),
                service + "_base": getattr(profile, service + "_base")}, service
    return {"speech_base": profile.speech_base, "speech_model": profile.speech_model}, "speech"


def asset_cost_model(kind, fields):
    return MediaProfile.model_validate(fields).cost_model(kind)
