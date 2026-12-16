"""Chronological, model-backed series inventory. Identity and look are separate records."""
from collections.abc import Callable
import math
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, PrivateAttr, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError
from .brand_design import SCAN_RULE
from .currency import SourceMoney, SOURCE_MONEY_INSTRUCTIONS, combine_source_money
from .cast_appearance import ScreenAppearance, SOURCE_GUIDE, combine_appearance
from . import story_context
from .domain import StrictModel
from .inventory_fields import InventoryFields
from .photo_props import GUIDE as PHOTO_GUIDE
from . import render_media as media
from .render_services import ServiceFailure
from .model_errors import ModelFailure

BATCH_SIZE=8


class StoryIdentity(InventoryFields):
    name: str = Field(min_length=1,max_length=54)
    evidence: str = Field(min_length=1,max_length=160)


class AssetDescription(InventoryFields):
    kind: Literal["characters","settings","props"]
    identity: str = Field(min_length=1,max_length=72)
    name: str = Field(min_length=1,max_length=54)
    look: str = Field(default="",max_length=72)
    look_name: str = Field(default="",max_length=48)
    design: str = Field(min_length=1,max_length=145)
    identity_design: str = Field(default="",max_length=160)
    appearance: ScreenAppearance | None = None
    story_identity: StoryIdentity | None = None
    voice_direction: str = Field(default="",max_length=100)
    evidence: str = Field(min_length=1,max_length=160)
    uncertain: bool
    story_brands: list[str] = Field(default_factory=list, max_length=12)
    source_money: list[SourceMoney] = Field(default_factory=list, max_length=15)


def valid_box(box):
    if box is None or len(box)!=4:
        return False
    x,y,w,h=box
    return 0<=x<1 and 0<=y<1 and w>0 and h>0 and x+w<=1.001 and y+h<=1.001


class EvidenceBox(StrictModel):
    left: float = Field(ge=0,lt=1)
    top: float = Field(ge=0,lt=1)
    right: float = Field(gt=0,le=1)
    bottom: float = Field(gt=0,le=1)

    def rect(self):
        return [self.left,self.top,round(self.right-self.left,12),round(self.bottom-self.top,12)]


def parse_evidence_box(value):
    # Older responses and internal video observations supply normalized XYWH.
    if isinstance(value,list) and len(value)==4 and all(type(n) in (int,float) for n in value):
        if not valid_box(value):
            return None
        x,y,w,h=value
        value=dict(left=x,top=y,right=min(1,x+w),bottom=min(1,y+h))
    if value is None:
        return None
    try:
        box=EvidenceBox.model_validate(value)
    except ValidationError:
        return None
    return box if valid_box(box.rect()) else None


BOX_INSTRUCTIONS = """For box, use an object with left, top, right and bottom as fractions of image width
or height from 0 to 1. For example {"left":0.2,"top":0.3,"right":0.6,"bottom":0.9} covers a rectangle
starting one fifth from the left. Require left < right and top < bottom. For a full-frame set the
corners are 0, 0, 1, 1. If the asset cannot be localized reliably, set box to null."""


class Observation(AssetDescription):
    _reference_anchor = PrivateAttr(default=False)
    box: EvidenceBox | None = None

    @field_validator("box",mode="before")
    @classmethod
    def normalize_box(cls,value):
        return parse_evidence_box(value)

    @model_validator(mode="after")
    def validate_look(self):
        if self.kind=="characters" and (not self.look.strip() or not self.look_name.strip()):
            raise PydanticCustomError("missing_character_look","角色缺少造型编号或名称")
        return self


class FrameScan(InventoryFields):
    story_background: story_context.StoryBackground | None = None
    frame: int = Field(ge=0)
    staging: str = Field(default="",max_length=240)
    observations: list[Observation]
    unresolved: str = Field(max_length=180)

    @field_validator("staging",mode="before")
    @classmethod
    def normalize_staging(cls,value):
        if isinstance(value,dict):
            value=list(value.values())
        if isinstance(value,list):
            value="；".join(text.strip() for text in value if isinstance(text,str) and text.strip())
        return value.strip()[:240] if isinstance(value,str) else ""


class Scan(InventoryFields):
    frames: list[FrameScan]


def schedule(run, *, verify=False):
    frames=[]
    for ep in run["episodes"]:
        for index,clip in enumerate(ep["clips"]):
            a,b=clip["start"],clip["start"]+clip["frames"]-1
            positions=({a,b,(a+b)//2,*range(a,b+1,media.FPS)} if not verify else
                       (set(range(a+media.FPS//2,b+1,media.FPS)) or {(a+b)//2}))
            frames.extend((ep["id"],index,frame) for frame in sorted(positions))
    return frames


def frame_path(folder,ep,frame):
    return folder/"inventory"/f"{ep}-{frame}.jpg"


def prepare_frames(run,folder,samples):
    import subprocess
    from tempfile import TemporaryDirectory
    from collections import defaultdict
    episodes=defaultdict(list)
    for ep,_,f in samples:
        if not frame_path(folder,ep,f).exists():
            episodes[ep].append(f)
    (folder/"inventory").mkdir(exist_ok=True)
    for ep,frames in episodes.items():
        for offset in range(0,len(frames),800):
            selected=frames[offset:offset+800]
            filt="select='"+"+".join(f"eq(n,{f})" for f in selected)+"',scale='min(800,iw)':-2"
            with TemporaryDirectory(dir=folder/"inventory") as tmp:
                subprocess.run(["ffmpeg","-nostdin","-v","error","-i",str(folder/ep/"source.mp4"),
                    "-vf",filt,"-fps_mode","vfr","-q:v","3",str(Path(tmp)/"%06d.jpg")],
                    check=True,capture_output=True,timeout=600)
                for i,f in enumerate(selected,1):
                    source=Path(tmp)/f"{i:06d}.jpg"
                    if not source.exists():
                        raise ServiceFailure("抽帧未覆盖计划位置，已停止分析")
                    source.replace(frame_path(folder,ep,f))


CASTING_OBSERVATIONS = (
    "For characters use identity_design for evidence-supported life stage, role or occupation and "
    "family generation when established by the scene. Keep exact age and seniority unspecified unless stated. "
    "Use faces only to track recurring appearances. Omit source facial features, measurements and likeness "
    "from character names, design briefs, look descriptions and evidence. "
    "In each look design capture visible hair length, texture, fringe, part, and whether it is loose, tied or braided. "
    "In evidence cite what supports the role or relationship. Distinguish a scene hairstyle or age change from the base identity."
)+" "+SOURCE_GUIDE


SET_PROP_EVIDENCE = (
    "The design text for sets and props must stand on its own without the source frame. For a set, record "
    "its function, entrances and paths used by the actors, important landmarks and time of day where visible. "
    "For a prop, record its function, physical format and exact readable story clues. Identify which colors, "
    "marks or shapes carry a plot meaning so other art and styling can be redesigned for the target market."
    " When a garment or accessory from a character's look is featured in its own shot or insert, catalogue it "
    "also as a standalone prop. This includes a close-up of a worn accessory or a shot focused on an item "
    "being removed, folded, picked up, carried, handed over or put back on. Keep the item in the look design "
    "when worn. Give the standalone prop its own identity ID, name, visible evidence and description of its "
    "color, material and distinctive details. Record the prop in the frames or beats where it is featured, "
    "including when the wearer is off-screen. Reuse its prop ID when the same item reappears. "
    "For example, register a military-green jacket as a prop when it is shown folded on a chair and picked up "
    "later, while keeping it in the character's jacket look. Ordinary clothing visible only as part of a look "
    "stays in that look."
)


INSTRUCTIONS="""You catalogue ALL story-relevant visible characters, locations and props in every supplied numbered
source frame. In staging describe camera framing/angle, blocking, visible actions, expressions and movement in Chinese, including visual changes from adjacent frames. Describe what can actually be seen in Chinese. Identify a recurring character by face and continuity
even after clothing changes. Track identity and costume/look separately. Hair, uniform, age phase and accessories
that materially change a look require a distinct look record; camera angle or lighting alone do not. Reuse the
same look on recurrence. A base character description records the narrative role and life stage; a look design describes the clothing
and styling for the target market. For each character provide identity_design with supported age range and story role separate from clothing and voice_direction with a short original voice direction for the localized performance. Set those fields empty for sets/props. Do not impersonate a real voice. Preserve clues, inscriptions, conditions and plot functions of recurring props.
For existing identity and look send their catalogue IDs. Introduce new identities or looks using short 'new:' keys,
reusing them within this batch. 'look' and 'look_name' are empty for props and settings. Character boxes
must include the visible costume and face. Return staging as a single short string. Record uncertain
identity, occlusion, indistinct clothing, unreadable clues and ambiguous ownership as uncertain or unresolved.
Do not identify people by real-world names. Never invent continuity from an unseen frame. Return each numbered frame exactly once."""+"\n"+BOX_INSTRUCTIONS+"\n"+SOURCE_MONEY_INSTRUCTIONS+"\n"+SCAN_RULE+"\n"+CASTING_OBSERVATIONS+"\n"+PHOTO_GUIDE+"\n"+SET_PROP_EVIDENCE


VERIFY_INSTRUCTIONS = """This is an independent omission check across all episodes. Examine each frame before
comparing with the previous catalogue. Look for brief appearances, people in the background, new wardrobe,
objects passing between people, location changes and evidence missed on the first scan. Report all visible
assets including newly discovered ones. An existing catalogue entry alone is never proof that it is visible."""


def batch_location(run,batch,start,verifying):
    positions={ep["id"]:ep["position"] for ep in run["episodes"]}
    first,_,first_frame=batch[0]
    last,_,last_frame=batch[-1]
    phase="补漏复查" if verifying else "首轮解析"
    return (f"{phase}，采样 {start+1}–{start+len(batch)}，"
            f"第 {positions[first]} 集 {first_frame/media.FPS:.2f} 秒至"
            f"第 {positions[last]} 集 {last_frame/media.FPS:.2f} 秒")


def catalog_refs(folder,catalog,sheet_prefix="catalog"):
    # Names, descriptions and ownership persist for every record. Reference photos are
    # sent in contact sheets so a returning role can be matched across batch boundaries.
    from . import storyboard
    from .director import source_crop
    refs=[]
    records=list(catalog.values())
    for k in range(0,len(records),9):
        group=records[k:k+9]
        picture=storyboard.ref_sheet([source_crop(folder,a) for a in group],
                                     folder/"inventory"/f"{sheet_prefix}-{k}.jpg")
        refs.append(("定稿候选按从左到右、从上到下排列 "+", ".join(a["candidate"] for a in group),picture))
    return refs


def apply_scan(agent,run_id,batch,result,start,verifying,*,allow_full_frame=False):
    catalog={a["candidate"]:a for a in agent["assets"]}
    # Stage a whole batch before committing any new evidence.
    staging=[]
    new=dict(catalog)
    aliases=agent.get("asset_aliases",{})
    additions=[]
    issues=[]
    bindings={}
    for result_frame in sorted(result.frames,key=lambda r:r.frame):
        ep,index,f=batch[result_frame.frame]
        if result_frame.staging:
            staging.append(dict(episode=ep,index=index,sample=f,note=result_frame.staging))
        def resolve(token,kind,name,obs,box,parent=None):
            if token.startswith("new:"):
                key=str(uuid5(UUID(run_id),f"{start}/{kind}/{parent}/{token}"))
            else:
                key=token
            while key in aliases:
                key=aliases[key]["target"]
            if key not in new:
                if not token.startswith("new:"):
                    raise ServiceFailure("模型引用未登记的资产编号，请继续重试本批")
                design=obs.design if kind!="characters" or parent else (obs.identity_design or
                    "Create an original localized performer consistent with the character's age and role.")
                new[key]=dict(candidate=key,kind=kind,name=name,direction=design,reason=obs.evidence,
                    episode=ep,index=index,sample=f,rect=box,parent=parent,
                    voice_direction=obs.voice_direction if kind=="characters" and not parent else "")
                if obs.box is None:
                    new[key]["reference_kind"]="frame"
                if obs._reference_anchor:
                    new[key]["reference_anchor"]=True
            if new[key]["kind"]!=kind or new[key].get("parent")!=parent:
                raise ServiceFailure("造型引用了不同角色的身份，已停止本批")
            if kind=="characters" and not parent:
                observed=obs.appearance.model_dump() if obs.appearance and not obs.uncertain else {}
                new[key]=dict(new[key],appearance=combine_appearance(new[key].get("appearance"),observed))
                proof=obs.story_identity
                if proof and proof.name.strip() and proof.evidence.strip():
                    new[key]["story_identities"]={**new[key].get("story_identities",{}),proof.name.strip():proof.evidence.strip()}
            if obs.story_brands:
                new[key]=dict(new[key],story_brands=list(dict.fromkeys([*new[key].get("story_brands",[]),*obs.story_brands])))
            if kind in {"props","settings"} and obs.source_money:
                new[key]=dict(new[key],source_money=combine_source_money(new[key].get("source_money",[]),
                    [row.model_dump(mode="json") for row in obs.source_money]))
            current=new[key]
            if (not current.get("manual_reference") and current.get("reference_kind")=="frame"
                    and (obs.box is not None or obs._reference_anchor and not current.get("reference_anchor"))):
                new[key]=dict(current,episode=ep,index=index,sample=f,rect=box,
                              reference_kind="crop" if obs.box else "frame",reference_anchor=obs._reference_anchor)
            return key
        if result_frame.unresolved or not result_frame.observations:
            issues.append(dict(episode=ep,index=index,sample=f,reason=result_frame.unresolved or "此帧未识别到资产"))
        for o in result_frame.observations:
            if o.box is None and not allow_full_frame:
                # Preserve the detected asset as a case. Do not use ungrounded geometry as a design reference.
                name=o.name+("／"+o.look_name if o.look_name else "")
                issues.append(dict(episode=ep,index=index,sample=f,type="missing_box",asset_name=name,asset_kind=o.kind,
                                   reason=f"「{name}」缺少可靠的截图位置。{o.evidence}",
                                   detected=o.model_dump(exclude={"box"}),scan_batch=start))
                continue
            box=o.box.rect() if o.box else [0,0,1,1]
            identity=resolve(o.identity,o.kind,o.name,o,box)
            look=None
            if o.kind=="characters":
                look=resolve(o.look,o.kind,new[identity]["name"]+"／"+o.look_name,o,box,identity)
            bindings[o.identity,o.look]=(identity,look)
            additions.append(dict(episode=ep,index=index,sample=f,identity=identity,look=look,
                                  box=box,reason=o.evidence,uncertain=o.uncertain))
            if o.uncertain:
                issues.append(dict(episode=ep,index=index,sample=f,reason=o.evidence,identity=identity,look=look,box=box))
    agent["assets"]=list(new.values())
    history=agent.setdefault("appearances",[])
    problems=agent.setdefault("issues",[])
    def appearance_key(o):
        return (o["episode"],o["sample"],o.get("identity"),o.get("look"))
    if verifying:
        prior={appearance_key(o) for o in history}
        known_looks={}
        for item in history:
            if item.get("look"):
                known_looks.setdefault((item["episode"],item["sample"],item["identity"]),set()).add(item["look"])
        for item in additions:
            known=known_looks.get((item["episode"],item["sample"],item["identity"]),set())
            if known and item.get("look") and item["look"] not in known:
                issues.append(dict(item,reason="两轮解析对同一画面的造型判断不同，请核对原片。",conflicts=sorted(known)))
        additions=[o for o in additions if appearance_key(o) not in prior]
        def case_key(o):
            return (*appearance_key(o),o.get("type"),o.get("asset_name"),(o.get("detected") or {}).get("identity"))
        registered={case_key(o) for o in problems}
        issues=[o for o in issues if case_key(o) not in registered]
    agent.setdefault("staging",[]).extend(staging)
    history.extend(additions)
    problems.extend(issues)
    return bindings


def inventory(manager,run,folder,config,ask:Callable):
    agent=run["agent"]
    use_video=agent.get("scan_mode")=="video"
    if not agent["processed"] and not any(e.get("scanned_shots") for e in run["episodes"]) and config:
        use_video=config.inventory_mode=="video"
    agent["scan_mode"]="video" if use_video else "frames"
    if use_video:
        from .episode_scan import independent_inventory, video_pass
        if agent.get("inventory_strategy")=="independent" or not any(ep.get("scanned_shots") for ep in run["episodes"]):
            independent_inventory(manager,run,folder,config,ask)
            return
        # Preserve completed batches from older jobs whose IDs already span episodes.
        agent.pop("verification_frames",None)
        video_pass(manager,run,folder,config,ask)
    else:
        agent.pop("inventory_strategy",None)
        agent.pop("inventory_stage",None)
        first=schedule(run)
        scan_samples(manager,run,folder,config,ask,first+schedule(run,verify=True),len(first))


def scoped_catalog(agent,episode,indices,required=(),limit=18):
    assets={a["candidate"]:a for a in agent["assets"]}
    distance={}
    for obs in agent.get("appearances",[]):
        if obs["episode"]!=episode or obs.get("ignored"):
            continue
        offset=min(abs(obs["index"]-i) for i in indices)
        for key in (obs["look"],obs["identity"]):
            if key:
                distance[key]=min(offset,distance.get(key,offset))
    keys=dict.fromkeys(k for k in required if k in assets)
    for key in sorted(distance,key=distance.get):
        if len(keys)>=limit:
            break
        keys[key]=None
    for key in list(keys):
        if assets[key].get("parent"):
            keys[assets[key]["parent"]]=None
    return {key:assets[key] for key in keys if key in assets}


def scan_samples(manager,run,folder,config,ask,samples,first_count,sheet_prefix="catalog"):
    agent=run["agent"]
    agent.update(sample_count=len(samples),first_count=first_count)
    prepare_frames(run,folder,sorted(set(samples)))
    manager.save(run)
    while agent["processed"]<len(samples):
        start=agent["processed"]
        verifying=start>=first_count
        stop=len(samples) if verifying else first_count
        batch=samples[start:min(start+agent.get("scan_batch_size",BATCH_SIZE),stop)]
        catalog={a["candidate"]:a for a in agent["assets"]}
        if agent.get("inventory_strategy")=="independent":
            catalog=scoped_catalog(agent,batch[0][0],[index for _,index,_ in batch])
        refs=catalog_refs(folder,catalog,sheet_prefix)
        records=list(catalog.values())
        refs.extend((f"本批画面 {i}",frame_path(folder,ep,f)) for i,(ep,_,f) in enumerate(batch))
        instructions=INSTRUCTIONS+"\n"+VERIFY_INSTRUCTIONS if verifying else INSTRUCTIONS
        instructions+="\n"+story_context.GUIDE+" Attach new evidence to the supporting frame only."
        try:
            result=ask(config,instructions,{"market":run["country"],"language":run["locale"],
                "brief":agent["brief"],"art_direction":run["art_direction"],
                "scan_phase":"verification" if verifying else "initial",
                "catalog":[{k:a.get(k) for k in ("candidate","kind","name","parent","reason","voice_direction")} for a in records],
                "frames":[{"frame":i,"episode":ep,"shot":index+1,"seconds":f/media.FPS}
                          for i,(ep,index,f) in enumerate(batch)]},refs,Scan)
        except ModelFailure as exc:
            exc.diagnostic["location"]=batch_location(run,batch,start,verifying)
            retries=agent.get("batch_retries",0)
            if (exc.diagnostic.get("detail")=="达到输出长度限制" and len(batch)>1
                    and retries<agent.get("max_attempts",3)):
                agent.update(scan_batch_size=max(1,len(batch)//2),batch_retries=retries+1)
                manager.save(run)
                continue
            raise
        if sorted(r.frame for r in result.frames)!=list(range(len(batch))):
            raise ServiceFailure("模型返回的帧号不完整，已保留此前批次")
        apply_scan(agent,run["id"],batch,result,start,verifying)
        by_id={ep["id"]:ep for ep in run["episodes"]}
        for frame in result.frames:
            if frame.story_background is not None:
                eid,_,sample=batch[frame.frame]
                segment=by_id[eid].setdefault("story_segments",{}).setdefault(str(sample),{})
                segment.update(frame.story_background.model_dump(exclude_none=True))
        agent.pop("batch_retries",None)
        agent["processed"]+=len(batch)
        manager.save(run)


def appearance_index(agent):
    """Group verified and provisional sightings by asset and shot for the review UI."""
    by_asset={}
    for o in agent.get("appearances",[]):
        if o.get("ignored"):
            continue
        for asset in (o["identity"],o.get("look")):
            if asset:
                shots=by_asset.setdefault(asset,{})
                samples=shots.setdefault((o["episode"],o["index"]),set())
                samples.add(o["sample"])
    return {asset:[dict(episode=ep,index=index,first=min(samples),last=max(samples),count=len(samples))
                   for (ep,index),samples in sorted(shots.items())]
            for asset,shots in by_asset.items()}


def bind_looks(clip, observations):
    """Split conditioning when an already-seen character changes wardrobe in a shot."""
    by_time={}
    for obs in observations:
        by_time.setdefault(obs["sample"],[]).append(obs)
    starts=[clip["start"]]
    previous={}
    for frame,visible in sorted(by_time.items()):
        looks={o["identity"]:o["look"] for o in visible if o["look"]}
        if frame>starts[-1] and any(k in previous and previous[k]!=v for k,v in looks.items()):
            starts.append(frame)
        previous.update(looks)
    spans=[]
    for i,start in enumerate(starts):
        end=starts[i+1] if i+1<len(starts) else clip["start"]+clip["frames"]
        ids={o[k] for f,entries in by_time.items() if start<=f<end for o in entries
             for k in ("identity","look") if o[k]}
        spans.append({"start":start,"asset_ids":sorted(ids)})
    clip["look_spans"]=spans
    clip["asset_ids"]=sorted({key for span in spans for key in span["asset_ids"]})
