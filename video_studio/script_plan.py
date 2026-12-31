"""Import screenplay text and turn source passages into a validated shot plan."""

from io import BytesIO
from pathlib import Path
import re
import textwrap
from typing import Annotated, Literal
import unicodedata
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from pydantic import Field, StringConstraints, ValidationInfo, model_validator
from pydantic_core import PydanticCustomError

from .domain import StrictModel
from .source_shots import english_description
from .video_models import VIDEO_LIMITS

SCRIPT_LIMIT = 500_000
UPLOAD_LIMIT = 5 * 1024 * 1024
MAX_SHOT_REFERENCES = max(limits[2] for limits in VIDEO_LIMITS.values())
SCRIPT_EXTENSIONS = {".txt", ".md", ".fountain", ".docx"}
EPISODE = re.compile(
    r"^(?:#{1,6}\s*|【\s*|\[\s*)?(?:"
    r"第\s*[零〇一二三四五六七八九十百两\d]+\s*[集话話回章部]|"
    r"(?:episode|ep\.?|chapter)\s*\d+)(?![\d场幕镜节節]|\s*第?[零〇一二三四五六七八九十百两\d]+\s*[场幕镜节節])"
    r"(?:\s*[:：.\-—、|】\]].*|\s+.*|[^\d\s].{0,60}|\s*)$",
    re.IGNORECASE,
)
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
ACTION_SENTENCE = re.compile(r"(?<=[。！？!?])\s*(?=\S)")
SCENE_HEADING = re.compile(r"^(?:\d{1,3}\s*[-–—－]\s*\d{1,3}(?=\D|$)|(?:INT|EXT|I/E)\.)", re.IGNORECASE)
VOICE_LINE = re.compile(
    r"^(?P<speaker>[^:：△]{1,80})[:：]\s*[（(]\s*(?P<mode>V\.?\s*O\.?|O\.?\s*S\.?|旁白|画外音|畫外音)"
    r"\s*[）)]\s*(?P<text>.+)$", re.IGNORECASE,
)

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1400)]


def normalize_script(text):
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not re.search(r"[^\W_]", text) or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        raise ValueError("剧本为空或包含无法读取的字符")
    if len(text) > SCRIPT_LIMIT:
        raise ValueError(f"完整剧本最多可导入 {SCRIPT_LIMIT:,} 字符")
    return text


def read_script(filename, data):
    extension = Path(filename).suffix.lower()
    if extension not in SCRIPT_EXTENSIONS:
        raise ValueError("请选择 TXT、Markdown、Fountain 或 DOCX 文件")
    if len(data) > UPLOAD_LIMIT:
        raise ValueError("剧本文件不能超过 5 MB")
    if extension == ".docx":
        try:
            with ZipFile(BytesIO(data)) as archive:
                entry = archive.getinfo("word/document.xml")
                if entry.file_size > UPLOAD_LIMIT:
                    raise ValueError("DOCX 正文解压后超过 5 MB")
                content = archive.read(entry)
            if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", content, re.IGNORECASE) or b"\0" in content:
                raise ValueError("DOCX 正文包含不支持的 XML 内容")
            root = ElementTree.fromstring(content)
            lines = []
            for paragraph in root.iter(WORD_NS + "p"):
                parts = []
                for node in paragraph.iter():
                    if node.tag == WORD_NS + "t":
                        parts.append(node.text or "")
                    elif node.tag in {WORD_NS + "br", WORD_NS + "cr"}:
                        parts.append("\n")
                    elif node.tag == WORD_NS + "tab":
                        parts.append("\t")
                lines.append("".join(parts))
            return normalize_script("\n".join(lines))
        except (BadZipFile, ElementTree.ParseError, KeyError, RuntimeError, NotImplementedError) as exc:
            raise ValueError("无法读取 DOCX 正文，请重新保存文档后上传") from exc
    encodings = ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeError:
            continue
        return normalize_script(text)
    raise ValueError("无法识别剧本编码，请另存为 UTF-8 后上传")


def slice_script(text):
    """Keep each episode together while identifying the source lines for its shots."""
    episodes = []
    title = "第 1 集"
    lines = []
    found_header = False

    def add_episode():
        if lines:
            episodes.append(dict(title=title, chunks=[lines], shots=[], planned=0))

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if len(line) <= 90 and EPISODE.fullmatch(line):
            if found_header:
                add_episode()
                lines = []
            title = re.sub(r"^#{1,6}\s*", "", line)
            found_header = True
        else:
            beats = ACTION_SENTENCE.split(line) if line.startswith(("△", "▲")) else [line]
            for beat in beats:
                lines.extend(textwrap.wrap(beat, width=600, expand_tabs=False, replace_whitespace=False))
    add_episode()
    if not episodes:
        raise ValueError("剧本缺少正文")
    return episodes


def name_key(name):
    folded = " ".join(unicodedata.normalize("NFKC", name).split()).casefold()
    return re.sub(r"\s*/\s*", "/", folded)


def relevant_assets(assets, source_lines, previous_shot=None, latest_outfits=None):
    text = name_key(" ".join(source_lines))
    by_id = {asset["id"]: asset for asset in assets}
    selected = {asset["id"] for asset in assets if name_key(asset["name"]) in text}
    if previous_shot and not SCENE_HEADING.match(source_lines[0]):
        selected.update(previous_shot["references"])
    characters = {by_id[key].get("parent", key) for key in selected}
    for asset in assets:
        if asset.get("parent") in characters and name_key(asset["name"]).partition("/")[2] in text:
            selected.add(asset["id"])
    latest = {look for key, look in (latest_outfits or {}).items() if key in characters}
    selected.update(latest)
    selected.update(by_id[key]["parent"] for key in tuple(selected) if by_id[key].get("parent"))
    result = []
    for asset in assets:
        if asset["id"] not in selected:
            continue
        record = {field: asset[field] for field in ("name", "kind", "description")}
        if parent := asset.get("parent"):
            record.update(character=by_id[parent]["name"], last_used=asset["id"] in latest)
        result.append(record)
    return result


class ScriptAsset(StrictModel):
    name: Name
    kind: Literal["character", "outfit", "location", "prop"]
    description: Description
    character: Name | None = None

    @model_validator(mode="after")
    def check_character(self):
        if self.kind == "outfit":
            character, _, outfit = name_key(self.name).partition("/")
            if not self.character or character != name_key(self.character) or not outfit:
                raise ValueError("Name an outfit Character Name / Outfit Name and specify its base character.")
        elif self.character:
            raise ValueError("Only outfit assets declare a base character.")
        return self


class ScriptDialogue(StrictModel):
    speaker: Name
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    mode: Literal["onscreen", "voiceover", "offscreen"] = "onscreen"


class TimedDialogue(ScriptDialogue):
    start: float = Field(ge=0, lt=15)
    end: float = Field(gt=0, le=15)
    delivery: Name


class ActionBeat(StrictModel):
    at: float = Field(ge=0, lt=15)
    action: Description


class Staging(StrictModel):
    camera: Description
    movement: Description
    beats: list[ActionBeat] = Field(min_length=2)
    ending: Description

    def check_times(self, seconds, dialogue):
        times = [round(beat.at, 3) for beat in self.beats]
        if times[0] != 0 or times[-1] >= seconds or times != sorted(set(times)):
            raise PydanticCustomError("script_action_timing", "动作起点必须从 0 秒开始，依次递增且小于镜头时长 {seconds} 秒",
                                      {"seconds": seconds})
        last = 0
        for index, cue in enumerate(dialogue, 1):
            if not last <= round(cue.start, 3) < round(cue.end, 3) <= seconds:
                raise PydanticCustomError("script_dialogue_timing", "第 {line} 句对白的时间须按顺序排列，结束须晚于开始且不超过 {seconds} 秒",
                                          {"line": index, "seconds": seconds})
            last = round(cue.end, 3)

    def describe(self, seconds):
        rows = [f"起幅　{self.camera}", f"运镜　{self.movement}"]
        for beat, stop in zip(self.beats, [b.at for b in self.beats[1:]] + [seconds]):
            rows.append(f"{beat.at:g}–{stop:g} 秒　{beat.action}")
        return "\n".join([*rows, f"落幅　{self.ending}"])


class ScriptShot(StrictModel):
    title: Name
    end_line: int = Field(ge=1)
    seconds: int = Field(ge=4, le=15)
    direction: Description
    references: list[Name] = Field(default_factory=list, max_length=MAX_SHOT_REFERENCES)
    dialogue: list[ScriptDialogue] = Field(default_factory=list, max_length=12)


def check_english_description(text, names, field):
    prose = text
    for name in sorted(names, key=len, reverse=True):
        prose = prose.replace(name, "")
    if not re.search(r"[A-Za-z]", prose) or not english_description(prose):
        raise PydanticCustomError("script_h3_english", "{field} must be written in natural English for H3.",
                                  {"field": field})


class ShootingPlan(StrictModel):
    staging: Staging
    dialogue: list[TimedDialogue] = Field(default_factory=list, max_length=12)
    visual_style: Description | None = None

    @model_validator(mode="after")
    def check_shooting_plan(self, info: ValidationInfo):
        context = info.context or {}
        if "windows" not in context:
            check_prompt_style(self.visual_style, context)
            self.check_window(context, context.get("english_names"))
        return self

    def check_window(self, context, english_names=None):
        if "seconds" in context:
            self.staging.check_times(context["seconds"], self.dialogue)
        if "dialogue" in context:
            fields = {"speaker", "mode", "text"}
            expected = [{key:line[key] for key in fields} for line in context["dialogue"]]
            if [line.model_dump(include=fields) for line in self.dialogue] != expected:
                raise PydanticCustomError("script_dialogue_changed", "对白的说话人、类型或原文有改动，请逐句按原顺序保留")
        if english_names is not None:
            staging = self.staging
            fields = [("camera", staging.camera), ("movement", staging.movement), ("ending", staging.ending)]
            fields.extend((f"beats.{index}.action", beat.action) for index, beat in enumerate(staging.beats, 1))
            fields.extend((f"dialogue.{index}.delivery", line.delivery) for index, line in enumerate(self.dialogue, 1))
            for field, description in fields:
                check_english_description(description, english_names, field)


def check_prompt_style(style, context):
    if "english_names" in context and context.get("style"):
        check_english_description(style or "", (), "visual_style")


class ShootingSequence(StrictModel):
    shots: list[ShootingPlan] = Field(min_length=2)
    visual_style: Description | None = None

    @model_validator(mode="after")
    def check_sequence(self, info: ValidationInfo):
        if not info.context:
            return self
        check_prompt_style(self.visual_style, info.context)
        windows = info.context["windows"]
        cast = info.context.get("cast_by_picture", {})
        if len(self.shots) != len(windows):
            raise PydanticCustomError("script_shot_count", "合并段要求 {expected} 个子镜头，模型返回了 {actual} 个",
                                      {"expected": len(windows), "actual": len(self.shots)})
        for index, (plan, window) in enumerate(zip(self.shots, windows), 1):
            location = {"shot_number": window.get("number"), "window": index}
            try:
                plan.check_window(window, info.context.get("english_names"))
            except PydanticCustomError as exc:
                raise PydanticCustomError(exc.type, exc.message_template, {**(exc.context or {}), **location}) from exc
            allowed = {cast[i] for i in window["pictures"] if i in cast}
            # Only visual blocking is constrained. VO/OS can name or be spoken by anyone.
            prose = plan.staging.describe(window["seconds"])
            for name in set(cast.values()) - allowed:
                if len(name)>1 and name in prose and not any(name in actor for actor in allowed):
                    raise PydanticCustomError("script_unbound_actor", "画面调度写入了角色「{actor}」，该镜头没有绑定其参考图",
                                              {**location, "actor": name})
        return self


def dialogue_source(text):
    text = unicodedata.normalize("NFKC", text)
    return "".join(char for char in text if not char.isspace())


class ScriptBreakdown(StrictModel):
    assets: list[ScriptAsset] = Field(default_factory=list)
    shots: list[ScriptShot] = Field(min_length=1)

    @model_validator(mode="after")
    def verify_coverage(self, info: ValidationInfo):
        context = info.context or {}
        source = context.get("source_lines")
        if source is None:
            return self
        known = {name_key(asset["name"]): asset for asset in context.get("assets", [])}
        for asset in self.assets:
            key = name_key(asset.name)
            if key in known:
                raise ValueError(f"Asset {asset.name} is already defined. Reuse its existing name.")
            known[key] = asset.model_dump()
        for asset in self.assets:
            if asset.character and known.get(name_key(asset.character), {}).get("kind") != "character":
                raise ValueError(f"Outfit {asset.name} requires a base character named {asset.character}.")
        offset = 0
        for shot in self.shots:
            if not offset < shot.end_line <= len(source):
                raise ValueError("Shot end_line values must increase and stay within the numbered source lines.")
            if len({name_key(name) for name in shot.references}) != len(shot.references):
                raise ValueError("List each reference only once per shot.")
            if missing := [name for name in shot.references if name_key(name) not in known]:
                raise ValueError(f"Define or reuse these references: {', '.join(missing)}.")
            actors = [name_key(item.get("character") or item["name"]) for name in shot.references
                      if (item := known[name_key(name)])["kind"] in {"character", "outfit"}]
            if len(actors) != len(set(actors)):
                raise ValueError("Use one reference per person per shot. Split shots when a character changes outfits.")
            source_excerpt = [item["text"] for item in source[offset:shot.end_line]]
            excerpt = dialogue_source("".join(source_excerpt))
            spoken_offset = 0
            for line in shot.dialogue:
                spoken = dialogue_source(line.text)
                position = excerpt.find(spoken, spoken_offset)
                if position < 0:
                    raise ValueError(f"Copy each line of dialogue verbatim in source order. Check {line.speaker}'s dialogue.")
                spoken_offset = position + len(spoken)
            for raw in source_excerpt:
                if match := VOICE_LINE.fullmatch(raw):
                    mode = re.sub(r"[.\s]", "", match["mode"]).lower()
                    mode = "offscreen" if mode == "os" else "voiceover"
                    if not any(line.mode == mode and name_key(line.speaker) == name_key(match["speaker"])
                               and dialogue_source(line.text) == dialogue_source(match["text"]) for line in shot.dialogue):
                        raise ValueError(f"Preserve the marked {mode} line by {match['speaker'].strip()} verbatim.")
            offset = shot.end_line
        if offset != len(source):
            raise ValueError("The last shot must end at the last source line.")
        return self


PLAN_INSTRUCTIONS = f"""You are storyboarding a supplied screenplay episode. The source is already written. Preserve its story,
events, character identities and language. Convert only source_lines into consecutive, individually filmable shots.
Every source line belongs to a shot exactly once. end_line is the inclusive ending source line number; the next shot
starts at the next line. Cover every line through the last number, including the last action or dialogue. Attach setup
notes to the nearest relevant shot instead of filming title cards. Keep continuity with prior_context and preserve the
requested art direction. Reuse an existing asset by its exact name when it depicts the same person, location, or prop,
even when the script uses a different expression for it. A change of lighting or camera angle does not create a new asset.
Define assets for identifiable cast, locations, and distinctive props needed by the shots. If a shot has identifiable
characters, a relevant setting, or a distinctive story prop, bind those assets. Reserve empty references for shots without
an identifiable visual asset. Keep names unique across kinds.
For each character, create one base identity describing only the same face, age, hair, and build throughout the story.
Keep clothing out of the base identity. Provide a default outfit even when no clothing is specified, consistent with the
setting and occupation. For multiple looks, register each separately and select the appropriate one for each shot.
Register distinct story wardrobes as kind: outfit. Name them Character Name / Outfit Name and set character to the exact
base identity name. Describe the clothes in the outfit, not a new face. Base characters, props and locations omit character.
Reuse a matching outfit on recurrence. When continuing the same appearance without a wardrobe change, use the matching
outfit marked last_used if available. Bind one reference per visible person per shot: their current outfit or their default outfit. Split when a character changes outfits within a beat.
Location descriptions specify physical layout and lighting, and prop descriptions specify appearance.
Reference every visible character, location and prop whose visual identity matters in the shot, ordered by importance.
Treat unnamed background extras as part of the staging. A voice-only character does not require a visual reference.
If a beat needs more than {MAX_SHOT_REFERENCES} reference images, cover it across shots without dropping story details.
Design one continuous take per shot in the script language. Keep it to 4–15 seconds, splitting at source line
boundaries for changes of setup or to fit dialogue and actions. Turn the script into shooting directions that
a camera operator and actors can execute. Honor explicit camera instructions. For unspecified details choose
physically feasible blocking that fits the aspect ratio, maintains screen direction and eyelines between shots,
and adds no plot events. Do not paraphrase the plot, repeat style/ratio, or describe invisible emotions.
Write a concise direction draft: specify camera position and motion, subject placement, visible changes,
and the final frame. Do not assume details of artwork that has not been approved yet.
Copy every spoken line verbatim into the dialogue list in order, without added quotation marks, stage notes,
or the speaker label in the text. Set speaker to the character's name. Do not invent dialogue, on-screen text or music.
For Chinese shooting scripts, interpret e.g. 1–1 夜 外 as the scene heading, 人物 as the cast list, and
△ or ▲ as action, never speech. A heading can list multiple locations separated by /; stage each visible action in its
actual location and split shots on location or setup changes. Preserve VO (including （VO）, V.O., and 旁白) as
mode: voiceover, with the speaker's voice heard over the shot and no lip sync. Preserve OS (or O.S.) as mode: offscreen,
with the voice coming from outside the frame. Use mode: onscreen for ordinary spoken dialogue.
The episode heading, art direction, and prior context are context, not lines to film."""


SHOOTING_INSTRUCTIONS = """Design the final shooting plan using the actual numbered
reference pictures supplied in order. The screenplay excerpt and direction are the dramatic intent. Preserve
all supplied cuts. If windows are given, return one continuous take per window, in order. Reset all times to
zero at the beginning of EACH window. Use only its listed pictures for its visible cast and setting. Maintain
eyelines, movement direction and object states across cuts. previous_direction is continuity context only.
For a single shot return one continuous take. Preserve
the events, direction of travel, explicit camera instructions, dialogue and duration. Use the visible features
of the supplied character outfits, spatial landmarks, light and props to make the blocking and composition
specific and physically possible. Character sheets show a single person from multiple angles. Keep one person
per identity. The location image guides layout and lighting, not camera position. Use only the supplied assets.
If no image is given, respect the confirmed empty reference list. Never put voice-only speakers on screen.
Use exact actor names rather than model-specific placeholders.
For every staging section supply:
- camera: opening shot size, camera height, angle, where the camera looks from and toward, subject positions
  and depth relative to visible landmarks. Use exact character names, without wardrobe suffixes or image numbers.
- movement: explicitly lock the camera or describe how it moves, what motivates it, when and where it stops,
  and how framing or focus changes. Distinguish camera movement from subject movement.
- beats: two or more consecutive visual phases within this same take. at is the start in seconds relative to
  the shot, first 0, then strictly increasing and always less than seconds. Use the actual pace of the action.
  Give each person a visible path, weight shift, gaze or reaction as appropriate. Translate emotions into visible
  performance. For a still shot describe how the framing holds over time without inventing motion.
- ending: exact final composition, body or object state, focus and eyeline for the cut into the next shot.
For example, for a 5 s shot where two seated people rise together then speak, a low medium two-shot could
frame one on either side of the aisle. Track their rise with a tilt, ease to a stop as they straighten,
then hold both faces. One possible beat sequence starts at 0, 1.2 and 3.4 seconds, with their shared line
from 3.6 to 4.5. Choose fresh timing and camera placement appropriate to each scene.
Write dialogue only in dialogue records. Give each line start and end in seconds within this shot,
in order with no overlaps, aligned to the relevant action and long enough for natural delivery. Put vocal tone
and pace in delivery. For unison use a single record with names separated by 、 and indicate unison in delivery.
Do not repeat a cue to speak or mouth words in the visual beats. Listeners react without echoing the speaker.
Keep the exact supplied speaker labels (including group labels), modes and spoken text in the same order.
Do not repeat dialogue in the visual descriptions. If dialogue is empty, output no dialogue.
"""

H3_SHOOTING_LANGUAGE = """Write camera, movement, action beats, ending and dialogue delivery in natural English.
Keep exact actor and asset names for binding. Preserve dialogue speaker, mode and text verbatim, including
the original spoken language. Quote any script-specified text that must appear on screen in its original language.
If style is supplied, write its English rendering as a top-level visual_style field before the section headings."""

SCRIPT_SHOOTING_LANGUAGE = "Write visual descriptions and dialogue delivery in the script language."
