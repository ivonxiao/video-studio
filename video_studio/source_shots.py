"""Read the original edit shot by shot, before localized prompts are assembled."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal
from unicodedata import name as unicode_name

import cv2
import numpy as np
from pydantic import Field, field_validator

from .dialogue_timing import output_time
from .domain import Content, StrictModel
from .inventory_fields import InventoryFields
from .llm_usage import check_run_active
from .model_errors import ModelFailure
from .model_text import ModelTextError
from .render_media import FPS
from .render_services import ServiceFailure
from .video_prompt import _QUOTED, h3_subject_clause


SAMPLE_INTERVAL_SECONDS = .65
MAX_SHOT_SAMPLES = 16
MAX_DENSE_SHOT_SAMPLES = 32
MAX_BATCH_SAMPLES = 80
MAX_BATCH_SHOTS = 8
H3_CONTACT_SHEET_CELLS = 12
VISUAL_FIELDS = ("opening", "change", "closing", "camera", "continuation")
DESCRIPTION_FIELDS = (*VISUAL_FIELDS, "story")
CANDIDATE_REFERENCE = re.compile(r"<\s*Asset\s+([0-9]+)\s*>",re.I)
SOURCE_ASSET_REFERENCE = re.compile(r"<AssetID ([^<>]+)>")
TEXT_HEADING = re.compile(r"^\[?(shot|镜头|section|阶段)\s*([0-9]+)(?=$|[\s\]:：.])",re.I)
TEXT_FIELD = re.compile(r"^([^:：]{1,40})[:：]\s*(.*)$")
TEXT_ASSET = re.compile(r"^<?asset\s+([0-9]+)>?$",re.I)
TEXT_FIELDS = {field:field for field in DESCRIPTION_FIELDS}
TEXT_FIELDS.update({"visible assets":"visible_assets","transition":"transition_from_previous",
                    "transition from previous":"transition_from_previous","hard cut":"hard_cut"})
EMPTY_TEXT = {"","-","—","none","null","n/a","unknown","无","不确定"}


def english_description(text):
    prose=_QUOTED.sub("",SOURCE_ASSET_REFERENCE.sub("",text))
    return not any(char.isalpha() and not char.isascii() and "LATIN" not in unicode_name(char,"")
                   for char in prose)


class SubjectDefinition(StrictModel):
    asset: int = Field(ge=1)
    description: Content = Field(max_length=500)

    @field_validator("description")
    @classmethod
    def plain_description(cls,value):
        if re.search(r"[\r\n<>]",value):
            raise ValueError("Write one plain-text description without reference labels.")
        return value


class VisualReading(InventoryFields):
    opening: str = ""
    change: str = ""
    closing: str = ""
    camera: str = ""
    story: str = ""
    visible_assets: list[int] | None = None
    subject_definitions: list[SubjectDefinition] = Field(default_factory=list)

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
    transition_from_previous: Literal["cut", "continuous"] | None = None


class SourceShots(StrictModel):
    shots: list[ShotReading]

    @classmethod
    def parse_model_text(cls,text,context):
        expected={row["shot"]:row for row in context["shot_list"]}
        blocks={}
        shot=None
        fields=None
        field=None
        has_shot_heading=False
        for raw in text.splitlines():
            line=re.sub(r"^(?:#{1,6}\s+|[-*+]\s+|[0-9]+[.)]\s+)","",raw.strip())
            line=re.sub(r"^\*\*([^*]+)\*\*",r"\1",line)
            if not line or line.startswith(("~~~","\x60\x60\x60")):
                continue
            if heading:=TEXT_HEADING.match(line):
                kind,number=heading[1].lower(),int(heading[2])
                field=None
                fields=None
                if kind in {"shot","镜头"}:
                    has_shot_heading=True
                    shot=number if number in expected and number not in blocks else None
                    if shot is not None:
                        fields={}
                        blocks[shot]=(fields,{})
                        trailing=line[heading.end():].lstrip("] ：:.—-")
                        if trailing and not trailing.startswith(("(","（")):
                            field="change"
                            fields[field]=[trailing]
                elif shot is not None:
                    _,sections=blocks[shot]
                    if 1<=number<=len(expected[shot].get("seconds",[])) and number not in sections:
                        fields={}
                        sections[number]=fields
                continue
            if match:=TEXT_FIELD.match(line):
                label=match[1].casefold().replace("_"," ").strip()
                if asset:=TEXT_ASSET.fullmatch(label):
                    key=int(asset[1])
                else:
                    key=TEXT_FIELDS.get(label)
                if key is not None:
                    if fields is None and not has_shot_heading and not blocks and len(expected)==1:
                        shot=next(iter(expected))
                        fields={}
                        blocks[shot]=(fields,{})
                    if fields is not None:
                        field=key
                        fields.setdefault(field,[]).append(match[2])
                    continue
            if fields is not None:
                key=field if isinstance(field,int) or field in DESCRIPTION_FIELDS else "change"
                fields.setdefault(key,[]).append(line)

        english=context.get("description_language")=="English"
        readings=[]
        for number,row in expected.items():
            if number not in blocks:
                continue
            fields,sections=blocks[number]
            candidates={asset["number"] for asset in row.get("possible_assets",[])}
            observation=text_observation(fields,candidates,english=english)
            staged=[]
            for sample,values in sorted(sections.items()):
                details=text_observation(values,candidates,english=english)
                if any(details[name] for name in VISUAL_FIELDS):
                    hard_cut=" ".join(values.get("hard_cut",[])).strip().casefold()
                    staged.append(ShotSection(first_sample=sample,hard_cut=hard_cut in {"yes","true","是"},**details))
            if len(staged)==1 or (staged and staged[0].first_sample!=1):
                for name in DESCRIPTION_FIELDS:
                    if not observation[name]:
                        observation[name]=" ".join(dict.fromkeys(getattr(section,name) for section in staged
                                                                 if getattr(section,name)))
                visible=(observation["visible_assets"] or [])+[asset for section in staged for asset in section.visible_assets or []]
                observation["visible_assets"]=list(dict.fromkeys(visible)) if visible else observation["visible_assets"]
                definitions={definition.asset:definition for section in staged for definition in section.subject_definitions}
                definitions.update((definition.asset,definition) for definition in observation["subject_definitions"])
                observation["subject_definitions"]=list(definitions.values())
                staged=[]
            if staged and observation["visible_assets"] is None and all(section.visible_assets is not None for section in staged):
                observation["visible_assets"]=list(dict.fromkeys(asset for section in staged for asset in section.visible_assets))
            continuation=observation.pop("continuation")
            if continuation and not observation["opening"]:
                observation["opening"]=continuation
            if not staged and not any(observation[name] for name in VISUAL_FIELDS):
                continue
            transition=" ".join(fields.get("transition_from_previous",[])).strip().casefold()
            readings.append(ShotReading(shot=number,sections=staged or None,
                                        transition_from_previous=transition if transition in {"cut","continuous"} else None,
                                        **observation))
        if missing:=expected.keys()-{reading.shot for reading in readings}:
            raise ModelTextError("Return a Shot heading and visual description for shots "+", ".join(map(str,sorted(missing)))+".")
        return cls(shots=readings)


def text_observation(fields,candidates,*,english):
    values={key:" ".join(part for part in parts if part).strip() for key,parts in fields.items()}
    prose={name:values.get(name,"") for name in DESCRIPTION_FIELDS}
    prose={name:"" if value.casefold() in EMPTY_TEXT else value for name,value in prose.items()}
    listed=values.get("visible_assets","")
    if listed.casefold() in {"none","no assets","无","[]"}:
        visible=[]
    else:
        numbers=re.findall(r"[0-9]+",listed)
        if not numbers:
            numbers=[number for name in VISUAL_FIELDS for number in CANDIDATE_REFERENCE.findall(prose[name])]
        visible=list(dict.fromkeys(int(n) for n in numbers if int(n) in candidates)) if numbers else None
    bound=set(visible or [])
    for name,description in prose.items():
        prose[name]=CANDIDATE_REFERENCE.sub(
            lambda match:f"<Asset {int(match[1])}>" if int(match[1]) in bound else "",description).strip()
    definitions=[SubjectDefinition(asset=key,description=value) for key,value in values.items()
                 if key in bound and 0<len(value)<=500 and "<" not in value and ">" not in value
                 and value.casefold() not in EMPTY_TEXT
                 and (not english or (english_description(value) and h3_subject_clause(value)))]
    return dict(prose,visible_assets=visible,subject_definitions=definitions)


INSTRUCTIONS="""按给定镜号为影视转绘记录原片。每张图是一组原片采样，编号格从左到右、从上到下按时间读。
编号格有原片秒数，空白格忽略。同一角色在不同格出现表示不同时间。「前一镜末帧」只用来核对边界，不计为本镜的动作、入画角色或 sections 格号。
先按相邻格梳理动作发生的顺序，再写可直接表演的画面。opening 交代动作开始前的人物身份、站位、朝向、姿态，以及手上或附近道具的状态。change 写从这一状态到下一状态之间可见的变化。closing 交代动作结束后仍可见的落点、姿态和道具归属。
change 优先写清有证据的动作链。指明谁先行动、动作朝向谁或什么、接触在哪里发生、对方或道具怎样随之变化，以及最后停在哪里。人物与人物、物体或支撑面有可见接触时，明确双方和接触先后。多人连贯互动时，角色一换就重新点明行动者，避免让代词承担身份判断。
只有画面支持联系时才把反应写成前一动作的结果。只能看出先后时，就按先后分开写。只能看到动作前后时，写清这两个状态和可见遮挡，不补中间的接触、路径、原因或交接结果。
保留原片节奏。写明哪些动作短促、哪些持续、哪些中间停顿，清楚区分同步发生与依次发生。短促但改变后续状态的动作要单独写。未变化的字段可留空，避免用三个字段复述同一个动作。
opening、change、closing 和 camera 只写可以直接呈现的画面和动作，省略观察过程、画面证据是否充分及对不可见事件的判断。没有可观察的变化时，change 留空。用自然句子表达先后关系，不用箭头。不得根据角色名称或剧情预设补写动作。
story 用一句简短英文概括当前镜头或观察段里实际可见的剧情进展，有明确主体时使用正文相同的 <Asset N>。交代发生了什么和可见结果，省略景别、机位和重复姿态。延续同一个状态、没有新进展时留空。
camera 写开场景别、角度、机位相对人物和场景边界的位置。以出入口、固定陈设、地面和背景边界作空间锚点，区分画面左右与人物自身左右，交代前景、背景、人物移动方向和入画出画侧。用地标、边框、透视或主体大小的连续变化判断运镜，写清从哪种构图出发、跟随谁、方向和速度如何变化、最后落到哪种构图。
人物在固定背景中走动、前景短暂遮挡、焦点变化和摄影机移动分别记录。证据不足时写画面构图或变化，省略无法确认的机位运动和镜头术语。
相邻镜号是自动找到的候选边界。若已提供上一镜相邻末帧，或同批有上一镜且 compare_with_previous 为 true，对照边界两侧的背景、视角、构图和动作轨迹。
Transition 在画面明确跳到另一角度或画面时写 cut；背景和机位变化连续、动作轨迹贯通时写 continuous；证据不足或没有可比前帧时写 unknown。快速动作、摇移和短暂遮挡不能单独作为切镜证据。
确认切镜后，从新机位的初始画面写；确认同一镜头时，从上一条记录的动作状态接着写。
hard_cuts 是该镜头记录内已知的原片硬切时间，按切点分清前后机位和动作。
在 sections 里按原片时间分配关键动作，遇到机位更换、人物入画出画、互动对象变化、重要交接完成，或长镜头中的动作明显进入下一阶段时拆段。一次短促变化也可以占一小段。持续动作和停顿保留实际占用的时间，不把各阶段平均分配。没有独立阶段的普通镜头可留空。
同一采样网格里，前一批人物退场后换另一批人物，或画面经遮挡、叠化后换到别的人物时，必须拆段，即使地点相同、未提供硬切秒点。禁止把前后两段的演员汇总为同一画面。
每段的 first_sample 使用第一个能确认该阶段已经开始的采样格编号。首段从格 1 开始，后续编号递增，不能同格重复。用格号定位时间，不在正文编造更精确的秒点。机位连续移动或同镜中动作换阶段时 hard_cut 为 false，只有该段开头实际切到新镜头时才为 true。
每段分别记录本段实际拍到的 opening、change、closing、camera 和 visible_assets。同一角色从一个观察段进入下一个观察段时，沿用该段结尾的位置、朝向、姿势和道具状态，只有原片拍到变化时才更新。continuation 只写从该段中途接入时仍可见的状态，省略已完成的动作。
同镜有多人时逐个追踪，交代各自的初始位置、移动或转身以及最终状态。刚出画的人按实际出画方向记录，暂时被挡住的人和留在场内但不再行动的人分别记录。镜头重新看到同一个人时延续已有身份和造型。场景布局和道具沿用前段状态，只有看见移动、交接或换场时才更新。
把剧情所需的信息直接写进实际可见的动作和反应。静止或空镜如实记录。
分镜是对画面的观察，不能把上下文台词当作已经发生的画面，也不要虚构动机、对白或镜头。只描述说话时可见的视线或表情，不复述或概括嘴里说的内容，台词由独立的对白轨安排。
忽略对白、旁白、翻译和音效字幕，以及水印和非剧情宣传字样。台词、说话人和时点只以音频对白轨为准。
保留剧情相关的画面文字，包括叠加的人物姓名与身份关系、时间与日期、时间跳转、地点和剧情说明，也包括信件、招牌和手机屏幕上的关键文字。把看清的原文放在引号中，写进实际出现阶段的画面描述，记录出现或消失、位置及其呈现方式或实物载体。不猜测看不清的内容，不把画面文字写成对白。
possible_assets 是候选资产，并非出场名单。visible_assets 只返回本镜采样中确实入画的候选编号，
画外对白、前后镜出现、或当集其他时段出现都不算。人物选实际穿戴的具体造型，能区分时只选对应造型；空镜写 Visible assets: none。
在 opening、change、closing、camera 或 continuation 的正文里，用 possible_assets 中给出的 <Asset N> 标签指代已确认角色、场景或道具。标签直接放在它实际入画、移动、被交接或影响构图的句子里，避免只在句首列一遍编号。同镜动作涉及两名已绑定人物时，把各自的标签放到对应动作一侧。
每个列入 visible_assets 的人物至少在一处实际入画描述中用其标签。sections 的正文只使用各自 visible_assets 中的标签。无法绑定的可见人物用稳定的画面称谓继续描述，不借用其他人的编号。明确写出人物、摄影机、背景和场景边界之间的内外、远近与遮挡关系。
侧身、背身或面部遮挡时，可以结合该人已确认的剧情身份、可见服装、位置和连续动作绑定现场人物。只听到名字或声音时，不添加未入画的人物。
无法可靠判断候选和画面对应关系时写 Visible assets: unknown。已有候选名可用于称呼角色。动作描述保留穿脱、拿取等情节动作，
照片、证件或画像中的人物属于道具画面。把静态照片内容与现场人物的动作分开记录，visible_assets 只绑定实际入画的道具和现场人物。
照片特写写明相纸和可见边缘，照片中的人物只用静态姿态描述。道具拿起、搬动及放回时，原片清楚可见的承托面、握持方式、落点和松手顺序按实际画面记录。遮挡或出画时只记能确认的动作，不推测未见的接触细节。
交接物按已辨认的具体道具称呼，例如旧照片，勿把照片概括成纸张。写到手持或交接已辨认的道具时，同时把它列入本段 visible_assets。递物时若只看到手或袖口，说明身体和脸在画外，不把手部的主人列入现场人物绑定。
眼镜、耳饰、口罩和帽子等可摘戴配件单独观察。清楚看见时写明由谁佩戴、摘下或戴回，以及镜头开头和结尾的状态。
触摸耳侧、拨头发或调整耳饰只写可见动作。配件被遮住时，保持未确认状态，避免推断人物完成了摘戴。
服饰、发型、道具外观和场景的颜色、材质及款式由本地化定稿决定，无需写入动作描述。
不要描述演员的面部比例或复制其相貌，不需要款式设计建议。危险动作只写戏剧动作和画面结果，
无需操作步骤、器械机理或实施技巧。不要根据静帧推测不可见的画外事件。"""

H3_SOURCE_INSTRUCTIONS="""Analyze the original edit for MiniMax H3 Ref2VA. Return one plain-text observation per requested shot.
Each image is a contact sheet. Read numbered cells left to right, top to bottom, using their original timestamps.
When a shot has multiple sheets, follow the continuous cell numbers across them as one timeline.
Ignore blank cells. PREV is context immediately before the numbered frames. Use it only to compare the
boundary for a cut or continuous motion. It is outside the requested time range.

Write every shot and section's opening, change, closing, continuation, camera and story directly in natural
English, including when candidate names are in another language. Preserve <Asset N> labels verbatim.
Ignore captions for dialogue, narration, translations or sound effects, as well as watermarks and promotional text.
Record story-relevant on-screen text, including character names and relationships, dates, times, elapsed time,
locations and explanatory cards. Include writing on objects when it matters to the story. Quote readable source
wording in the visual field for the phase where it appears. Describe its placement and when it appears or
disappears in the sampled sequence. For in-world text, identify the object or screen carrying it.
Dialogue, speaker identity and speech timing come from the separate audio-based track. Describe visible speech
or reactions without inventing spoken text or reading visual text aloud.

Write only actions and details visible in the samples. Use opening to establish subjects' screen positions,
facing, pose and prop ownership. In change, state who acts, toward what, and in which order. Describe contact,
reaction, and any change of support or ownership the frames show. Keep brief changes and pauses distinct from
ongoing action. Use closing for the resulting positions and prop state. Keep unobserved intermediates out,
including contact or transfer hidden by an occlusion. Describe dramatic outcomes without procedural details.
If an object changes hands or comes to rest, state the visible holder or support before and after the change.
Distinguish separate contacts and simultaneous actions where the frames support the distinction.
In change, write one sentence for each distinct visible beat, in order. Track changes of screen position,
direction, pace, posture, and an object or other person's visible response when relevant. Keep the onset,
intermediate movement, and settling distinct when the frames show each. Put outcome-only summaries in story.
Leave unchanged fields empty when their content would repeat another field. Use story for one short sentence
about the visible narrative beat, with the same asset labels.

In camera, describe the opening framing, angle and the subjects' positions against fixed scene anchors.
Write camera movement in natural English within the shot. Separate subject movement from camera movement.
When the samples establish the movement, name its type and direction, such as a push-in, pan, sideways
tracking movement, tilt, or zoom. Distinguish camera translation, rotation, and focal-length changes using
the visible framing and parallax. If the type is uncertain, describe the visible framing change. Give the
amplitude when meaningful, using the amount of reframing or the opening and ending shot sizes. Describe
clearly slow, fast, accelerating, or decelerating movement when visible. Leave ordinary amplitude and speed
implicit. State a fixed camera when the view holds. Keep a continuous camera move within the same shot.
When the view establishes a door, fence, wall or other boundary, state the side occupied by the camera in
camera and the side occupied by the relevant subjects in opening or continuation. Specify whether an entry
starts at a frame edge within the same space or crosses a physical boundary. Name a doorway or opening
only when the movement through it is visible. Omit a side when the samples do not establish it.
Use Transition: cut for a visible discontinuity, continuous for a matching camera and action trajectory,
or unknown if the preceding frame cannot be compared reliably.
Split sections for actual cuts, changes in visible cast, or materially different action phases. When an
interaction ends and a new one begins, describe both phases separately even if the camera stays fixed.
Use the first supporting numbered cell as first_sample, start at 1, and keep numbers strictly increasing.
Set hard_cut only when the section opens on a new angle. Carry positions, wardrobe and prop state across
continuous sections. Use continuation for state still visible when playback enters a section partway through.

Bind only candidates visibly present in the observation. Use visible_assets for their candidate numbers and
the matching <Asset N> in sentences where a bound character is visible. Use the correct costume variant.
An offscreen voice or a person depicted on a photo is not an on-camera person. Keep unresolved visible people
distinct using stable descriptive labels. Do not rename candidates or add costumes, camera moves or story facts.
For subject_definitions, use Asset N lines for reusable visible content. Write one short English noun phrase
that can follow "is". Identify the character, setting or prop and what the approved picture contributes
to the remake, such as the character's appearance, a location's layout, or a prop's recognizable form.
End that phrase with {reference} as the one placeholder for its source picture, for example:
Asset 2: the shop attendant whose appearance and wardrobe come from {reference}
Asset 3: the shop interior whose counter and shelving layout come from {reference}
When there are sections, give the definition in the section where the asset is visible and keep its meaning
stable across sections. Put movements, transient poses and outcomes in Opening, Change, or Closing. Use
candidate names only for matching. Let the approved reference supply the appearance and wardrobe. Omit
unsupported details, original asset labels, and offscreen uses.
Use complete sentences with enough detail to distinguish each visible beat. Return the original shot numbers."""

TEXT_OUTPUT_INSTRUCTIONS="""
Write plain text with the following headings and labels. Start each requested shot with Shot followed by
its supplied shot number. Write each field as a label and a colon followed by its value. Use the requested
description language for values. Omit optional fields when there is nothing to report. Use none when no
candidate is visible and unknown when you cannot establish the visible candidates or transition.

Shot 12
Transition: continuous
Visible assets: 1, 2
Opening: …
Change: …
Closing: …
Camera: …
Story: …
Asset 2: …

When a shot needs separate phases, add a heading Section followed by the first supporting numbered frame
cell for that phase, beginning at Section 1. Write that phase's own fields beneath its heading. Use
Hard cut: yes only for an actual cut at the section boundary. Use Continuation: for visible state when
entering halfway through a section. Asset N lines describe the verified candidate N as instructed above.
The example numbers are placeholders. Use the supplied shot, cell, and candidate numbers in your response."""

H3_SPLIT_INSTRUCTIONS=("\nReview only this shot's contact sheets. Return separate sections before and after any "
                       "change of camera angle or visible cast, with each section's own people and props.")


def candidate_assets(clip,catalog):
    keys=clip.get("asset_ids",[])
    identities={catalog[key].get("parent") or key for key in keys if key in catalog}
    related=[key for key,asset in catalog.items() if asset.get("parent") in identities]
    parents={catalog[key]["parent"] for key in related}
    return [key for key in dict.fromkeys([*keys,*related]) if key in catalog and key not in parents]


def sample_offsets(clip, sample_fps=None, *, preserve_rate=False):
    count=clip["frames"]
    if count<2:
        return list(range(count))
    last=count-1
    interval=SAMPLE_INTERVAL_SECONDS if sample_fps is None else 1/sample_fps
    if preserve_rate and sample_fps is not None:
        max_samples=count
    else:
        max_samples=MAX_DENSE_SHOT_SAMPLES if sample_fps and sample_fps>1/SAMPLE_INTERVAL_SECONDS else MAX_SHOT_SAMPLES
    desired=1+math.ceil(last/(FPS*interval))
    size=min(count,max_samples,max(5,desired))
    offsets={round(last*i/(size-1)) for i in range(size)}
    cuts=sorted({frame-clip["start"] for frame in clip.get("internal_cuts",[])
                 if clip["start"]<frame<clip["start"]+count})
    if preserve_rate and sample_fps is not None:
        return sorted(offsets|{neighbor for cut in cuts for neighbor in (cut-1,cut)})
    max_cuts=(max_samples-2)//2
    if len(cuts)>max_cuts:
        cuts=[cuts[round(i*(len(cuts)-1)/(max_cuts-1))] for i in range(max_cuts)]
    required={0,last,*(neighbor for cut in cuts for neighbor in (cut-1,cut))}
    for offset in sorted(required-offsets):
        if len(offsets)==max_samples:
            nearest=min(offsets-required,key=lambda existing:(abs(existing-offset),existing))
            offsets.remove(nearest)
        offsets.add(offset)
    return sorted(offsets)


def sample_grid(frames,seconds,previous=None,*,first_sample=1):
    height,width=frames[0].shape[:2]
    cells=[(frame,f"{n}  {time:.3f}s") for n,(frame,time) in enumerate(zip(frames,seconds),first_sample)]
    if previous is not None:
        frame,time=previous
        cells.insert(0,(frame,f"PREV  {time:.3f}s"))
    columns=math.ceil(math.sqrt(len(cells)))
    rows=math.ceil(len(cells)/columns)
    label_height=23
    cell_width=max(124,width)
    cell_height=height+label_height
    grid=np.full((rows*cell_height,columns*cell_width,3),239,dtype=np.uint8)
    for n,(frame,label) in enumerate(cells):
        row,column=divmod(n,columns)
        x,y=column*cell_width,row*cell_height
        picture_left=x+(cell_width-width)//2
        grid[y+label_height:y+cell_height,picture_left:picture_left+width]=frame
        cv2.putText(grid,label,(x+5,y+16),
                    cv2.FONT_HERSHEY_SIMPLEX,.44,(24,24,24),1,cv2.LINE_AA)
    return grid


def ordered_sections(shot, sample_count):
    sections=shot.sections or []
    positions=[section.first_sample for section in sections]
    if positions and positions[0]==1 and positions==sorted(set(positions)) and positions[-1]<=sample_count:
        return sections
    return []


def read_long_shot(config,ask,ep,index,directory,catalog,offsets,window_limit):
    # Balance windows so the last one has enough context to describe its own actions.
    window_size=math.ceil(len(offsets)/math.ceil(len(offsets)/window_limit))
    readings=[]
    sections=[]
    for start in range(0,len(offsets),window_size):
        check_run_active()
        window=offsets[start:start+window_size]
        shot=read_batch(config,ask,ep,[index],directory,catalog,
                        video_family="minimax-h3",sampling={index:window}).shots[0]
        readings.append(shot)
        local_sections=ordered_sections(shot,len(window)) or [
            ShotSection(first_sample=1,**shot.model_dump(exclude={"shot","sections","transition_from_previous"}))
        ]
        for section in local_sections:
            updates={"first_sample":start+section.first_sample}
            if start and section.first_sample==1 and shot.transition_from_previous=="cut":
                updates["hard_cut"]=True
            sections.append(section.model_copy(update=updates))
    assets=None
    if all(shot.visible_assets is not None for shot in readings):
        assets=list(dict.fromkeys(asset for shot in readings for asset in shot.visible_assets))
    merged=readings[0].model_copy(update=dict(
        change=" ".join(dict.fromkeys(shot.change for shot in readings if shot.change)),
        closing=readings[-1].closing,
        story=" ".join(dict.fromkeys(shot.story for shot in readings if shot.story)),
        visible_assets=assets,sections=sections,
    ))
    return SourceShots(shots=[merged])


def read_batch(config,ask,ep,indices,directory,catalog,*,video_family=None,sampling):
    rows=[]
    shot_pictures={}
    h3=video_family=="minimax-h3"
    stream=cv2.VideoCapture(str(directory/ep["id"]/"source.mp4"))

    def read_frame(frame_number,shot):
        stream.set(cv2.CAP_PROP_POS_FRAMES,frame_number)
        ok,frame=stream.read()
        if not ok:
            raise ServiceFailure(f"第 {ep['position']} 集镜头 {shot} 原片帧读取失败")
        h,w=frame.shape[:2]
        scale=min(1,420/max(w,h))
        return cv2.resize(frame,(max(1,round(w*scale)),max(1,round(h*scale))),interpolation=cv2.INTER_AREA)

    with TemporaryDirectory() as temp:
        try:
            for position,i in enumerate(indices):
                clip=ep["clips"][i]
                start=clip["start"]
                offsets=sampling[i]
                seconds=[round((start+offset)/FPS,3) for offset in offsets]
                frames=[read_frame(start+offset,i+1) for offset in offsets]
                previous=None
                first_frame=start+offsets[0]
                if first_frame>0 and (offsets[0]>0 or position==0 or indices[position-1]!=i-1):
                    previous=(read_frame(first_frame-1,i+1),round((first_frame-1)/FPS,3))
                sheets=shot_pictures[i+1]=[]
                start_cell=0
                while start_cell<len(frames):
                    boundary=previous if start_cell==0 else None
                    stop_cell=(min(len(frames),start_cell+H3_CONTACT_SHEET_CELLS-int(boundary is not None))
                               if h3 else len(frames))
                    file=Path(temp)/f"shot-{i+1}-{start_cell+1}.jpg"
                    grid=sample_grid(frames[start_cell:stop_cell],seconds[start_cell:stop_cell],
                                     boundary,first_sample=start_cell+1)
                    if not cv2.imwrite(str(file),grid,[cv2.IMWRITE_JPEG_QUALITY,87]):
                        raise ServiceFailure("分镜采样图无法写入")
                    if h3:
                        caption=f"Shot {i+1}, cells {start_cell+1}–{stop_cell} of {len(frames)} numbered frames."
                        if boundary is not None:
                            caption+=(" PREV is the preceding frame within the same shot." if offsets[0] else
                                      " PREV is the previous shot's last frame.")
                    else:
                        caption=f"镜头 {i+1}，{len(frames)} 个编号帧，从左到右再从上到下"
                        if boundary is not None:
                            caption+="，PREV 为前一镜末帧"
                    sheets.append((caption,file))
                    start_cell=stop_cell
                candidates=candidate_assets(clip,catalog)
                possible=[]
                for n,key in enumerate(candidates,1):
                    asset=catalog[key]
                    entry=dict(number=n,ref=f"<Asset {n}>",name=asset["name"],kind=asset["kind"])
                    role=catalog.get(asset.get("parent"),asset)
                    if role.get("story_identities"):
                        entry["story_identity"]=role["story_identities"]
                    possible.append(entry)
                rows.append(dict(shot=i+1,seconds=seconds,compare_with_previous=first_frame>0,
                    previous_frame_in_grid=previous is not None,
                    hard_cuts=[round(frame/FPS,3) for frame in clip.get("internal_cuts",[])
                               if first_frame<=frame<=start+offsets[-1]],possible_assets=possible))
        finally:
            stream.release()
        context=dict(episode=ep["position"],shot_list=rows)
        instructions=(H3_SOURCE_INSTRUCTIONS if h3 else INSTRUCTIONS)+TEXT_OUTPUT_INSTRUCTIONS
        if h3:
            context["description_language"]="English"
        pictures=[picture for sheets in shot_pictures.values() for picture in sheets]
        try:
            reading=ask(config,instructions,context,pictures,SourceShots)
        except ModelFailure as exc:
            exc.diagnostic["location"]=f"第 {ep['position']} 集，镜头 {indices[0]+1}–{indices[-1]+1}"
            raise
        for shot in reading.shots:
            row=next(row for row in rows if row["shot"]==shot.shot)
            if not row["compare_with_previous"]:
                shot.transition_from_previous=None
            visible=set(shot.visible_assets or ())
            people=[asset for asset in row["possible_assets"] if asset["kind"]=="characters" and asset["number"] in visible]
            changes_view=row["hard_cuts"] or re.search(
                r"先后(?:采用|使用)|切换|切到|转场|切入|转到|不同机位|"
                r"\b(?:cuts?|switches?|changes?)\s+(?:to|angle)|different camera angle|new camera angle",shot.camera,re.I)
            if len(people)<2 or not changes_view or len(shot.sections or ())>1:
                continue
            check_run_active()
            try:
                retry_row=dict(row,compare_with_previous=row["previous_frame_in_grid"])
                follow_up=H3_SPLIT_INSTRUCTIONS if h3 else (
                    "\n这次只核查这一个镜头的采样。输出机位或画内人物变化前后的独立 sections，逐段写各自实际可见人物和道具。")
                retry=ask(config,instructions+follow_up,
                          dict(context,shot_list=[retry_row]),shot_pictures[shot.shot],SourceShots).shots[0]
            except ModelFailure:
                continue
            if len(retry.sections or ())>1 and all(section.visible_assets is not None for section in retry.sections):
                shot.sections=retry.sections
        return reading


def needs_reading(clip,video_family=None):
    reading=clip.get("source_reading")
    if not reading:return True
    if video_family=="minimax-h3" and any(
        not english_description(part.get("reference_text",{}).get(field,part.get(field,"")))
        for part in [reading,*(reading.get("sections") or [])]
        for field in DESCRIPTION_FIELDS
    ):
        return True
    # Earlier readings sometimes transcribed a prop mechanism instead of dramatic action.
    return not clip.get("performance_reading") and any(term in value for value in reading.values()
        if isinstance(value,str) for term in ("击锤","待击上膛","装填弹药"))


def store_reading(observation,candidates,catalog,*,exclude):
    data=observation.model_dump(exclude=exclude|{"subject_definitions"})
    references={n:(key,catalog[key]["name"]) for n,key in enumerate(candidates,1)}
    bound={}
    for field in DESCRIPTION_FIELDS:
        text=data.get(field,"")
        if CANDIDATE_REFERENCE.search(text):
            bound[field]=CANDIDATE_REFERENCE.sub(lambda m:f"<AssetID {references[int(m[1])][0]}>",text)
            data[field]=CANDIDATE_REFERENCE.sub(lambda m:references[int(m[1])][1],text)
    if bound:
        data["reference_text"]=bound
    if observation.subject_definitions:
        data["subject_definitions"]={references[definition.asset][0]:definition.description
                                     for definition in observation.subject_definitions}
    return data


def prepare(manager,run,directory,config,ask,*,selection=None,checkpoint=True,sample_fps=None):
    catalog={a["candidate"]:a for a in run["agent"]["assets"]}
    video_family=run.get("video_family")
    h3=video_family=="minimax-h3"
    sheet_limit=H3_CONTACT_SHEET_CELLS if h3 else MAX_BATCH_SAMPLES
    request_limit=min(MAX_BATCH_SAMPLES,sheet_limit*MAX_BATCH_SHOTS)
    window_limit=request_limit-1
    batches=[]
    for ep in run["episodes"]:
        batch={}
        sample_count=0
        sheet_count=0
        for index,clip in enumerate(ep["clips"]):
            if (index not in selection.get(ep["id"],()) if selection is not None else not needs_reading(clip,video_family)):
                continue
            offsets=sample_offsets(clip,sample_fps,preserve_rate=h3)
            count=len(offsets)
            context_frame=int(clip["start"]>0 and index-1 not in batch)
            sheets=math.ceil((count+context_frame)/sheet_limit)
            if batch and (sheet_count+sheets>MAX_BATCH_SHOTS or sample_count+count+context_frame>MAX_BATCH_SAMPLES):
                batches.append((ep,batch))
                batch={}
                sample_count=0
                sheet_count=0
                context_frame=int(clip["start"]>0)
                sheets=math.ceil((count+context_frame)/sheet_limit)
            batch[index]=offsets
            sample_count+=count+context_frame
            sheet_count+=sheets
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
                ep,sampling=entry
                indices=list(sampling)
                index=indices[0]
                offsets=sampling[index]
                if h3 and len(indices)==1 and len(offsets)+int(ep["clips"][index]["start"]>0)>request_limit:
                    future=pool.submit(copy_context().run,read_long_shot,config,ask,ep,index,directory,catalog,
                                       offsets,window_limit)
                else:
                    future=pool.submit(copy_context().run,read_batch,config,ask,ep,indices,directory,catalog,
                                       video_family=video_family,sampling=sampling)
                active[future]=(ep,sampling)
            if not active:
                return
            finished,_=wait(active,return_when=FIRST_COMPLETED)
            for future in finished:
                ep,sampling=active.pop(future)
                readings=future.result()
                for shot in readings.shots:
                    clip=ep["clips"][shot.shot-1]
                    clip["performance_reading"]=True
                    candidates=candidate_assets(clip,catalog)
                    reading=store_reading(shot,candidates,catalog,exclude={"shot","visible_assets","sections"})
                    offsets=sampling[shot.shot-1]
                    observations=ordered_sections(shot,len(offsets))
                    if len(observations)>1:
                        sections=[]
                        for section in observations:
                            data=store_reading(section,candidates,catalog,exclude={"first_sample","visible_assets"})
                            data["start"]=clip["start"]+offsets[section.first_sample-1]
                            if section.visible_assets is not None and all(1<=n<=len(candidates) for n in section.visible_assets):
                                data["asset_ids"]=list(dict.fromkeys(candidates[n-1] for n in section.visible_assets))
                            sections.append(data)
                        reading["sections"]=sections
                    clip["source_reading"]=reading
                    if shot.visible_assets is not None and all(1<=n<=len(candidates) for n in shot.visible_assets):
                        clip["confirmed_asset_ids"]=list(dict.fromkeys(candidates[n-1] for n in shot.visible_assets))
                if checkpoint:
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
              r"在(?:他|她)?(?:的)?(?:左|右|前|后|中央|中心|画面)|"
              r"\s+(?:is\s+)?(?:visible|stands?|standing|sits?|sitting|crouches?|crouching|enters?|entering|leaves?|leaving|"
              r"walks?|walking|runs?|running|turns?|turning|moves?|moving|stops?|stopping|speaks?|speaking|holds?|holding|"
              r"reaches?|reaching|faces?|facing|on\s+(?:the\s+)?(?:left|right|center|screen)|"
              r"in\s+(?:the\s+)?(?:foreground|background|frame)))")
_UNSEEN_SUBJECT = re.compile(r"(?:画外(?:的)?|看向|望向|面向|望着|想起|提到|谈到|听见|"
                             r"off[\s-]screen|looks?\s+at|mentions?|refers?\s+to|hears?)\s*$",re.I)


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
    pattern=re.compile("(?:"+"|".join(re.escape(n) for n in sorted(names,key=lambda n:(-len(n),n)))+")"+_ON_CAMERA,re.I)
    matched=[]
    for reading in readings:
        text="。".join(reading.get(phase,"") for phase in ("camera","opening","change","closing","continuation"))
        matched.extend(names[match[0]] for match in pattern.finditer(text)
                       if not _UNSEEN_SUBJECT.search(text[max(0,match.start()-24):match.start()]))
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


def timeline(ep,job,*,use_references=False):
    rows=[]
    start=job["start"]
    stop=start+job["frames"]
    points=job.get("time_map")
    seconds_per_frame=1/FPS if job.get("real_time") and not job.get("full_timing") else job["duration"]/job["frames"]
    def seconds(frame):
        return output_time(points,frame/FPS) if points else (frame-start)*seconds_per_frame

    def visual(reading,field):
        if use_references and field in reading.get("reference_text",{}):
            return reading["reference_text"][field]
        return reading.get(field,"")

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
                         segment_seconds=[round(seconds(p),3) for p in (a,b)],camera=visual(section,"camera"),
                         story_context=visual(section,"story") if a==begin and b==section_end else "",visual_section=True,
                         hard_cut=bool(section.get("hard_cut") and a==begin and a>left))
                if a==first and reading.get("transition_from_previous")=="continuous":
                    row["continues_camera"]=True
                elif a==begin and begin>left and not section.get("hard_cut"):
                    row["continues_camera"]=True
                if "asset_ids" in section:
                    row["section_assets"]=section["asset_ids"]
                if a==begin:
                    row["opening"]=visual(section,"opening")
                elif section.get("continuation"):
                    row["opening"]=visual(section,"continuation")
                if a<=(begin+section_end-1)/2<b and section.get("change"):
                    row["change"]=visual(section,"change")
                if b==section_end and section.get("closing"):
                    row["closing"]=visual(section,"closing")
                rows.append(row)
            continue
        cuts=clip.get("internal_cuts",[])
        camera=visual(reading,"camera")
        if cuts and left>=cuts[-1]:
            camera=reading.get("after_cut_camera",camera)
        row=dict(shot=i+1,source_seconds=[round(left/FPS,3),round(right/FPS,3)],
                 segment_seconds=[round(seconds(p),3) for p in (left,right)],
                 camera=camera,story_context=visual(reading,"story") if left==first and right==last else "")
        if left==first and reading.get("transition_from_previous")=="continuous":
            row["continues_camera"]=True
        internal_cuts=[round(seconds(p),3) for p in cuts if left<p<right]
        if internal_cuts:
            row["internal_cuts"]=internal_cuts
        # A long source shot can straddle jobs. Its opening and ending happen only once.
        if left==first and reading.get("opening"):row["opening"]=visual(reading,"opening")
        if left<=(first+last-1)/2<right and reading.get("change"):row["change"]=visual(reading,"change")
        if right==last and reading.get("closing"):row["closing"]=visual(reading,"closing")
        if first<left or right<last:row["continuation"]=True
        rows.append(row)
    return rows
