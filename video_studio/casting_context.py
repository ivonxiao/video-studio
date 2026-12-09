"""Project source inventory prose onto story and styling cues suitable for a recast."""
import re


# Source records, including old role names and costume directions, may describe the
# original actor's face. Only copy recognized story facts and garment phrases.
_STAGE = (r"(?:约|大约)?\d{1,2}(?:\s*[-–至到]\s*\d{1,2})?\s*岁(?:左右)?|"
          r"[二三四五六七八九十两]+十?[多余]?岁|婴儿|幼儿|儿童|小孩|少年|少女|青少年|年轻|青年|成年|中年|老年|年迈")
_ROLE = (r"(?:富家|豪门|富二代|贫家|邻家)[男女]|[男女](?=[A-Za-z]|$)|男主角?|女主角?|男孩|女孩|男子|女子|男性|女性|男人|女人|男士|女士|先生|太太|夫人|"
         r"(?:男|女)?(?:宾客|客人|学生|医生|护士|助理|秘书|律师|警察|警官|教师|老师|记者|司机|保镖|"
         r"管家|保姆|佣人|服务员|经理|总裁|董事长|老板|员工|教授|军官|士兵|工人|厨师|店员|艺人|"
         r"歌手|演员|病人|新郎|新娘|同事|同学)|小学生|中学生|高中生|大学生|实习生")
_RELATIVE = r"祖母|祖父|外婆|外公|爷爷|奶奶|父亲|母亲|爸爸|妈妈|丈夫|妻子|女儿|儿子|兄弟|姐妹|哥哥|姐姐|弟弟|妹妹|继母|继父|孙女|孙子"
_STORY = (r"(?:在)?(?:医院|病房|学校|公司|办公室|婚礼|宴会)|"
          rf"(?:探视|探望|照顾|接送|保护|陪伴|寻找|联系)?(?:自己的?)?(?:{_RELATIVE})|"
          r"沉稳|内敛|严肃|威严|活泼|自信|拘谨|干练|温和|疲惫|端庄")
_COLOR = r"(?:棕黄|黄棕|棕红|红棕|栗棕|灰棕|亚麻|(?:深|浅|亮|暗|米|酒|藏|灰|墨|玫瑰)?(?:黑|白|红|黄|金|银|蓝|绿|灰|紫|棕|褐|粉|橙|青)|咖啡|卡其|米|驼)(?:色)?"
_CLOTHES = (r"西装|西服|正装|礼服|制服|校服|套装|裙装|连衣裙|百褶裙|长裙|短裙|裙|西裤|长裤|"
            r"牛仔裤|夹克|外套|风衣|大衣|卫衣|马甲|背心|衬衫|上衣|毛衣|T恤|领带|领结|"
            r"白大褂|医护外套|手术服|围裙|运动服|运动鞋|高跟鞋|皮鞋|靴|帽子|眼镜|耳环|耳钉|项链|戒指|腕表|手表|胸针")
_DETAIL = r"长袖|短袖|无袖|方领|翻领|圆领|立领|V领|修身|宽松|开叉|条纹|格纹|波点|印花|蕾丝|真丝|针织|牛仔|羊毛|棉质|皮质|双排扣"
_ENGLISH = (r"\b(?:\d{1,2}(?:[-– ]to[-– ]\d{1,2})?[- ]years?[- ]old|child|teenager|young adult|middle[- ]aged|elderly|"
            r"woman|man|girl|boy|mother|father|daughter|son|grandmother|grandfather|student|guest|assistant|"
            r"teacher|doctor|nurse|lawyer|officer|manager|director|bride|groom|"
            r"(?:(?:light|dark|short|long|black|white|red|brown|grey|gray|blue|navy|green|silk|striped|fitted)\s+)*"
            r"(?:suit|coat|jacket|shirt|dress|skirt|uniform|trousers|shoes|tie|glasses))\b")
_CUES = re.compile(rf"(?:{_STAGE}|{_ROLE}|{_STORY}|(?:{_COLOR})?(?:(?:{_DETAIL})的?)*(?:{_CLOTHES})|{_ENGLISH})", re.I)
_CLOTHING_COLOR = re.compile(rf"(?:(?:{_COLOR})(?:与|和|及|、|/|配)?){{1,3}}(?:的)?"
                             rf"(?=(?:(?:{_DETAIL})的?)*(?:{_CLOTHES}|医护外套|衣服|衣着|衣装|身影))")
_EN_CLOTHING_COLOR = re.compile(
    r"\b(?:(?:light|dark|pale|deep|navy|black|white|red|brown|grey|gray|blue|green|yellow|pink|purple|"
    r"orange|beige|silver|golden|maroon|burgundy|teal|ivory)[ -]+)+"
    r"(?=(?:(?:silk|striped|fitted|cotton|wool|leather|long|short)[ -]+)*"
    r"(?:suit|coat|jacket|shirt|dress|skirt|uniform|trousers|shoes|tie)\b)",re.I)
_ROLE_NAME = re.compile(_ROLE)
_CHILD_ROLE = r"小女孩|小男孩|小姑娘|幼童|孩童|小朋友"
_SUBJECT_NAME = re.compile(rf"(?:女儿|儿子|{_CHILD_ROLE}|女主角?|男主角?)(?P<name>(?!的)[\u3400-\u9fff]{{2,4}})$")
_SENIOR = re.compile(r"老年男子|年长男子|老年男士|老年男性|老人|老者")
_COSTUME = (r"(?:晚礼服|连体睡衣|睡衣|睡袍|睡裙|睡裤|家居服|纱裙|西装|西服|正装|礼服|旗袍|制服|校服|套装|"
            r"裙装|连衣裙|百褶裙|半身裙|长裙|短裙|牛仔裤|西裤|长裤|短裤|裤子|夹克|外套|风衣|大衣|"
            r"卫衣|马甲|背心|衬衫|衬衣|上衣|毛衣|针织衫|开衫|T恤|白大褂|运动服|衣服|衣装|便装|"
            r"运动鞋|鞋子|皮鞋|高跟鞋|拖鞋|凉鞋)")
_COSTUME_DETAILS = (rf"(?:中式|西式|亮片|纱质|缎面|毛绒|法兰绒|镶边|荷叶边|绣花|刺绣|"
                    rf"(?:绣有|印有|缀有)[^，、。；！？→\n@<>的]{{1,14}}的|{_DETAIL})")
_COSTUME_DESCRIPTION = (rf"(?:(?:(?:{_COLOR}(?:与|和|及|、|/|配|相间|拼色)?){{1,3}}的?)?"
                        rf"(?:{_COSTUME_DETAILS}的?){{0,6}}{_COSTUME}"
                        rf"|{_COLOR}(?:衣|裙|裤)|裙)(?:套装|两件套|三件套|造型|穿搭){{0,2}}")
_WARDROBE = rf"(?:一[件条套顶双])?{_COSTUME_DESCRIPTION}(?:(?:与|和|、|搭配|配着?)(?:一[件条套顶双])?{_COSTUME_DESCRIPTION})*"
_WEARING = r"(?:身穿|身着|穿着|一身|一袭|穿(?!上|进|过|出))"
_WARDROBE_CHANGE = re.compile(r"(?:换上|穿上|脱下|脱掉|换下|披上|取下|套上)(?:一[件条套顶双])?$")
_BARE_FEET = re.compile(r"(?:赤着脚|光着脚|赤脚|光脚|赤足)(?=一步步|缓缓|慢慢|快步|从|走|跑|站|踩|踏)")
_SHOE_CHANGE = re.compile(r"(?:脱下|脱掉|穿上|换上|取下|踢掉)[^，。；→]{0,10}鞋|(?:将|把)[^，。；→]{0,8}鞋(?:脱下|脱掉|取下|踢掉)")
_WARDROBE_INTERMEDIATE = (rf"(?:年幼|幼童|孩童|小朋友|小女孩|小男孩|小姑娘|小伙子|年长|老人|老者|"
                          rf"{_STAGE}|{_ROLE}|{_RELATIVE})")
_PROP_NAME = re.compile(r"智能手机|手机|托盘|酒杯|茶杯|水杯|药瓶|钥匙|信封|信件|项链|手表|托架|监护仪|"
                        r"花束|包裹|行李箱|公文包|钱包|拐杖|手杖|轮椅|护目镜|奖杯|徽章|证件|便签|手枪|"
                        r"高脚杯|邀请函|书签|照片|相框|皮包|手提包|公仔|书籍|跑车|超跑|汽车")
_SET_NAME = re.compile(r"ICU病房|入口广场|儿童卧室|射击场|图书馆|停车场|咖啡厅|宴会厅|办公区|楼梯区|"
                       r"派对场地|客厅|书房|卧室|大厅|病房|走廊|厨房|花园|庭院|广场|餐厅|教室|办公室|"
                       r"门厅|楼梯间|医院|街道|店铺")
_ASSET_MATERIAL = (r"牛皮纸|亚克力|钢化玻璃|大理石|不锈钢|红木|胡桃木|实木|原木|"
                   r"皮革|皮质|金属|塑料|纸质|陶瓷|玻璃|石材|木质|木制|钢制|铜制|铝制")
_PROP_STYLE = (r"雕花|镂空|烫金|鎏金|镀金|镶钻|无标识|复古|老式|半透明|透明|磨砂|哑光|"
               r"长方形|椭圆形|圆形|方形|条纹|格纹|印花|小巧|小型|大型")
_SET_STYLE = (r"公主风|欧式装饰|古典装饰|传统装饰|欧式|美式|中式|现代风|古典|复古|传统|豪华|奢华|简约|极简|"
              r"巴洛克|挑空层高|挑空|复式|花格|雕花|镂空|格栅|木(?=地板|地面|门|窗|书架)|砖(?=地面|墙)")
_SET_FIXTURE = r"门口|出入口|走廊|楼梯|窗户|门|窗|墙面|墙|地板|地面|天花板|大床|床沿|床头柜|床头|沙发|桌子|椅子|窗帘|书架|柜台|地毯|吊灯"


def without_reference_colors(text,reference):
    return re.sub(rf"(?:(?:{_COLOR})(?:与|和|及|、|/|配)?){{1,3}}(?:的)?(?={reference})","",text)


# Only locations and explicitly linked family actions survive projection from scene prose.
# A noun such as "女学生" in "拦截女学生" identifies the other person in the scene.
_SCENE = re.compile(r"(?:在)?(?:医院|病房|学校|公司|办公室|婚礼|宴会)|"
                    rf"(?:探视|探望|照顾|接送|保护|陪伴|寻找|联系)(?:自己的?)?(?:{_RELATIVE})")
_SOCIAL_ROLE = (r"(?:家族|家业|企业|集团)(?:的)?(?:掌权者|掌权人|掌权老人|掌门人|继承人|创始人|管理者|负责人|高管)|"
                r"家庭权威长辈|家族[男女]?主人的配偶|富家千金|研究员|科学家|实验员|\b(?:business owner|family patriarch|"
                r"family matriarch|executive|founder|heiress|heir)\b")
_SUBJECT = re.compile(rf"{_SOCIAL_ROLE}|{_STAGE}|年长|老人|{_ROLE}|{_RELATIVE}|"
                      r"沉稳|内敛|严肃|威严|活泼|自信|拘谨|干练|温和|疲惫|端庄|"
                      r"\b(?:male|female|boy|girl|man|woman|student|doctor|teacher|nurse|lawyer|"
                      r"mother|father|son|daughter|assistant|guest|young adult|elderly|middle[- ]aged)\b",re.I)
_MALE = re.compile(r"男|先生|父亲|爸爸|丈夫|祖父|爷爷|外公|新郎|儿子|哥哥|弟弟|孙子|\b(?:male|man|boy|father|son)\b",re.I)
_FEMALE = re.compile(r"女|女士|太太|夫人|母亲|妈妈|妻子|祖母|奶奶|外婆|新娘|姐姐|妹妹|\b(?:female|woman|girl|mother|daughter)\b",re.I)


def subject_label(name):
    # In a possessive label (e.g. 女主的司机), the final noun names the subject.
    return name.rsplit("的",1)[-1]


def casting_sex(name):
    label=casting_cues(subject_label(name),pattern=_SUBJECT)
    male=bool(_MALE.search(label))
    female=bool(_FEMALE.search(label))
    if male != female:
        return "male" if male else "female"
    return ""


def subject_context(name,note,direction):
    role=casting_cues(subject_label(name),pattern=_SUBJECT)
    # Legacy fallback directions repeat the source label inside an English template.
    # Exclude clauses involving other people from actor-specific attributes.
    traits=[fragment for value in (note,direction) for fragment in re.split(r"[，。；,;\n]",value or "")
            if not re.search(r"Design the stable facial identity|[与向被]|和(?:[男女]|自己的)|(?:[男女]主|[父母]亲)的|探视|拦截|告知|照顾|寻找|联系|保护",fragment,re.I)]
    return " / ".join(dict.fromkeys(v for v in [role,casting_cues(*traits,pattern=_SUBJECT)] if v))


def scene_context(reason):
    return casting_cues(reason,pattern=_SCENE)


def without_clothing_colors(text):
    text=_CLOTHING_COLOR.sub("",text.replace("白大褂","医护外套"))
    return _EN_CLOTHING_COLOR.sub("",text)


def character_reference_names(name):
    identity,*looks=re.split(r"[／/]",name,maxsplit=1)
    identity=identity.strip()
    names={identity}
    names.update(_ROLE_NAME.findall(identity))
    names.update(re.findall(_CHILD_ROLE,identity))
    if person:=_SUBJECT_NAME.search(identity):
        names.add(person[0])
        names.add(person["name"])
    if _SENIOR.search(identity):
        names.update(("老人","老者"))
    if heir:=re.search(r"(?:年轻|青年)?继承人$",identity):
        names.update((heir[0],"继承人"))
    if looks and (look:=re.fullmatch(rf"(?P<wardrobe>{_WARDROBE})(?P<trait>威严|流泪|流着泪|含泪|流泪的)?"
                                    rf"(?P<label>(?:{_STAGE})?(?:{_ROLE}))",looks[0].strip())):
        names.update((look["wardrobe"]+look["label"],look["label"]))
        if look["trait"]=="威严":
            names.add(look[0])
    names.update(term[1:] for term in tuple(names) if len(term)>2 and term[0] in "男女"
                 and term[1:] not in {"宾客","客人","学生","同学"} and _ROLE_NAME.fullmatch(term[1:]))
    if proper:=re.search(r"[A-Za-z][A-Za-z.'’-]*(?:\s+[A-Za-z][A-Za-z.'’-]*)+",identity):
        names.add(proper[0])
    return {term for term in names if len(term)>1}


def without_reference_wardrobe(text, references):
    if not references:
        return text
    reference="(?:"+"|".join(re.escape(ref) for ref in sorted(references,key=lambda ref:(-len(ref),ref)))+r")(?!\d|第\d+格)"
    def strip_outfit(match):
        return match[0] if _WARDROBE_CHANGE.search(text[:match.start()]) else ""

    text=re.sub(rf"{_WEARING}?{_WARDROBE}\s*的?\s*"
                rf"(?:{_WARDROBE_INTERMEDIATE}\s*){{0,4}}小?(?={reference})",strip_outfit,text)
    text=re.sub(rf"{_WEARING}?{_WARDROBE}\s*(流着泪|流泪|含泪)的?\s*(?={reference})",
                lambda m:m[0] if _WARDROBE_CHANGE.search(text[:m.start()]) else m[1]+"的",text)
    text=re.sub(rf"{_WEARING}(?:{_COLOR}|{_COSTUME_DETAILS}){{1,6}}的?\s*(?={reference})","",text)
    text=re.sub(rf"({reference})\s*(?:{_WEARING}|着){_WARDROBE}",r"\1",text)
    text=re.sub(rf"{_WEARING}(?:中老年|青少年|{_STAGE})(?={reference})","",text)
    text=re.sub(rf"({reference})\s*[（(]\s*{_WEARING}?{_WARDROBE}\s*[）)]",r"\1",text)
    return "".join(_BARE_FEET.sub("",beat) if re.search(reference,beat) and not _SHOE_CHANGE.search(beat) else beat
                   for beat in re.split(r"([。；！？→])",text))


def prop_reference_names(name):
    heads={match[0] for match in _PROP_NAME.finditer(name) if not name[match.end():].strip()}
    if "智能手机" in heads:
        heads.add("手机")
    return heads


def setting_reference_names(name):
    heads={match[0] for match in _SET_NAME.finditer(name) if not name[match.end():].strip()}
    heads.update(short for short,long in (("卧室","儿童卧室"),("病房","ICU病房"),("广场","入口广场")) if long in heads)
    return heads


def without_bound_asset_details(text, references, *, setting=False, bound_scene=False):
    if not references:
        return text
    reference="(?:"+"|".join(re.escape(ref) for ref in sorted(references,key=lambda ref:(-len(ref),ref)))+r")(?!\d)"
    style=_SET_STYLE if setting else _PROP_STYLE
    detail=rf"(?:{_COLOR}(?:调|系)?|{_ASSET_MATERIAL}|{style})"
    descriptors=rf"{detail}(?:[ \t]*(?:、|和|与|及)?[ \t]*{detail}){{0,7}}(?:款式|样式|风格|材质|质感|配色|饰面)?"
    text=re.sub(rf"{descriptors}(?:制成|制作)?的?[ \t]*(?={reference})","",text)
    text=re.sub(rf"({reference})[ \t]*[（(][ \t]*{descriptors}[ \t]*[）)]",r"\1",text)
    appearance=(rf"(?:的)?(?:颜色|配色|材质|外观|风格|装修|造型)?"
                rf"(?:为|是|呈现?|采用|使用|由){descriptors}(?:制成|制作)?")
    text=re.sub(rf"(^|[，。；,;])[ \t]*{reference}{appearance}[ \t]*(?:[，。；！？,.!?;]|$)",r"\1",text)
    text=re.sub(rf"({reference}){appearance}(?=[ \t]*(?:[，。；、！？,.!?;]|$))",r"\1",text)
    if setting:
        text=re.sub(rf"({reference}的){descriptors}的?(?={_SET_FIXTURE})",r"\1",text)
        if bound_scene or re.search(reference,text):
            text=re.sub(rf"{descriptors}的?(?={_SET_FIXTURE})","",text)
            text=re.sub(r"大床床沿","床沿",text)
    return text


def casting_cues(*fields,pattern=_CUES):
    phrases = []
    for value in fields:
        end = -1
        for match in pattern.finditer(value or ""):
            if match.start() == end:
                phrases[-1] += match.group()
            else:
                phrases.append(match.group())
            end = match.end()
    return " / ".join(dict.fromkeys(phrases))
