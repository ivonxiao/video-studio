"""Translate source and editor descriptions into the current visual references."""
import re
from collections import defaultdict

from .casting_context import (character_reference_names, prop_reference_names, setting_reference_names,
                              without_bound_asset_details, without_clothing_colors, without_reference_colors,
                              without_reference_wardrobe)


REFERENCE = r"(?:@图片\d+|图\d+|<Picture \d+>)(?:第\d+格)?"
SHOT = re.compile(r"^\s*镜头(?:引用)?\s*(\d+)(?=\s|[（(:：·])")
EDITOR_SHOT = re.compile(r"^\s*镜头\s*(\d+)\s*(?:[（(][^）)\n]*[）)]\s*)?[：:]")
ANNOTATED_REFERENCE = re.compile(rf"({REFERENCE})「([^」\n]+)」")
DOUBLE_REFERENCE = re.compile(rf"({REFERENCE})(?!\d|第\d+格)(?:[ \t]*\1(?!\d|第\d+格))+")
CATEGORIES = {"characters":"人物", "settings":"场景", "props":"道具"}

_QUOTED_TEXT = r'“[^”\n]*”|「[^」\n]*」|『[^』\n]*』|"[^"\n]*"'
_QUOTED = re.compile(rf"({_QUOTED_TEXT})")
_VISUAL_SEPARATOR = re.compile(rf'{_QUOTED_TEXT}|(?P<separator>[ \t]*→[ \t]*|[，,。；;！？!?])')
_DUPLICATE_SEPARATOR = re.compile(
    rf'{_QUOTED_TEXT}|(?P<separator>[ \t]*→[ \t]*|[。；;！？!?]|(?<!\d)[，,]|[，,](?!\d)|\.(?=\s|$))')
_SHOT_REFERENCES = re.compile(rf"(本镜(?:使用|参考)[ \t]*)({REFERENCE}(?:[ \t]*[、,，][ \t]*{REFERENCE})+)")
_OVERLAY = re.compile(r"字幕|叠字|文字叠加|标题卡|字卡|姓名条|角标|水印|片[头尾](?:文字|字样|提示|标题)|"
                      r"\b(?:subtitles?|text overlays?|title cards?|end cards?|lower thirds?|watermarks?)\b",re.I)
_END_LABEL = re.compile(r"未完待续|敬请期待|to be continued",re.I)
_PRESENTATION = re.compile(r"画面|屏幕|出现|显示|浮现|弹出|竖排|字样|片尾|右侧|左侧|"
                           r"\b(?:appears?|shows?|displays?|pops? up|on[- ]screen)\b",re.I)
_PHYSICAL_WRITING = re.compile(r"招牌|门牌|路牌|信封|信件|证件|纸条|照片|包装|(?:手机|电脑|电视)屏幕|"
                               r"\b(?:sign|letter|envelope|phone screen|label|photograph)\b",re.I)
_NO_OVERLAY = re.compile(r"禁止|不要|不得|去除|移除|无(?:任何)?字幕|\b(?:no|without)\s+subtitles?\b",re.I)
_SPOKEN = re.compile(r"(?:说|说道|喊|喊道|念|念道|朗读|台词|对白|旁白|切镜处保持对白连续|\b(?:says?|reads?|whispers?))\s*[：:]?\s*$",re.I)
_INSCRIPTION = re.compile(r"(?:写着|写有|刻着|刻有|印着|印有|显示(?:文字|字样)?|标有|印有字样)\s*[：:]?\s*$")
_INFERRED_SPEECH = re.compile(
    r"(?:[，,、]\s*|(?<=。)|^)\s*(?:(?:口中|嘴里)(?:低声|轻声|反复)?(?:念叨|自语|嘀咕|嘟囔|说着)|"
    r"(?:低声|轻声)自语)(?:着)?[^，,、。；;！!？?→\n]*")
_PRINT_HANDLING = (r"双手(?:握持|握住|拿着|拿住|托住)|手持|握住|捏住|折叠|折弯|压折|撕开|翻转|放回|递出|接过|拾起|捡起|"
                   r"(?:拇指|手指|指尖|指腹)(?:轻轻)?(?:按在|压住|碰到|推着)")
_PROP_HANDLING = re.compile(r"放回|放下|摆齐|摆放|放到|放进|归位|塞进|推入|搁在|递出|递给|接过|托住|拿起|捡起|拾起|举起")
PROP_CONTINUITY = "按本镜已写明的动作和接触关系，连续呈现道具运动，避免道具无故悬停或跳位。"
_LEGACY_PROP_RULES = (
    "道具拿起前由原支撑面承托，搬动时用手握稳。放回时先让底部接触指定支撑面，确认承重后再松手。"
    "交接时等对方握稳再松手，禁止让道具停在半空。",
    "把道具底面放稳在书架或柜格的水平层板上，层板承重后再放手。镜头交代底面与层板的接触。",
)


def spoken_quotes(prompt):
    """Locate explicitly spoken quotes, excluding inscriptions and visual descriptions."""
    return [match for match in _QUOTED.finditer(prompt)
            if _SPOKEN.search(prompt[prompt.rfind("\n",0,match.start())+1:match.start()])]


def replace_spoken_quote(prompt,match,text):
    # Prefer quote marks absent from the new line so the transcript stays parseable.
    for left,right in ((match[0][0],match[0][-1]),("“","”"),("「","」"),("『","』"),('"','"')):
        if right not in text:
            return prompt[:match.start()]+left+text+right+prompt[match.end():]
    return None


def without_inferred_speech(text):
    """Drop oral summaries from source actions. The separately scheduled script owns speech."""
    parts=_QUOTED.split(text)
    for index in range(0,len(parts),2):
        parts[index]=_INFERRED_SPEECH.sub("",parts[index])
    return "".join(parts)


def physical_props(text, visible, photos, props):
    # Editable prompts can contain the exact rules added by older prompt formats.
    if any(rule in text for rule in _LEGACY_PROP_RULES):
        parts=_QUOTED.split(text)
        for index in range(0,len(parts),2):
            for rule in _LEGACY_PROP_RULES:
                parts[index]=parts[index].replace(rule,"")
        text="".join(parts)
    paper_refs=visible&photos
    if paper_refs:
        sheets="、".join(sorted(paper_refs))
    if visible and visible<=photos:
        paper="(?:相纸|"+"|".join(re.escape(token)+r"(?!\d|第\d+格)" for token in sorted(visible))+")"
        context=r"[^，,、。；;！!？?→\n]{0,12}"
        hands_on_paper=(rf"(?:{_PRINT_HANDLING})\s*(?:着|了)?(?:这张|那张|一张|同一张)?\s*{paper}|"
                        rf"{paper}(?:的)?(?:边角|边缘|纸面|中部){context}(?:{_PRINT_HANDLING})")
        if not re.search(hands_on_paper,text):
            return (f"拍实体相纸特写，{sheets}的相纸边缘和相纸外的真实背景同时可见。"
                    "相纸上的人和场景是静止印刷图像，全程限制在相纸边界内。镜头只拍相纸，禁止进入印刷场景、"
                    "把照片人物叠到背景中或让人物离开相纸。")
    if visible&props and _PROP_HANDLING.search(text) and PROP_CONTINUITY not in text:
        text=text.rstrip("。 ")+"。"+PROP_CONTINUITY
    if paper_refs:
        instruction=(f"{sheets}的正面始终沿用定稿的同一张印刷图像，保持照片的横竖比例和人物构图。"
                     "分镜所写的翻面、递交和举起只改变相纸姿态，正面再入画时保留同一图案。")
        if instruction not in text:
            text=text.rstrip("。 ")+"。"+instruction
    return text


def _unique_reference_list(match):
    tokens=re.findall(REFERENCE,match[2])
    unique=list(dict.fromkeys(tokens))
    return match[0] if tokens==unique else match[1]+"、".join(unique)


def _without_repeated_clauses(text,spoken):
    parts=[]
    start=0
    for match in _DUPLICATE_SEPARATOR.finditer(text):
        if separator:=match["separator"]:
            parts.append((text[start:match.start()],separator))
            start=match.end()
    parts.append((text[start:],""))
    kept=[]
    for clause,separator in parts:
        key=clause.strip()
        if not key and kept and separator and separator==kept[-1][1]:
            continue
        if not key or key in spoken or _QUOTED.search(clause):
            key=None
        if key and kept and key==kept[-1][2]:
            kept[-1]=(kept[-1][0],separator,key)
        else:
            kept.append((clause,separator,key))
    return "".join(clause+separator for clause,separator,_ in kept)


def clean_submission(text,spoken=()):
    """Clean exact duplicates within a visual instruction, leaving quoted text and shot boundaries intact."""
    spoken=set(spoken)
    output=[]
    previous=None
    for line in text.split("\n"):
        if line.strip() in spoken or any(cue and (at:=line.find(cue))>=0 and _SPOKEN.search(line[:at])
                                        for cue in spoken):
            output.append(line)
            previous=None
            continue
        pieces=_QUOTED.split(line)
        for index in range(0,len(pieces),2):
            piece=DOUBLE_REFERENCE.sub(r"\1",pieces[index])
            pieces[index]=_SHOT_REFERENCES.sub(_unique_reference_list,piece)
        line="".join(pieces)
        heading=EDITOR_SHOT.match(line)
        start=heading.end() if heading else 0
        line=line[:start]+_without_repeated_clauses(line[start:],spoken)
        key=None if _QUOTED.search(line) else line.strip() or None
        if not key or key!=previous:
            output.append(line)
        previous=key
    return "\n".join(output)


def without_conflicting_group_stance(opening,actors):
    """Keep explicit seated and standing roles when a summary says everyone stands."""
    if not 2<=actors<=10:
        return opening
    count=("零","一","两","三","四","五","六","七","八","九","十")[actors]
    group=rf"[，,]((?:{count}人|所有人|在场人物|全体人物)(?:均|都))"
    summary=re.search(group+r"([^，。！？；]*?)(?:站立|站着)([。！？]?)$",opening)
    if not summary or not re.search(r"坐在|坐于|坐着|端坐|落座",opening[:summary.start()]):
        return opening
    detail=summary[2].strip()
    return opening[:summary.start()]+("，"+summary[1]+detail if detail else "")+summary[3]


def without_overlays(text):
    """Remove source overlay cues from visual prose while retaining photographed text."""
    if not (_OVERLAY.search(text) or _END_LABEL.search(text)):
        return text

    def is_overlay(clause):
        prose=re.sub(_QUOTED_TEXT,"",clause)
        if _PHYSICAL_WRITING.search(prose) or _NO_OVERLAY.search(prose):
            return False
        return bool(_OVERLAY.search(prose) or (
            _END_LABEL.search(clause) and not _SPOKEN.search(prose)
            and (_PRESENTATION.search(prose) or not prose.strip(" ：:") or _END_LABEL.fullmatch(prose.strip()))
        ))

    clauses=[]
    start=0
    for match in _VISUAL_SEPARATOR.finditer(text):
        if not (separator:=match["separator"]):
            continue
        clauses.append((text[start:match.start()],separator))
        start=match.end()
    clauses.append((text[start:],""))
    if not any(is_overlay(clause) for clause,_ in clauses):
        return text
    kept=[]
    for clause,separator in clauses:
        if is_overlay(clause):
            if kept and separator in {"。","！","？","!","?"}:
                kept[-1]=(kept[-1][0],separator)
        else:
            kept.append((clause,separator))
    return "".join(clause+separator for clause,separator in kept).strip(" ，,；;→")


def editor_mentions(images):
    labels=defaultdict(list)
    for key,item in images.items():
        if item.get("kind") in CATEGORIES and item.get("name"):
            labels[item.get("video_label") or item["name"]].append(key)
    return {key:"@"+name+(f"〔{index}〕" if len(keys)>1 else "")
            for name,keys in labels.items() for index,key in enumerate(sorted(keys),1)}


def editor_references(prompt,mentions):
    keys={name:key for key,name in mentions.items()}
    if not keys:
        return {int(heading[1])-1:[] for line in prompt.splitlines() if (heading:=EDITOR_SHOT.match(line))}
    pattern=re.compile("|".join(re.escape(name) for name in sorted(keys,key=len,reverse=True)))
    result={}
    for line in prompt.splitlines():
        if heading:=EDITOR_SHOT.match(line):
            refs=result.setdefault(int(heading[1])-1,[])
            refs.extend(keys[token] for token in dict.fromkeys(pattern.findall(line[heading.end():]))
                        if keys[token] not in refs)
    return result


def asset_aliases(images,catalog,key):
    image=images[key]
    asset=catalog.get(key,image)
    names={image.get("name"),image.get("video_label"),asset.get("name")}
    if image["kind"]=="characters":
        parent=image.get("parent") or asset.get("parent")
        actor=catalog.get(parent,images.get(parent,{}))
        names.add(actor.get("name"))
        localized=(actor or asset).get("localized_names",{})
        names.update(localized.get(field) for field in ("name","given","address"))
        names.update(localized.get("aliases") or {})
        for name in tuple(names):
            if name:
                names.update(character_reference_names(name))
        appearance=(actor or asset).get("appearance") or {}
        if "老人" in names and appearance.get("gender")=="male":
            names.update(("老年男子","老年男士","老年男性","年长男子"))
    return {name.strip() for name in names if name and name.strip()}


def alias_mappings(images,catalog,tokens):
    per_asset={key:asset_aliases(images,catalog,key) for key in tokens}
    reference_heads={"settings":setting_reference_names,"props":prop_reference_names}
    scoped_heads={key:{head for name in per_asset[key] for head in reference_heads[images[key]["kind"]](name)}
                  for key in tokens if images[key]["kind"] in reference_heads}
    for key in tokens:
        image=images[key]
        if image["kind"]!="characters":
            continue
        actor=catalog.get(image.get("parent") or key,image)
        appearance=actor.get("appearance") or {}
        if appearance.get("life_stage") in {"青年","年轻"}:
            heads={"年轻人","青年人"}
            if appearance.get("gender")=="male":
                heads.update(("年轻男子","青年男子"))
            elif appearance.get("gender")=="female":
                heads.update(("年轻女子","青年女子"))
            scoped_heads[key]=heads
    mentions=editor_mentions(images)
    roles={key for key,image in images.items() if image["kind"]=="characters"}
    role_names={key:asset_aliases(images,catalog,key) for key in roles}

    def mapping(keys,*,include_scoped_heads=False):
        labels=defaultdict(set)
        for key in keys:
            for name in per_asset.get(key,()):
                labels[name].add(tokens[key])
            if include_scoped_heads:
                for name in scoped_heads.get(key,()):
                    labels[name].add(tokens[key])
        return {name:next(iter(refs)) for name,refs in labels.items() if len(refs)==1}

    # An unbound asset can be mentioned in source beats without there being an image to cite.
    fallback={item["name"]:CATEGORIES[item["kind"]] for key,item in images.items()
              if key not in tokens and item.get("kind") in CATEGORIES and len(item.get("name",""))>=4}
    fallback.update({term:"" for item in images.values() if item.get("video_label")
                     for term in item.get("video_source_terms",[]) if term})
    defaults={**fallback,**mapping(tokens)}
    defaults.update({mentions[key]:tokens.get(key,CATEGORIES[images[key]["kind"]]) for key in mentions})

    def for_shot(keys,*,scoped=False):
        if not scoped:
            return {**defaults,**mapping(keys,include_scoped_heads=True)}
        bound=set(keys)
        offscreen={name:"画外人物" for key in roles-bound for name in role_names[key]}
        offscreen.update({mentions[key]:"画外人物" for key in roles-bound if key in mentions})
        offscreen.update({tokens[key]:"画外人物" for key in roles-bound if key in tokens and
                          all(other not in bound for other in tokens if tokens[other]==tokens[key])})
        return {**defaults,**offscreen,**mapping(keys,include_scoped_heads=True)}

    return for_shot


def rewrite(text,aliases,spoken=(),*,cast=(),props=(),settings=(),bound_scene=False):
    if not text:
        return text
    spoken=set(spoken)
    def remove_old_annotation(match):
        if match[2] in spoken:
            return match[0]
        label=aliases.get(match[2],"")
        return label if re.fullmatch(REFERENCE,label) else match[1]

    text=ANNOTATED_REFERENCE.sub(remove_old_annotation,text)
    terms=sorted(aliases,key=lambda name:(-len(name),name))
    patterns=[re.escape(name)+r"(?!\d|第\d+格)" if re.fullmatch(REFERENCE,name) else
              rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])" if name.isascii() else re.escape(name) for name in terms]
    replacements=re.compile("|".join(patterns)) if patterns else None
    pieces=_QUOTED.split(text)
    previous=""
    for index,piece in enumerate(pieces):
        if index%2 and (piece[1:-1] in spoken or _INSCRIPTION.search(previous)):
            continue
        previous=piece
        if replacements:
            piece=replacements.sub(lambda match:aliases[match[0]],piece)
        piece=without_reference_wardrobe(piece,cast)
        piece=without_bound_asset_details(piece,props)
        piece=without_bound_asset_details(piece,settings,setting=True,bound_scene=bound_scene)
        piece=without_reference_colors(piece,REFERENCE)
        pieces[index]=DOUBLE_REFERENCE.sub(r"\1",without_clothing_colors(piece))
    return "".join(pieces)
