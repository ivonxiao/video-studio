"""Model pricing and provider-reported image, video and speech usage."""
from contextlib import contextmanager, nullcontext
from math import isfinite
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .domain import StrictModel


MediaKind = Literal["image", "video", "speech"]
CostKind = Literal["image", "video", "speech", "text"]
PricingMode = Literal["image", "second", "tokens", "io_tokens", "image_tokens"]
PricingResolution = Literal["480p", "720p", "1080p"]
ResolutionRate = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def seedance_output_token_usage(usage):
    outputs=usage.get("output_tokens")
    return (usage.get("kind")=="video" and (usage.get("protocol") or "").startswith("seedance-")
            and usage.get("input_tokens") is None and outputs is not None
            and usage.get("total_tokens") in (None,outputs) and usage.get("cached_tokens") in (None,0))


class MediaPrice(StrictModel):
    mode: PricingMode
    currency: str = Field(default="CNY", pattern=r"^[A-Z]{3}$")
    unit_rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    resolution_rates: dict[PricingResolution, ResolutionRate] | None = None
    input_rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cached_input_rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    image_input_rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    output_rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def required_rates(self):
        if self.resolution_rates is not None and self.mode!="second":
            raise ValueError("分辨率单价适用于按时长计费")
        fields = {
            "io_tokens": (self.input_rate, self.output_rate),
            "image_tokens": (self.input_rate, self.image_input_rate, self.output_rate),
        }.get(self.mode, () if self.resolution_rates else (self.unit_rate,))
        if any(rate is None for rate in fields):
            raise ValueError("请填写此计费方式的全部单价")
        if self.cached_input_rate is not None and self.mode!="io_tokens":
            raise ValueError("缓存命中单价适用于按输入与输出 tokens 计价")
        return self

    def supports(self, kind: MediaKind):
        if self.resolution_rates is not None:
            return kind=="video"
        if self.mode in {"image", "image_tokens"}:
            return kind=="image"
        return self.mode!="second" or kind!="image"

    def second_rate(self, resolution):
        return (self.resolution_rates or {}).get((resolution or "").lower(), self.unit_rate)

    def cost(self, usage):
        if self.mode=="io_tokens":
            inputs=usage.get("input_tokens")
            outputs=usage.get("output_tokens")
            if inputs is None and (self.input_rate==0 or seedance_output_token_usage(usage)):
                inputs=0
            # Estimate at the regular input rate when the provider omits the cache breakdown.
            cached=usage.get("cached_tokens") or 0
            return input_output_cost(inputs,cached,0 if self.output_rate==0 and outputs is None else outputs,
                                     self.input_rate,self.cached_input_rate,self.output_rate)
        fields = {
            "image": (("quantity", self.unit_rate),),
            "second": (("media_seconds", self.second_rate(usage.get("variant"))),),
            "tokens": (("total_tokens", self.unit_rate),),
            "image_tokens": (("input_text_tokens", self.input_rate), ("input_image_tokens", self.image_input_rate),
                             ("output_tokens", self.output_rate)),
        }[self.mode]
        if all(rate is not None and (usage.get(name) is not None or rate == 0) for name, rate in fields):
            units = sum((usage.get(name) or 0) * rate for name, rate in fields)
            return units / 1_000_000 if self.mode.endswith("tokens") else units


class MediaPricingEdit(StrictModel):
    model_key: str = Field(max_length=64, pattern=r"^[0-9a-f]{64}$")
    price: MediaPrice | None


class CostClear(StrictModel):
    scope: Literal["all", "project"]
    project_id: UUID | None = None

    @model_validator(mode="after")
    def require_scope(self):
        if (self.scope=="project")!=(self.project_id is not None):
            raise ValueError("按剧清除必须指定短剧，清除全部时请勿指定短剧")
        return self


def number(*values, integer=False):
    return next((value for value in values if type(value) in {int, float} and 0 <= value < 1e15
                 and isfinite(value) and (not integer or type(value) is int)), None)


def cached_input_tokens(usage, *, prefer_prompt=False):
    def field(obj,key):
        return obj.get(key) if isinstance(obj,dict) else getattr(obj,key,None)

    keys=("prompt_tokens_details","input_tokens_details") if prefer_prompt else ("input_tokens_details","prompt_tokens_details")
    return number(*(field(field(usage,key),"cached_tokens") for key in keys),
                  field(usage,"prompt_cache_hit_tokens"),field(usage,"cached_tokens"),integer=True)


def input_output_cost(inputs, cached, outputs, input_rate, cached_rate, output_rate):
    if inputs is None or outputs is None or input_rate is None or output_rate is None:
        return None
    if cached is None and cached_rate is not None and inputs>0:
        return None
    cached=cached or 0
    if cached>inputs or (cached>0 and cached_rate is None):
        return None
    return ((inputs-cached)*input_rate+cached*(cached_rate or 0)+outputs*output_rate)/1_000_000


def provider_usage(body, *, seconds=None, quantity=None):
    output = body.get("output") or body.get("task")
    output = output if isinstance(output, dict) else {}
    usage = body.get("usage") or output.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    inputs = number(usage.get("input_tokens"), usage.get("prompt_tokens"), integer=True)
    outputs = number(usage.get("output_tokens"), usage.get("completion_tokens"), integer=True)
    total = number(usage.get("total_tokens"), usage.get("video_tokens"), integer=True)
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    details = usage.get("input_tokens_details")
    details = details if isinstance(details, dict) else {}
    duration = number(usage.get("duration"), usage.get("output_video_duration"), usage.get("video_seconds"), usage.get("seconds"),
                      body.get("duration"), output.get("duration"))
    return dict(input_tokens=inputs, output_tokens=outputs, total_tokens=total,cached_tokens=cached_input_tokens(usage),
                input_image_tokens=number(details.get("image_tokens"), integer=True),
                input_text_tokens=number(details.get("text_tokens"), integer=True),
                quantity=number(usage.get("generated_images"), usage.get("video_count"), quantity, integer=True),
                media_seconds=duration if duration is not None else seconds,
                duration_source="provider" if duration is not None else "request" if seconds is not None else None)


def track(ledger, model, *, seconds=None, variant=None):
    return _track(ledger, model, seconds, variant) if ledger else nullcontext()


@contextmanager
def _track(ledger, model, seconds, variant):
    call_id = ledger.start_media(model, seconds, variant)
    values = {}
    started = monotonic()
    try:
        yield values
    except Exception as exc:
        values.setdefault("status", "failed")
        values.setdefault("finish_reason", type(exc).__name__)
        raise
    else:
        values.setdefault("status", "success")
    finally:
        ledger.finish_media(call_id, dict(values, duration_ms=int((monotonic() - started) * 1000)))
