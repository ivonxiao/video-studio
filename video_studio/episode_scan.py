"""Episode video discovery with local reference frames at returned timestamps."""
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import copy_context
from copy import deepcopy
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
from uuid import NAMESPACE_OID, uuid5

from pydantic import Field, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError
from . import render_media as media
from . import visual_inventory as vi, story_context
from .inventory_fields import InventoryFields
from .model_errors import ModelFailure

EPISODE_CONCURRENCY = 3


class Visible(InventoryFields):
    key: str
    evidence_seconds: float | None = Field(default=None,ge=0,allow_inf_nan=False)
    box: vi.EvidenceBox | None = None
    uncertain: bool | None = None

    @field_validator("box",mode="before")
    @classmethod
    def normalize_box(cls,value):
        return vi.parse_evidence_box(value)


class Beat(InventoryFields):
    seconds: float = Field(ge=0,allow_inf_nan=False)
    end_seconds: float | None = Field(default=None,ge=0,allow_inf_nan=False)
    staging: str = Field(default="",max_length=240)
    visible: list[Visible]
    visible_character_count: int | None = Field(ge=0)
    doubt: str = Field(default="",max_length=180)


class EpisodeAsset(vi.AssetDescription):
    evidence_seconds: float | None = Field(default=None,ge=0,allow_inf_nan=False)
    evidence_box: vi.EvidenceBox | None = None

    @field_validator("evidence_box",mode="before")
    @classmethod
    def normalize_evidence_box(cls,value):
        return vi.parse_evidence_box(value)

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_box(cls,value):
        if isinstance(value,dict) and "box" in value:
            value=dict(value)
            box=value.pop("box")
            if value.get("evidence_seconds") is not None:
                value.setdefault("evidence_box",box)
            return value
        return value

    @model_validator(mode="after")
    def set_look_id(self):
        if self.kind=="characters" and not self.look and self.look_name.strip():
            self.look="new:"+uuid5(NAMESPACE_OID,self.identity+"/"+self.look_name).hex
        return self

    @property
    def evidence_key(self):
        return (self.look or self.identity) if self.kind=="characters" else self.identity


class EpisodeScan(InventoryFields):
    story_background: story_context.StoryBackground | None = None
    assets: list[EpisodeAsset]
    beats: list[Beat]

    def definitions(self):
        definitions={}
        looks_by_identity={}
        for asset in self.assets:
            key=asset.evidence_key
            definitions[key]=asset
            if asset.kind=="characters":
                looks_by_identity.setdefault(asset.identity,set()).add(key)
        aliases={key:next(iter(looks)) for key,looks in looks_by_identity.items() if len(looks)==1}
        return definitions,aliases

    def beat_times(self,duration,definitions,aliases):
        times={}
        for beat in self.beats:
            if beat.seconds>=duration:
                continue
            for item in beat.visible:
                key=item.key if item.key in definitions else aliases.get(item.key)
                if key is not None:
                    seconds=item.evidence_seconds
                    times.setdefault(key,seconds if seconds is not None and seconds<duration else beat.seconds)
        return times

    @model_validator(mode="after")
    def require_timed_assets(self,info:ValidationInfo):
        context=info.context or {}
        duration=context.get("duration_seconds")
        if duration is None:
            return self
        definitions,aliases=self.definitions()
        times=self.beat_times(duration,definitions,aliases)
        errors=[]
        known_characters={asset["candidate"] for asset in context.get("catalog",[])
                          if asset["kind"]=="characters"}
        refers_to_character=any(item.key in known_characters for beat in self.beats
                                if beat.seconds<duration for item in beat.visible)
        if (context.get("known_character_appearance") or refers_to_character) and not any(
            asset.kind=="characters" for asset in self.assets
        ):
            errors.append(dict(loc=("assets",),input=None,type=PydanticCustomError(
                "missing_visible_characters","已有出场证据，请补充画面中可见的角色和造型")))
        for index,beat in enumerate(self.beats):
            count=beat.visible_character_count
            if count is None or beat.seconds>=duration:
                continue
            actors={asset.identity for item in beat.visible
                    if (asset:=definitions.get(item.key) or definitions.get(aliases.get(item.key)))
                    and asset.kind=="characters"}
            if count!=len(actors):
                errors.append(dict(loc=("beats",index,"visible"),input=None,type=PydanticCustomError(
                    "beat_character_count_mismatch",
                    "{seconds} 秒画面记录了 {count} 位角色，visible 关联了 {linked} 位独立角色。请核对该时刻并补齐角色、造型和出场，或修正人数",
                    {"seconds":beat.seconds,"count":count,"linked":len(actors)})))
        seen=set()
        for index,asset in enumerate(self.assets):
            key=asset.evidence_key
            seconds=asset.evidence_seconds
            if key in seen:
                errors.append(dict(loc=("assets",index,"identity"),input=key,
                    type=PydanticCustomError("duplicate_video_asset","同一个资产或造型编号只能定义一次")))
            elif (seconds is None or seconds>=duration) and key not in times:
                errors.append(dict(loc=("assets",index,"evidence_seconds"),input=seconds,
                    type=PydanticCustomError("missing_asset_timestamp",
                        "「{name}」缺少有效出场秒数，应在 0 至 {duration} 秒之间且小于视频时长",
                        {"name":asset.name,"duration":round(duration,3)})))
            seen.add(key)
        if errors:
            raise ValidationError.from_exception_data(type(self).__name__,errors)
        return self


PROMPT="""Review the supplied video in chronological order from its first frame through its ending. Identify story-relevant characters, distinct costumes, sets and props.
Check the opening, every change in the visible cast, and the closing. Include each identifiable on-screen participant who acts, is acted upon, or visibly reacts in the foreground. Include a silent or unnamed participant and a person who appears only briefly, even if they leave or are partially occluded. An incidental background crowd need not be catalogued person by person.
For each included person, create an identity and a look in assets and cite that look in beats.visible when the person appears. An actor mentioned only as someone's opponent, customer, or companion in staging still needs their own entry if visibly present. Use a provisional descriptive ID for a clearly distinct person whose name is unknown. Use null for an uncertain box and uncertain for unresolved identity or wardrobe; keep the visible evidence.
In assets, describe each asset once. Use new: IDs for new assets and reuse a catalogue ID when appropriate.
Use a character's name when the original story establishes it. Otherwise use a distinctive label based on
what the clip shows. Avoid generic protagonist labels and invented names or narrative roles.
Set story_identity only when dialogue or source text explicitly establishes a character's name and the
surrounding shots or action clearly connect it to the person on screen. Use the most complete established
name and cite the naming clue and the connection in evidence. A mention of someone off-screen, a generic
description, or a resemblance alone is insufficient. Use the same established identity across viewpoints
and wardrobe changes. Use null when the name is unknown.
For every character entry give the character identity ID, distinct look ID and a descriptive look name. Preserve clues and inscriptions.
For each character give identity_design with the supported age range, occupation and narrative role, separately from clothing. Do not invent source observations.
Return beats in ascending time order. Start a separate beat when a participant enters or leaves, or when there is a meaningful change in wardrobe, action or ownership. Give short appearances their own beat instead of folding them into a later shot.
At each beat's seconds, count the distinct visible story-relevant people before matching them to asset IDs. Set visible_character_count to that number, including zero for a beat with no such person. Use null only if the frame does not support a reliable count. Each counted person must have a separate character identity in assets and a corresponding look ID in this beat's visible list. Count people rather than costume IDs. Do not include off-screen participants or background-only extras in that count.
Give seconds relative to the start of the supplied video at a moment the referenced assets are actually visible.
When the same listed assets stay continuously visible, also give end_seconds. For a brief appearance use null.
For each visible item cite the look ID for a character or identity ID for a set or prop.
Every asset must have an actual visible timestamp within the supplied clip: give evidence_seconds as a number
relative to the start of this clip, strictly less than duration_seconds. If relying on a beat, include that
asset's key in its visible list. Never put the only timestamp in prose or invent a time. Omit an asset if you
cannot locate it anywhere in the clip. A box is optional. If possible, include the character's face and outfit
within evidence_box at the same timestamp. Use uncertain for identity or wardrobe uncertainty.
In beats.visible, provide evidence_seconds for the specific appearance when it differs from the beat timestamp.
A timeline boundary is often a cut or a reaction shot. For a character use a frame with the face and
correct outfit visible. Give evidence_seconds with sub-second precision when possible.
The optional box applies only at its evidence_seconds. Use null when the crop is uncertain.
Use the surrounding shots, dialogue and continuity to resolve identity and wardrobe before marking uncertain.
Include side and back views in visible when continuous action, wardrobe, position and dialogue support the
same on-screen character. Reuse the established look ID when clothing stays the same. If only a specific
appearance remains unclear, set uncertain on that visible item instead of marking all sightings uncertain.
Use doubt only for a remaining ambiguity about asset identity, wardrobe or timing. Do not repeat routine visibility
limitations or subtitle text as doubts.
Keep action notes and descriptions short and in Chinese. Describe the visible evidence and avoid guesses."""+"\n"+vi.BOX_INSTRUCTIONS+"\n"+vi.SOURCE_MONEY_INSTRUCTIONS+"\n"+vi.SCAN_RULE+"\n"+vi.CASTING_OBSERVATIONS+"\n"+vi.PHOTO_GUIDE+"\n"+vi.SET_PROP_EVIDENCE+"\n"+story_context.GUIDE


def apply_episode(run,ep,start,end,result,folder,*,scope=None):
    catalog={a["candidate"]:a for a in run["agent"]["assets"]}
    definitions,aliases=result.definitions()

    # Some models use unprefixed local IDs. Definitions make their intended scope explicit.
    def local_token(token):
        if not token or token in catalog or token.startswith("new:"):
            return token
        return "new:"+uuid5(NAMESPACE_OID,token).hex

    def observation_for(asset,box,uncertain=None):
        if not asset or asset.kind=="characters" and not (asset.look and asset.look_name.strip()):
            return None
        identity,look=local_token(asset.identity),local_token(asset.look)
        known,wardrobe=catalog.get(identity),catalog.get(look)
        if ((known and (known["kind"]!=asset.kind or known.get("parent")))
                or (not known and not identity.startswith("new:"))
                or (asset.kind=="characters" and ((wardrobe and wardrobe.get("parent")!=identity)
                    or (not wardrobe and not look.startswith("new:"))))):
            return None
        fields=asset.model_dump(exclude={"evidence_seconds","evidence_box"})
        if uncertain is not None:
            fields["uncertain"]=uncertain
        return vi.Observation.model_validate(dict(fields,identity=identity,look=look,box=box))

    clips=ep["clips"]
    shot_starts=[c["start"] for c in clips[start:end]]
    stop_frame=clips[end-1]["start"]+clips[end-1]["frames"]
    duration=(stop_frame-shot_starts[0])/media.FPS
    batch_id=f"{ep['id']}/{start}"
    if scope:
        batch_id=f"{ep['id']}/{scope}/{start}"
    beat_times=result.beat_times(duration,definitions,aliases)
    batch=[]
    frames=[]
    grounded=set()
    located_anchors=set()
    for beat in result.beats:
        if beat.seconds>=duration:
            continue
        frame=shot_starts[0]+int(beat.seconds*media.FPS)
        if not shot_starts[0]<=frame<stop_frame:
            continue
        index=start+bisect_right(shot_starts,frame)-1
        observations=[]
        evidence_at={}
        for item in beat.visible:
            key=item.key if item.key in definitions else aliases.get(item.key)
            asset=definitions.get(key)
            if not asset:
                continue
            seconds=item.evidence_seconds
            evidence_box=item.box
            if seconds is None:
                seconds=asset.evidence_seconds if key not in grounded else None
                evidence_box=asset.evidence_box
            elif not evidence_box and seconds==asset.evidence_seconds:
                evidence_box=asset.evidence_box
            evidence_frame=(shot_starts[0]+int(seconds*media.FPS) if seconds is not None and seconds<duration else None)
            observation=observation_for(asset,evidence_box if evidence_frame==frame else None,item.uncertain)
            if observation is None:
                continue
            grounded.add(key)
            if evidence_frame is not None and (evidence_box is not None or asset.kind=="settings"):
                located_anchors.add((key,evidence_frame))
            if evidence_frame==frame:
                observation._reference_anchor=True
            observations.append(observation)
            if evidence_frame is not None and evidence_frame!=frame:
                evidence=observation.model_copy(update={"box":evidence_box})
                evidence._reference_anchor=True
                evidence_at.setdefault(evidence_frame,[]).append(evidence)
        if observations:
            frames.append(vi.FrameScan(frame=len(batch),staging=beat.staging,observations=observations,unresolved=beat.doubt))
            batch.append((ep["id"],index,frame))
            if beat.end_seconds is not None and beat.end_seconds>beat.seconds:
                end_frame=shot_starts[0]+ceil(min(duration,beat.end_seconds)*media.FPS)
                # Use the reported interval for local shot bindings. A crop applies only at its original timestamp.
                continuing=[obs.model_copy(update={"box":None}) for obs in observations]
                for obs in continuing:
                    obs._reference_anchor=False
                for offset in range(index-start+1,bisect_right(shot_starts,end_frame-1)):
                    frames.append(vi.FrameScan(frame=len(batch),observations=continuing,unresolved=""))
                    batch.append((ep["id"],start+offset,shot_starts[offset]))
        for evidence_frame,items in evidence_at.items():
            evidence_shot=start+bisect_right(shot_starts,evidence_frame)-1
            frames.append(vi.FrameScan(frame=len(batch),observations=items,unresolved=""))
            batch.append((ep["id"],evidence_shot,evidence_frame))
        if not observations and beat.staging:
            run["agent"].setdefault("staging",[]).append(dict(
                episode=ep["id"],index=index,sample=frame,note=beat.staging))

    candidates=[]
    unlinked_frames=[]
    for key,asset in definitions.items():
        sample=(shot_starts[0]+int(asset.evidence_seconds*media.FPS)
                if asset.evidence_seconds is not None and asset.evidence_seconds<duration else None)
        if (sample is not None and (key,sample) not in located_anchors and not asset.uncertain
                and (key not in grounded or asset.evidence_box is not None)):
            observation=observation_for(asset,asset.evidence_box)
            if observation is not None:
                index=start+bisect_right(shot_starts,sample)-1
                observation._reference_anchor=True
                frames.append(vi.FrameScan(frame=len(batch),observations=[observation],unresolved=""))
                batch.append((ep["id"],index,sample))
                continue
        if key in grounded:
            continue
        candidate=dict(candidate=f"{batch_id}/{key}",episode=ep["id"],index=start,
                       kind=asset.kind,name=asset.name+("／"+asset.look_name if asset.look_name else ""),
                       reason=asset.evidence,pending_evidence=True)
        if sample is None and key in beat_times:
            sample=shot_starts[0]+int(beat_times[key]*media.FPS)
        if sample is not None:
            index=start+bisect_right(shot_starts,sample)-1
            candidate.update(index=index,sample=sample)
            unlinked_frames.append((ep["id"],index,sample))
        candidates.append(candidate)
    vi.prepare_frames(run,folder,sorted(set(batch+unlinked_frames)))
    bindings=vi.apply_scan(run["agent"],run["id"],batch,vi.Scan(frames=frames),f"video/{batch_id}",False,
                           allow_full_frame=True)
    run["agent"].setdefault("video_candidates",[]).extend(candidates)
    if result.story_background is not None and not scope:
        ep.setdefault("story_segments",{})[str(start)]=result.story_background.model_dump(exclude_none=True)
    if scope:
        return {key:bindings[local_token(a.identity),local_token(a.look)] for key,a in definitions.items()
                if (local_token(a.identity),local_token(a.look)) in bindings}


def video_span(ep,start,limit):
    clips=ep["clips"]
    end=min(len(clips),start+limit)
    first=clips[start]["start"]
    while end>start+1 and clips[end-1]["start"]+clips[end-1]["frames"]-first>media.FPS*240:
        end-=1
    duration=(clips[end-1]["start"]+clips[end-1]["frames"]-first)/media.FPS
    return end,first,duration


@contextmanager
def video_input(folder,ep,start,end,first,duration):
    source=folder/ep["id"]/"source.mp4"
    if start==0 and end==len(ep["clips"]):
        yield source
        return
    with TemporaryDirectory(dir=folder) as tmp:
        video=Path(tmp)/"segment.mp4"
        media.ffmpeg(["-ss",str(first/media.FPS),"-i",str(source),"-t",str(duration),
                      "-map","0:V:0","-map","0:a:0?","-c:v","libx264","-preset","veryfast","-crf","18",
                      "-c:a","aac","-b:a","192k"],video)
        yield video


def video_pass(manager,run,folder,config,ask,stop=None):
    agent=run["agent"]
    for ep in run["episodes"]:
        clips=ep["clips"]
        while (start:=ep.get("scanned_shots",0))<len(clips):
            if stop and stop.is_set():
                return
            count=ep.get("video_batch_size",len(clips))
            end,first,duration=video_span(ep,start,count)
            catalog={a["candidate"]:a for a in agent["assets"]}
            (folder/"inventory").mkdir(exist_ok=True)
            if agent.get("inventory_strategy")=="independent":
                catalog=vi.scoped_catalog(agent,ep["id"],[start])
            known_character_appearance=any(
                start<=item["index"]<end and not item.get("uncertain")
                and catalog.get(item["identity"],{}).get("kind")=="characters"
                for item in agent.get("appearances",[]) if item["episode"]==ep["id"]
            )
            with video_input(folder,ep,start,end,first,duration) as video:
                try:
                    result=ask(config,PROMPT,{"episode":ep["position"],"market":run["country"],"language":run["locale"],
                        "brief":agent["brief"],"art_direction":run["art_direction"],
                        "catalog":[{k:a.get(k) for k in ("candidate","kind","parent","name")} for a in catalog.values()],
                        "duration_seconds":duration,"known_character_appearance":known_character_appearance},
                        [("待解析分集视频",video)],EpisodeScan)
                except ModelFailure as exc:
                    exc.diagnostic["location"]=f"第 {ep['position']} 集，{first/media.FPS:.2f}–{first/media.FPS+duration:.2f} 秒"
                    if (exc.diagnostic.get("detail")=="达到输出长度限制" and end-start>1
                            and ep.get("video_retries",0)<agent.get("max_attempts",3)):
                        ep.update(video_batch_size=max(1,(end-start)//2),video_retries=ep.get("video_retries",0)+1)
                        manager.save(run)
                        continue
                    raise
            apply_episode(run,ep,start,end,result,folder)
            ep["scanned_shots"]=end
            ep.pop("video_retries",None)
            manager.save(run)


def independent_inventory(manager,run,folder,config,ask):
    agent=run["agent"]
    if agent.get("inventory_stage")=="complete":
        return
    if agent.get("inventory_strategy")!="independent":
        agent.update(inventory_strategy="independent",inventory_stage="episodes",processed=0,
                     first_count=0,sample_count=0)
        manager.save(run)

    if agent["inventory_stage"]=="episodes":
        stop=Event()
        write_lock=Lock()

        def process(ep):
            if stop.is_set() or ep.get("scan_complete"):
                return
            local_ep=deepcopy(ep)
            local_agent=deepcopy(ep.get("scan_inventory",{}))
            if not local_agent:
                local_agent=dict(assets=[],processed=0,brief=agent["brief"],
                                 inventory_strategy="independent",max_attempts=agent.get("max_attempts",3))
            local_agent["max_attempts"]=agent.get("max_attempts",3)
            empty_legacy=bool(local_ep.get("scanned_shots") and not local_ep.get("video_checkpoint_schema")
                              and not local_agent["assets"] and not local_agent["processed"])
            if empty_legacy:
                for field in ("scanned_shots","video_recheck_shots","video_batch_size","video_retries"):
                    local_ep.pop(field,None)
                local_agent.pop("verification_frames",None)
            local_ep["video_checkpoint_schema"]=2
            local_run=dict(run,agent=local_agent,episodes=[local_ep])

            def checkpoint(_):
                with write_lock:
                    ep["scan_inventory"]=deepcopy(local_agent)
                    for key in ("scanned_shots","video_batch_size","video_retries","video_recheck_shots","video_checkpoint_schema","scan_complete","story_segments"):
                        if key in local_ep:
                            ep[key]=deepcopy(local_ep[key])
                        else:
                            ep.pop(key,None)
                    manager.save(run)

            local_manager=SimpleNamespace(save=checkpoint)
            try:
                if empty_legacy:
                    checkpoint(local_run)
                video_pass(local_manager,local_run,folder,config,ask,stop=stop)
                if local_ep.get("scanned_shots",0)<len(local_ep["clips"]):
                    return
                local_agent.pop("verification_frames",None)
                local_ep["scan_complete"]=True
                checkpoint(local_run)
            except Exception:
                stop.set()
                raise

        with ThreadPoolExecutor(max_workers=EPISODE_CONCURRENCY) as pool:
            futures=[pool.submit(copy_context().run,process,ep) for ep in run["episodes"]]
            for future in as_completed(futures):
                future.result()

        inventories=[ep["scan_inventory"] for ep in run["episodes"]]
        for key in ("assets","appearances","issues","staging"):
            agent[key]=deepcopy([item for local in inventories for item in local.get(key,[])])
        agent["video_candidates"]=[item for local in inventories for item in local.get("video_candidates",[])]
        agent.update(processed=sum(a["processed"] for a in inventories),
                     sample_count=sum(a.get("sample_count",0) for a in inventories),inventory_stage="merging")
        manager.save(run)

    from . import asset_merge
    asset_merge.reconcile(manager,run,folder,config,ask)
    agent["inventory_stage"]="complete"
    manager.save(run)
