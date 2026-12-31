"""Compile timed screenplay shots against the actual ordered image uploads."""

import re

from . import h3_segment, native_av, video_prompt
from .script_plan import name_key


def speaker_label(speaker, cast, separator=" and "):
    if name_key(speaker) in cast:
        return cast[name_key(speaker)], False
    names = re.split(r"\s*[、，,／/]+\s*", speaker)
    if len(names) == 1:
        pair = next(((speaker[:i], speaker[i+1:]) for i, char in enumerate(speaker)
                     if char in "与和" and name_key(speaker[:i]) in cast and name_key(speaker[i+1:]) in cast), None)
        if pair:
            names = pair
    return separator.join(cast.get(name_key(name), name) for name in names), len(names) > 1


def dialogue_cue(line, cast, language):
    speaker, together = speaker_label(line["speaker"], cast)
    if line["mode"] == "voiceover":
        source = f"{speaker} (voice-over narration, no lip motion)"
    elif line["mode"] == "offscreen":
        source = f"{speaker} (voice from outside the frame, no visible lip sync)"
    else:
        source = speaker
    verb = "speak in unison" if together else "says"
    words = video_prompt.h3_dialogue_tag(line["text"], language)
    return (f"From {h3_segment.timecode(line['start'])} to {h3_segment.timecode(line['end'])}, "
            f"({line['delivery']}) {source} {verb} {words}")


def actor_name(asset):
    name = asset["name"]
    return re.split(r"[/／]", name, maxsplit=1)[0].strip() if asset["kind"] == "outfit" else name


def timed_video_prompt(run, shot, assets):
    picture = native_av.reference_label(run["video_family"])
    takes = shot.get("takes") or [shot]
    lines = [f"本段 {shot['seconds']} 秒，画幅 {run['ratio']}。"]
    if run["style"]:
        lines.append("影像风格："+run["style"])
    if len(takes) > 1:
        lines.append(video_prompt.DIRECT_CUT_RULE)
    categories = {"character": "人物", "outfit": "人物造型", "location": "场景", "prop": "道具"}
    slots = [(asset, picture.format(index)) for index, asset in enumerate(assets, 1)]
    if slots:
        references = "、".join(f"{label}（{categories[asset['kind']]}定稿）" for asset, label in slots)
        lines.extend(["定稿参考："+references+"。", video_prompt.REFERENCE_RETENTION_RULE])
    if shot["dialogue"]:
        lines.append(f"对白沿用剧本语言（{run['language']}）和原文，仅画内说话者跟随台词对口型。"
                     "画外音只发声，其他人物按分镜动作和表情回应。")
    offset = 0
    parts = shot.get("parts") or []
    for index, take in enumerate(takes):
        seconds = take["seconds"]
        selected = slots
        if len(takes) > 1:
            bound = set(take["references"])
            selected = [(asset, label) for asset, label in slots if asset["id"] in bound]
        cast = {actor_name(asset): label for asset, label in selected if asset["kind"] in {"character", "outfit"}}
        props = {asset["name"]: label for asset, label in selected if asset["kind"] == "prop"}
        locations = {asset["name"]: label for asset, label in selected if asset["kind"] == "location"}
        aliases = {**locations, **props, **cast}
        spoken = [cue["text"] for cue in take["dialogue"]]

        def visual(text):
            text = video_prompt.without_inferred_speech(video_prompt.without_discarded_screen_text(text))
            return video_prompt.rewrite(text, aliases, spoken, cast=cast.values(), props=props.values(),
                                        settings=locations.values(), bound_scene=bool(locations))

        number = parts[index]["number"] if index < len(parts) else shot.get("number", 1) + index
        lines.append(f"镜头 {number}（{offset:g}–{offset + seconds:g} 秒）："+("切到新机位。" if index else ""))
        if selected:
            lines.append("本镜参考 "+"、".join(label for _, label in selected)+"。")
        if cast:
            lines.append("画内主要角色只限 "+"、".join(cast.values())+"。每名角色只出现一次。")
        staging = take["staging"]
        lines.extend(["起幅："+visual(staging["camera"]), "运镜："+visual(staging["movement"])])
        beats = staging["beats"]
        for beat, end in zip(beats, [beat["at"] for beat in beats[1:]] + [seconds]):
            lines.append(f"{offset + beat['at']:g}–{offset + end:g} 秒："+visual(beat["action"]))
        lines.append("落幅："+visual(staging["ending"]))
        speakers = {name_key(name): label for name, label in cast.items()}
        for cue in take["dialogue"]:
            speaker, together = speaker_label(cue["speaker"], speakers if cue["mode"] == "onscreen" else {}, "、")
            mode = {"voiceover": "旁白", "offscreen": "画外音", "onscreen": "画内对白"}[cue["mode"]]
            verb = "齐说" if together else "说"
            lines.append(f"对白（{offset + cue['start']:g}–{offset + cue['end']:g} 秒）"
                         f" {speaker}（{mode}，{cue['delivery']}）{verb}：“{cue['text']}”")
        offset += seconds
    if not shot["dialogue"]:
        lines.append("本段无对白，只保留环境声和动作声。")
    lines.append(native_av.VIDEO_OUTPUT_RULE)
    return "\n".join(lines)


def shooting_prompt(run, shot, assets):
    family = run["video_family"]
    if family != "minimax-h3":
        return timed_video_prompt(run, shot, assets)
    picture = native_av.reference_label(family)
    takes = shot.get("takes") or [shot]
    cast, names, definitions, retained = {}, {}, [], []
    for index, asset in enumerate(assets, 1):
        kind, name = asset["kind"], asset["name"]
        label = picture.format(index)
        if kind in {"character", "outfit"}:
            actor = actor_name(asset)
            subject = f"<Subject {len(cast)+1}>"
            cast[name_key(actor)] = names[actor] = subject
            definitions.append(f"{subject} is {actor} from {label}, wearing the reference outfit.")
            retained.append(f"{label} ({name}) — preserve the face, build, hair and clothing of {subject}.")
        elif kind == "location":
            retained.append(f"{label} ({name}) — use the set layout and landmarks, with the camera as directed below.")
        else:
            retained.append(f"{label} ({name}) — preserve the prop's shape, scale and markings.")

    # Substitute only in visual prose. Speaker names and quoted words are handled separately.
    def actor_pattern(name):
        # Avoid e.g. Ann inside Anna, or 路人1 inside 路人10.
        left = r"(?<![A-Za-z0-9])" if name[0].isascii() else ""
        right = r"(?![A-Za-z0-9])" if name[-1].isascii() else ""
        return left + re.escape(name) + right

    pattern = re.compile("|".join(actor_pattern(name) for name in sorted(names, key=len, reverse=True))) if names else None

    def visual(text):
        return pattern.sub(lambda match: names[match[0]], text) if pattern else text

    cuts = "one continuous take" if len(takes)==1 else f"{len(takes)} shots with direct cuts at the marked times"
    style = shot.get("visual_style") or run["style"]
    summary = f"{shot['seconds']} seconds, {run['ratio']}, {cuts}. {style}".strip()
    lines = []
    if definitions:
        lines.extend(["subject_definitions:", *definitions])
    lines.extend(["summary:", ("[reference generation] " if assets else "") + summary])
    if retained:
        lines.extend(["retention_analysis:", *retained])
    lines.append("detailed_description:")
    lines.extend(video_prompt.h3_visual_rules(has_location=any(a["kind"]=="location" for a in assets),
                                             has_dialogue=bool(shot["dialogue"])))
    offset = 0
    for index,take in enumerate(takes,1):
        staging = take["staging"]
        header = "[Shot 1]" if index==1 else f"[Shot {index}] At {h3_segment.timecode(offset)}, cut directly."
        lines.extend([header+" "+visual(staging["camera"]), "Camera movement: "+visual(staging["movement"])])
        if len(takes)>1:
            slots = [picture.format(i) for i,asset in enumerate(assets,1) if asset["id"] in take["references"]]
            lines.append("References for this shot only: "+", ".join(slots)+".")
        events = []
        beats = staging["beats"]
        for beat, end in zip(beats, [b["at"] for b in beats[1:]] + [take["seconds"]]):
            events.append((beat["at"], f"From {h3_segment.timecode(offset+beat['at'])} to {h3_segment.timecode(offset+end)}, "
                           + visual(beat["action"])))
        for line in take["dialogue"]:
            timed = dict(line,start=line["start"]+offset,end=line["end"]+offset)
            events.append((line["start"], dialogue_cue(timed, cast, run["language"])))
        lines.extend(text for _, text in sorted(events, key=lambda item: item[0]))
        lines.append("End frame: " + visual(staging["ending"]))
        offset += take["seconds"]
    if shot["dialogue"]:
        lines.append("Only the named on-screen speakers lip-sync during their lines. Listeners never echo them.")
    else:
        lines.append("No spoken dialogue.")
    lines.extend([video_prompt.H3_AUDIO_RULE, video_prompt.H3_NO_SOUNDSCAPE, video_prompt.H3_NO_MUSIC])
    return "\n".join(lines)
