"""Plan native audiovisual generations against the preserved source timeline."""
import math
import re
import subprocess
from copy import deepcopy
from tempfile import TemporaryDirectory
from pathlib import Path
from pydantic import Field
from .brand_design import BRAND_RULE, brand_guide
from .source_shots import reconcile_cast, section_ranges, timeline
from .domain import StrictModel
from .llm_usage import check_run_active
from . import render_media as media, storyboard, currency, video_prompt, character_names, wearable_continuity, speech_fit, dialogue_timing
from .render_services import Rejected, ServiceFailure, VIDEO_LIMITS


STORYBOARD_FORMAT = 3
VIDEO_PROMPT_FORMAT = 25
SHORT_DRAFT_MERGE_SECONDS = 5
LOCALIZATION_PREFIX = "项目本地化要求 · "
SOURCE_BACKGROUND_PREFIX = "原作剧情背景"
LEGACY_SUBTITLE_RULE = "成片要求：全片禁止输出任何语言的字幕，包括对白字幕、旁白字幕、翻译字幕和音效字幕。台词仅通过声音呈现；参考画面已有的字幕也须去除。保留剧情需要的招牌、信件、手机屏幕等场景内文字。"
VIDEO_OUTPUT_RULE = (
    "成片要求：全程输出纯画面，禁止出现任何语言的字幕或文字叠加，包括对白字幕、旁白字幕、翻译字幕、"
    "音效字幕、人物姓名条、标题卡和角标。参考素材中已有的叠字和字幕也须去除。"
    "招牌、信件或手机屏幕上与剧情有关的文字仅在对应实物上呈现。"
    "全程禁止背景音乐（BGM）和任何配乐，包括片头、转场和片尾音乐。"
    "只保留分镜指定的对白、旁白、现场环境声和动作声。此要求适用于所有镜头和参考素材。"
)


def final_video_prompt(text, *, target=None):
    # Older editable drafts included a brand instruction that implied subtitles.
    text=text.replace("Apply the same substitutions to any legacy quoted brand in spoken dialogue or subtitles.",
                      "Apply the same substitutions to any legacy quoted brand in spoken dialogue.")
    first,_,rest=text.partition("\n")
    if first in (LEGACY_SUBTITLE_RULE,VIDEO_OUTPUT_RULE):
        text=rest
    text="\n".join(line for line in text.split("\n") if not line.lstrip().startswith(SOURCE_BACKGROUND_PREFIX))
    if target:
        rule=(f"{LOCALIZATION_PREFIX}目标市场 {target['country']}，目标语言 {target['locale']}。"
              "按当地生活环境和剧情年代呈现人物造型、场景和道具。"
              "剧情、动作、反应、人物出入场和镜头顺序严格遵循本段分镜与对白。只呈现本镜明确写出的事件和动作，"
              "禁止增添或补演未写明的动机、动作、交接结果和过渡镜头，也不重复已完成的动作。缺少细节时沿用已明确的画面状态。"
              "同一角色在连续镜头中沿用所绑定稿的脸、发型、体型和整套服装。只有明确换装时才改变造型。"
              "对白只使用目标语言，按对白安排的说话人和时段，逐句准确、清楚地说出引号内的台词。"
              "镜头动作仅提供表演与构图，未安排台词的时间只保留环境声与动作声，不即兴补说或提前说下一镜的台词。"
              "剧情需要的实物文字使用目标语言和当地书写习惯。")
        body=[line for line in text.splitlines() if not line.startswith(LOCALIZATION_PREFIX)]
        text="\n".join([rule,*body])
    return VIDEO_OUTPUT_RULE+"\n"+text if text else VIDEO_OUTPUT_RULE


class MissingServices(ServiceFailure):
    def __init__(self,*names):
        self.names=list(names)
        super().__init__("请在制作模型中补全所需接口，再继续当前任务。")


class Line(StrictModel):
    index: int
    speaker: str = Field(min_length=1,max_length=60)
    text: str = Field(min_length=1,max_length=1000)
    speaker_id: str | None = Field(default=None,max_length=72)


class Translation(StrictModel):
    lines: list[Line]


class LocalizedNameLine(Line):
    implicit_names: list[str] = Field(default_factory=list,max_length=16)


class LocalizedNameDialogue(StrictModel):
    lines: list[LocalizedNameLine]


def subtitles(source):
    streams=media.probe(source,"-select_streams","s","-show_streams")["streams"]
    track=next((s for s in streams if s["codec_name"] in {"subrip","ass","ssa","mov_text","webvtt","text"}),None)
    if not track:return None
    raw=subprocess.run(["ffmpeg","-nostdin","-v","error","-i",str(source),"-map",f"0:{track['index']}",
        "-f","srt","-"],capture_output=True,check=True,text=True,timeout=120).stdout
    def seconds(t):
        h,m,s=t.replace(",",".").split(":")
        return int(h)*3600+int(m)*60+float(s)
    cues=[]
    for block in re.split(r"\n\s*\n",raw.strip()):
        lines=block.splitlines()
        if len(lines)>=3 and " --> " in lines[1]:
            a,b=lines[1].split(" --> ")
            value=re.sub("<[^>]+>",""," ".join(lines[2:])).strip()
            if value:cues.append(dict(start=seconds(a),end=seconds(b),text=value))
    return cues or None


def prepare_dialogue(manager,run,root,services,config,ask):
    for ep in run["episodes"]:
        if "lines" in ep:continue
        if not ep["audio"]:
            ep["lines"]=[]
            continue
        if "source_lines" not in ep:
            original=manager.store.path/"videos"/run["project_id"]/(ep["id"]+ep["extension"])
            cues=subtitles(original)
            if cues is None:
                if not services.keys.get("speech") or not services.profile.speech_model:
                    raise MissingServices("speech")
                duration=ep["frames"]/media.FPS
                for start in range(ep.get("transcribed_to",0),math.ceil(duration),300):
                    with TemporaryDirectory(dir=root/ep["id"]) as tmp:
                        audio=Path(tmp)/"speech.mp3"
                        subprocess.run(["ffmpeg","-nostdin","-v","error","-ss",str(start),"-i",str(root/ep["id"]/"source.mp4"),
                            "-t","300","-vn","-ac","1","-ar","16000","-b:a","64k",str(audio)],check=True,timeout=180)
                        rows=services.transcribe(audio)
                    chunk=[]
                    for c in rows:
                        value=c["text"].strip()
                        a,b=float(c["start"]),float(c["end"])
                        if not math.isfinite(a+b) or a<0 or b<=a:raise ServiceFailure("台词时间戳无效")
                        if value and start+a<duration:chunk.append(dict(start=start+a,end=min(duration,start+b),text=value))
                    ep.setdefault("transcribed",[]).extend(chunk)
                    ep["transcribed_to"]=start+300
                    manager.save(run)
                cues=ep.pop("transcribed",[])
            ep["source_lines"]=cues
            manager.save(run)
    character_names.prepare(manager,run,config,ask)
    character_names.prepare_dialogue_names(manager,run,config,ask)
    names=character_names.Names(run)
    for ep in run["episodes"]:
        if "lines" in ep:
            continue
        translated=ep.setdefault("translated",[])
        for previous in translated:
            speaker,role=names.speaker(previous["speaker"],previous.get("speaker_id"))
            previous.update(text=names.replace(previous["text"]),speaker=speaker,speaker_id=role)
        while len(translated)<len(ep["source_lines"]):
            i=len(translated)
            chunk=ep["source_lines"][i:i+24]
            hints=[s for s in run["agent"]["staging"] if s["episode"]==ep["id"] and
                   chunk[0]["start"]-1<=s["sample"]/media.FPS<=chunk[-1]["end"]+1]
            rows=ask(config,"Translate each source line into the target locale for a short drama. "
                "Write the line as a local speaker would say it in this situation. Localize idioms, honorifics, family terms and register, "
                "preserving respect, relationships, emotion and plot facts without carrying over word order or stacking translated titles. "
                "Keep the line concise enough to speak in the available time. "
                "Use the locked localized character names for spoken mentions of the matching person, including appropriate given-name and honorific forms. "
                "Keep generic titles and family forms of address where the source does not use a personal name. "
                "Set speaker_id to the supplied role_id only when evidence identifies the speaker. Entries marked dialogue_only "
                "are for spoken mentions and are not speaker IDs. Leave speaker_id null when unknown. "
                "Return each supplied index once. Paraphrase incidental real brands, and use the assigned fictional brand name for essential mentions. "+brand_guide(run),
                dict(locale=run["locale"],country=run["country"],context=translated[-3:],
                     cast=[a["name"] for a in run["agent"]["assets"] if a["kind"]=="characters" and not a.get("parent")],
                     character_names=names.context(run,ep["id"],chunk),
                     visuals=[s["note"] for s in hints],lines=[dict(index=i+j,**c) for j,c in enumerate(chunk)]),[],Translation)
            values=sorted(rows.lines,key=lambda v:v.index)
            if [v.index for v in values]!=list(range(i,i+len(chunk))):raise ServiceFailure("翻译台词未完整对应原片")
            for cue,line in zip(chunk,values):
                speaker,role_id=names.speaker(line.speaker,line.speaker_id)
                translated.append(dict(start=cue["start"],end=cue["end"],text=names.replace(line.text),
                                       speaker=speaker,speaker_id=role_id))
            manager.save(run)
        ep["lines"]=ep.pop("translated")
        ep["dialogue_names_applied_signature"]=character_names.dialogue_signature(ep)
        manager.save(run)
    run["character_names_applied"]=True
    manager.save(run)


def localize_prepared_dialogue(manager,run,directory,config,ask,*,gateway=False):
    character_names.prepare(manager,run,config,ask)
    character_names.prepare_dialogue_names(manager,run,config,ask)
    staged=deepcopy(run)
    names=character_names.Names(staged)
    changed=0
    for original,episode in zip(run["episodes"],staged["episodes"]):
        source=episode.get("source_lines",[])
        lines=episode.get("lines",[])
        for line in lines:
            speaker,role=names.speaker(line["speaker"],line.get("speaker_id"))
            line.update(speaker=speaker,speaker_id=role,text=names.replace(line["text"]))
            if line.get("before_speech_fit"):
                line["before_speech_fit"]=names.replace(line["before_speech_fit"])
        mentions={i:names.mentions(row["text"]) for i,row in enumerate(source[:len(lines)])}
        rephrase=character_names.needs_dialogue_application(episode)
        affected=[i for i,(old,new) in enumerate(zip(original.get("lines",[]),lines)) if i in mentions
                  and (old["text"]!=new["text"] or rephrase and mentions[i])]
        accepted=True
        for start in range(0,len(affected),24):
            chunk=affected[start:start+24]
            result=ask(config,"Polish these existing localized lines for natural spoken dialogue in the target market. "
                "Keep their intent, plot facts, speaker and addressee. Use how people in this relationship would actually address each other. "
                "Replace phonetic or reordered original names using the supplied source-to-target names, even when the previous "
                "translation spelled a name differently. Say the full localized name when the source says the full name. "
                "Use an appropriate given name or form of address with a nickname or title, based on the relationship. "
                "A pronoun or a term of affection can naturally stand in for a self-reference or familiar address. "
                "If you use one instead of a name, list that person's full localized name in implicit_names for the line. "
                "Drop literal or stacked honorifics when the source does not use them. Be concise and keep each line separate. "
                "Return the supplied indices and speakers.",
                dict(country=run["country"],locale=run["locale"],
                     lines=[dict(index=i,source=source[i]["text"],speaker=lines[i]["speaker"],text=lines[i]["text"],
                                 names=mentions[i],seconds=round(source[i]["end"]-source[i]["start"],2)) for i in chunk]),[],LocalizedNameDialogue)
            values={row.index:row for row in result.lines}
            if len(values)!=len(result.lines) or set(values)!=set(chunk):
                accepted=False
                continue
            for i in chunk:
                text=names.replace(values[i].text.strip())
                if text and all(name["name"] in values[i].implicit_names or
                                any(form in text for form in (name.get("name"),name.get("given"),name.get("address")) if form)
                                for name in mentions[i]):
                    lines[i]["text"]=text
                else:
                    accepted=False
        if accepted and rephrase:
            episode["dialogue_names_applied_signature"]=character_names.dialogue_signature(episode)
        revised={old["text"]:new["text"] for old,new in zip(original.get("lines",[]),episode.get("lines",[]))
                 if old["text"]!=new["text"]}
        changed+=sum(old["text"]!=new["text"] for old,new in zip(original.get("lines",[]),lines))
        for slot,prompt in episode.get("prompt_edits",{}).items():
            for quote in reversed(video_prompt.spoken_quotes(prompt)):
                current=quote[0][1:-1]
                text=revised.get(current,names.replace(current))
                if text!=current:
                    prompt=video_prompt.replace_spoken_quote(prompt,quote,text) or prompt
            episode["prompt_edits"][slot]=prompt
        if episode.get("jobs") and (episode.get("lines")!=original.get("lines") or
                                    episode.get("prompt_edits")!=original.get("prompt_edits")):
            for i,(job,cues) in enumerate(zip(episode["jobs"],dialogue_by_job(episode))):
                job["prompt"],_=job_request(staged,episode,directory/episode["id"],job,i,cues,preview=True,gateway=gateway)
                job["prompt_format"]=VIDEO_PROMPT_FORMAT
    staged["board"]["revision"]+=1
    check_run_active()
    run.update(staged)
    return changed


def conflicting_looks(left,right,parents):
    looks={parents[key]:key for key in left if parents.get(key)}
    return any(parents.get(key) in looks and looks[parents[key]]!=key for key in right)


def plan_jobs(ep,family,assets):
    low,high,limit=VIDEO_LIMITS[family]
    ceiling=high*media.FPS
    parents={a["candidate"]:a.get("parent") for a in assets}
    characters={a["candidate"] for a in assets if a.get("kind")=="characters"}
    jobs=[]
    atom=None
    def commit():
        if atom:
            atom["duration"]=max(low,math.ceil(atom["frames"]/media.FPS))
            jobs.append(atom)
    cues=ep.get("lines",[])
    def in_speech(frame):
        return any(c["start"]<frame/media.FPS<c["end"] for c in cues)
    for index,c in enumerate(ep["clips"]):
        sections=section_ranges(c)
        if sections and all("asset_ids" in section for section,_ in sections):
            spans=[section for section,_ in sections]
        else:
            spans=c.get("look_spans") or [{"start":c["start"],"asset_ids":c.get("asset_ids",[])}]
        for j,span in enumerate(spans):
            start=span["start"]
            end=spans[j+1]["start"] if j+1<len(spans) else c["start"]+c["frames"]
            ids=set(span["asset_ids"])
            # A look includes its approved face. Supply the specific look to the video model.
            ids.difference_update({parents.get(k) for k in ids})

            while start<end:
                existing=set(atom["asset_ids"]) if atom else set()
                conflict=conflicting_looks(existing,ids,parents)
                cutoff=span.get("hard_cut") and start==span["start"] and existing&characters and ids&characters
                cast_changes=cutoff and not (existing&ids&characters) and atom["frames"]>=low*media.FPS and not in_speech(start)
                if atom and (conflict or cast_changes or len(existing|ids)>limit or atom["frames"]==ceiling or
                             atom["frames"]>=low*media.FPS and atom["frames"]+end-start>ceiling and not in_speech(start)):
                    commit()
                    atom=None
                    existing=set()
                if atom is None:atom=dict(start=start,frames=0,shots=[],asset_ids=[])
                stop=min(end,start+ceiling-atom["frames"])
                if stop<end and in_speech(stop):
                    gaps=[round(cue["end"]*media.FPS) for cue in cues if start+media.FPS<=round(cue["end"]*media.FPS)<stop]
                    if gaps:stop=max(gaps)
                atom["frames"]+=stop-start
                atom["asset_ids"].extend(key for key in span["asset_ids"] if key in ids and key not in existing)
                if index not in atom["shots"]:atom["shots"].append(index)
                start=stop
                if stop<end:
                    commit()
                    atom=None
    commit()
    return jobs


def refresh_jobs(run,episode_ids=None,*,preserve_plans=False):
    from .visual_inventory import bind_looks
    appearances={}
    for o in run["agent"].get("appearances",[]):
        if not o.get("ignored"):
            appearances.setdefault((o["episode"],o["index"]),[]).append(o)
    assets=run["agent"]["assets"]
    identity={a["candidate"]:a.get("parent") or a["candidate"] for a in assets}
    for ep in run["episodes"]:
        if episode_ids is not None and ep["id"] not in episode_ids:
            continue
        for i,c in enumerate(ep["clips"]):
            sightings=appearances.get((ep["id"],i),[])
            bind_looks(c,sightings)
            if "confirmed_asset_ids" in c:
                observed=set(c["asset_ids"])
                for n,span in enumerate(c["look_spans"]):
                    end=c["look_spans"][n+1]["start"] if n+1<len(c["look_spans"]) else c["start"]+c["frames"]
                    grounded={o.get("look") for o in sightings
                              if not o.get("uncertain") and span["start"]<=o["sample"]<end}
                    present=set(span["asset_ids"])
                    roles={identity.get(key,key) for key in present}
                    looks={role:[key for key in span["asset_ids"] if key in grounded and identity.get(key)==role]
                           for role in roles}
                    bound=[]
                    for key in c["confirmed_asset_ids"]:
                        role=identity.get(key,key)
                        if key in present:
                            bound.append(key)
                        elif role in roles and key not in observed:
                            bound.append(looks[role][0] if len(looks[role])==1 else key)
                    span["asset_ids"]=list(dict.fromkeys(bound))
                c["asset_ids"]=list(dict.fromkeys(key for span in c["look_spans"] for key in span["asset_ids"]))
        ep["jobs"]=plan_jobs(ep,run["video_family"],assets)
        if not preserve_plans:
            ep.pop("video_plans",None)


def switch_storyboard_family(run,family):
    previous=run["video_family"]
    fields=("start","frames","duration","shots","asset_ids","dialogue_timing")
    restored=set()
    fresh=set()
    for ep in run["episodes"]:
        plans=ep.setdefault("video_plans",{})
        if ep.get("jobs"):
            plans[previous]=[{key:job[key] for key in fields if key in job} for job in ep["jobs"]]
        if family in plans:
            ep["jobs"]=plans.pop(family)
            restored.add(ep["id"])
        else:
            fresh.add(ep["id"])
    run["video_family"]=family
    if fresh:
        refresh_jobs(run,fresh,preserve_plans=True)
        for ep in run["episodes"]:
            if ep["id"] in fresh:
                restore_legacy_video_segments(ep,family)
    return restored


def restore_legacy_video_segments(ep,family):
    """Use archived source ranges when this model was used before its plan was saved."""
    jobs=ep["jobs"]
    if not jobs:
        return
    low,high,_=VIDEO_LIMITS[family]
    left,right=jobs[0]["start"],jobs[-1]["start"]+jobs[-1]["frames"]
    ranges=[]
    for slot,takes in ep.get("segment_versions",{}).items():
        parts=slot.split("/")
        if takes.get("items") and len(parts)==4 and parts[0]==family and all(value.isdecimal() for value in parts[1:]):
            start,frames,duration=map(int,parts[1:])
            if frames and left<=start<start+frames<=right and low<=duration<=high:
                ranges.append((start,start+frames,duration))
    ranges.sort()
    if not ranges or any(end>start for (_,end,_),(start,_,_) in zip(ranges,ranges[1:])):
        return
    plan=[]
    for start,end,duration in [*ranges,(right,right,0)]:
        for source in jobs:
            a,b=max(source["start"],left),min(source["start"]+source["frames"],start)
            if a<b:
                gap=draft_job_range(ep,source,a,b)
                gap["duration"]=max(low,math.ceil(gap["frames"]/media.FPS))
                plan.append(gap)
        if start<end:
            overlaps=[job for job in jobs if job["start"]<end and start<job["start"]+job["frames"]]
            source={key:list(dict.fromkeys(value for job in overlaps for value in job[key])) for key in ("shots","asset_ids")}
            plan.append(dict(draft_job_range(ep,source,start,end),duration=duration))
        left=end
    ep["jobs"]=plan



def speech_window(cue,job):
    start=job["start"]/media.FPS
    duration=job["frames"]/media.FPS
    left=max(cue["start"],start)
    right=min(cue["end"],start+duration)
    crosses_cut=left>cue["start"] or right<cue["end"]
    scale=1 if job.get("real_time") and not job.get("full_timing") else job["duration"]/duration
    screen_seconds=(right-left)*(scale if job.get("full_timing") else 1)
    return dict(at=round((left-start)*scale,3),finish_by=round((right-start)*scale,3),
                screen_seconds=round(screen_seconds,3),
                characters_per_second=round(sum(c.isalnum() for c in cue["text"])/screen_seconds,1),
                crosses_cut=crosses_cut)


def dialogue_by_job(ep,*,include_source=False,locale=None,family=None):
    groups=[[] for _ in ep["jobs"]]
    for index,cue in enumerate(ep.get("lines",[])):
        # Assign a boundary-spanning utterance once, to its largest overlap.
        a,b=cue["start"]*media.FPS,cue["end"]*media.FPS
        overlaps=[max(0,min(b,j["start"]+j["frames"])-max(a,j["start"])) for j in ep["jobs"]]
        if any(overlaps):
            owner=overlaps.index(max(overlaps))
            if include_source:
                sources=ep.get("source_lines",[])
                cue=dict(cue,line_index=index,source_text=sources[index]["text"] if index<len(sources) else None)
            groups[owner].append(cue)
    if include_source:
        for job,cues in zip(ep["jobs"],groups):
            new_prompt=(family and job.get("prompt_format")==VIDEO_PROMPT_FORMAT
                        and prompt_slot(family,job) not in ep.get("prompt_edits",{}))
            plan=output_timing(job,cues,locale,full_timing=bool(new_prompt))
            for cue,timing in zip(cues,planned_dialogue(ep,plan,cues)):
                cue["timing"]=timing
                if locale:
                    cue["speech_fit"]=speech_fit.estimate_timing(locale,cue["text"],timing["screen_seconds"])
            if locale and new_prompt:
                for window in flexible_dialogue(ep,plan,cues,locale):
                    first=window["indices"][0]
                    count=len(window["indices"])
                    display=dict(at=window["at"],finish_by=window["finish_by"],line_count=count,**window["fit"])
                    for index in window["indices"]:
                        cues[index]["dialogue_window"]=dict(display,first=index==first)
    return groups


def sync_prompt_dialogue(prompt,cues):
    quotes=video_prompt.spoken_quotes(prompt)
    if not cues or len(quotes)!=len(cues):
        return False
    values=[match[0][1:-1].strip() for match in quotes]
    if not all(0<len(value)<=1000 for value in values):
        return False
    for cue,value in zip(cues,values):
        if value!=cue["text"]:
            cue.setdefault("before_speech_fit",cue["text"])
            cue["text"]=value
    return True


def prompt_slot(family,job):
    return f"{family}/{job['start']}/{job['frames']}/{job['duration']}"


def output_timing(job,cues,locale,*,full_timing):
    plan=dict(job,full_timing=full_timing)
    if full_timing and job.get("dialogue_timing") and cues and locale:
        start=job["start"]/media.FPS
        end=(job["start"]+job["frames"])/media.FPS
        plan["time_map"],plan["dialogue_timings"]=dialogue_timing.schedule(cues,locale,start,end,job["duration"])
    return plan


def planned_dialogue(ep,job,cues):
    """Give a late final line space before the cut when there is room in its source shot."""
    if "dialogue_timings" in job:
        return job["dialogue_timings"]
    timings=[speech_window(cue,job) for cue in cues]
    if not timings or not job.get("real_time") or job.get("full_timing"):
        return timings
    last=timings[-1]
    safe_end=job["frames"]/media.FPS-.6
    if last["finish_by"]<=safe_end:
        return timings
    cue=cues[-1]
    start=job["start"]/media.FPS
    spoken_at=start+last["at"]
    shot_start=next((c["start"]/media.FPS for c in ep.get("clips",[]) if
                     c["start"]/media.FPS<=spoken_at<(c["start"]+c["frames"])/media.FPS),spoken_at)
    earliest=max(0,shot_start-start,timings[-2]["finish_by"]+.08 if len(timings)>1 else 0)
    source_span=min(last["screen_seconds"],cue["end"]-cue["start"])
    if source_span<=0 or safe_end-earliest<source_span:
        return timings
    at=max(earliest,min(last["at"],safe_end-source_span-.15))
    span=safe_end-at
    last.update(at=round(at,3),finish_by=round(safe_end,3),screen_seconds=round(span,3),
                characters_per_second=round(sum(c.isalnum() for c in cue["text"])/span,1))
    return timings


def flexible_dialogue(ep,job,cues,locale):
    """Share screen time across a line's source shots without moving picture cuts."""
    if not cues or not job.get("real_time") or "dialogue_timings" in job:
        return []
    start=job["start"]/media.FPS
    end=(job["start"]+job["frames"])/media.FPS
    scale=job["duration"]/(end-start) if job.get("full_timing") else 1
    source_cues=ep.get("lines",cues)
    available_start=max((line["end"] for line in source_cues if line["start"]<start<line["end"]),default=start)
    available_end=min((line["start"] for line in source_cues if line["start"]<end<line["end"]),default=end)
    shots=[(i,ep["clips"][i]["start"]/media.FPS,
            (ep["clips"][i]["start"]+ep["clips"][i]["frames"])/media.FPS) for i in job.get("shots",[])]
    groups=[]
    previous=None
    for i,cue in enumerate(cues):
        a,b=cue["start"],cue["end"]
        if (a<start or b>end or i and a<cues[i-1]["end"]
                or i+1<len(cues) and b>cues[i+1]["start"]):
            previous=None
            continue
        covered=[(n,left,right) for n,left,right in shots if a<right and b>left]
        if not covered:
            previous=None
            continue
        if previous is None or previous[-1][1][-1][0]<covered[0][0]:
            previous=[]
            groups.append(previous)
        previous.append((i,covered))

    windows=[]
    for group in groups:
        indices=[i for i,_ in group]
        lines=[cues[i] for i in indices]
        _,left,_=group[0][1][0]
        _,_,right=group[-1][1][-1]
        previous_end=cues[indices[0]-1]["end"] if indices[0]>0 else start
        next_start=cues[indices[-1]+1]["start"] if indices[-1]+1<len(cues) else end
        left=max(available_start,left,previous_end)
        right=min(available_end,right,next_start)
        gaps=[b["start"]-a["end"] for a,b in zip(lines,lines[1:])]
        pauses=[round(gap,2) if gap>=1.5 else .15 for gap in gaps]
        at=(left-start)*scale
        finish=(right-start)*scale-(.25 if right==end else .1)
        if finish<=at:
            continue
        seconds=sum(speech_fit.estimate_seconds(locale,cue["text"]) for cue in lines)+sum(pauses)
        line_shots=[[n for n,_,_ in covered] for _,covered in group]
        windows.append(dict(indices=indices,at=round(at,3),finish_by=round(finish,3),
                            pauses=pauses,line_shots=line_shots,fit=speech_fit.assess_timing(seconds,finish-at)))
    return windows


def video_asset_name(item):
    return item.get("video_label") or item["name"]


def video_reference_note(item):
    exclusion=item.get("video_reference_exclusion") or {}
    return exclusion.get("description") if exclusion.get("version") and exclusion["version"]==item.get("version") else None


def shot_asset_ids(clip,job):
    start,end=job["start"],job["start"]+job["frames"]
    sections=section_ranges(clip,start,end)
    if sections and all("asset_ids" in section for section,_ in sections):
        return list(dict.fromkeys(key for section,_ in sections for key in section["asset_ids"] if key in job["asset_ids"]))
    spans=clip.get("look_spans") or [dict(start=clip["start"],asset_ids=clip.get("asset_ids",[]))]
    keys=[]
    for index,span in enumerate(spans):
        until=spans[index+1]["start"] if index+1<len(spans) else clip["start"]+clip["frames"]
        if span["start"]<end and until>start:
            keys.extend(key for key in span["asset_ids"] if key in job["asset_ids"])
    return list(dict.fromkeys(keys))


def job_shot_assets(run,ep,job,index,section_assets=None):
    slot=prompt_slot(run["video_family"],job)
    edits=ep.get("shot_reference_edits",{}).get(slot,{})
    if str(index) in edits:
        return edits[str(index)]
    clip=ep["clips"][index]
    keys=shot_asset_ids(clip,job)
    if section_assets is not None:
        keys=[key for key in keys if key in section_assets]
    images=(run.get("board") or {}).get("images",{})
    if slot not in ep.get("prompt_edits",{}) and clip.get("source_reading"):
        sections=section_ranges(clip,job["start"],job["start"]+job["frames"])
        readings=[row for row,_ in sections if section_assets is None or row.get("asset_ids")==section_assets]
        if not sections:
            readings=[clip["source_reading"]]
        keys=reconcile_cast(ep,readings,keys,images)
    if not clip.get("confirmed_asset_ids"):
        return keys
    roles={key:images[key]["parent"] for key in keys if key in clip["confirmed_asset_ids"]
           and images.get(key,{}).get("parent")}
    if not roles:
        return keys
    left=max(clip["start"],job["start"])
    right=min(clip["start"]+clip["frames"],job["start"]+job["frames"])
    proof={role:set() for role in roles.values()}
    for row in run.get("agent",{}).get("appearances",[]):
        if row["episode"]!=ep["id"] or row["index"]!=index or not left<=row["sample"]<right:
            continue
        look=row.get("look")
        role=row["identity"]
        if role in proof and images.get(look,{}).get("parent")==role and not row.get("ignored") and not row.get("uncertain"):
            proof[role].add(look)
    resolved={key:next(iter(proof[role])) for key,role in roles.items() if len(proof[role])==1}
    return [resolved.get(key,key) for key in keys]


def job_assets(run,ep,job):
    slot=prompt_slot(run["video_family"],job) if ep.get("shot_reference_edits") else None
    bound=[job_shot_assets(run,ep,job,i) for i in job["shots"]]
    if slot in ep.get("shot_reference_edits",{}):
        return list(dict.fromkeys(key for keys in bound for key in keys))
    original=[shot_asset_ids(ep["clips"][i],job) for i in job["shots"]]
    section_groups=[section_ranges(ep["clips"][i],job["start"],job["start"]+job["frames"]) for i in job["shots"]]
    confirmed_sections=any(group and all("asset_ids" in section for section,_ in group) for group in section_groups)
    if original==bound and not confirmed_sections:
        return job["asset_ids"]
    used={key for keys in bound for key in keys}
    images=(run.get("board") or {}).get("images",{})
    replacements={old:new for prior,current in zip(original,bound) for old in prior if old not in used
                  for new in current if images.get(old,{}).get("parent") and
                  images.get(old,{}).get("parent")==images.get(new,{}).get("parent")}
    ordered=[replacements.get(key,key) for key in job["asset_ids"]]
    ordered=[key for key in ordered if key in used]
    return list(dict.fromkeys([*ordered,*(key for keys in bound for key in keys)]))


def video_assets(run,ep,job):
    images=(run.get("board") or {}).get("images",{})
    return [dict(id=key,name=video_asset_name(images[key]),text_only=bool(video_reference_note(images[key])))
            for key in job_assets(run,ep,job) if key in images and images[key].get("name")]


def reference_approval_error(images,keys):
    for key in keys:
        item=images[key]
        if item["status"]!="approved":
            return f"请先核准分镜引用的资产「{item['name']}」"
    return None


def reference_label(family):
    return {"wan3":"图{}","minimax-h3":"<Picture {}>"}.get(family,"@图片{}")


def video_reference_plan(run,ep,folder,job,i,*,preview=False,gateway=False,tiles=None):
    from .photo_props import is_photo, print_reference

    refs=[]
    names=[]
    associations=[]
    images=run["board"]["images"]
    seen={}
    keys=job_assets(run,ep,job)
    if not preview and (error:=reference_approval_error(images,keys)):
        raise ServiceFailure(error)
    for key in keys:
        item=images[key]
        if video_reference_note(item):
            continue
        ref=storyboard.image_file(folder.parent,item)
        marker=(ref,item["kind"]=="characters" if gateway else None)
        if marker in seen:
            slot=seen[marker]
            associations[slot].append(key)
            names[slot]+="、"+video_asset_name(item)
            continue
        seen[marker]=len(refs)
        if not preview and is_photo(item):
            ref=print_reference(ref)
        refs.append(ref)
        associations.append([key])
        names.append(video_asset_name(item))
    notes=[]
    rework=job.get("rework") or {}
    repair_shot=None if rework.get("automatic") else rework.get("shot")
    for index in job["shots"]:
        clip=ep["clips"][index]
        if clip.get("keyframe"):
            item=images[clip["keyframe"]]
            refs.append(storyboard.image_file(folder.parent,item))
            names.append("修订构图")
            associations.append([])
        if repair_shot!=index+1:
            continue
        if correction:=rework.get("correction") or clip.get("correction"):
            notes.append(correction)
        if ref:=clip.get("repair_reference"):
            refs.append(folder/(ref["id"]+".jpg"))
            names.append("已核准的 "+ref["label"])
            associations.append([])
    limit=VIDEO_LIMITS[run["video_family"]][2]
    def character(ids):
        return any(images[key]["kind"]=="characters" for key in ids)

    if len(refs)>limit:
        entries=list(zip(refs,names,associations))
        groups=[entries]
        if gateway:
            groups=[[entry for entry in entries if character(entry[2])==role] for role in (True,False)]
        groups=[group for group in groups if group]
        packed=[]
        for index,group_entries in enumerate(groups):
            available=limit-len(packed)-(len(groups)-index-1)
            size=math.ceil(len(group_entries)/available)
            for j in range(0,len(group_entries),size):
                group=group_entries[j:j+size]
                target=folder/f"job-{i}-refs-{len(packed)}.jpg"
                sheet=target if preview else storyboard.ref_sheet([r for r,_,_ in group],target)
                packed.append((sheet,"从左到右、从上到下："+"，".join(n for _,n,_ in group),
                               [key for _,_,ids in group for key in ids]))
                if tiles is not None and len(group)>1:
                    for cell,(_,_,ids) in enumerate(group,1):
                        tiles.update((key,cell) for key in ids)
        refs,names,associations=map(list,zip(*packed))
    if gateway:
        from .seedance_gateway import GatewayReference

        refs=[GatewayReference(ref,character(ids)) for ref,ids in zip(refs,associations)]
    return refs,names,associations,notes


def reference_entries(run,ep,folder,job,i,*,gateway=False):
    tiles={}
    _,names,associations,_=video_reference_plan(run,ep,folder,job,i,preview=True,gateway=gateway,tiles=tiles)
    label=reference_label(run["video_family"])
    return [dict(label=label.format(n),name=name,asset_ids=ids,tiles={key:tiles[key] for key in ids if key in tiles})
            for n,(name,ids) in enumerate(zip(names,associations),1)]


def asset_token(label,tile):
    return f"{label}第{tile}格" if tile else label


def reference_asset_tokens(entries):
    return {key:asset_token(entry["label"],entry.get("tiles",{}).get(key))
            for entry in entries for key in entry["asset_ids"]}


def replace_reference_tokens(prompt,replacements):
    if not replacements:
        return prompt
    pattern="(?:"+"|".join(re.escape(key) for key in sorted(replacements,key=len,reverse=True))+r")(?!\d|第\d+格)"
    return re.sub(pattern,lambda match:replacements[match[0]],prompt)


def remap_prompt_references(prompt,old,new,*,images=None):
    replacements={}
    by_asset=reference_asset_tokens(new)
    for entry in old:
        keys=set(entry["asset_ids"])
        match=next((ref for ref in new if keys.intersection(ref["asset_ids"]) or
                    not keys and not ref["asset_ids"] and entry["name"]==ref["name"]),None)
        replacements[entry["label"]]=match["label"] if match else ""
        for key in entry.get("tiles",{}):
            replacements[asset_token(entry["label"],entry["tiles"][key])]=by_asset.get(key,"")
        if images:
            for key in entry["asset_ids"]:
                name="「"+video_asset_name(images[key])+"」"
                replacements[entry["label"]+name]=by_asset.get(key,"")
    return replace_reference_tokens(prompt,replacements)


def editable_prompt_body(prompt):
    lines=[line for line in prompt.splitlines() if line not in {VIDEO_OUTPUT_RULE,LEGACY_SUBTITLE_RULE}
           and not line.lstrip().startswith(SOURCE_BACKGROUND_PREFIX)
           and not line.startswith((LOCALIZATION_PREFIX,"定稿参考：","角色定稿中的不同视角","同一角色换装：",
                                    "视频道具定稿 ","照片道具 ","逐镜资产绑定：","镜头引用 "))]
    for index,line in enumerate(lines):
        if heading:=video_prompt.EDITOR_SHOT.match(line):
            body=re.sub(r"^(?:本镜(?:使用|参考)[^。\n]*。|本镜无已绑定的参考资产。)\s*","",line[heading.end():])
            lines[index]=line[:heading.end()]+video_prompt.without_overlays(body)
    return "\n".join(lines)


def prompt_editor_text(prompt,entries,images):
    mentions=video_prompt.editor_mentions(images)
    replacements={label:mentions[key] for key,label in reference_asset_tokens(entries).items()}
    return replace_reference_tokens(editable_prompt_body(prompt),replacements)


def prompt_with_editable_references(run,ep,job,entries,mentions):
    images=run["board"]["images"]
    replacements={label:mentions[key] for key,label in reference_asset_tokens(entries).items()}
    # A shared or packed image can represent multiple assets. Choose the label for
    # the asset actually bound to this shot before exposing it as an editable token.
    tokens=reference_asset_tokens(entries)
    for n,key in enumerate((a["id"] for a in video_assets(run,ep,job) if a["text_only"]),1):
        tokens[key]=f"文字道具{n}"
        replacements[tokens[key]]=mentions[key]
    found=set()
    lines=[]
    for line in editable_prompt_body(job["prompt"]).splitlines():
        heading=video_prompt.EDITOR_SHOT.match(line)
        shot=int(heading[1])-1 if heading else None
        if shot not in job["shots"]:
            lines.append(replace_reference_tokens(line,replacements))
            continue
        found.add(shot)
        keys=job_shot_assets(run,ep,job,shot)
        local={token:video_prompt.CATEGORIES[images[key]["kind"]] for key,token in tokens.items()}
        local.update({tokens[key]:mentions[key] for key in keys if key in tokens})
        line=replace_reference_tokens(line,local)
        shown=set(video_prompt.editor_references(line,mentions).get(shot,()))
        missing=[mentions[key] for key in keys if key in mentions and key not in shown]
        if missing:
            line=line[:heading.end()]+"本镜参考 "+"、".join(missing)+"。"+line[heading.end():]
        lines.append(line)
    for shot in job["shots"]:
        if shot not in found:
            names=[mentions[key] for key in job_shot_assets(run,ep,job,shot) if key in mentions]
            prefix="本镜参考 "+"、".join(names)+"。" if names else ""
            lines.append(f"镜头 {shot+1}："+prefix)
    return "\n".join(lines)


def job_request(run,ep,folder,job,i,cues,*,preview=False,gateway=False,refresh_reference_guide=False):
    from .photo_props import is_photo

    images=run["board"]["images"]
    tiles={}
    refs,_,associations,notes=video_reference_plan(run,ep,folder,job,i,preview=preview,gateway=gateway,tiles=tiles)
    start,end=job["start"],job["start"]+job["frames"]
    asset_ids=job_assets(run,ep,job)
    seen=set()
    beats=[]
    for s in sorted((s for s in run["agent"]["staging"] if s["episode"]==ep["id"] and start<=s["sample"]<end),key=lambda s:s["sample"]):
        key=(s["index"],s["note"])
        if key not in seen:
            beats.append([round((s["sample"]-start)*job["duration"]/job["frames"],2),s["index"]+1,s["note"]])
            seen.add(key)
    cast_names=run.get("character_names",{})
    catalog={a["candidate"]:dict(a,localized_names=cast_names[a["candidate"]]) if a["candidate"] in cast_names else a
             for a in run["agent"]["assets"]}
    slot=prompt_slot(run["video_family"],job)
    override=ep.get("prompt_edits",{}).get(slot)
    timing_job=output_timing(job,cues,run["locale"],full_timing=override is None)
    shots=timeline(ep,timing_job)
    wearables=wearable_continuity.plan(ep,catalog) if shots and override is None else []
    parts=[f"本段 {job['duration']} 秒，依镜号顺序剪辑实拍短剧。"]
    if override is None:
        parts.append("镜头时间为参考，可为完整动作与对白微调秒点。相邻镜号是独立机位，"
                     "按分镜所列顺序直接硬切，不能用摇移、溶解或叠化把两个机位接成一个镜头。"
                     "在本段结束前完成已列动作和台词。完成后保持分镜明确的画面状态。")
    label=reference_label(run["video_family"])
    slots={key:asset_token(label.format(n),tiles.get(key)) for n,ids in enumerate(associations,1) for key in ids}
    cast_tokens={slot_token for key,slot_token in slots.items() if images[key]["kind"]=="characters"}
    prop_tokens={slot_token for key,slot_token in slots.items() if images[key]["kind"]=="props"}
    photo_tokens={slot_token for key,slot_token in slots.items() if is_photo(images[key])}
    setting_tokens={slot_token for key,slot_token in slots.items() if images[key]["kind"]=="settings"}
    text_refs={key:f"文字道具{n}" for n,key in enumerate((key for key in asset_ids if video_reference_note(images[key])),1)}
    tokens={**slots,**text_refs}
    aliases=video_prompt.alias_mappings(images,catalog,tokens)
    shot_assets={n:job_shot_assets(run,ep,job,n) for n in job["shots"]}
    by_shot={n:aliases(keys,scoped=True) for n,keys in shot_assets.items()}
    bound_scenes={n for n,keys in shot_assets.items() if any(slots.get(key) in setting_tokens for key in keys)}
    defaults=aliases(())
    spoken=tuple(cue["text"] for cue in cues)

    def rewrite_visual(text,shot=None,*,keys=None):
        mapping=by_shot.get(shot,defaults) if keys is None else aliases(keys,scoped=True)
        bound_scene=shot in bound_scenes if keys is None else any(slots.get(key) in setting_tokens for key in keys)
        return video_prompt.rewrite(text,mapping,spoken,cast=cast_tokens,props=prop_tokens,
                                    settings=setting_tokens,bound_scene=bound_scene)

    voices={}
    costumes={}
    for key,token in slots.items():
        asset=catalog.get(key,images[key])
        if asset["kind"]=="characters":
            parent=asset.get("parent") or images[key].get("parent")
            actor=catalog.get(parent,asset)
            if actor.get("voice_direction"):voices[token]=actor["voice_direction"]
            if parent:costumes.setdefault(parent,[]).append(token)
    reference_guide=[]
    if refs:
        references=[slots[key]+"（"+video_prompt.CATEGORIES[images[key]["kind"]]+"定稿）" for key in slots]
        references.extend(label.format(n)+"（构图或修订参考）" for n,ids in enumerate(associations,1) if not ids)
        reference_guide.append("定稿参考："+"；".join(dict.fromkeys(references))+
                     "。对应人物定稿锁定该角色的脸、发型及整套服装（颜色、材质、款式和配件）。"
                     "同一角色从正面切到背面仍是同一个人，同一时刻同一角色只出现一次。"
                     "人物站位和走位以各镜分镜为准，镜头之间的站位变化按原片切点呈现。"
                     "同一造型的脸和服装不得与同行角色互换。"
                     "道具的颜色、材质和造型以对应定稿图为准。场景的建筑外观、装修和配色以对应定稿图为准。"
                     "按分镜描述安排人物相对位置、进出方向和画面占比，每镜只呈现该镜指定角色。")
        if any(images[key].get("design_format")==storyboard.CHARACTER_TURNAROUND for key in slots):
            reference_guide.append("角色定稿中的不同视角属于同一人。成片采用分镜规定的构图。")
        for key,slot_token in slots.items():
            if slot_token in photo_tokens:
                reference_guide.append(f"照片道具 {slot_token} 是一张固定的实体冲印照片。"
                                       "每次正面入画都保留定稿中同一人物的肖像、构图和相纸边框，仅随手持角度改变透视或遮挡。"
                                       "交接和放置始终使用同一张照片，不可变成空白纸张、文件或另一张照片。"
                                       "照片里的人是静止的印刷图像，始终限制在相纸边界内，不能成为现场人物、画外人像或叠加画面。"
                                       "只在分镜指定时拍相纸特写，镜头不进入照片里的场景。")
        for group in costumes.values():
            if len(set(group))>1:
                reference_guide.append("同一角色换装："+"、".join(group)+"。保持同一张脸，分别采用各图的造型。")
    for key,token in text_refs.items():
        description=video_prompt.rewrite(video_reference_note(images[key]),defaults)
        reference_guide.append(f"视频道具定稿 {token}：{description}")
    parts.extend(reference_guide)
    shot_cast={}
    if shots:
        if i and not shots[0].get("visual_section"):
            previous=timeline(ep,ep["jobs"][i-1])
            if previous and previous[-1]["shot"]==shots[0]["shot"]:
                parts.append("衔接：接续同一原片镜头，沿用分镜明确记录的人物与道具状态，依本段列出的动作继续。")
        for shot in shots:
            a,b=shot["segment_seconds"]
            index=shot["shot"]-1
            section_assets=shot.get("section_assets")
            keys=shot_assets[index] if section_assets is None else job_shot_assets(run,ep,job,index,section_assets)
            active=list(dict.fromkeys(tokens[k] for k in keys if k in tokens))
            cast="本镜使用"+"、".join(active)+"。" if active else "本镜无已绑定的参考资产。"
            all_active=list(dict.fromkeys(tokens[k] for k in shot_assets[index] if k in tokens))
            shot_cast[shot["shot"]]="本镜使用"+"、".join(all_active)+"。" if all_active else "本镜无已绑定的参考资产。"
            actors=sum(k in slots and images[k]["kind"]=="characters" for k in keys)
            on_camera=list(dict.fromkeys(slots[k] for k in keys if k in slots and images[k]["kind"]=="characters"))
            crowd=re.search(r"人群|围观者|路人|群众|宾客们|一众宾客", " ".join(shot.get(phase,"") for phase in ("opening","change","closing")))
            if on_camera:
                label="画内主要角色只限" if crowd else "画内现场人物只限"
                cast_rule=label+"、".join(on_camera)+"，每名角色只出现一次，画外人物不得入画。"
                if crowd:
                    cast_rule+="背景群众按本镜描述出现，群众不得沿用有定稿角色的脸与服装。"
            elif re.search(r"空镜|无人物|无人入画|特写[^。]*?(?:手|指)",shot["camera"]) and not crowd:
                cast_rule="本镜不出现现场人物的脸或身体，只按动作要求呈现局部手部或道具。"
            else:
                cast_rule=""
            accessory_note=""
            if wearables:
                plan=wearables[index]
                people={catalog.get(key,{}).get("parent") or images[key].get("parent") or key:slots[key]
                        for key in keys if key in slots and images[key]["kind"]=="characters"}
                clip=ep["clips"][index]
                after_change=start>clip["start"]+(clip["frames"]-1)/2
                accessory_note=wearable_continuity.prompt_lines(plan,people,includes_change="change" in shot,
                                                               after_change=after_change)
            phases=[video_prompt.without_inferred_speech(video_prompt.without_overlays(shot[k]))
                    for k in ("opening","change","closing") if shot.get(k)]
            if shot.get("opening"):
                phases[0]=video_prompt.without_conflicting_group_stance(phases[0],actors)
            action=" → ".join(filter(None,phases))
            visual="。".join(filter(None,(video_prompt.without_overlays(shot["camera"]),action)))
            description=rewrite_visual(visual+"。" if visual else "",index,keys=keys if section_assets is not None else None)
            description=video_prompt.physical_props(description,set(active),photo_tokens,prop_tokens)
            cuts="".join(f"本镜在约 {cut:g} 秒切到另一机位，直接硬切。"
                         for cut in shot.get("internal_cuts",[]))
            if shot.get("hard_cut"):
                cuts="切到新机位。"+cuts
            parts.append(f"镜头 {shot['shot']}（{a:g}–{b:g} 秒）：{cast}{cuts}{cast_rule}{accessory_note}{description}")
    else:
        parts.extend(f"镜头 {shot}（约 {at:g} 秒）："+rewrite_visual(video_prompt.without_overlays(note),shot-1)
                     for at,shot,note in beats)
    if voices:parts.append("声线："+"；".join(f"{k}，{rewrite_visual(v)}" for k,v in voices.items()))
    if cues:
        parts.append(f"对白使用 {run['locale']}，按所列顺序自然完整说出引号内台词，可见说话人的口型跟随发音，画外对白沿用画外声。")
        windows={window["indices"][0]:window for window in flexible_dialogue(ep,timing_job,cues,run["locale"])} if override is None else {}
        grouped={index for window in windows.values() for index in window["indices"]}
        for n,(cue,timing) in enumerate(zip(cues,planned_dialogue(ep,timing_job,cues))):
            if window:=windows.get(n):
                first=window["line_shots"][0][0]+1
                last=window["line_shots"][-1][-1]+1
                picture=f"镜头 {first}" if first==last else f"镜头 {first}–{last}"
                parts.append(f"{picture} 对白（{window['at']:g}–{window['finish_by']:g} 秒）："
                             "按分镜安排动作先后，动作和反应按对应台词发生。在这段时间内按顺序说完整句，"
                             "自然安排开口与换句，末句说完再收镜。")
                for position,(index,line_shots) in enumerate(zip(window["indices"],window["line_shots"])):
                    line=cues[index]
                    speaker=video_prompt.rewrite(line["speaker"],by_shot.get(line_shots[0],defaults))
                    if position and window["pauses"][position-1]>=1:
                        parts.append(f"此处停顿约 {window['pauses'][position-1]:g} 秒。")
                    content=f"“{line['text']}”"
                    if len(line_shots)==1:
                        parts.append(f"镜头 {line_shots[0]+1}内{speaker}说：{content}")
                    else:
                        parts.append(f"{speaker}从镜头 {line_shots[0]+1}说到镜头 {line_shots[-1]+1}，"
                                     f"切镜处保持对白连续：{content}")
            if n in grouped:
                continue
            index=next((n for n in job["shots"] if ep["clips"][n]["start"]<=cue["start"]*media.FPS<
                        ep["clips"][n]["start"]+ep["clips"][n]["frames"]),None)
            speaker=video_prompt.rewrite(cue["speaker"],by_shot.get(index,defaults))
            parts.append(f"{timing['at']:g} 秒开口，最晚在 {timing['finish_by']:g} 秒完整说完，{speaker}自然从容地说：“{cue['text']}”")
        parts.append("把画面切点与说话者对齐，所有台词在有效画面内说完。说完末句后保持动作和环境声到切点。")
    else:
        parts.append("本段只有环境声和分镜指定的动作声，保持无对白。")
    amounts=currency.reference_amounts(images[key] for key in asset_ids)
    if amounts:parts.append("画面金额："+"；".join(amounts))
    parts.extend(rewrite_visual(video_prompt.without_overlays(note)) for note in notes)
    parts.append(brand_guide(run)+" Apply the same substitutions to any legacy quoted brand in spoken dialogue.")
    text="\n".join(parts)
    if override is not None:
        if refresh_reference_guide or photo_tokens or slot in ep.get("shot_reference_edits",{}) or any(
            re.match(r"定稿参考："+video_prompt.REFERENCE+r"\s*对应",line) for line in override.splitlines()
        ):
            cast=[f"镜头引用 {n} · {description}" for n,description in shot_cast.items()]
            override="\n".join([*reference_guide,"逐镜资产绑定：",*cast,editable_prompt_body(override)])
        lines=[]
        for line in override.splitlines():
            if line.startswith(LOCALIZATION_PREFIX):
                continue
            if line in {VIDEO_OUTPUT_RULE,LEGACY_SUBTITLE_RULE,BRAND_RULE} or line.startswith(
                ("定稿参考：","角色定稿中的不同视角","同一角色换装：","镜头引用 ","视频道具定稿 ","照片道具 ")
            ):
                lines.append(line)
                continue
            match=video_prompt.SHOT.match(line)
            if match:
                line=line.split("。剧情：",1)[0]
            heading=video_prompt.EDITOR_SHOT.match(line)
            if heading:
                line=line[:heading.end()]+video_prompt.without_overlays(line[heading.end():])
            elif line.strip() not in spoken:
                line=video_prompt.without_overlays(line)
            index=int(match[1])-1 if match else None
            if heading and index in shot_assets:
                description=rewrite_visual(line[heading.end():],index)
                keys={slots[key] for key in shot_assets[index] if key in slots}
                line=line[:heading.end()]+video_prompt.physical_props(description,keys,photo_tokens,prop_tokens)
            else:
                line=rewrite_visual(line,index)
            lines.append(line)
        for note in notes:
            correction=rewrite_visual(video_prompt.without_overlays(note))
            if correction and correction not in lines:
                lines.append(correction)
        text="\n".join(lines)
    return video_prompt.clean_submission(final_video_prompt(text,target=run),spoken),refs


def dialogue_issue_details(ep,dialogue=None):
    issues=[]
    count=0
    indices={id(cue):n for n,cue in enumerate(ep.get("lines",[]))}
    groups=dialogue if dialogue is not None else dialogue_by_job(ep)
    for index,(job,cues) in enumerate(zip(ep.get("jobs",[]),groups),1):
        for cue in cues:
            count+=1
            line_index=cue["line_index"] if dialogue is not None else indices[id(cue)]
            window=cue.get("dialogue_window")
            fit=window or cue.get("speech_fit")
            if dialogue is not None and fit and not fit["fits"] and (not window or window["first"]):
                label="连续对白" if window and window["line_count"]>1 else cue["text"]
                issues.append(dict(segment=index,line_index=line_index,cause="duration",
                                   message=f"第 {index} 段 · {label}（预计 {fit['seconds']:.1f} 秒，可用 {fit['available_seconds']:.1f} 秒）"))
            if cue["text"] not in (job.get("prompt") or ""):
                issues.append(dict(segment=index,line_index=line_index,cause="prompt",
                                   message=f"第 {index} 段 · 提示词中的对白与台词列表不一致「{cue['text']}」"))
    if count!=len(ep.get("lines",[])):
        issues.append(dict(segment=None,line_index=None,cause="timeline",message="存在未映射到画面的台词，请核对字幕时间轴"))
    return issues


def dialogue_issues(ep):
    return [issue["message"] for issue in dialogue_issue_details(ep)]


def dialogue_cut(job,cues,locale):
    """Choose a source dialogue boundary that balances the output reading time."""
    start,end=job["start"],job["start"]+job["frames"]
    amounts=[speech_fit.estimate_seconds(locale,cue["text"]) for cue in cues]
    total=sum(amounts)
    running=0.
    splits=[]
    for index,(line,following) in enumerate(zip(cues,cues[1:])):
        running+=amounts[index]
        cut=round(min(line["end"],following["start"])*media.FPS)
        if start<cut<end:
            splits.append((abs(total-2*running),cut))
    return min(splits)[1] if splits else None


def draft_job_range(ep,job,start,end):
    shots=[n for n in job["shots"] if ep["clips"][n]["start"]<end
           and ep["clips"][n]["start"]+ep["clips"][n]["frames"]>start]
    section=dict(start=start,frames=end-start,shots=shots,asset_ids=job["asset_ids"])
    used={key for n in shots for key in shot_asset_ids(ep["clips"][n],section)}
    section["asset_ids"]=[key for key in job["asset_ids"] if key in used]
    return section


def merge_short_drafts(run,ep,low,high,limit):
    """Keep short source cuts inside a neighboring request when the shot references fit."""
    parents={item["candidate"]:item.get("parent") for item in run["agent"]["assets"]}
    jobs=ep["jobs"]
    locale=run["locale"]
    index=0
    merged_any=False
    while index<len(jobs):
        if jobs[index]["duration"]>SHORT_DRAFT_MERGE_SECONDS:
            index+=1
            continue
        candidates=[]
        for first in (index-1,index):
            if first<0 or first+1>=len(jobs):
                continue
            left,right=jobs[first:first+2]
            if left["start"]+left["frames"]!=right["start"]:
                continue
            assets=list(dict.fromkeys(left["asset_ids"]+right["asset_ids"]))
            frames=left["frames"]+right["frames"]
            if len(assets)>limit or frames>high*media.FPS:
                continue
            shared=set(left["shots"])&set(right["shots"])
            if any(conflicting_looks(shot_asset_ids(ep["clips"][n],left),shot_asset_ids(ep["clips"][n],right),parents)
                   for n in shared):
                continue
            merged=dict(start=left["start"],frames=frames,shots=list(dict.fromkeys(left["shots"]+right["shots"])),asset_ids=assets)
            proposed=jobs[:first]+[merged]+jobs[first+2:]
            cues=dialogue_by_job({**ep,"jobs":proposed})[first]
            duration=max(low,math.ceil(max(frames/media.FPS,dialogue_timing.required_seconds(cues,locale))))
            separate=left["duration"]+right["duration"]
            if duration<=min(high,separate):
                merged["duration"]=duration
                candidates.append((duration-separate,duration,first,merged))
        if not candidates:
            index+=1
            continue
        _,_,first,merged=min(candidates,key=lambda item:item[:3])
        jobs[first:first+2]=[merged]
        merged_any=True
        index=max(0,first-1)
    return merged_any


def plan_draft_dialogue(run,ep,*,refresh_existing=False):
    """Fit unsent automatic drafts before storing their prompts and time ranges."""
    family=run["video_family"]
    saved_slots={slot for slot,takes in ep.get("segment_versions",{}).items() if takes.get("items")}
    saved_slots.update(slot for field in ("prompt_edits","shot_reference_edits") for slot in ep.get(field,{}))
    saved_durations={}
    for slot in saved_slots:
        segment,_,duration=slot.rpartition("/")
        if segment.startswith(family+"/") and duration.isdecimal():
            saved_durations.setdefault(segment,set()).add(int(duration))
    submitted={job["start"] for job in ep["jobs"] if any(job.get(field) for field in ("done","task","submitting"))}
    # Keep existing segment indexes stable once this model has work referencing them.
    draft_only=not (submitted or saved_durations)
    can_split=draft_only and not refresh_existing
    low,high,limit=VIDEO_LIMITS[family]
    locale=run["locale"]
    changed=set()
    while True:
        for index,(job,cues) in enumerate(zip(ep["jobs"],dialogue_by_job(ep))):
            if job["start"] in submitted or refresh_existing and not cues:
                continue
            segment=f"{family}/{job['start']}/{job['frames']}"
            saved=saved_durations.get(segment,())
            if saved and (job.get("prompt") or job.get("duration") in saved):
                continue
            required=dialogue_timing.required_seconds(cues,locale)
            if can_split and required>high and (cut:=dialogue_cut(job,cues,locale)) is not None:
                ep["jobs"][index:index+1]=[draft_job_range(ep,job,job["start"],cut),
                    draft_job_range(ep,job,cut,job["start"]+job["frames"])]
                break
            source_seconds=job["frames"]/media.FPS
            duration=max(low,min(high,math.ceil(max(source_seconds,required))))
            if saved and not job.get("prompt"):
                # Reuse this model's saved slot when switching back to the same source segment.
                job["duration"]=min(saved,key=lambda seconds:(abs(seconds-duration),seconds))
                continue
            if refresh_existing:
                duration=max(duration,job["duration"])
            if duration!=job.get("duration") or bool(cues)!=bool(job.get("dialogue_timing")):
                job.update(duration=duration,dialogue_timing=bool(cues))
                changed.add(job["start"])
        else:
            if draft_only and run.get("agent") and merge_short_drafts(run,ep,low,high,limit):
                changed={job["start"] for job in ep["jobs"]}
                continue
            return changed


def prepare_episode_prompts(run,ep,directory,*,gateway=False,refresh_durations=False,preserve_timing=False):
    if not ep.get("jobs"):
        raise ServiceFailure("当前分集缺少可审阅的分镜")
    changed=set() if preserve_timing else plan_draft_dialogue(run,ep,refresh_existing=refresh_durations)
    for i,(job,cues) in enumerate(zip(ep["jobs"],dialogue_by_job(ep))):
        if refresh_durations and job["start"] not in changed:
            continue
        slot=prompt_slot(run["video_family"],job)
        job["real_time"]=slot not in ep.get("prompt_edits",{}) or ep.get("prompt_timebases",{}).get(slot)=="realtime"
        job["prompt"],_=job_request(run,ep,directory/ep["id"],job,i,cues,preview=True,gateway=gateway)
        job["prompt_format"]=VIDEO_PROMPT_FORMAT
    return bool(changed)


def prepare_storyboard(run,directory,*,gateway=False,restored_plans=()):
    for ep in run["episodes"]:
        prepare_episode_prompts(run,ep,directory,gateway=gateway,preserve_timing=ep["id"] in restored_plans)
    run.update(state="storyboard_review",storyboard_format=STORYBOARD_FORMAT,missing=[],
               note="台词与分镜提示词已就绪，请审阅后确认是否生成视频。")
    run["board"]["revision"]+=1


def render_job(manager,run,ep,folder,job,i,cues,svc):
    if job.get("submitting"):
        from .productions import UnknownSubmission
        raise UnknownSubmission("请核对视频生成任务的受理状态")
    if not job.get("task"):
        gateway=svc.profile.uses_seedance_asset_library()
        text,refs=job_request(run,ep,folder,job,i,cues,gateway=gateway)
        job["prompt"]=text
        job["prompt_format"]=VIDEO_PROMPT_FORMAT
        job["keep_generated_duration"]=True
        job["submitted_references"]=reference_entries(run,ep,folder,job,i,gateway=gateway)
        job["submitted_shot_assets"]={str(n):job_shot_assets(run,ep,job,n) for n in job["shots"]}
        images=run["board"]["images"]
        job["submitted_asset_versions"]={key:images[key]["version"] for shot in job["submitted_shot_assets"].values()
                                          for key in shot if key in images and images[key].get("version")}
        if refs and gateway:
            from .seedance_gateway import SeedanceAssetLibrary

            run["note"]="正在准备 Seedance 参考图。"
            manager.save(run)
            refs=SeedanceAssetLibrary(svc,manager.root.parent/"seedance-assets").prepare(refs)
            run["note"]="Seedance 参考图已就绪，正在生成分段视频。"
        w,h=ep["width"],ep["height"]
        ratio=min(((16,9),(9,16),(4,3),(3,4),(1,1),(21,9)),key=lambda r:abs(math.log((w/h)/(r[0]/r[1]))))
        manager.submit_once(run,job,"task",lambda:svc.submit_video(text,refs,job["duration"],f"{ratio[0]}:{ratio[1]}"))
    try:
        url=svc.await_video(job["task"])
    except Rejected:
        job.pop("task")
        raise
    raw=folder/f"native-{i}-raw.mp4"
    svc.download(url,raw)
    try:
        frames=conform_av(raw,folder/f"native-{i}.mp4",ep,job["frames"],job["duration"],
                          real_time=job.get("real_time",False),keep_duration=job.get("keep_generated_duration",False))
    except (ValueError,subprocess.CalledProcessError) as exc:
        job.pop("task",None)
        raise ServiceFailure("模型输出的音频、画面或时长不完整，请重试此生成段。") from exc
    if job.get("keep_generated_duration") and (record_duration:=getattr(svc,"record_video_duration",None)):
        record_duration(job["task"],frames/media.FPS)
    from . import segment_versions
    from uuid import uuid4
    request=run.get("segment_request") or {}
    take=request.get("id") or str(uuid4())
    rework=job.get("rework",{}) if not request else {}
    origin="auto_rework" if rework.get("automatic") else "manual" if request or rework else "batch"
    segment_versions.archive(run,ep,job,folder,i,take,svc.profile.video_model(),
                             resolution=svc.profile.generation_resolution or svc.profile.resolution_options()[0],
                             origin=origin,rework_shot=rework.get("shot"),frames=frames)
    raw.unlink(missing_ok=True)
    (folder/f"native-{i}.mp4").unlink(missing_ok=True)
    job["done"]=True
    if job.pop("rework",None):
        job["prompt"],_=job_request(run,ep,folder,job,i,cues,preview=True,
                                    gateway=svc.profile.uses_seedance_asset_library())
    for index in job["shots"]:
        ep["clips"][index]["done"]=all(j.get("done") for j in ep["jobs"] if index in j["shots"])
    manager.save(run)


def conform_av(source,dest,ep,frames,requested,*,real_time=False,keep_duration=False):
    streams=media.probe(source,"-show_streams")["streams"]
    video=next((s for s in streams if s["codec_type"]=="video"),{})
    audio=next((s for s in streams if s["codec_type"]=="audio"),{})
    duration=float(video.get("duration") or 0)
    audio_duration=float(audio.get("duration") or 0)
    if abs(duration-requested)>.45 or not audio or audio_duration<duration-.45:
        raise ValueError("incomplete audio/video")
    if keep_duration:
        if audio_duration>duration+.45:
            raise ValueError("unexpected audio duration")
        frames=math.ceil(max(duration,audio_duration)*media.FPS-.001)
        real_time=True
    target=frames/media.FPS
    if real_time and not keep_duration and duration+1/media.FPS<target:raise ValueError("missing active picture")
    playback=1 if real_time else target/duration
    speed=1/playback
    tempos=[]
    while speed>2:
        tempos.append("atempo=2")
        speed/=2
    if speed!=1:
        tempos.append(f"atempo={speed:.8f}")
    with TemporaryDirectory(dir=dest.parent) as tmp:
        video=Path(tmp)/"picture.mp4"
        audio=Path(tmp)/"voice.m4a"
        media.ffmpeg(["-i",str(source),"-an","-vf",
            f"setpts=(PTS-STARTPTS)*{playback:.9f},fps=24,setsar=1,tpad=stop_mode=clone:stop_duration=0.5",
            "-frames:v",str(frames),"-c:v","libx264","-preset","veryfast","-pix_fmt","yuv420p"],video)
        media.ffmpeg(["-i",str(source),"-vn","-af",",".join([*tempos,"apad=pad_dur=0.25"]),
            "-t",str(target),"-c:a","aac","-ar","48000","-ac","2"],audio)
        media.ffmpeg(["-i",str(video),"-i",str(audio),"-map","0:v:0","-map","1:a:0","-c","copy"],dest)
    streams=media.probe(dest,"-show_streams")["streams"]
    if int(next(s for s in streams if s["codec_type"]=="video")["nb_frames"])!=frames:
        raise ValueError("incorrect frame count")
    return frames


def render(manager,run,ep,folder,services):
    from .video_work import video_slot

    ep["stage"]="visual"
    manager.save(run)
    for i,(job,cues) in enumerate(zip(ep["jobs"],dialogue_by_job(ep))):
        if not job.get("done"):
            with video_slot(manager.root,manager.video_concurrency):
                render_job(manager,run,ep,folder,job,i,cues,services)
    ep["stage"]="assembling"
    manager.save(run)
    from .segment_versions import selected_take,take_frames,file_for
    inputs=[]
    for i,j in enumerate(ep["jobs"]):
        selected=selected_take(run,ep,j)
        file=file_for(folder,selected["id"]) if selected else folder/f"native-{i}.mp4"
        inputs.append((file,take_frames(j,selected)))
    assemble_takes(inputs,ep,folder/"final.mp4")
    from uuid import uuid4
    ep.update(stage="completed",generation=str(uuid4()))
    manager.save(run)


def assemble_takes(inputs,episode,out):
    parts=[]
    for file,frames in inputs:
        stream=media.probe(file,"-select_streams","v:0","-show_entries","stream=width,height")["streams"][0]
        parts.append((file,(stream["width"],stream["height"]),frames))
    # Keep individual takes at their native size. Match mixed versions for concatenation.
    canvas=max((size for _,size,_ in parts),key=lambda size:size[0]*size[1])
    with TemporaryDirectory(dir=out.parent) as tmp:
        work=Path(tmp)
        files=[]
        for i,(file,size,frames) in enumerate(parts):
            name=f"part-{i}.mp4"
            converted=work/name
            if size!=canvas:
                w,h=canvas
                media.ffmpeg(["-i",str(file),"-vf",f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
                              "-c:v","libx264","-preset","veryfast","-pix_fmt","yuv420p","-c:a","copy"],converted)
            else:
                converted.hardlink_to(file)
            files.append(f"file '{name}'\nduration {frames/media.FPS:.9f}\n")
        listing=work/"concat.txt"
        listing.write_text("".join(files))
        merged=work/"merged.mp4"
        total_frames=sum(frames for _,_,frames in parts)
        media.ffmpeg(["-f","concat","-safe","1","-i",str(listing),"-map","0:v:0","-map","0:a:0",
                      "-c:v","copy","-c:a","aac","-af","aresample=async=1:first_pts=0","-t",str(total_frames/media.FPS)],merged)
        media.verify_output(merged,dict(episode,frames=total_frames,audio=True))
        merged.replace(out)
