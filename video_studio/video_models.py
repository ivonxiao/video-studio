"""Video planning capabilities and editable provider model IDs."""
from dataclasses import dataclass
from typing import Literal

VideoFamily = Literal["seedance-2.0","seedance-2.0-fast","seedance-2.0-mini",
                      "seedance-2.5","seedance-2.5-flash","minimax-h3","wan3"]
VideoProtocol = Literal["ark","wan","minimax","openrouter","h3-comfyui"]


@dataclass(frozen=True)
class VideoModel:
    name: str
    field: str
    connection: str
    limits: tuple[int,int,int]
    suggestions: tuple[str,...]

    @property
    def protocol_field(self):
        return "seedance_protocol" if self.connection=="video" else self.connection+"_protocol"


MODELS={
    "seedance-2.0": VideoModel("Seedance 2.0","seedance_20_model","video",(4,15,9),("doubao-seedance-2-0-260128",)),
    "seedance-2.0-fast": VideoModel("Seedance 2.0 Fast","seedance_fast_model","video",(4,15,9),("doubao-seedance-2-0-fast-260128",)),
    "seedance-2.0-mini": VideoModel("Seedance 2.0 Mini","seedance_mini_model","video",(4,15,9),("doubao-seedance-2-0-mini-260615",)),
    "seedance-2.5": VideoModel("Seedance 2.5","seedance_25_model","video",(4,30,30),("doubao-seedance-2-5-260628",)),
    "seedance-2.5-flash": VideoModel("Seedance 2.5 Flash","seedance_flash_model","video",(4,30,10),("doubao-seedance-2-5-flash-261115",)),
    "minimax-h3": VideoModel("MiniMax H3","minimax_model","minimax",(4,15,9),("MiniMax-H3","MiniMax-H3-Highspeed","MiniMax-H3-Lite")),
    "wan3": VideoModel("Wan 3.0","wan_model","wan",(2,30,10),("wan3.0-video","wan3.0-video-prime")),
}
VIDEO_LIMITS={family:model.limits for family,model in MODELS.items()}
MODEL_OPTIONS=[dict(value=family,label=model.name,field=model.field,connection=model.connection,
                    limits=model.limits,suggestions=model.suggestions) for family,model in MODELS.items()]
