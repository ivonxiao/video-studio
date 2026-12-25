"""Analyze the exact generation window and return the H3 prompt as plain text."""

import math
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2

from . import dialogue_timing, video_prompt
from .llm_usage import check_run_active
from .model_text import ModelTextError
from .render_media import FPS
from .render_services import ServiceFailure
from .source_shots import H3_CONTACT_SHEET_CELLS, sample_grid


INSTRUCTIONS = f"""Write the final MiniMax H3 Ref2VA submission prompt in plain text and natural English.
The numbered pictures are the actual approved reference files in upload order. The separately labelled
source contact sheets are evidence only and have no Picture number. Use the source frames to stage the
video. Use the approved pictures for appearance, wardrobe, scenery, props and any specified keyframe.
The listed shots are the exact output intervals. Read the source cells left to right and top to bottom,
using the output times printed above them. Ignore blank cells. Describe only the visible portion of each
action in its listed interval. A shot can begin or end in the middle of motion. Compare its first,
intermediate and final frames for each moving subject. Even a short last shot can contain a visible
approach, change in distance, entry or turn. State how far the visible motion gets by the last frame.
Keep actions beyond the current interval out. Distinguish each person's movement, timing and direction.
Match the source's screen-time pacing. For a multi-phase movement, compare consecutive sampled poses
to establish the onset, major changes of support or direction, mid-motion positions, and settling.
Give these phases their observed time ranges or milestones in natural English within the same shot.
Preserve a continuous motion across changing poses and use a hold only when the frames show one.
Describe where movement accelerates, slows, or stays visibly suspended. Preserve the amount of playback
time spent in each phase. Use the supplied sampled timecodes as evidence. Avoid replacing an extended
visible phase with one immediate action, or inserting a pause, repeated attempt, or extra movement.
For consequential actions such as a fall, recoil, stumble, or dropped object, describe the visible
cause and effect in order: who or what initiates the action, how the affected person or object
responds (for example, absorbs a hit or loses support), and how the movement ends. Preserve the
visible timing and direction so the outcome follows naturally. If contact is occluded or the cause
is outside the listed interval, describe the visible motion and reaction without inventing a cause
or specifying an unseen point of contact.
For shots with required interior time landmarks, include at least that many distinct interior clock
times in the shot's prose. For a static shot, use the interior times to describe its sustained hold.
Write these as part of the existing shot, for example "By 00:05.250, the curtain is halfway open.
From 00:06.000 to 00:07.250 it continues to drift left." Use MM:SS.mmm. Keep cut headings unchanged.
Establish the camera and relevant subjects on specific sides of visible boundaries, such as doors,
fences and walls, when those sides are relevant and supported by the frames. During motion near a
boundary, anchor the starting place, visible path, and ending place to the correct side. If a boundary
constrains movement or separates subjects, describe its relevant observed state and whether the
subject stops before it or crosses it. Keep boundary states and sides consistent across cuts unless
the source shows a change. A frame edge is part of the image and does not imply a doorway or a
physical crossing. Keep the source camera side and angle even if a location reference has another view.
Describe camera motion naturally within the shot, with its visible type, direction, and any meaningful
change in framing or speed. Distinguish motion of the camera from movement of the subject.
Use the supplied dialogue start and end times on the output timeline. Put both times immediately
before the speaker and the verbatim <d> tag in the same sentence, using “From START to END”.
Write each scripted utterance once. If the line continues over a cut, keep the full time window with
its single tag and describe the continuation in the next shot without repeating the line.
For each line with speaker_references, define the speaker's Subject using one of those approved
Pictures as its first Picture source. For a contact sheet, write "<Picture N>, tile M" with the
supplied numbers. Introduce that line with "<Subject N> says " immediately before its <d> tag,
using the Subject defined for that speaker. Each line's voice and speech articulation belong only to
its assigned speaker during that line. Include any vocal delivery, such as shouting or whispering,
in the same timed sentence as its <d> tag. Use surrounding prose for visible action and leave out
any separate cue to vocalize. Other people keep their natural expressions and do not mouth
or echo the words. Describe a visible listener's reaction through gaze, a pause, or head and body
movement when supported by the source. Leave ordinary mouth posture out of the prose, including
lip poses while listening and incidental mouth movements before or after speaking.
If the speaker's mouth is off-screen or obscured, state where the voice is heard from and keep the
mouth out of view. Preserve a separate mouth action only when the frames clearly show an independent
event with a distinct effect, such as exhaling visible smoke, at its observed time.
Ignore dialogue, narration, translation and sound-effect subtitles, as well as watermarks and promotional text.
Keep source text that carries story information, including on-screen character introductions and relationships,
dates, times, elapsed time, locations, explanatory cards and meaningful writing on objects or screens.
In each relevant shot, quote the exact text to render in the supplied target locale and format dates, times and
numbers for the target country. Use the approved character names, including when the text names someone off-screen.
Preserve the facts, placement, and visible interval of the writing. Adapt typography and reading direction
to the target language and keep in-world text on its carrier.
Do not invent unreadable text. Keep on-screen writing visual only, with no <d> tag. Use only the supplied
audio-based dialogue track for spoken words, speakers and speech timing.
Omit ambient sound, sound effects, and music throughout the prompt. Write spoken dialogue only
inside the supplied <d> tags in the relevant shots. Keep overall_soundscape set to N/A even when
the segment has scripted dialogue.

Return only the prompt, in this layout:
subject_definitions:
<Subject 1> is the shop attendant in <Picture 1>, wearing the reference outfit.
summary:
[reference generation] A short summary of this output window.
retention_analysis:
State what the used references contribute, and where.
detailed_description:
[Shot 1] Write the opening composition and the visible sequence of events in the first interval.
[Shot 2] At 00:02.500, describe the next interval in the same way.
{video_prompt.H3_NO_SOUNDSCAPE}
{video_prompt.H3_NO_MUSIC}

Use the exact supplied shot headings at the start of lines. Write the first without a timestamp.
Define each used Subject once, using natural phrases that cite its Picture source, then refer to the
Subject in the shots. Write the literal angle brackets around every numbered subject label in the
definitions, summary, retention analysis and shots. For example, write "<Subject 1> turns toward the
door." Use the actual content of the supplied pictures. Mention standalone Pictures for shot-specific
keyframes. If a picture is a contact sheet, identify the tile specified for the asset. Keep actions in the
shot descriptions. Use only the provided Picture slots. Omit unused assets and empty optional sections."""


DETAIL = re.compile(r"(?m)^detailed_description:[ \t]*")
SHOT = re.compile(r"(?m)^\[Shot (\d+)\](?: At (\d{2}:\d{2}\.\d{3}),)?[ \t]+(?=\S)")
CLOCK = re.compile(r"(?<![\d:])\d{2}:[0-5]\d\.\d{3}(?!\d)")
SUBJECT_LABEL = re.compile(r"(?<![\w<])Subject[ \t]+([1-9][0-9]*)(?![\w>])")
SUBJECT_TAG = re.compile(r"<Subject [1-9][0-9]*>")
SUBJECT_DEFINITIONS = re.compile(r"(?ms)^subject_definitions:[ \t]*(.*?)(?=^[a-z_]+:[ \t]*|\Z)")
SPEAKER_PREFIX = re.compile(r"(<Subject [1-9][0-9]*>)(?:[ \t]+\(S\d+\))?[ \t]+"
                            r"(?:says|asks|answers|replies|adds|shouts|whispers)[:,]?[ \t]*$",re.I)
PICTURE_SOURCE = re.compile(r"(<Picture [1-9][0-9]*>)(?:,?[ \t]+tile[ \t]+([1-9][0-9]*))?")


def is_prompt(text):
    return bool(text.lstrip().startswith(("subject_definitions:", "summary:", "detailed_description:"))
                and DETAIL.search(text))


def normalize_subject_labels(text):
    pieces=video_prompt._QUOTED.split(text)
    for index in range(0,len(pieces),2):
        pieces[index]=SUBJECT_LABEL.sub(lambda match:f"<Subject {match[1]}>",pieces[index])
    return "".join(pieces)


def validate_dialogue_speakers(text,dialogue,*,strict=False):
    if not any(cue.get("speaker_references") for cue in dialogue):
        return
    definitions=SUBJECT_DEFINITIONS.search(text)
    sources={}
    for line in definitions[1].splitlines() if definitions else ():
        if subject:=SUBJECT_TAG.match(line.strip()):
            sources.setdefault(subject[0],[]).extend(
                (picture,int(tile) if tile else None) for picture,tile in PICTURE_SOURCE.findall(line))
    for n,(cue,quote) in enumerate(zip(dialogue,video_prompt.spoken_quotes(text,h3=True)),1):
        if not (references:=cue.get("speaker_references")):
            continue
        prefix=text[text.rfind("\n",0,quote.start())+1:quote.start()]
        speaker=SPEAKER_PREFIX.search(prefix)
        if not speaker and not strict:
            continue
        approved={(ref["label"],ref.get("tile")) for ref in references}
        cited=sources.get(speaker[1],[]) if speaker else []
        if approved.intersection(cited[:1] if strict else cited):
            continue
        allowed=", ".join(ref["label"]+(f", tile {ref['tile']}" if ref.get("tile") else "")
                          for ref in references)
        raise ModelTextError(f"Dialogue line {n} belongs to {cue['speaker']} ({allowed}). "
                             "Use the Subject defined from that reference immediately before the <d> tag.")


@dataclass(frozen=True)
class H3SegmentPrompt:
    text: str

    @classmethod
    def parse_model_text(cls,text,context):
        text=text.strip()
        if text.startswith("\x60\x60\x60") and text.endswith("\x60\x60\x60"):
            text=text.partition("\n")[2].removesuffix("\x60\x60\x60").strip()
        if not is_prompt(text) or "\noverall_soundscape:" not in text or "\nnon_diegetic_music:" not in text:
            raise ModelTextError("Return the H3 prompt with detailed_description, overall_soundscape and non_diegetic_music.")
        text=video_prompt.h3_dialogue_only(normalize_subject_labels(text))
        definitions=SUBJECT_DEFINITIONS.search(text)
        lines=definitions[1].splitlines() if definitions else ()
        defined={match[0] for line in lines if (match:=SUBJECT_TAG.match(line.strip()))}
        used_subjects={label for part in video_prompt._QUOTED.split(text)[::2] for label in SUBJECT_TAG.findall(part)}
        if missing:=used_subjects-defined:
            raise ModelTextError("Define each subject before using its label. Missing: "+", ".join(sorted(missing)))
        detail=DETAIL.search(text)
        visual=text[detail.end():].partition("\noverall_soundscape:")[0]
        dialogue=context.get("dialogue",[])
        dialogue_times={cue[key] for cue in dialogue for key in ("start","end") if key in cue}
        if "dialogue" in context:
            quotes=video_prompt.spoken_quotes(text,h3=True)
            if [match[0] for match in quotes]!=[cue["tag"] for cue in dialogue]:
                raise ModelTextError("Copy the supplied <d> dialogue tags exactly once and in order.")
            validate_dialogue_speakers(text,dialogue,strict=True)
            for n,(cue,quote) in enumerate(zip(dialogue,quotes),1):
                start,end=cue.get("start"),cue.get("end")
                if start is None or end is None:
                    continue
                prefix=text[text.rfind("\n",0,quote.start())+1:quote.start()]
                if CLOCK.findall(prefix)[-2:]!=[start,end]:
                    raise ModelTextError(f"Put 'From {start} to {end}' before the speaker and <d> tag for dialogue line {n}.")
        headings=list(SHOT.finditer(visual))
        shots=[(int(match[1]),match[2] or "") for match in headings]
        if "shots" in context:
            expected=[(n,shot["time"] if n>1 else "") for n,shot in enumerate(context["shots"],1)]
            if shots!=expected:
                raise ModelTextError("Use every supplied shot heading and its exact cut time, in order.")
            ends=[match.start() for match in headings[1:]]+[len(visual)]
            for n,(heading,end,window) in enumerate(zip(headings,ends,context["shots"]),1):
                if minimum:=window.get("required_interior_times",0):
                    prose=video_prompt._QUOTED.sub("",visual[heading.end():end])
                    clocks=set(CLOCK.findall(prose))
                    if any(not window["time"]<=clock<=window["end"] for clock in clocks-dialogue_times):
                        raise ModelTextError(f"Keep [Shot {n}] timing landmarks within {window['time']}–{window['end']}.")
                    interior={clock for clock in clocks if window["time"]<clock<window["end"]}
                    if len(interior)<minimum:
                        raise ModelTextError(f"Use at least {minimum} distinct interior source times in [Shot {n}] to describe its pacing.")
        elif not shots or [number for number,_ in shots]!=list(range(1,len(shots)+1)):
            raise ModelTextError("Use consecutive shot headings starting with [Shot 1].")
        available={ref["label"] for ref in context["references"]}
        used=set(re.findall(r"<Picture[^<>\n]*>",text))
        if extra:=used-available:
            raise ModelTextError("Use only the supplied Picture labels. Unknown: "+", ".join(sorted(extra)))
        return cls(text)


def timecode(seconds):
    minutes,millis=divmod(round(seconds*1000),60000)
    return f"{minutes:02d}:{millis/1000:06.3f}"


def shot_windows(ep,job,plan):
    start=job["start"]
    stop=start+job["frames"]
    cuts={start,stop}
    for index in job["shots"]:
        clip=ep["clips"][index]
        if (clip.get("source_reading") or {}).get("transition_from_previous")!="continuous":
            cuts.add(clip["start"])
        cuts.update(clip.get("internal_cuts",()))
    boundaries=sorted(frame for frame in cuts if start<=frame<=stop)
    def at(frame):
        if points:=plan.get("time_map"):
            return dialogue_timing.output_time(points,frame/FPS)
        return (frame-start)*job["duration"]/job["frames"]
    return [
        dict(first_frame=left,last_frame=right-1,time=timecode(at(left)),end=timecode(at(right)),
             heading=f"[Shot {n}] At {timecode(at(left))}," if n>1 else "[Shot 1]")
        for n,(left,right) in enumerate(zip(boundaries,boundaries[1:]),1)
    ],at


def source_frames(shots,sample_fps):
    start,stop=shots[0]["first_frame"],shots[-1]["last_frame"]+1
    sample_fps=sample_fps or 4
    density=max(1,sample_fps/4)
    uniform_budget=math.ceil(84*density)
    step=max(1,round(FPS/sample_fps),math.ceil((stop-start)/uniform_budget))
    frames=set(range(start,stop,step))
    edge_window=3*FPS//4
    edge_step=max(1,3/density)
    edge_offsets=[int(i*edge_step) for i in range(math.ceil(edge_window/edge_step))]
    for shot in shots:
        left,right=shot["first_frame"],shot["last_frame"]
        frames.update((left,right))
        if right-left<FPS or left==start or right==stop-1:
            for offset in edge_offsets:
                if offset<min(edge_window,right-left+1):
                    frames.update((left+offset,right-offset))
    return sorted(frames)


def write_prompt(config,ask,source,context,reference_files,at,sample_fps):
    samples=source_frames(context["shots"],sample_fps)
    shots=[]
    for shot in context["shots"]:
        first,last=shot["first_frame"],shot["last_frame"]
        evidence=[timecode(at(frame)) for frame in samples if first<=frame<=last]
        duration=at(last+1)-at(first)
        minimum=0
        if duration>=4 and len(evidence)>=4:
            minimum=3 if duration>=6 else 2
        shots.append(dict(shot,sampled_timecodes=evidence,required_interior_times=minimum))
    context=dict(context,shots=shots,dialogue=[
        dict(cue,start=timecode(cue["start"]),end=timecode(cue["end"])) for cue in context.get("dialogue",[])
    ])
    with TemporaryDirectory() as temp:
        pictures=[(f"{ref['label']} approved reference",image)
                  for ref,image in zip(context["references"],reference_files,strict=True)]
        stream=cv2.VideoCapture(str(source))
        try:
            for offset in range(0,len(samples),H3_CONTACT_SHEET_CELLS):
                check_run_active()
                group=samples[offset:offset+H3_CONTACT_SHEET_CELLS]
                frames=[]
                for index in group:
                    stream.set(cv2.CAP_PROP_POS_FRAMES,index)
                    ok,frame=stream.read()
                    if not ok:
                        raise ServiceFailure(f"读不到原片第 {index} 帧，无法解析本段提示词")
                    height,width=frame.shape[:2]
                    scale=min(1,420/max(width,height))
                    frames.append(cv2.resize(frame,(max(1,round(width*scale)),max(1,round(height*scale))),
                                             interpolation=cv2.INTER_AREA))
                sheet=Path(temp)/f"source-{offset+1}.jpg"
                grid=sample_grid(frames,[at(index) for index in group],first_sample=offset+1)
                if not cv2.imwrite(str(sheet),grid,[cv2.IMWRITE_JPEG_QUALITY,87]):
                    raise ServiceFailure("分段采样图无法写入")
                pictures.append((f"Source cells {offset+1}–{offset+len(group)}, labelled with output seconds.",sheet))
        finally:
            stream.release()
        return ask(config,INSTRUCTIONS,context,pictures,H3SegmentPrompt).text
