"""Re-read the source video for unresolved asset records without reopening approved designs."""
from bisect import bisect_right
from copy import deepcopy
from math import ceil

from pydantic import Field, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from . import director, native_av, render_media as media, visual_inventory as vi
from .domain import StrictModel
from .inventory_fields import InventoryFields
from .episode_scan import video_input, video_span
from .model_errors import ModelFailure
from .candidate_links import link_pending_candidates


class Presence(StrictModel):
    start_seconds: float = Field(ge=0,allow_inf_nan=False)
    end_seconds: float = Field(gt=0,allow_inf_nan=False)


class Finding(InventoryFields):
    candidate: str = Field(min_length=1,max_length=160)
    target: str = Field(default="",max_length=72)
    look_name: str = Field(default="",max_length=48)
    evidence_seconds: float = Field(ge=0,allow_inf_nan=False)
    evidence_box: vi.EvidenceBox | None = None
    appearances: list[Presence] = Field(default_factory=list)

    @field_validator("evidence_box",mode="before")
    @classmethod
    def normalize_box(cls,value):
        return vi.parse_evidence_box(value)


class PendingScan(InventoryFields):
    findings: list[Finding]

    @model_validator(mode="after")
    def validate_findings(self,info:ValidationInfo):
        if info.context is None:
            return self
        duration=info.context["duration_seconds"]
        pending={a["candidate"]:a for a in info.context["candidates"]}
        catalog={a["candidate"]:a for a in info.context["catalog"]}
        seen=set()
        errors=[]
        for index,item in enumerate(self.findings):
            asset=pending.get(item.candidate)
            target=catalog.get(item.target)
            if not asset or item.candidate in seen:
                errors.append(dict(loc=("findings",index,"candidate"),input=item.candidate,
                    type=PydanticCustomError("invalid_pending_candidate","请选择待定位资产列表中的唯一编号")))
            elif ((item.target and (not target or target["kind"]!=asset["kind"])) or
                  (asset["kind"]=="characters" and not (target and target.get("parent") or item.look_name.strip()))):
                errors.append(dict(loc=("findings",index,"target"),input=item.target,
                    type=PydanticCustomError("invalid_pending_target","请选择同类资产，登记角色身份时须提供造型名称")))
            if item.evidence_seconds>=duration:
                errors.append(dict(loc=("findings",index,"evidence_seconds"),input=item.evidence_seconds,
                    type=PydanticCustomError("missing_asset_timestamp","出场秒数须在视频范围内")))
            if any(span.start_seconds>=span.end_seconds or span.end_seconds>duration for span in item.appearances):
                errors.append(dict(loc=("findings",index,"appearances"),input=None,
                    type=PydanticCustomError("invalid_pending_span","出场区间须在视频范围内且结束晚于开始")))
            seen.add(item.candidate)
        if errors:
            raise ValidationError.from_exception_data(type(self).__name__,errors)
        return self


PROMPT="""Locate only the listed unresolved assets in the supplied original episode video.
Return at most one finding for each candidate, and omit candidates you cannot confidently locate
or distinguish from existing assets. Candidate names and descriptions are clues only. Use the video
as the evidence. Give a numeric evidence_seconds within this clip when the target asset is clearly visible.
The evidence_box is optional and applies only to that frame. Include the visible ranges for the same asset
and costume in appearances, as seconds relative to this clip. List disjoint ranges separately.
For a known asset, use its existing ID as target. Prefer a known costume ID for a known character wearing
the same clothes. For a known character with a new costume, use its identity ID and give the new look_name.
Use an empty target only for a genuinely new asset, and give a descriptive look_name for a new character.
Do not infer unseen appearances or invent timestamps."""+"\n"+vi.BOX_INSTRUCTIONS


def evidence_frames(ep,start,end,first,finding):
    clips=ep["clips"][start:end]
    starts=[clip["start"] for clip in clips]
    primary=first+int(finding.evidence_seconds*media.FPS)
    frame_set={(ep["id"],start+bisect_right(starts,primary)-1,primary)}
    for span in finding.appearances:
        begin=first+int(span.start_seconds*media.FPS)
        stop=first+ceil(span.end_seconds*media.FPS)
        for i,clip in enumerate(clips,start):
            sample=max(begin,clip["start"])
            if sample<min(stop,clip["start"]+clip["frames"]):
                frame_set.add((ep["id"],i,sample))
    return primary,frame_set


def apply_findings(run,folder,ep,start,end,first,result,pending):
    frames={finding.candidate:evidence_frames(ep,start,end,first,finding) for finding in result.findings}
    samples={sample for _,sample_set in frames.values() for sample in sample_set}
    if samples:
        vi.prepare_frames(run,folder,sorted(samples))
    agent=run["agent"]
    appearances=agent.setdefault("appearances",[])
    catalog={a["candidate"]:a for a in agent["assets"]}
    existing={(a["episode"],a["sample"],a["identity"]):a["look"] for a in appearances if not a.get("ignored")}
    for finding in result.findings:
        asset=pending[finding.candidate]
        primary,frame_set=frames[finding.candidate]
        target=catalog.get(finding.target)
        if target and target["kind"]=="characters":
            identity=target.get("parent") or target["candidate"]
            current_look=existing.get((ep["id"],primary,identity))
            if current_look and current_look!=finding.target:
                continue
        name,_,old_look=asset["name"].partition("／")
        box=finding.evidence_box.rect() if finding.evidence_box else [0,0,1,1]
        command=director.AgentCommand(action="annotate",revision=run["board"]["revision"],target=finding.target,
            annotation=director.Annotation(episode=ep["id"],frame=primary,kind=asset["kind"],name=name[:54],
                look=(finding.look_name or old_look)[:48],box=box,pending_candidate=asset["candidate"]))
        identity,look=director.annotate(run,folder,command,recovered=True)
        existing[(ep["id"],primary,identity)]=look
        for episode,index,sample in sorted(frame_set):
            key=(episode,sample,identity)
            if key in existing:
                continue
            appearances.append(dict(episode=episode,index=index,sample=sample,identity=identity,look=look,
                box=[0,0,1,1],reason="待定位资产重新解析的出场区间",uncertain=False))
            existing[key]=look


def reparse(manager,run,folder,config,ask):
    task=run["evidence_reparse"]
    requested=set(task["candidates"])
    for ep in run["episodes"]:
        eid=ep["id"]
        if eid not in task["positions"]:
            continue
        while (start:=task["positions"][eid])<len(ep["clips"]):
            agent=run["agent"]
            pending={a["candidate"]:a for a in agent["video_candidates"]
                     if a["candidate"] in requested and a["episode"]==eid and not a.get("resolved")}
            if not pending:
                break
            end,first,duration=video_span(ep,start,len(ep["clips"]))
            kinds={a["kind"] for a in pending.values()}
            context=dict(episode=ep["position"],duration_seconds=duration,
                candidates=[{k:a.get(k) for k in ("candidate","kind","name","reason")} for a in pending.values()],
                catalog=[{k:a.get(k) for k in ("candidate","kind","name","parent","reason")}
                         for a in agent["assets"] if a["kind"] in kinds])
            with video_input(folder,ep,start,end,first,duration) as video:
                try:
                    result=ask(config,PROMPT,context,[("待定位资产所在原片",video)],PendingScan)
                except ModelFailure as exc:
                    exc.diagnostic["location"]=f"第 {ep['position']} 集，{first/media.FPS:.2f}–{first/media.FPS+duration:.2f} 秒"
                    raise
            # Prepare and attach the evidence as one checkpoint, so a failed clip cannot leave stale bindings.
            staged=dict(run,agent=deepcopy(agent),board=deepcopy(run["board"]),episodes=deepcopy(run["episodes"]))
            staged_pending={a["candidate"]:a for a in staged["agent"]["video_candidates"] if a["candidate"] in pending}
            apply_findings(staged,folder,ep,start,end,first,result,staged_pending)
            link_pending_candidates(staged["agent"])
            native_av.refresh_jobs(staged)
            run.update(agent=staged["agent"],board=staged["board"],episodes=staged["episodes"])
            task["positions"][eid]=end
            run["board"]["revision"]+=1
            manager.save(run)
