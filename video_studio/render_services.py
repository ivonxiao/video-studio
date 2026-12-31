"""Image editing and native audiovisual generation adapters."""
import base64
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import AliasChoices, Field, SecretStr, StringConstraints, field_validator, model_validator
from . import h3_comfyui
from .domain import StrictModel
from .media_usage import MediaKind, provider_usage, track
from .video_models import MODELS, VIDEO_LIMITS, VideoFamily, VideoProtocol


class ServiceFailure(Exception):
    pass


class SubmissionFailure(ServiceFailure):
    """The provider submission ended without a usable result."""


class Rejected(ServiceFailure):
    pass


class ImageRejected(Rejected):
    def __init__(self,diagnostic):
        self.diagnostic=diagnostic
        model=diagnostic.get("model")
        label=f"{model} 生图" if model else "生图"
        super().__init__(f"{label}请求被拒绝（HTTP {diagnostic['http_status']}）")


class VideoRejected(Rejected):
    def __init__(self,message,diagnostic):
        self.diagnostic=diagnostic
        super().__init__(message)


MEDIA_SERVICES = ("ark","openai","speech","video","minimax","wan","storage")
COS_HOST = re.compile(r"(?P<bucket>[a-z0-9-]+-[0-9]+)\.cos\.(?P<region>[a-z0-9-]+)\.myqcloud\.com")
ASSET_URI = re.compile(r"asset://[A-Za-z0-9_-]{1,180}")
QWEN_ASR_PATH = "/services/aigc/multimodal-generation/generation"
DEFAULT_VIDEO_CONCURRENCY = 5
MAX_VIDEO_CONCURRENCY = 32
VideoConcurrency = Annotated[int,Field(ge=1,le=MAX_VIDEO_CONCURRENCY)]


def openrouter_video_endpoint(base):
    url=urlsplit(base)
    path=url.path.rstrip("/")
    if not path.endswith("/videos"):
        path=(path or "/v1")+"/videos"
    return url._replace(path=path).geturl()


class VideoGenerationSettings(StrictModel):
    limit: VideoConcurrency


class VideoConcurrencyEdit(VideoGenerationSettings):
    family: VideoFamily


class MediaProfile(StrictModel):
    image_provider: Literal["seedream","gpt-image"] = "seedream"
    video_family: VideoFamily = "seedance-2.0"
    ark_base: str = "https://ark.cn-beijing.volces.com/api/v3"
    openai_base: str = "https://api.openai.com/v1"
    speech_base: str = "https://api.openai.com/v1"
    seedream_model: str = Field(default="",max_length=160)
    gpt_image_model: str = Field(default="",max_length=160)
    seedance_20_model: str = Field(default="",max_length=160)
    seedance_25_model: str = Field(default="",max_length=160)
    speech_model: str = Field(default="whisper-1",max_length=160)

    generation_resolution: str | None = None
    video_concurrency_limits: dict[str,VideoConcurrency] = Field(default_factory=dict)
    video_base: str = ""
    minimax_base: str = ""
    wan_base: str = ""
    storage_base: str = ""
    storage_bucket: str = Field(default="",pattern=r"^(?:[a-z0-9][a-z0-9.-]{1,61}[a-z0-9])?$")
    storage_region: Annotated[str,StringConstraints(strip_whitespace=True,pattern=r"^[a-zA-Z0-9-]{0,64}$")] = ""
    storage_addressing_style: Literal["auto","virtual","path"] = "auto"
    storage_access_key_id: str = Field(default="",max_length=128)
    seedance_protocol: Literal["ark","openrouter"] | None = None
    minimax_protocol: Literal["minimax","ark","openrouter","h3-comfyui"] = "minimax"
    wan_protocol: Literal["wan","ark","openrouter"] = "wan"
    seedance_fast_model: str = Field(default="",max_length=160)
    seedance_mini_model: str = Field(default="",max_length=160)
    seedance_flash_model: str = Field(default="",max_length=160)
    minimax_model: str = Field(default="",max_length=160)
    wan_model: str = Field(default="",max_length=160)

    @field_validator("video_base","minimax_base","wan_base")
    @classmethod
    def optional_base(cls,value):
        return cls.valid_base(value) if value.strip() else ""

    @model_validator(mode="before")
    @classmethod
    def read_legacy_settings(cls,values):
        if not isinstance(values,dict) or not ({"cos_base","cos_secret_id","h3_motion_mode"}&values.keys()):
            return values
        values=values.copy()
        values.pop("h3_motion_mode",None)
        if (access_key:=values.pop("cos_secret_id",None)) is not None:
            values.setdefault("storage_access_key_id",access_key)
        if (old_base:=values.pop("cos_base",None)) is None or "storage_base" in values:
            return values
        if not isinstance(old_base,str):
            raise ValueError("请输入对象存储服务的 HTTPS Endpoint")
        if not old_base.strip():
            values.update(storage_base="",storage_bucket="")
            return values
        parsed=urlsplit(cls.valid_base(old_base))
        match=COS_HOST.fullmatch(parsed.netloc)
        if parsed.scheme!="https" or parsed.path or not match:
            raise ValueError("旧存储桶地址无效，请填写 S3 兼容 Endpoint 和桶名")
        bucket,region=match.group("bucket","region")
        values.update(storage_base=f"https://cos.{region}.myqcloud.com",storage_bucket=bucket,
                      storage_region=region,storage_addressing_style="virtual")
        return values

    @field_validator("storage_base")
    @classmethod
    def validate_storage_endpoint(cls,value):
        if not value.strip():
            return ""
        base=cls.valid_base(value)
        if urlsplit(base).scheme!="https":
            raise ValueError("请填写对象存储服务的 HTTPS Endpoint")
        return base

    def storage_ready(self,secret):
        return bool(self.storage_base and self.storage_bucket and self.storage_access_key_id.strip() and secret)

    @field_validator("ark_base","openai_base","speech_base")
    @classmethod
    def valid_base(cls,value):
        url=urlsplit(value.strip())
        if not url.hostname or url.username or url.password or url.fragment or url.query or (
            url.scheme!="https" and not (url.scheme=="http" and url.hostname in {"localhost","127.0.0.1","::1"})):
            raise ValueError("请填写 HTTPS 接口基地址或本机 HTTP 地址")
        return value.strip().rstrip("/")

    def video_model(self):
        return getattr(self,MODELS[self.video_family].field).strip()

    def video_service(self):
        service=MODELS[self.video_family].connection
        return "ark" if service=="video" and not self.video_base else service

    def video_url(self):
        return getattr(self,self.video_service()+"_base")

    def concurrency_key(self):
        url=urlsplit(self.video_url())
        return f"{url.scheme}://{url.netloc.lower()}{url.path}\n{self.video_model()}"

    def legacy_concurrency_limit(self):
        return self.video_concurrency_limits.get(self.concurrency_key(),DEFAULT_VIDEO_CONCURRENCY)

    def video_protocol(self) -> VideoProtocol:
        if self.video_service()=="ark":return "ark"
        protocol=getattr(self,MODELS[self.video_family].protocol_field)
        if protocol:return protocol
        # Earlier Seedance profiles stored only the address and model.
        return "openrouter" if urlsplit(self.video_url()).path.rstrip("/").endswith("/v1/videos") else "ark"

    def uses_seedance_asset_library(self):
        if not self.video_model() or not self.video_family.startswith("seedance-") or self.video_protocol()!="ark":
            return False
        host=(urlsplit(self.video_url()).hostname or "").rstrip(".")
        return host=="fzyinghe.com" or host.endswith(".fzyinghe.com")

    def resolution_options(self):
        if self.video_family=="minimax-h3":
            if self.video_protocol()=="h3-comfyui":return ("768p",)
            model=self.video_model().lower()
            if model in {"minimax-h3",""}:return ("768p","2k")
            if model in {"minimax-h3-lite","minimax-h3-highspeed","minimax-h3-max"}:return ("480p","768p")
            return ("480p","768p","2k")
        if self.video_family=="wan3":return ("480p","720p","1080p")
        if self.video_family in {"seedance-2.0","seedance-2.5"}:return ("480p","720p","1080p","4k")
        return ("480p","720p")

    def for_production(self,run):
        family=run["video_family"]
        selection=run.get("video_configuration") or {}
        fields={**selection.get("settings",{}),"video_family":family}
        fields.pop("h3_motion_mode",None)
        if selection and MODELS[family].connection=="video":
            fields.setdefault("seedance_protocol",None)
        profile=self.model_copy(update=fields)
        options=profile.resolution_options()
        saved=run.get("video_resolutions",{}).get(family)
        profile.generation_resolution=saved if saved in options else options[0]
        return profile

    def video_snapshot(self):
        service=self.video_service()
        model=MODELS[self.video_family]
        fields=["video_family",model.field,service+"_base"]
        fields.append("video_base" if service=="ark" else model.protocol_field)
        return dict(self.model_dump(include=set(fields)),generation_resolution=self.generation_resolution or self.resolution_options()[0])

    def for_video_task(self,snapshot):
        if not snapshot:return self
        # Old submissions used the shared Ark credentials and endpoint.
        pinned=dict(snapshot)
        pinned.pop("h3_motion_mode",None)
        if "ark_base" in pinned:pinned.setdefault("video_base","")
        if "video_base" in pinned:pinned.setdefault("seedance_protocol",None)
        saved=self.model_copy(update=pinned)
        if "generation_resolution" not in pinned:
            saved.generation_resolution="768p" if saved.video_protocol()=="minimax" else "720p"
        if saved.video_url()!=getattr(self,saved.video_service()+"_base"):
            raise ServiceFailure("请恢复本任务提交时使用的视频接口地址，再继续查询")
        return saved

    def image_model(self):
        return self.seedream_model if self.image_provider=="seedream" else self.gpt_image_model

    def speech_endpoint(self):
        url=urlsplit(self.speech_base)
        if url.path.endswith(QWEN_ASR_PATH) or url.path.endswith("/audio/transcriptions"):
            return self.speech_base
        if (url.hostname=="maas.qianwenaiapi.com" and self.speech_model=="qwen-audio-3.1-asr-flash"
                and url.path in {"","/compatible-mode/v1","/api/v1"}):
            return url._replace(path="/api/v1"+QWEN_ASR_PATH).geturl()
        return self.speech_base+"/audio/transcriptions"

    def cost_model(self, kind: MediaKind):
        if kind=="image":
            model,provider=self.image_model(),self.image_provider
            endpoint=self.ark_base if provider=="seedream" else self.openai_base
            stage,default="图片生成","image" if provider=="seedream" else "image_tokens"
        elif kind=="video":
            model,provider,endpoint=self.video_model(),self.video_family,self.video_url()
            stage,default="视频生成","tokens" if provider.startswith("seedance-") else "second"
        else:
            model,endpoint=self.speech_model,self.speech_endpoint()
            provider="qwen-asr" if endpoint.endswith(QWEN_ASR_PATH) else "openai-compatible"
            stage="原片转写"
            default="io_tokens" if model.lower().startswith(("gpt-4o-transcribe","gpt-4o-mini-transcribe")) else "second"
        key=hashlib.sha256(f"{kind}\n{provider}\n{endpoint}\n{model}".encode()).hexdigest()
        return dict(key=key,kind=kind,model=model,provider=provider,endpoint=endpoint,stage=stage,default_mode=default)

    def cost_models(self):
        images=[self.model_copy(update={"image_provider":provider}).cost_model("image") for provider in ("seedream","gpt-image")]
        videos=[self.model_copy(update={"video_family":family}).cost_model("video") for family in MODELS]
        return [entry for entry in [*images,*videos,self.cost_model("speech")] if entry["model"] and entry["endpoint"]]


class MediaEdit(MediaProfile):
    video_concurrency_edit: VideoConcurrencyEdit | None=None
    video_key: SecretStr | None=None
    wan_key: SecretStr | None=None
    minimax_key: SecretStr | None=None
    ark_key: SecretStr | None=None
    openai_key: SecretStr | None=None
    speech_key: SecretStr | None=None
    storage_key: SecretStr | None=Field(default=None,validation_alias=AliasChoices("storage_key","cos_key"))


def image_type(header):
    if header.startswith(b"\x89PNG"):
        return "image/png"
    if header[:4]==b"RIFF" and header[8:12]==b"WEBP":
        return "image/webp"
    return "image/jpeg"


def uri(path):
    data=path.read_bytes()
    return f"data:{image_type(data)};base64,"+base64.b64encode(data).decode()


def upload_image(path):
    data=path.read_bytes()
    mime=image_type(data)
    return "image[]",(path.stem+"."+mime.split("/")[1],data,mime)


def https_reference(value):
    if not isinstance(value,str):
        return False
    try:
        url=urlsplit(value)
    except ValueError:
        return False
    return url.scheme=="https" and bool(url.hostname)


def h3_transport(base):
    # A local SSH forward must bypass system proxies, including macOS proxy settings.
    return {"trust_env": False} if urlsplit(base).hostname in {"localhost", "127.0.0.1", "::1"} else {}


class MediaServices:
    def __init__(self,profile,keys):
        self.profile=profile
        self.keys=keys
        self.ledger=None

    def headers(self,service):
        return {"Authorization":"Bearer "+self.keys[service]}

    @staticmethod
    def response(res,service):
        if res.is_error:
            if res.status_code==429 or 400<=res.status_code<500 and res.status_code!=408:
                code=res.status_code
                raise Rejected(f"{service} 拒绝请求（HTTP {code}），请核对模型权限、额度与输入素材。")
            raise ServiceFailure(f"{service} 返回 HTTP {res.status_code}，请稍后核对任务。")
        return res.json()

    def image_response(self,res,endpoint,files,size):
        provider=self.profile.image_provider
        if res.is_error and 400<=res.status_code<500 and res.status_code!=408:
            from .model_errors import safe_text

            try:
                data=res.json()
            except ValueError:
                data={}
            data=data if isinstance(data,dict) else {}
            error=data.get("error",data)
            error=error if isinstance(error,dict) else {"message":error}
            key=self.keys.get("ark" if provider=="seedream" else "openai")

            def clean(value):
                return safe_text(value,key)

            request_id=next((res.headers[h] for h in ("x-request-id","x-tt-logid","request-id") if h in res.headers),
                            data.get("request_id"))
            raise ImageRejected(dict(provider=provider,model=clean(self.profile.image_model()),endpoint=endpoint,
                http_status=res.status_code,detail=clean(error.get("message")) or clean(error.get("detail")),
                code=clean(error.get("code")) or clean(error.get("type")),param=clean(error.get("param")),
                request_id=clean(request_id),images=len(files),size=size))
        return self.response(res,provider)

    def image(self,source,approved,prompt,size,dest):
        files=[path for path in (source,approved) if path is not None]
        profile=self.profile
        model=profile.image_model()
        prompt=prompt.replace("@Shot","reference image 1").replace("@Assets",
            "reference image 2" if source is not None else "reference image 1")
        if profile.image_provider=="seedream":
            endpoint="/images/generations"
            output_size="2K"
            payload={"model":model,"prompt":prompt,
                     "size":output_size,"response_format":"b64_json","stream":False,"watermark":False}
            if files:
                payload["image"]=[uri(f) for f in files]
            args=dict(json=payload)
            base, service=profile.ark_base,"ark"
        else:
            output_size="1024x1024" if size[0]==size[1] else "1536x1024" if size[0]>size[1] else "1024x1536"
            payload={"model":model,"prompt":prompt,"size":output_size}
            if files:
                endpoint="/images/edits"
                args=dict(data=payload,files=[upload_image(f) for f in files])
            else:
                endpoint="/images/generations"
                args=dict(json=payload)
            base, service=profile.openai_base,"openai"
        with track(self.ledger,profile.cost_model("image"),variant=output_size) as call:
            headers=self.headers(service)
            res=httpx.post(base+endpoint,headers=headers,timeout=480,**args)
            if res.status_code==404 and endpoint=="/images/edits":
                from .llm_usage import check_run_active

                check_run_active()
                endpoint="/images/generations"
                payload={**payload,"image":[uri(path) for path in files]}
                res=httpx.post(base+endpoint,headers=headers,timeout=480,json=payload)
            body=self.image_response(res,endpoint,files,output_size)
            results=body["data"]
            if call is not None:
                count=sum(bool(item.get("b64_json") or item.get("url")) for item in results)
                call.update(provider_usage(body,quantity=count),request_id=body.get("request_id") or res.headers.get("x-request-id"))
                if service=="ark" and call["total_tokens"] is None:
                    call["total_tokens"]=call["output_tokens"]
            if not results:
                raise ServiceFailure("图片模型未返回生成结果")
            result=results[0]
        if result.get("b64_json"):
            data=base64.b64decode(result["b64_json"],validate=True)
            if not data: raise ServiceFailure("图片模型返回空文件")
            temp=dest.with_suffix(".partial")
            temp.write_bytes(data)
            temp.replace(dest)
        else:
            self.download(result["url"],dest)

    def transcribe(self,audio):
        from .llm_usage import check_run_active

        check_run_active()
        with track(self.ledger,self.profile.cost_model("speech")) as call:
            return self._transcribe(audio,call)

    def _transcribe(self,audio,call):
        endpoint=self.profile.speech_endpoint()
        if endpoint.endswith(QWEN_ASR_PATH):
            audio_data="data:audio/mpeg;base64,"+base64.b64encode(audio.read_bytes()).decode("ascii")
            message={"role":"user","content":[{"type":"input_audio","input_audio":{"data":audio_data}}]}
            parameters={"format":"mp3","sample_rate":"16000"}
            if self.profile.speech_model=="qwen-audio-3.1-asr-flash":
                parameters["speaker_diarization_enabled"]=True
            response=httpx.post(endpoint,headers=self.headers("speech"),json={"model":self.profile.speech_model,
                "input":{"messages":[message]},"parameters":parameters},timeout=360)
            data=self.speech_response(response,endpoint)
            self.transcription_usage(call,response,data,audio)
            output=data.get("output")
            if not isinstance(output,dict):
                raise ServiceFailure("千问转写响应缺少 output")
            sentences=output.get("sentences")
            if sentences is None:
                single=output.get("sentence")
                if isinstance(single,dict) and single.get("text")==output.get("text"):
                    sentences=[single]
                elif output.get("text")=="":
                    sentences=[]
            if not isinstance(sentences,list) or not sentences and output.get("text"):
                raise ServiceFailure("千问转写未返回完整的句级时间戳")
            try:
                return [dict(text=s["text"],start=s["begin_time"]/1000,end=s["end_time"]/1000)
                        for s in sentences if s["text"].strip()]
            except (KeyError,TypeError,AttributeError) as exc:
                raise ServiceFailure("千问转写返回了无效的句子或时间戳") from exc
        with audio.open("rb") as f:
            response=httpx.post(endpoint,headers=self.headers("speech"),
                data={"model":self.profile.speech_model,"response_format":"verbose_json","timestamp_granularities[]":"segment"},
                files={"file":("source.mp3",f,"audio/mpeg")}, timeout=360)
        data=self.speech_response(response,endpoint)
        self.transcription_usage(call,response,data,audio)
        if not isinstance(data.get("segments"),list) or data.get("text","").strip() and not data["segments"]:
            raise ServiceFailure("转写接口未返回带时间戳的台词")
        return data["segments"]

    @staticmethod
    def transcription_usage(call,response,data,audio):
        if call is None:
            return
        call.update(provider_usage(data),status="success",request_id=data.get("request_id") or response.headers.get("x-request-id"))
        if call["media_seconds"] is None:
            import subprocess

            from .render_media import probe

            try:
                duration=float(probe(audio,"-show_format")["format"]["duration"])
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                return
            if 0 < duration < 1e6:
                call.update(media_seconds=duration,duration_source="audio")

    def speech_response(self,response,endpoint):
        if response.is_error:
            from .model_errors import safe_text
            try:
                data=response.json()
            except ValueError:
                data={}
            data=data if isinstance(data,dict) else {}
            error=data.get("error",data)
            error=error if isinstance(error,dict) else {"message":error}
            details=[safe_text(value,self.keys.get("speech")) for value in
                     (error.get("code"),error.get("message"),data.get("request_id") or response.headers.get("x-request-id"))]
            message=" · ".join(filter(None,details)) or "服务未提供错误详情"
            failure=Rejected if 400<=response.status_code<500 and response.status_code!=408 else ServiceFailure
            raise failure(f"台词转写 HTTP {response.status_code} · {self.profile.speech_model} · {urlsplit(endpoint).path} · {message}")
        return response.json()

    def video_rejection(self,res,operation="视频生成"):
        from .model_errors import safe_text

        try:
            body=res.json()
        except ValueError:
            body={}
        plain=res.headers.get("content-type","").split(";")[0].strip()=="text/plain"
        if isinstance(body,str):body={"message":body}
        if not isinstance(body,dict):body={}
        error=body.get("error") or body.get("base_resp") or body
        if not isinstance(error,dict):error={"message":error}
        key=self.keys.get(self.profile.video_service())
        def clean(value):
            return safe_text(str(value) if isinstance(value,int) else value,key)
        code=clean(error.get("code")) or clean(error.get("type")) or clean(error.get("status_code")) or clean(body.get("code"))
        message=clean(error.get("message")) or clean(error.get("detail")) or clean(error.get("status_msg"))
        if not message and plain:message=clean(res.text)
        message=message or "接口未提供错误说明"
        param=clean(error.get("param"))
        request_id=clean(body.get("request_id")) or clean(error.get("request_id")) or next(
            (clean(res.headers[h]) for h in ("x-request-id","x-tt-logid","request-id") if res.headers.get(h)),"")
        parts=[f"{clean(self.profile.video_model())} {operation}请求被拒绝（HTTP {res.status_code}）",
               code,message,f"参数 {param}" if param else "",
               f"请求 ID {request_id}" if request_id else ""]
        return VideoRejected(" · ".join(filter(None,parts)),dict(
            http_status=res.status_code,error_code=code or None,request_id=request_id or None,failure_detail=message))

    def upload_h3(self, base, headers, file, label):
        hint = "请检查本机 SSH 隧道和远端 ComfyUI 服务" if h3_transport(base) else "请检查 H3 服务与网关"
        try:
            response = httpx.post(base+"/upload/image", headers=headers, files={"image":file},
                                  data={"type":"input","overwrite":"true"}, timeout=120, **h3_transport(base))
        except httpx.HTTPError as exc:
            raise ServiceFailure(f"自部署 H3 上传{label}无法连接 {urlsplit(base).netloc}，{hint}。本镜头尚未提交。") from exc
        if response.is_error:
            raise ServiceFailure(f"自部署 H3 上传{label}返回 HTTP {response.status_code}，{hint}。本镜头尚未提交。")
        return self.response(response, "自部署 H3 上传"+label)

    def submit_video(self,prompt,references,duration,ratio,*,motion_guide=None,aligned_motion=False,audio="generate"):
        p=self.profile
        lo,hi,limit=VIDEO_LIMITS[p.video_family]
        if not lo<=duration<=hi or len(references)>limit:
            raise Rejected("分镜超出所选视频模型的时长或参考图数量")
        protocol=p.video_protocol()
        if (motion_guide is not None or aligned_motion) and protocol!="h3-comfyui":
            raise Rejected("原片深度引导需要使用自部署 H3")
        if aligned_motion and motion_guide is None:
            raise Rejected("缺少按帧对齐所需的原片引导")
        resolution=p.generation_resolution or p.resolution_options()[0]
        base=p.video_url()
        headers=self.headers(p.video_service())
        if p.uses_seedance_asset_library() and any(
            not isinstance(ref,str) or not (ASSET_URI.fullmatch(ref) or https_reference(ref))
            for ref in references
        ):
            raise Rejected("此中转站的参考图须使用 asset:// 素材或 HTTPS 公网地址")
        urls=[ref if isinstance(ref,str) else uri(ref) for ref in references] if protocol!="h3-comfyui" else []
        if protocol=="openrouter":
            endpoint=openrouter_video_endpoint(base)
            payload={"model":p.video_model(),"prompt":prompt,"generate_audio":True,"duration":duration,
                     "resolution":resolution.lower(),"aspect_ratio":ratio}
            if urls:
                payload["input_references"]=[{"type":"image_url","image_url":{"url":url}} for url in urls]
        elif protocol=="h3-comfyui":
            if ratio not in h3_comfyui.SIZES or resolution!="768p":
                raise Rejected("自部署 H3 仅支持 768P 横版 16:9 或竖版 9:16")
            if not references or any(not isinstance(ref,Path) for ref in references):
                raise Rejected("自部署 H3 需要 1–9 张本地静态参考图")
            if not 1<=len(prompt.strip())<=95000:
                raise Rejected("自部署 H3 提示词须为 1–95000 字符")
            endpoint=base+"/prompt"
            names=[]
            for ref in references:
                try:
                    name,data=h3_comfyui.png_reference(ref)
                except (OSError,subprocess.SubprocessError) as exc:
                    raise Rejected("无法转换 H3 参考图为 PNG") from exc
                uploaded=self.upload_h3(base,headers,(name,data,"image/png"),"参考图")
                if uploaded.get("name")!=name or uploaded.get("subfolder"):
                    raise Rejected("H3 参考图上传后文件名不匹配")
                names.append(name)
            guide=None
            if motion_guide is not None:
                with motion_guide.open("rb") as content:
                    guide="ds-guide-"+hashlib.file_digest(content,"sha256").hexdigest()+".mp4"
                    content.seek(0)
                    uploaded=self.upload_h3(base,headers,(guide,content,"video/mp4"),"原片引导视频")
                if uploaded.get("name")!=guide or uploaded.get("subfolder"):
                    raise Rejected("H3 原片引导视频上传后文件名不匹配")
            payload=h3_comfyui.workflow(prompt,names,duration,ratio,guide=guide,aligned=aligned_motion,audio=audio)
        elif protocol=="wan":
            endpoint=base+"/services/aigc/video-generation/video-synthesis"
            headers["X-DashScope-Async"]="enable"
            payload={"model":p.video_model(),"input":{"prompt":prompt,"media":[{"type":"reference_image","url":u} for u in urls]},
                     "parameters":{"audio":True,"duration":duration,"resolution":resolution.upper(),"ratio":ratio,"watermark":False,"prompt_extend":False}}
        else:
            content=[{"type":"text","text":prompt}]
            content.extend({"type":"image_url","role":"reference_image","image_url":{"url":u}} for u in urls)
            payload={"model":p.video_model(),"content":content,"generate_audio":True,"duration":duration,"ratio":ratio}
            if protocol=="minimax":
                endpoint=base+"/video_generation"
                payload.update(resolution=resolution.upper(),aigc_watermark=False)
            else:
                endpoint=base+"/contents/generations/tasks"
                payload.update(resolution=resolution.lower(),watermark=False)
        with track(self.ledger,p.cost_model("video"),seconds=duration,variant=resolution) as call:
            transport = h3_transport(base) if protocol=="h3-comfyui" else {}
            res=httpx.post(endpoint,headers=headers,json=payload,timeout=180,**transport)
            if call is not None:
                call["http_status"]=res.status_code
            if res.is_error:
                error=self.video_rejection(res)
                if call is not None:
                    call.update(error.diagnostic)
                    call["finish_reason"]=error.diagnostic["error_code"] or f"HTTP {res.status_code}"
                raise error
            body=self.response(res,p.video_family)
            task=(body["prompt_id"] if protocol=="h3-comfyui" else body["output"]["task_id"] if protocol=="wan"
                  else body["task_id" if protocol=="minimax" else "id"])
            if call is not None:
                call.update(status="pending",task_id=str(task),request_id=body.get("request_id") or res.headers.get("x-request-id"))
            return task

    def cancel_h3_video(self,task):
        if self.profile.video_protocol()!="h3-comfyui":
            return
        try:
            prompt_id=str(UUID(str(task)))
            base=self.profile.video_url()
            headers=self.headers(self.profile.video_service())
            with httpx.Client(timeout=5,**h3_transport(base)) as client:
                client.post(base+"/queue",headers=headers,json={"delete":[prompt_id]}).raise_for_status()
                client.post(base+"/interrupt",headers=headers,json={"prompt_id":prompt_id}).raise_for_status()
        except (httpx.HTTPError,ValueError) as exc:
            raise ServiceFailure("自部署 H3 服务器未确认中止。请检查生成队列。") from exc

    def await_video(self,task,*,on_poll=None):
        from .llm_usage import check_run_active

        p=self.profile
        protocol=p.video_protocol()
        call=self.ledger.video_call(p.cost_model("video")["key"],task) if self.ledger else None
        if call and call["status"] in {"success","failed"}:
            call=None
        base=p.video_url()
        if protocol=="h3-comfyui":
            path=base+"/history/"
        elif protocol=="openrouter":
            path=openrouter_video_endpoint(base)+"/"
        else:
            path=base+{"ark":"/contents/generations/tasks/","wan":"/tasks/","minimax":"/query/video_generation/"}[protocol]
        url=h3_comfyui.history_path(base,task) if protocol=="h3-comfyui" else path+quote(str(task),safe="")
        deadline=time.monotonic()+10800
        transport = h3_transport(base) if protocol=="h3-comfyui" else {}
        failures = 0
        missing = 0
        with httpx.Client(timeout=12 if on_poll else 45,**transport) as client:
            while time.monotonic()<deadline:
                check_run_active()
                error = None
                try:
                    res=client.get(url,headers=self.headers(p.video_service()))
                    if res.status_code>=500 or res.status_code==429:
                        error = f"HTTP {res.status_code}"
                except httpx.HTTPError as exc:
                    if not on_poll:
                        raise
                    error = "查询超时" if isinstance(exc, httpx.TimeoutException) else "连接中断"
                if error:
                    if on_poll:
                        failures += 1
                        hint = "，请检查 H3 服务和本机 SSH 隧道" if protocol=="h3-comfyui" and transport else ""
                        on_poll("retry", error+hint, failures)
                        if failures >= 5:
                            raise ServiceFailure(f"连续 {failures} 次无法查询视频任务（{error}）{hint}。恢复后继续制作将查询原任务。")
                    time.sleep(8)
                    continue
                failures = 0
                if res.is_error:
                    if call:
                        error=self.video_rejection(res,operation="查询视频任务")
                        self.ledger.finish_media(call["id"],error.diagnostic)
                    raise ServiceFailure(f"查询视频任务返回 HTTP {res.status_code}，继续时将复用任务编号")
                try:
                    body=res.json()
                except ValueError as exc:
                    raise ServiceFailure("视频状态响应无法解析，请检查连接后继续查询原任务") from exc
                if protocol=="openrouter":
                    result=body
                    status=body["status"].lower()
                    video=next((item for field in ("mirror_urls","unsigned_urls")
                                for item in (body.get(field) or []) if https_reference(item)),None)
                elif protocol=="h3-comfyui":
                    result,video=h3_comfyui.result(body,task,base)
                    status=result["status"]
                    if on_poll and status == "pending":
                        # ComfyUI returns an empty history for both a live job and an unknown ID.
                        try:
                            queue = client.get(base+"/queue", headers=self.headers(p.video_service()))
                            queue.raise_for_status()
                            jobs = queue.json()
                            status = next((label for field, label in (("queue_running","running"),("queue_pending","queued"))
                                           if any(len(item)>1 and item[1]==task for item in jobs[field])), "unconfirmed")
                        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                            status = "unconfirmed"
                        missing = missing+1 if status == "unconfirmed" else 0
                        if missing >= 5:
                            raise ServiceFailure("H3 连续 5 次未能在队列或历史中确认原任务。请核对服务和任务记录，继续制作会复用原编号。")
                elif protocol=="wan":
                    result=body["output"]
                    status=result["task_status"].lower()
                    video=result.get("video_url")
                else:
                    result=body.get("task",body) if protocol=="minimax" else body
                    status=result["status"].lower()
                    video=(result.get("content") or {}).get("url" if protocol=="minimax" else "video_url")
                if on_poll:
                    on_poll(status, None, missing)
                if status==("completed" if protocol=="openrouter" else "succeeded"):
                    if call:
                        values=provider_usage(body,seconds=call["requested_seconds"],quantity=1)
                        if protocol=="ark" and values["total_tokens"] is None and values["input_tokens"] is None:
                            values["total_tokens"]=values["output_tokens"]
                        usage=body.get("usage")
                        if isinstance(usage,dict) and isinstance(usage.get("served_model"),str):
                            values["served_model"]=usage["served_model"]
                        self.ledger.finish_media(call["id"],dict(values,status="success",http_status=res.status_code,
                                                                 error_code=None,failure_detail=None))
                    if not video:raise ServiceFailure("视频任务已完成，但接口未返回产物地址")
                    return video
                if status in {"failed","cancelled","canceled","expired","unknown"}:
                    from .model_errors import safe_text

                    reported=result.get("error")
                    error=reported if isinstance(reported,dict) else {}
                    key=self.keys.get(p.video_service())
                    error_code=safe_text(str(error.get("code") or result.get("code") or ""),key)
                    code=error_code or status
                    detail=safe_text(error.get("message") if error else reported,key) if protocol=="openrouter" else None
                    if call:
                        self.ledger.finish_media(call["id"],dict(status="failed",finish_reason=code[:160],
                            http_status=res.status_code,error_code=error_code or None,failure_detail=detail or None))
                    raise Rejected(f"视频模型任务失败（{code}）"+(f" · {detail}" if detail else "，请核对参考素材及模型权限"))
                time.sleep(8)
        raise ServiceFailure("视频模型仍在处理，稍后可继续查询原任务")

    def record_video_duration(self, task, seconds):
        if not self.ledger:
            return
        call=self.ledger.video_call(self.profile.cost_model("video")["key"],task)
        if call and call["status"]=="success" and call["duration_source"]=="request" and seconds>0:
            self.ledger.finish_media(call["id"],dict(status="success",media_seconds=seconds,duration_source="output"))

    def download(self,url,path):
        p=self.profile
        headers=None
        h3_download=p.video_protocol()=="h3-comfyui" and url.startswith(p.video_url()+"/view?")
        if not h3_download and not url.startswith("https://"):
            raise ServiceFailure("供应商未返回 HTTPS 下载地址")
        if h3_download:
            headers=self.headers(p.video_service())
        if p.video_protocol()=="openrouter":
            endpoint=urlsplit(openrouter_video_endpoint(p.video_url()))
            target=urlsplit(url)
            if (target.scheme,target.netloc.lower())==(endpoint.scheme,endpoint.netloc.lower()) and (
                    target.path.startswith(endpoint.path+"/") and target.path.endswith("/content")):
                headers=self.headers(p.video_service())
        tmp=path.with_suffix(".download")
        try:
            transport = h3_transport(url) if h3_download else {}
            with httpx.stream("GET",url,headers=headers,follow_redirects=not h3_download,timeout=180,**transport) as res:
                if not res.is_success:raise ServiceFailure(f"下载产物返回 HTTP {res.status_code}")
                with tmp.open("wb") as output:
                    for block in res.iter_bytes():output.write(block)
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)
