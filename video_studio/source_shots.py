"""Read the original edit shot by shot, before localized prompts are assembled."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from pydantic import Field, ValidationInfo, field_validator, model_validator

from .dialogue_timing import output_time
from .domain import StrictModel
from .inventory_fields import InventoryFields
from .llm_usage import check_run_active
from .model_errors import ModelFailure
from .render_media import FPS
from .render_services import ServiceFailure


SAMPLE_INTERVAL_SECONDS = .65
MAX_SHOT_SAMPLES = 16
MAX_BATCH_SAMPLES = 80
MAX_BATCH_SHOTS = 8


class VisualReading(InventoryFields):
    opening: str = ""
    change: str = ""
    closing: str = ""
    camera: str = ""
    story: str = ""
    visible_assets: list[int] | None = None

    @field_validator("visible_assets",mode="before")
    @classmethod
    def ignore_unusable_asset_numbers(cls,value):
        if isinstance(value,list) and all(type(n) is int or isinstance(n,str) and n.isascii() and n.isdecimal()
                                          for n in value):
            return value
        return None


class ShotSection(VisualReading):
    first_sample: int = Field(ge=1)
    continuation: str = ""
    hard_cut: bool = False


class ShotReading(VisualReading):
    shot: int = Field(ge=1)
    sections: list[ShotSection] | None = None


class SourceShots(StrictModel):
    shots: list[ShotReading]

    @model_validator(mode="after")
    def cover_shots(self,info:ValidationInfo):
        if info.context:
            expected=[s["shot"] for s in info.context["shot_list"]]
            if sorted(s.shot for s in self.shots)!=sorted(expected):
                raise ValueError("每个所给镜号必须恰好返回一次")
        return self


INSTRUCTIONS="""按给定镜号为影视转绘记录原片。每张图是一镜的采样网格，先从左到右再从上到下阅读。
每个有效格都有编号和原片秒数，空白格忽略。同一个人在不同格出现表示不同时间。
逐镜用精简中文写出 opening 开始姿态、change 可见动作或反应及顺序、
closing 结束时人物和道具状态。指出谁对谁做什么、走位方向、视线、接触与交接结果。
只记录采样格直接支持的动作和状态。若只看到起点和终点，只写这两个状态，不推断中间的动作、路径或原因。
看不清、被遮挡或原片切掉的动作直接留空。不得根据常识、资产名称、相邻镜头或剧情背景补写事件、动作、反应和结果。story 留空。
camera 写实际景别、角度、主体在画面的位置及可见的摄影机运动，分清机位变化和人物移动。
给定镜号之间是实际画面切点。切到另一机位要描述新机位的初始画面，不能把相邻镜头合写成摇镜或移镜。
hard_cuts 是该镜头记录内已知的原片硬切时间，按切点分清前后机位和动作。
如果这组采样里还有不同机位、人物进入退出或重要道具交接完成，在 sections 按可见变化拆成连续观察段；普通单镜头可留空。
同一采样网格里，前一批人物退场后换另一批人物，或画面经遮挡、叠化后换到别的人物时，必须拆段，即使地点相同、未提供硬切秒点。禁止把前后两段的演员汇总为同一画面。
每段的 first_sample 是从 1 开始的网格编号。首段从格 1 开始，后续段按顺序递增，不能同格重复。hard_cut 只标该段开头切到了新机位。
每段分别记录本段实际拍到的 opening、change、closing、camera 和 visible_assets。continuation 只写从该段中途接入时仍可见的状态，省略已完成的动作。
同镜有多个人时，逐人写清画面左中右、前后关系和坐站姿态，保持角色与位置一一对应。不同姿态分开写，避免用全员站立之类的概括。
把剧情所需的信息直接写进实际可见的动作和反应。看不到运镜则只写构图，静止或空镜如实记录。
分镜是对画面的观察，不能把上下文台词当作已经发生的画面，也不要虚构动机、对白或镜头。只描述说话时可见的视线或表情，不复述或概括嘴里说的内容，台词由独立的对白轨安排。
镜头描述省略画面外叠加的字幕、标题、片尾提示、水印和其他图层文字。保留剧情需要的实物文字及其载体，例如信件、招牌和手机屏幕。
possible_assets 是候选资产，并非出场名单。visible_assets 只返回本镜采样中确实入画的候选编号，
画外对白、前后镜出现、或当集其他时段出现都不算。人物选实际穿戴的具体造型，能区分时只选对应造型；空镜可返回空数组。
侧身、背身或面部遮挡时，可以结合该人已确认的剧情身份、可见服装、位置和连续动作绑定现场人物。只听到名字或声音时，不添加未入画的人物。
无法可靠判断候选和画面对应关系时返回 null。已有候选名可用于称呼角色。动作描述保留穿脱、拿取等情节动作，
照片、证件或画像中的人物属于道具画面。把静态照片内容与现场人物的动作分开记录，visible_assets 只绑定实际入画的道具和现场人物。
照片特写写明相纸和可见边缘，照片中的人物只用静态姿态描述。道具拿起、搬动及放回时，原片清楚可见的承托面、握持方式、落点和松手顺序按实际画面记录。遮挡或出画时只记能确认的动作，不推测未见的接触细节。
交接物按已辨认的具体道具称呼，例如旧照片，勿把照片概括成纸张。写到手持或交接已辨认的道具时，同时把它列入本段 visible_assets。递物时若只看到手或袖口，说明身体和脸在画外，不把手部的主人列入现场人物绑定。
眼镜、耳饰、口罩和帽子等可摘戴配件单独观察。清楚看见时写明由谁佩戴、摘下或戴回，以及镜头开头和结尾的状态。
触摸耳侧、拨头发或调整耳饰只写可见动作。配件被遮住时，保持未确认状态，避免推断人物完成了摘戴。
服饰、发型、道具外观和场景的颜色、材质及款式由本地化定稿决定，无需写入动作描述。
不要描述演员的面部比例或复制其相貌，不需要款式设计建议。危险动作只写戏剧动作和画面结果，
无需操作步骤、器械机理或实施技巧。不要根据静帧推测不可见的画外事件。"""


def candidate_assets(clip,catalog):
    keys=clip.get("asset_ids",[])
    identities={catalog[key].get("parent") or key for key in keys if key in catalog}
    related=[key for key,asset in catalog.items() if asset.get("parent") in identities]
    parents={catalog[key]["parent"] for key in related}
    return [key for key in dict.fromkeys([*keys,*related]) if key in catalog and key not in parents]


def sample_offsets(clip):
    count=clip["frames"]
    if count<2:
        return list(range(count))
    last=count-1
    desired=1+math.ceil(last/(FPS*SAMPLE_INTERVAL_SECONDS))
    size=min(count,MAX_SHOT_SAMPLES,max(5,desired))
    offsets={round(last*i/(size-1)) for i in range(size)}
    cuts=sorted({frame-clip["start"] for frame in clip.get("internal_cuts",[])
                 if clip["start"]<frame<clip["start"]+count})
    max_cuts=(MAX_SHOT_SAMPLES-2)//2
    if len(cuts)>max_cuts:
        cuts=[cuts[round(i*(len(cuts)-1)/(max_cuts-1))] for i in range(max_cuts)]
    required={0,last,*(neighbor for cut in cuts for neighbor in (cut-1,cut))}
    for offset in sorted(required-offsets):
        if len(offsets)==MAX_SHOT_SAMPLES:
            nearest=min(offsets-required,key=lambda existing:(abs(existing-offset),existing))
            offsets.remove(nearest)
        offsets.add(offset)
    return sorted(offsets)


def sample_grid(frames,seconds):
    height,width=frames[0].shape[:2]
    columns=math.ceil(math.sqrt(len(frames)))
    rows=math.ceil(len(frames)/columns)
    label_height=23
    cell_width=max(124,width)
    cell_height=height+label_height
    grid=np.full((rows*cell_height,columns*cell_width,3),239,dtype=np.uint8)
    for n,(frame,time) in enumerate(zip(frames,seconds)):
        row,column=divmod(n,columns)
        x,y=column*cell_width,row*cell_height
        picture_left=x+(cell_width-width)//2
        grid[y+label_height:y+cell_height,picture_left:picture_left+width]=frame
        cv2.putText(grid,f"{n+1}  {time:.3f}s",(x+5,y+16),
                    cv2.FONT_HERSHEY_SIMPLEX,.44,(24,24,24),1,cv2.LINE_AA)
    return grid


def read_batch(config,ask,ep,indices,directory,catalog):
    rows=[]
    pictures=[]
    stream=cv2.VideoCapture(str(directory/ep["id"]/"source.mp4"))
    with TemporaryDirectory() as temp:
        try:
            for i in indices:
                clip=ep["clips"][i]
                start,count=clip["start"],clip["frames"]
                offsets=sample_offsets(clip)
                seconds=[round((start+offset)/FPS,3) for offset in offsets]
                frames=[]
                for offset in offsets:
                    stream.set(cv2.CAP_PROP_POS_FRAMES,start+offset)
                    ok,frame=stream.read()
                    if not ok:
                        raise ServiceFailure(f"第 {ep['position']} 集镜头 {i+1} 原片帧读取失败")
                    h,w=frame.shape[:2]
                    scale=min(1,420/max(w,h))
                    frames.append(cv2.resize(frame,(max(1,round(w*scale)),max(1,round(h*scale))),interpolation=cv2.INTER_AREA))
                file=Path(temp)/f"shot-{i+1}.jpg"
                if not cv2.imwrite(str(file),sample_grid(frames,seconds),[cv2.IMWRITE_JPEG_QUALITY,87]):
                    raise ServiceFailure("分镜采样图无法写入")
                pictures.append((f"镜头 {i+1}，{len(frames)} 帧，从左到右再从上到下",file))
                candidates=candidate_assets(clip,catalog)
                possible=[]
                for n,key in enumerate(candidates,1):
                    asset=catalog[key]
                    entry=dict(number=n,name=asset["name"],kind=asset["kind"])
                    role=catalog.get(asset.get("parent"),asset)
                    if role.get("story_identities"):
                        entry["story_identity"]=role["story_identities"]
                    possible.append(entry)
                rows.append(dict(shot=i+1,seconds=seconds,hard_cuts=[round(frame/FPS,3) for frame in clip.get("internal_cuts",[])],
                    possible_assets=possible))
        finally:
            stream.release()
        try:
            reading=ask(config,INSTRUCTIONS,dict(episode=ep["position"],shot_list=rows),pictures,SourceShots)
        except ModelFailure as exc:
            exc.diagnostic["location"]=f"第 {ep['position']} 集，镜头 {indices[0]+1}–{indices[-1]+1}"
            raise
        for shot in reading.shots:
            row,picture=next((row,picture) for row,picture in zip(rows,pictures) if row["shot"]==shot.shot)
            visible=set(shot.visible_assets or ())
            people=[asset for asset in row["possible_assets"] if asset["kind"]=="characters" and asset["number"] in visible]
            changes_view=row["hard_cuts"] or re.search(r"先后(?:采用|使用)|切换|切到|转场|切入|转到|不同机位",shot.camera)
            if len(people)<2 or not changes_view or len(shot.sections or ())>1:
                continue
            check_run_active()
            try:
                retry=ask(config,INSTRUCTIONS+"\n这次只核查这一个镜头的采样。输出机位或画内人物变化前后的独立 sections，逐段写各自实际可见人物和道具。",
                          dict(episode=ep["position"],shot_list=[row]),[picture],SourceShots).shots[0]
            except ModelFailure:
                continue
            if len(retry.sections or ())>1 and all(section.visible_assets is not None for section in retry.sections):
                shot.sections=retry.sections
        return reading


def needs_reading(clip):
    reading=clip.get("source_reading")
    if not reading:return True
    # Earlier readings sometimes transcribed a prop mechanism instead of dramatic action.
    return not clip.get("performance_reading") and any(term in value for value in reading.values()
        for term in ("击锤","待击上膛","装填弹药"))


def prepare(manager,run,directory,config,ask):
    catalog={a["candidate"]:a for a in run["agent"]["assets"]}
    batches=[]
    for ep in run["episodes"]:
        batch=[]
        sample_count=0
        for index,clip in enumerate(ep["clips"]):
            if not needs_reading(clip):
                continue
            count=len(sample_offsets(clip))
            if batch and (len(batch)>=MAX_BATCH_SHOTS or sample_count+count>MAX_BATCH_SAMPLES):
                batches.append((ep,batch))
                batch=[]
                sample_count=0
            batch.append(index)
            sample_count+=count
        if batch:
            batches.append((ep,batch))
    queue=iter(batches)
    active={}
    with ThreadPoolExecutor(max_workers=3) as pool:
        while True:
            while len(active)<3:
                entry=next(queue,None)
                if entry is None:
                    break
                check_run_active()
                ep,indices=entry
                future=pool.submit(copy_context().run,read_batch,config,ask,ep,indices,directory,catalog)
                active[future]=ep
            if not active:
                return
            finished,_=wait(active,return_when=FIRST_COMPLETED)
            for future in finished:
                ep=active.pop(future)
                readings=future.result()
                for shot in readings.shots:
                    clip=ep["clips"][shot.shot-1]
                    clip["performance_reading"]=True
                    candidates=candidate_assets(clip,catalog)
                    reading=shot.model_dump(exclude={"shot","visible_assets","sections"})
                    offsets=sample_offsets(clip)
                    positions=[section.first_sample for section in shot.sections or []]
                    if len(positions)>1 and positions==sorted(set(positions)) and positions[0]==1 and positions[-1]<=len(offsets):
                        sections=[]
                        for section in shot.sections:
                            data=section.model_dump(exclude={"first_sample","visible_assets"})
                            data["start"]=clip["start"]+offsets[section.first_sample-1]
                            if section.visible_assets is not None and all(1<=n<=len(candidates) for n in section.visible_assets):
                                data["asset_ids"]=list(dict.fromkeys(candidates[n-1] for n in section.visible_assets))
                            sections.append(data)
                        reading["sections"]=sections
                    clip["source_reading"]=reading
                    if shot.visible_assets is not None and all(1<=n<=len(candidates) for n in shot.visible_assets):
                        clip["confirmed_asset_ids"]=list(dict.fromkeys(candidates[n-1] for n in shot.visible_assets))
                manager.save(run)


def section_ranges(clip,start=None,stop=None):
    sections=(clip.get("source_reading") or {}).get("sections") or []
    end=clip["start"]+clip["frames"]
    start=clip["start"] if start is None else start
    stop=end if stop is None else stop
    ranges=zip(sections,[section["start"] for section in sections[1:]]+[end])
    return [(section,until) for section,until in ranges if section["start"]<stop and until>start]


_ON_CAMERA = (r"(?=的?(?:面部|侧脸|正脸|上半身|全身)|正对镜头|背对镜头|侧对镜头|"
              r"(?:(?:仍|正|继续)?(?:站|坐|端坐|蹲|位于|入画|低头|抬头|转身|走近|停步|推门|开口|嘴唇|眼泪|满脸|面露))|"
              r"在(?:他|她)?(?:的)?(?:左|右|前|后|中央|中心|画面))")
_UNSEEN_SUBJECT = re.compile(r"(?:画外(?:的)?|看向|望向|面向|望着|想起|提到|谈到|听见)$")


def reconcile_cast(episode,readings,keys,images):
    """Repair a cast list when the existing source reading explicitly shows a known role."""
    from .video_prompt import asset_aliases

    observed={key for clip in episode["clips"] for key in clip.get("asset_ids",[])
              if images.get(key,{}).get("kind")=="characters"}
    if not observed or not readings:
        return keys
    roles={key:images[key].get("parent") or key for key in observed}
    names={}
    for key,role in roles.items():
        for name in asset_aliases(images,images,key):
            names.setdefault(name,set()).add(role)
    names={name:next(iter(identities)) for name,identities in names.items() if len(identities)==1}
    if not names:
        return keys
    pattern=re.compile("(?:"+"|".join(re.escape(n) for n in sorted(names,key=lambda n:(-len(n),n)))+")"+_ON_CAMERA)
    matched=[]
    for reading in readings:
        text="。".join(reading.get(phase,"") for phase in ("camera","opening","change","closing","continuation"))
        matched.extend(names[match[0]] for match in pattern.finditer(text)
                       if not _UNSEEN_SUBJECT.search(text[max(0,match.start()-4):match.start()]))
    resolved=[]
    for role in dict.fromkeys(matched):
        if any((images.get(key,{}).get("parent") or key)==role for key in keys):
            continue
        looks=[key for key,identity in roles.items() if identity==role and key!=role]
        if len(looks)==1:
            resolved.append(looks[0])
        elif not looks and role in observed:
            resolved.append(role)
    if not resolved:
        return keys
    if len(readings)==1 and len(set(matched))==1 and re.search(r"面部|脸",readings[0].get("camera","")) and "特写" in readings[0].get("camera",""):
        keys=[key for key in keys if images.get(key,{}).get("kind")!="characters"]
    return [*keys,*resolved]


def timeline(ep,job):
    rows=[]
    start=job["start"]
    stop=start+job["frames"]
    points=job.get("time_map")
    seconds_per_frame=1/FPS if job.get("real_time") and not job.get("full_timing") else job["duration"]/job["frames"]
    def seconds(frame):
        return output_time(points,frame/FPS) if points else (frame-start)*seconds_per_frame
    for i in job["shots"]:
        clip=ep["clips"][i]
        reading=clip.get("source_reading")
        if not reading:
            continue
        first=clip["start"]
        last=first+clip["frames"]
        left,right=max(start,first),min(stop,last)
        if sections:=section_ranges(clip,left,right):
            for section,section_end in sections:
                begin=section["start"]
                a,b=max(left,begin),min(right,section_end)
                if a>=b:
                    continue
                row=dict(shot=i+1,source_seconds=[round(p/FPS,3) for p in (a,b)],
                         segment_seconds=[round(seconds(p),3) for p in (a,b)],camera=section["camera"],
                         story_context=section.get("story",""),visual_section=True,
                         hard_cut=bool(section.get("hard_cut") and a==begin and a>left))
                if "asset_ids" in section:
                    row["section_assets"]=section["asset_ids"]
                if a==begin:
                    row["opening"]=section["opening"]
                elif section.get("continuation"):
                    row["opening"]=section["continuation"]
                if a<=(begin+section_end-1)/2<b and section.get("change"):
                    row["change"]=section["change"]
                if b==section_end and section.get("closing"):
                    row["closing"]=section["closing"]
                rows.append(row)
            continue
        cuts=clip.get("internal_cuts",[])
        camera=reading.get("after_cut_camera",reading.get("camera","")) if cuts and left>=cuts[-1] else reading.get("camera","")
        row=dict(shot=i+1,source_seconds=[round(left/FPS,3),round(right/FPS,3)],
                 segment_seconds=[round(seconds(p),3) for p in (left,right)],
                 camera=camera,story_context=reading.get("story",""))
        internal_cuts=[round(seconds(p),3) for p in cuts if left<p<right]
        if internal_cuts:
            row["internal_cuts"]=internal_cuts
        # A long source shot can straddle jobs. Its opening and ending happen only once.
        if left==first and reading.get("opening"):row["opening"]=reading["opening"]
        if left<=(first+last-1)/2<right and reading.get("change"):row["change"]=reading["change"]
        if right==last and reading.get("closing"):row["closing"]=reading["closing"]
        if first<left or right<last:row["continuation"]=True
        rows.append(row)
    return rows
