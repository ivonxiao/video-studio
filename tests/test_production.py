import base64
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import cv2
import numpy as np
from fastapi import HTTPException
from fastapi.testclient import TestClient
from video_studio.admin import create_app
from video_studio import currency, native_av, render_media, storyboard, video_work
from video_studio.media_presets import PresetSave
from video_studio.projects import ProjectStore
from video_studio.productions import Production
from video_studio.render_services import ImageRejected, MediaProfile, MediaServices, Rejected, ServiceFailure, SubmissionFailure


def make_source(file,audio,duration=2.5,frequency=440):
    inputs=["-f","lavfi","-i",f"testsrc2=size=360x640:rate=24:duration={duration}"]
    if audio:inputs+=["-f","lavfi","-i",f"sine=frequency={frequency}:duration={duration}"]
    subprocess.run(["ffmpeg","-nostdin","-v","error",*inputs,"-c:v","libx264","-pix_fmt","yuv420p",
                    "-c:a","aac",str(file)],check=True)


class TestServices:
    def __init__(self):
        self.image_count=0
        self.visual=0
        self.profile=MediaProfile(seedream_model="image-test",seedance_20_model="video-test")
        self.keys={"ark":"test","speech":"test"}
        self.jobs={}
        self.prompts=[]

    def image(self,source,approved,prompt,size,dest):
        self.image_count+=1
        if source or approved:
            shutil.copyfile(source or approved,dest)
        else:
            _,encoded=cv2.imencode(".jpg",np.full((64,96,3),235,dtype=np.uint8))
            dest.write_bytes(encoded.tobytes())

    def transcribe(self,audio):
        assert audio.is_file()
        return [dict(start=0.05,end=.8,text="你好。")]

    def submit_video(self,prompt,refs,duration,ratio):
        assert refs
        self.prompts.append(prompt)
        self.visual+=1
        key="cgt-"+str(self.visual)
        self.jobs[key]=duration
        return key

    def await_video(self,task):return task

    def download(self,task,file):
        if file.exists():file.unlink()
        make_source(file,True,self.jobs[task],880)


class ProductionTest(unittest.TestCase):
    @staticmethod
    def bind_test_video(manager,run):
        preset=manager.save_media_preset(PresetSave(kind="video",name="测试视频配置",family="seedance-2.0",
            connection=dict(model="test-model",base_url="https://video.example/v3",api_key="test-key")))
        run["video_configuration"]=dict(id=preset["id"])

    def test_wearable_state_does_not_invent_actions_or_backfill_an_unobserved_state(self):
        from video_studio import wearable_continuity

        assets=[dict(candidate="role",name="女主许宁",kind="characters"),
                dict(candidate="look",name="女主许宁／正装",kind="characters",parent="role"),
                dict(candidate="other",name="赵先生",kind="characters"),
                dict(candidate="garden",name="花园",kind="settings"),
                dict(candidate="room",name="客厅",kind="settings")]
        catalog={item["candidate"]:item for item in assets}
        rows=[
            ("女主站立","朝前看","站定","garden"),
            ("女主许宁佩戴着透明护目镜","女主将透明护目镜从脸上摘下，再看向赵先生","女主站定","garden"),
            ("女主走近赵先生","左手摘下右耳旁的透明眼镜，随后轻轻点头","女主点头","garden"),
            ("女主看向门口","女主戴上墨镜","停在原地","garden"),
            ("女主面对赵先生","女主摘下墨镜，再走进屋里","走向门","garden"),
            ("女主来到客厅","停在门边","看向前方","room"),
        ]
        clips=[]
        for i,(opening,change,closing,scene) in enumerate(rows):
            ids=["look",scene] if i==2 else ["look","other",scene]
            clips.append(dict(start=i*96,frames=96,asset_ids=ids,
                              source_reading=dict(opening=opening,change=change,closing=closing,camera="中景")))
        jobs=[dict(start=c["start"],frames=96,shots=[i],asset_ids=c["asset_ids"],duration=5)
              for i,c in enumerate(clips)]
        episode=dict(id="episode",clips=clips,jobs=jobs)
        images={key:dict(asset,status="approved",version=str(uuid4())) for key,asset in catalog.items()}
        run=dict(country="CN",locale="zh-Hans",video_family="seedance-2.0",episodes=[episode],
                 board=dict(images=images),agent=dict(assets=assets,staging=[]))
        prompts=[native_av.job_request(run,episode,Path("episode"),job,i,[],preview=True)[0] for i,job in enumerate(jobs)]
        self.assertNotIn("透明护目镜",prompts[0])
        self.assertIn("的透明护目镜按本镜记录的摘戴顺序和前后状态呈现",prompts[1])
        self.assertNotIn("全镜保持未佩戴",prompts[2])
        self.assertNotIn("抬手轻触耳侧",prompts[2])
        self.assertIn("摘下右耳旁的透明眼镜，随后轻轻点头",prompts[2])
        self.assertIn("戴上墨镜",prompts[3])
        self.assertIn("摘下墨镜",prompts[4])
        self.assertNotIn("配件佩戴以本镜状态为准",prompts[5])
        self.assertEqual(wearable_continuity.plan(episode,catalog)[2]["conflicts"],{("role","eyewear")})
        self.assertIn("摘下右耳旁的透明眼镜",episode["clips"][2]["source_reading"]["change"])

    def test_character_names_are_locked_across_episodes_and_source_names_are_replaced(self):
        from video_studio import character_names

        actor=dict(candidate="lucas",kind="characters",name="富家男Lucas",voice_direction="自然声线")
        look=dict(candidate="uniform",kind="characters",name="富家男Lucas／校服",parent="lucas")
        caller=dict(candidate="mother",kind="characters",name="Mrs. Sterling")
        extra=dict(candidate="doctor",kind="characters",name="急诊医生")
        episodes=[dict(id=str(n),position=n,audio=True,source_lines=[
            dict(start=.2,end=1.8,text="Hi, Lucas. Call Mrs. Sterling.")]) for n in (1,2)]
        run=dict(country="CN",locale="zh-Hans",episodes=episodes,agent=dict(assets=[actor,look,caller,extra],staging=[]))
        manager=SimpleNamespace(save=lambda _:None)
        def ask(config,instructions,context,pictures,schema):
            if schema is character_names.LocalizedCast:
                self.assertEqual([r["role_id"] for r in context["roles"]],["lucas","mother","doctor"])
                return schema.model_validate(dict(roles=[
                    dict(role_id="lucas",name="陆子衡",given="子衡",aliases=[
                        dict(source="Lucas",form="given"),dict(source="卢卡斯",form="given",evidence_name="Lucas")]),
                    dict(role_id="mother",name="周静雯",address="周女士",aliases=[dict(source="Mrs. Sterling",form="address")]),
                    dict(role_id="doctor",name="冯明诚",aliases=[dict(source="医生")]),
                ]),context=context)
            if schema is character_names.DialogueNames:
                return schema(names=[])
            self.assertIs(schema,native_av.Translation)
            self.assertEqual([entry["name"] for entry in context["character_names"]],["陆子衡","周静雯","冯明诚"])
            return schema(lines=[native_av.Line(index=0,speaker="富家男Lucas",speaker_id="lucas",
                                                text="卢卡斯，麻烦请 Mrs. Sterling 和医生过来。")])
        native_av.prepare_dialogue(manager,run,Path("unused"),None,None,ask)
        self.assertEqual(run["character_names"]["lucas"]["name"],"陆子衡")
        self.assertNotIn("uniform",run["character_names"])
        for ep in episodes:
            self.assertIn("Lucas",ep["source_lines"][0]["text"])
            self.assertEqual(ep["lines"][0]["text"],"子衡，麻烦请 周女士 和医生过来。")
            self.assertEqual(ep["lines"][0]["speaker"],"陆子衡")
            self.assertEqual(ep["lines"][0]["speaker_id"],"lucas")
        self.assertEqual(character_names.Names(run).replace("Lucasian / Lucas"),"Lucasian / 子衡")
        character_names.prepare(manager,run,None,lambda *_:self.fail("An assigned name must be reused"))

    def test_dialogue_uses_audio_timing_even_when_the_source_has_subtitles(self):
        from video_studio import character_names

        cue=dict(start=.5,end=1.5,text="Words from the audio.")
        episode=dict(id="episode",position=1,extension=".mp4",frames=48,audio=True)
        run=dict(project_id="project",country="US",locale="en",episodes=[episode],agent=dict(assets=[],staging=[]))
        transcribe=Mock(return_value=[cue])
        services=SimpleNamespace(keys={"speech":"test-key"},profile=SimpleNamespace(speech_model="test-asr"),
                                 transcribe=transcribe)

        def ask(_config,_instructions,context,_pictures,schema):
            self.assertEqual(context["lines"],[dict(index=0,**cue)])
            return schema(lines=[native_av.Line(index=0,speaker="Narrator",text=cue["text"])])

        with TemporaryDirectory() as tmp,patch.object(character_names,"prepare"),patch.object(character_names,"prepare_dialogue_names"):
            root=Path(tmp)
            original=root/"videos"/run["project_id"]/"episode.mp4"
            original.parent.mkdir(parents=True)
            source=root/"episode"/"source.mp4"
            source.parent.mkdir()
            video=root/"video.mp4"
            subtitles=root/"overlay.srt"
            make_source(video,True,duration=2)
            subtitles.write_text("1\n00:00:00,100 --> 00:00:01,000\nDifferent words from the subtitles.\n")
            subprocess.run(["ffmpeg","-v","error","-i",str(video),"-i",str(subtitles),
                            "-c:v","copy","-c:a","copy","-c:s","mov_text",str(original)],check=True)
            shutil.copyfile(original,source)
            manager=SimpleNamespace(store=SimpleNamespace(path=root),save=Mock())
            native_av.prepare_dialogue(manager,run,root,services,None,ask)
        transcribe.assert_called_once()
        self.assertEqual(episode["source_lines"],[cue])
        self.assertEqual(episode["lines"][0]["start"],cue["start"])

    def test_applying_names_to_existing_dialogue_keeps_original_and_archived_take(self):
        from video_studio import character_names

        actor=dict(candidate="hero",kind="characters",name="Lucas")
        image=dict(actor,version=str(uuid4()),status="approved")
        reading=dict(camera="中景",opening="Lucas 转身",change="停顿",closing="站稳")
        job=dict(start=0,frames=72,duration=4,shots=[0],asset_ids=["hero"],prompt="旧提示词",
                 done=True,real_time=True)
        slot=native_av.prompt_slot("seedance-2.0",job)
        old_take={"id":str(uuid4()),"prompt":"旧视频提交时的 Lucas"}
        episode=dict(id="e1",position=1,stage="completed",audio=True,clips=[
            dict(start=0,frames=72,source_reading=reading,asset_ids=["hero"])],
            lines=[dict(start=.5,end=2,text="Lukas，回来。",speaker="Lucas")],
            source_lines=[dict(start=.5,end=2,text="Lucas, come back.")],jobs=[job],
            prompt_edits={slot:"让 Lucas 自然地说：“Lukas，回来。”"},
            segment_versions={slot:dict(items=[old_take],selected=old_take["id"],last_number=1)})
        run=dict(country="CN",locale="zh-Hans",state="running",video_family="seedance-2.0",episodes=[episode],
                 board=dict(revision=2,images={"hero":image}),agent=dict(assets=[actor],staging=[]),
                 character_names={"hero":dict(name="陆子衡",given="子衡",aliases={"Lucas":"given"})})
        episode["dialogue_names_signature"]=character_names.dialogue_signature(episode)
        manager=SimpleNamespace(save=lambda _:self.fail("Revised cues must be saved as a unit"))
        def ask(config,instruction,context,pictures,schema):
            self.assertEqual(context["lines"][0]["text"],"Lukas，回来。")
            self.assertEqual(context["lines"][0]["names"][0]["name"],"陆子衡")
            return schema(lines=[dict(index=0,speaker="陆子衡",text="子衡，快回来。")])
        self.assertEqual(native_av.localize_prepared_dialogue(manager,run,Path("unused"),None,ask),1)
        updated=run["episodes"][0]
        self.assertEqual(updated["stage"],"completed")
        self.assertEqual(updated["source_lines"][0]["text"],"Lucas, come back.")
        self.assertEqual(updated["lines"][0]["speaker"],"陆子衡")
        self.assertEqual(updated["segment_versions"][slot]["items"],[old_take])
        self.assertIn("让 @图片1 自然地说：“子衡，快回来。”",updated["jobs"][0]["prompt"])
        self.assertFalse(character_names.needs_dialogue_application(updated))

    def test_dialogue_only_name_is_reused_and_existing_cast_aliases_are_extended(self):
        from video_studio import character_names

        run=dict(country="US",locale="en-US",agent=dict(assets=[dict(candidate="mia",name="赵美霞",kind="characters")]),
                 character_names={"mia":dict(name="Mia Chou",aliases={"赵美霞":"full"})},episodes=[
                     dict(source_lines=[dict(text="赵美霞拿走了照片，苏婉是清白的。")],
                          lines=[dict(text="Meixia Zhao took the photo. Su Wan is innocent.")]),
                     dict(source_lines=[dict(text="苏婉回来了。")])])
        calls=[]
        def ask(config,instruction,context,pictures,schema):
            calls.append(context)
            if len(calls)==1:
                return schema(names=[
                    dict(source="赵美霞",line=0,role_id="mia",aliases=[dict(source="Meixia Zhao")]),
                    dict(source="苏婉",line=0,name="Sophie Bennett",given="Sophie",aliases=[dict(source="Su Wan")]),
                    dict(source="不存在的人",line=0,name="Someone Else")])
            entries={entry["name"]:entry for entry in context["names"]}
            self.assertIn("Sophie Bennett",entries)
            return schema(names=[dict(source="苏婉",line=0,role_id=entries["Sophie Bennett"]["role_id"],
                                      aliases=[dict(source="Wan Su")])])
        manager=SimpleNamespace(save=lambda _:None)
        character_names.prepare_dialogue_names(manager,run,None,ask)
        character_names.prepare_dialogue_names(manager,run,None,ask)
        names=character_names.Names(run)
        self.assertEqual(len(calls),2)
        self.assertEqual(len(run["dialogue_character_names"]),1)
        self.assertEqual(names.replace("Meixia Zhao told WAN SU that Su Wan is back."),
                         "Mia Chou told Sophie Bennett that Sophie Bennett is back.")
        self.assertEqual(names.speaker("Sophie Bennett"),("Sophie Bennett",None))

    def test_video_prompt_uses_shot_reference_numbers_and_preserves_spoken_words(self):
        names={"lead":"女主许晴","party":"女主许晴／藏青色西装","work":"女主许晴／红色外套",
               "guest":"红裙女宾客","tray":"白色陶瓷托盘"}
        images={key:dict(name=name,kind="props" if key=="tray" else "characters",
                         version=str(uuid4()),status="approved")
                for key,name in names.items()}
        for key in ("party","work"):
            images[key]["parent"]="lead"
        catalog=[dict(item,candidate=key) for key,item in images.items()]
        outfit_a=dict(opening="女主穿藏青色西装走向红裙女宾客",change="周围宾客持续鼓掌，画面右侧弹出竖排白色“未完待续”字幕",
                      closing="女主接过白色托盘，旁白字幕出现在底部，人物姓名条写着“许晴／主办人”",
                      camera="全景平视",story="同一动作的重复复述")
        outfit_b=dict(opening="女主穿红色外套向右转身",change="女主在说话，手机屏幕显示“CALL, NOW”",closing="停在门边",
                      camera="固定机位",story="重复复述")
        ep=dict(id="episode",clips=[dict(start=0,frames=24,asset_ids=["party","guest","tray"],source_reading=outfit_a),
                                    dict(start=24,frames=24,asset_ids=["work"],source_reading=outfit_b)])
        job=dict(start=0,frames=48,duration=4,shots=[0,1],asset_ids=["party","guest","tray","work"])
        ep["jobs"]=[job]
        cue=dict(start=1.05,end=1.9,text="请让女主接过白色托盘。",speaker="女主许晴")
        run=dict(id="run",country="CN",locale="zh-Hans",video_family="seedance-2.0",episodes=[ep],
                 agent=dict(assets=catalog,staging=[]),board=dict(images=images))
        folder=Path("episode")
        prompt,refs=native_av.job_request(run,ep,folder,job,0,[cue],preview=True)
        self.assertEqual(len(refs),4)
        self.assertIn("目标市场 CN，目标语言 zh-Hans",prompt)
        self.assertIn("@图片1走向@图片2",prompt)
        self.assertIn("@图片1接过@图片3",prompt)
        self.assertIn("周围宾客持续鼓掌",prompt)
        self.assertIn("手机屏幕显示“CALL, NOW”",prompt)
        self.assertNotIn("未完待续",prompt)
        self.assertNotIn("旁白字幕出现在底部",prompt)
        self.assertIn("人物姓名条写着“许晴／主办人”",prompt)
        self.assertIn("@图片4向右转身",prompt)
        self.assertIn("同一角色换装：@图片1、@图片4",prompt)
        self.assertIn("“请让女主接过白色托盘。”",prompt)
        self.assertIn("@图片4自然从容地说",prompt)
        for old in ("藏青色","红色外套","红裙女宾客","同一动作的重复复述","。剧情：","女主许晴"):
            self.assertNotIn(old,prompt)
        entries=native_av.reference_entries(run,ep,folder,job,0)
        editor=native_av.prompt_editor_text(prompt,entries,images)
        self.assertNotIn(native_av.LOCALIZATION_PREFIX,editor)
        self.assertIn("@女主许晴／藏青色西装",editor)
        self.assertIn("@白色陶瓷托盘",editor)
        with patch.dict(native_av.VIDEO_LIMITS,{"seedance-2.0":(4,15,2)}):
            packed=native_av.reference_entries(run,ep,folder,job,0)
            packed_prompt,_=native_av.job_request(run,ep,folder,job,0,[cue],preview=True)
        self.assertEqual(native_av.reference_asset_tokens(packed)["guest"],"@图片1第2格")
        self.assertIn("@图片1第1格走向@图片1第2格",packed_prompt)

        run.update(country="US",locale="en-US")
        slot=native_av.prompt_slot(run["video_family"],job)
        ep["prompt_edits"]={slot:native_av.LOCALIZATION_PREFIX+"目标市场 JP，目标语言 ja。\n"
                                  "镜头 1（0–2 秒）：缓慢推向门口，片尾显示“未完待续”。\n"
                                  "招牌写着“EXIT”。\n右侧弹出翻译字幕。\n片尾时间字卡显示“三年后”。"}
        edited,_=native_av.job_request(run,ep,folder,job,0,[],preview=True)
        self.assertIn("目标市场 US，目标语言 en-US",edited)
        self.assertIn("当地日期、时间和数字格式",edited)
        self.assertIn("缓慢推向门口。",edited)
        self.assertIn("招牌写着“EXIT”。",edited)
        self.assertNotIn("未完待续",edited)
        self.assertNotIn("弹出翻译字幕",edited)
        self.assertIn("片尾时间字卡显示“三年后”",edited)
        self.assertNotIn("目标市场 JP",edited)
        self.assertEqual(edited.count(native_av.LOCALIZATION_PREFIX),1)

    def test_text_timing_uses_language_units_and_internal_pauses(self):
        from video_studio import speech_fit

        estimate=speech_fit.estimate_seconds
        self.assertAlmostEqual(estimate("en-US","I'll wait."),2/3.3,places=3)
        self.assertGreater(estimate("en-US","Dad, wait. Who sent it?"),estimate("en-US","Dad wait who sent it"))
        self.assertEqual(estimate("en-US","It cost $1,000."),estimate("en-US","It cost $1000."))
        self.assertAlmostEqual(estimate("zh-Hans","这照片。"),3/4.6,places=3)
        self.assertGreater(estimate("ja-JP","どこから来た？"),0)
        self.assertEqual(estimate("zh-Hans","这照片。"),estimate("cmn-Hant","這照片。"))
        self.assertTrue(speech_fit.estimate_timing("en-US","Dad, where's this from and who sent it?",3.67)["fits"])

    def test_dialogue_estimates_are_separate_from_missing_lines(self):
        longer="I have been waiting here for the last two hours."
        ep=dict(jobs=[dict(start=0,frames=24,duration=4,prompt=longer),
                      dict(start=24,frames=24,duration=4,prompt="Hold on")],
                lines=[dict(start=.1,end=.8,text=longer),dict(start=1.1,end=1.8,text="Goodbye"),
                       dict(start=2.1,end=2.8,text="Unmapped")])
        details=native_av.dialogue_issue_details(ep,native_av.dialogue_by_job(ep,include_source=True,locale="en-US"))
        self.assertEqual([(i["segment"],i["line_index"],i["cause"]) for i in details],
                         [(1,0,"duration"),(2,1,"prompt"),(None,None,"timeline")])
        self.assertEqual(native_av.dialogue_issues(ep),[i["message"] for i in details[1:]])

    def test_video_prompt_does_not_reuse_a_stale_repair_or_conflicting_group_stance(self):
        from video_studio import video_prompt

        opening="老人坐在沙发上，两个女孩站在右边，三人均面向正前方站立。"
        self.assertEqual(video_prompt.without_conflicting_group_stance(opening,3),
                         "老人坐在沙发上，两个女孩站在右边，三人均面向正前方。")
        self.assertEqual(video_prompt.without_conflicting_group_stance(opening,2),opening)

        job=dict(start=0,frames=24,duration=4,shots=[0],asset_ids=[])
        reading=dict(camera="固定近景",opening="站着",change="转头",closing="停下")
        clip=dict(start=0,frames=24,source_reading=reading,correction="改成绿色晚礼服",
                  repair_reference=dict(id="old",label="旧参考图"))
        ep=dict(id="episode",clips=[clip],jobs=[job])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",
                 board=dict(images={}),agent=dict(assets=[],staging=[]))
        folder=Path("unused")
        for rework in ({},dict(shot=1,automatic=True)):
            job["rework"]=rework
            prompt,refs=native_av.job_request(run,ep,folder,job,0,[],preview=True)
            self.assertNotIn("绿色",prompt)
            self.assertEqual(refs,[])
        job["rework"]=dict(shot=1,correction="保留流泪状态")
        prompt,refs=native_av.job_request(run,ep,folder,job,0,[],preview=True)
        self.assertIn("保留流泪状态",prompt)
        self.assertNotIn("绿色",prompt)
        self.assertEqual(refs,[folder/"old.jpg"])

    def test_character_reference_overrides_source_costume_with_role_between_label_and_image(self):
        from video_studio import video_prompt

        aliases={"念念":"@图片5","夫人":"@图片1","顾晓雅":"@图片2","信封":"@图片3"}
        cast={"@图片5","@图片1","@图片2"}
        original="紫衣夫人与绿裙顾晓雅站在门外，穿粉色条纹睡衣的幼童念念抱着信封坐在粉色床沿。"
        rewritten=video_prompt.rewrite(original,aliases,cast=cast)
        self.assertEqual(rewritten,"@图片1与@图片2站在门外，@图片5抱着@图片3坐在粉色床沿。")
        translated="我最喜欢粉色条纹睡衣。"
        prompt=f"念念身穿粉色和白色条纹连体睡衣，抱起信封，说：“{translated}”"
        result=video_prompt.rewrite(prompt,aliases,[translated],cast=cast)
        self.assertEqual(result,f"@图片5，抱起@图片3，说：“{translated}”")
        self.assertEqual(video_prompt.rewrite("穿浅黄色家居服的年幼女孩 图5走到门口",{},cast={"图5"}),"图5走到门口")
        self.assertEqual(video_prompt.rewrite("身穿粉色和白色相间的条纹睡衣的幼童@图片5起身",{},cast=cast),"@图片5起身")
        compound="身着黄色绣花旗袍套装的夫人背向镜头站在门边。"
        self.assertEqual(video_prompt.rewrite(compound,aliases,cast=cast),"@图片1背向镜头站在门边。")
        after_label="@图片1着黄色绣花旗袍套装造型站在@图片2的书架前。"
        self.assertEqual(video_prompt.rewrite(after_label,{},cast={"@图片1"}),"@图片1站在@图片2的书架前。")
        embroidered="身穿绣有金色花朵的旗袍的夫人站在门边。"
        self.assertEqual(video_prompt.rewrite(embroidered,aliases,cast=cast),"@图片1站在门边。")
        changing="穿上旗袍的夫人转身。"
        self.assertEqual(video_prompt.rewrite(changing,aliases,cast=cast),"穿上旗袍的@图片1转身。")

    def test_shot_rewrites_only_the_bound_cast_even_when_next_shot_uses_another_actor(self):
        images={"son":dict(kind="characters",name="家族年轻继承人",status="approved",version=str(uuid4())),
                "father":dict(kind="characters",name="家族长辈老人",status="approved",version=str(uuid4()))}
        solo=dict(opening="年轻继承人站定，面向老人。",change="年轻继承人抬眼。",closing="",camera="近景")
        duo=dict(opening="老人站在年轻继承人右前方。",change="",closing="",camera="中景")
        clips=[dict(start=0,frames=96,asset_ids=["son"],confirmed_asset_ids=["son"],source_reading=solo),
               dict(start=96,frames=96,asset_ids=["son","father"],confirmed_asset_ids=["son","father"],source_reading=duo)]
        job=dict(start=0,frames=192,duration=8,shots=[0,1],asset_ids=["son","father"])
        ep=dict(id="episode",clips=clips,jobs=[job])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",board=dict(images=images),
                 agent=dict(assets=[dict(value,candidate=key) for key,value in images.items()],staging=[]))
        prompt,_=native_av.job_request(run,ep,Path("unused"),job,0,[],preview=True)
        first,second=[line for line in prompt.splitlines() if line.startswith(("镜头 1（","镜头 2（"))]
        self.assertIn("@图片1站定，面向画外人物",first)
        self.assertNotIn("@图片2",first)
        self.assertIn("@图片2站在@图片1右前方",second)

    def test_cast_references_follow_explicit_source_evidence_and_strip_costume_labels(self):
        images={key:dict(kind="characters",name=name,status="approved",version=str(uuid4()),**extra)
                for key,name,extra in (
                    ("elder","周家老人",{}),
                    ("mother","周家夫人",{}),
                    ("daughter","女儿林晚",{}),
                    ("mother-look","周家夫人／紫色亮片晚礼服中年女士",{"parent":"mother"}),
                    ("daughter-look","女儿林晚／浅绿色纱质晚礼服流泪年轻女士",{"parent":"daughter"}))}
        clips=[dict(start=0,frames=96,asset_ids=["elder"],confirmed_asset_ids=["elder"],
                    source_reading=dict(camera="特写，聚焦林晚的面部",opening="林晚正对镜头，脸上挂着泪珠")),
               dict(start=96,frames=96,asset_ids=["elder","mother-look","daughter-look"],
                    source_reading=dict(camera="全景",opening="周家老人站在客厅，紫色亮片晚礼服中年女士在他左前方，"
                                                              "浅绿色纱质晚礼服流泪年轻女士在他右后方")),
               dict(start=192,frames=96,asset_ids=["elder"],
                    source_reading=dict(camera="近景",opening="周家老人看向画外的林晚"))]
        job=dict(start=0,frames=288,duration=12,shots=[0,1,2],asset_ids=["elder","mother-look","daughter-look"])
        ep=dict(id="episode",clips=clips,jobs=[job])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",board=dict(images=images),
                 agent=dict(assets=[dict(value,candidate=key) for key,value in images.items()],staging=[]))
        self.assertEqual(native_av.job_shot_assets(run,ep,job,0),["daughter-look"])
        self.assertEqual(native_av.job_shot_assets(run,ep,job,2),["elder"])
        prompt,_=native_av.job_request(run,ep,Path("unused"),job,0,[],preview=True)
        self.assertIn("@图片2在他左前方，流泪的@图片3在他右后方",prompt)
        self.assertNotRegex(prompt,"紫色亮片晚礼服|浅绿色纱质晚礼服")

    def test_source_speech_summary_cannot_add_dialogue_to_the_previous_segment(self):
        action="她沿书架伸手翻找，口中念叨着寻找白玉瓶子"
        clip=dict(start=0,frames=192,source_reading=dict(opening="她走向书架",closing="她停在书架前",
                                                       change=action,camera="跟拍"))
        jobs=[dict(start=start,frames=96,duration=4,shots=[0],asset_ids=[]) for start in (0,96)]
        cue=dict(start=4.5,end=6.5,text="Where did I put that jade bottle?",speaker="Eleanor")
        ep=dict(id="episode",clips=[clip],jobs=jobs,lines=[cue])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",board=dict(images={}),agent=dict(assets=[],staging=[]))
        groups=native_av.dialogue_by_job(ep)
        before,after=[native_av.job_request(run,ep,Path("unused"),job,i,groups[i],preview=True)[0]
                      for i,job in enumerate(jobs)]
        self.assertIn("她沿书架伸手翻找",before)
        self.assertNotIn("她沿书架伸手翻找",after)
        self.assertNotIn("白玉瓶子",before+after)
        self.assertNotIn(cue["text"],before)
        self.assertEqual(after.count(cue["text"]),1)

    def test_photographic_insert_keeps_the_print_flat_and_preserves_physical_prop_actions(self):
        from video_studio import video_prompt

        images={key:dict(kind="props",name=name,status="approved",version=str(uuid4()))
                for key,name in (("photo","冲印旧照片"),("book","旧书"))}
        clips=[dict(start=i*48,frames=48,asset_ids=ids,source_reading=dict(camera="特写",opening=opening,
                                                                       change="镜头固定",closing="动作结束"))
               for i,(ids,opening) in enumerate([
                   (["photo"],"冲印旧照片铺满画面，实验室女性手持文件查阅"),
                   (["photo"],"双手握持冲印旧照片，并将相纸捏弯"),
                   (["book"],"双手把旧书放回书架")])]
        job=dict(start=0,frames=144,duration=6,shots=[0,1,2],asset_ids=list(images))
        ep=dict(id="episode",clips=clips,jobs=[job])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",board=dict(images=images),
                 agent=dict(assets=[dict(value,candidate=key) for key,value in images.items()],staging=[]))
        folder=Path("unused")
        prompt,_=native_av.job_request(run,ep,folder,job,0,[],preview=True)
        static,fold,book=[line for line in prompt.splitlines() if line.startswith(("镜头 1（","镜头 2（","镜头 3（"))]
        self.assertIn("相纸边缘和相纸外的真实背景同时可见",static)
        self.assertNotIn("实验室女性手持文件",static)
        self.assertIn("双手握持@图片1，并将相纸捏弯",fold)
        self.assertIn("保持照片的横竖比例和人物构图",fold)
        self.assertIn("双手把@图片2放回书架",book)
        self.assertIn(video_prompt.PROP_CONTINUITY,book)
        self.assertNotRegex(book,"层板|松手|底面")

        slot=native_av.prompt_slot(run["video_family"],job)
        ep["prompt_edits"]={slot:"镜头 1（0–2 秒）：实验室女性手持文件走出旧照片。\n"
                                "镜头 2（2–4 秒）：双手握持冲印旧照片，并将相纸捏弯。\n"
                                "镜头 3（4–6 秒）：把旧书斜靠在书架里，再松开左手。"+
                                "".join(video_prompt._LEGACY_PROP_RULES)}
        edited,_=native_av.job_request(run,ep,folder,job,0,[],preview=True)
        self.assertNotIn("实验室女性手持文件",edited)
        self.assertIn("静止印刷图像",edited)
        self.assertIn("双手握持@图片1，并将相纸捏弯",edited)
        self.assertIn("把@图片2斜靠在书架里，再松开左手。",edited)
        self.assertNotIn("确认承重后再松手",edited)
        self.assertNotIn("底面与层板的接触",edited)

    def test_render_uses_the_unpadded_photo_reference_without_modifying_the_approved_image(self):
        import cv2
        import numpy as np
        from video_studio import storyboard

        image=np.full((400,400,3),255,dtype=np.uint8)
        image[100:300,45:355]=[98,122,154]
        image[150:215,140:205]=[30,68,170]
        item=dict(kind="props",name="童年合影",status="approved",version=str(uuid4()))
        job=dict(start=0,frames=96,duration=4,shots=[0],asset_ids=["photo"])
        ep=dict(id="episode",clips=[dict(start=0,frames=96,asset_ids=["photo"])],jobs=[job])
        run=dict(video_family="seedance-2.0",board=dict(images={"photo":item}))
        with TemporaryDirectory() as temp:
            root=Path(temp)
            path=storyboard.image_file(root,item)
            path.write_bytes(cv2.imencode(".png",image)[1].tobytes())
            original_bytes=path.read_bytes()
            sources,_,groups,_=native_av.video_reference_plan(run,ep,root/ep["id"],job,0,gateway=True)
            reference=sources[0].source
            self.assertNotEqual(reference,path)
            cropped=cv2.imread(str(reference))
            self.assertGreater(cropped.shape[1],cropped.shape[0])
            self.assertTrue(np.array_equal(cropped,image[92:308,37:363]))
            self.assertEqual(path.read_bytes(),original_bytes)
            self.assertEqual(groups,[["photo"]])

    def test_child_alias_does_not_duplicate_reference_or_reinstate_source_wardrobe(self):
        from video_studio import video_prompt

        images={"child":dict(name="顾家小女孩念念／粉色条纹睡衣持信封幼童",kind="characters"),
                "bedroom":dict(name="粉色公主风儿童卧室",kind="settings"),
                "letter":dict(name="棕黄色牛皮纸信封",kind="props")}
        refs={"letter":"@图片3","child":"@图片4","bedroom":"@图片5"}
        aliases=video_prompt.alias_mappings(images,{},refs)(list(refs))
        source=("切换到粉色公主风儿童卧室，穿粉色条纹睡衣的小女孩念念坐在粉色大床床沿，"
                "怀里抱着棕黄色牛皮纸信封。 → 小女孩抱起信封，赤着脚一步步走到门边。")
        expected="切换到@图片5，@图片4坐在床沿，怀里抱着@图片3。 → @图片4抱起@图片3，一步步走到门边。"
        options=dict(cast={"@图片4"},settings={"@图片5"},props={"@图片3"})
        self.assertEqual(video_prompt.rewrite(source,aliases,**options),expected)
        self.assertEqual(video_prompt.rewrite("穿粉色条纹睡衣的小@图片4@图片4坐在床沿",{},**options),"@图片4坐在床沿")
        self.assertEqual(video_prompt.rewrite("@图片4脱掉拖鞋后赤脚走到门边",{},**options),"@图片4脱掉拖鞋后赤脚走到门边")
        payload="@图片4@图片40、@图片4@图片4第2格、@图片4第2格@图片4第2格。"
        self.assertEqual(video_prompt.rewrite(payload,{}),"@图片4@图片40、@图片4@图片4第2格、@图片4第2格。")

    def test_referenced_prop_and_setting_keep_actions_and_visible_text_without_source_appearance(self):
        from video_studio import video_prompt

        images={"letter":dict(name="棕黄色牛皮纸信封",kind="props"),
                "bedroom":dict(name="粉色公主风儿童卧室",kind="settings"),
                "office":dict(name="深木色传统豪华书房",kind="settings")}
        mapping=video_prompt.alias_mappings(images,{},{"letter":"@图片1","bedroom":"@图片2","office":"@图片3"})
        through_door="幼童抱紧牛皮纸信封，从粉色公主风卧室的红木门走出。信封上印着“棕黄色牛皮纸信封”。"
        self.assertEqual(video_prompt.rewrite(through_door,mapping(["letter","bedroom","office"]),
                         props={"@图片1"},settings={"@图片2","@图片3"}),
                         "幼童抱紧@图片1，从@图片2的门走出。@图片1上印着“棕黄色牛皮纸信封”。")
        text="镜头推向@图片1，@图片1是长方形牛皮纸，信封已打开。她把信封递给门外的人。"
        self.assertEqual(video_prompt.rewrite(text,mapping(["letter"]),props={"@图片1"}),
                         "镜头推向@图片1，@图片1已打开。她把@图片1递给门外的人。")
        other_scene="她从粉色公主风卧室走出来，进入@图片3。"
        self.assertEqual(video_prompt.rewrite(other_scene,mapping(["office"]),settings={"@图片3"}),other_scene)
        fixture="@图片4站在中式花格窗边，望向院子。"
        self.assertEqual(video_prompt.rewrite(fixture,{},settings={"@图片3"},bound_scene=True),
                         "@图片4站在窗边，望向院子。")
        self.assertEqual(video_prompt.rewrite(fixture,{},settings={"@图片3"}),fixture)
        text="@图片4拿起@图片1（烫金牛皮纸），走过@图片3的深棕色木地板。"
        self.assertEqual(video_prompt.rewrite(text,{},props={"@图片1"},settings={"@图片3"},bound_scene=True),
                         "@图片4拿起@图片1，走过@图片3的地板。")

    def test_young_adult_description_only_uses_an_unambiguous_shot_reference(self):
        from video_studio import video_prompt

        stage={"life_stage":"青年","gender":"male"}
        images={"caller":dict(name="律师",kind="characters",appearance=stage),
                "host":dict(name="年轻继承人",kind="characters",appearance=stage)}
        mapping=video_prompt.alias_mappings(images,{},{"caller":"@图片1","host":"@图片2"})
        source="黑衣年轻人的手递出信封。"
        self.assertEqual(video_prompt.rewrite(source,mapping(["host"]),cast={"@图片1","@图片2"}),
                         "@图片2的手递出信封。")
        self.assertEqual(video_prompt.rewrite(source,mapping(["caller","host"]),cast={"@图片1","@图片2"}),source)

    def test_final_video_request_cleans_duplicate_visual_prose_before_submission(self):
        actor=dict(candidate="child",name="小女孩念念",kind="characters",status="approved")
        scene=dict(candidate="room",name="儿童卧室",kind="settings",status="approved")
        clips=[dict(start=n*48,frames=48,asset_ids=["child","room"]) for n in range(2)]
        job=dict(start=0,frames=96,duration=4,shots=[0,1],asset_ids=["child","room"])
        cues=[dict(start=.3,end=1.2,text="等等，等等！",speaker="念念")]
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",
                 board=dict(images={"child":dict(actor,version=str(uuid4())),
                                    "room":dict(scene,version=str(uuid4()))}),
                 agent=dict(assets=[actor,scene],staging=[]))
        source_background="原作剧情背景（主要发生地：中式书房）。按目标市场转换。"
        edited=(source_background+"\n镜头 1（0–2 秒）：本镜使用@图片1、@图片2、@图片1。固定机位。。固定机位。"
                "@图片1@图片1坐在床沿 → @图片1坐在床沿 → @图片1转身。\n"
                "镜头 2（2–4 秒）：固定机位。@图片1坐在床沿。门牌印着“右转，右转”。\n"
                "0.3 秒开口说：“等等，等等！”\n金额显示为 1,000,000。")
        ep=dict(id="episode",position=1,width=720,height=1280,clips=clips,jobs=[job],lines=cues,
                story_segments={"stored":{"place":{"value":"中式书房","evidence":"旧版剧情地点"}}},
                prompt_edits={native_av.prompt_slot(run["video_family"],job):edited})
        run["episodes"]=[ep]
        automatic,_=native_av.job_request(run,dict(ep,prompt_edits={}),Path("episode"),job,0,cues,preview=True)
        self.assertNotIn("中式书房",automatic)
        self.assertNotIn(source_background,native_av.editable_prompt_body(edited))
        preview,_=native_av.job_request(run,ep,Path("episode"),job,0,cues,preview=True)
        self.assertNotIn("原作剧情背景",preview)
        self.assertNotIn("中式书房",preview)
        recorded=[]
        def submit(prompt,refs,duration,ratio):
            recorded.append((prompt,len(refs),duration,ratio))
            return "video-task"
        def stop_after_submit(task):
            self.assertEqual(task,"video-task")
            raise RuntimeError("provider was mocked after submitting")
        manager=SimpleNamespace(submit_once=lambda run,job,field,send:job.update({field:send()}))
        service=SimpleNamespace(profile=SimpleNamespace(uses_seedance_asset_library=lambda:False),
                                submit_video=submit,await_video=stop_after_submit)
        with self.assertRaisesRegex(RuntimeError,"provider was mocked"):
            native_av.render_job(manager,run,ep,Path("episode"),job,0,cues,service)
        self.assertEqual(recorded,[(preview,2,4,"9:16")])
        self.assertEqual(job["prompt"],preview)
        self.assertIn("本镜使用@图片1、@图片2。固定机位。@图片1坐在床沿 → @图片1转身。",preview)
        self.assertEqual(preview.count("@图片1坐在床沿"),2)
        self.assertEqual(preview.count("固定机位"),2)
        self.assertIn("门牌印着“右转，右转”",preview)
        self.assertIn("“等等，等等！”",preview)
        self.assertIn("1,000,000",preview)
        self.assertEqual(next(iter(ep["prompt_edits"].values())),edited)

    def test_scene_detection_accepts_an_isolated_cut_within_a_scene(self):
        scores={24:.41,48:.20,49:.13,72:.057,73:.206,74:.04}
        metadata="".join(f"frame:0 pts:0 pts_time:{frame/24}\nlavfi.scene_score={score}\n"
                         for frame,score in scores.items())
        with patch.object(render_media.subprocess,"run",return_value=SimpleNamespace(stdout=metadata)):
            self.assertEqual(render_media.detect_cuts(Path("source.mp4")),[24,73])

    def test_storyboard_sampling_scales_with_duration_and_brackets_known_cuts(self):
        from video_studio import source_shots

        samples=source_shots.sample_offsets
        self.assertEqual(samples(dict(start=0,frames=3)),[0,1,2])
        self.assertEqual(len(samples(dict(start=0,frames=48))),5)
        self.assertEqual(len(samples(dict(start=0,frames=136))),10)
        offsets=samples(dict(start=50,frames=720,internal_cuts=[215,624]))
        self.assertEqual((len(offsets),offsets[0],offsets[-1]),(16,0,719))
        self.assertTrue({164,165,573,574}.issubset(offsets))
        h3_offsets=samples(dict(start=2042,frames=296),4,preserve_rate=True)
        self.assertEqual((len(h3_offsets),h3_offsets[0],h3_offsets[-1]),(51,0,295))
        self.assertLessEqual(max(b-a for a,b in zip(h3_offsets,h3_offsets[1:])),6)
        cut_offsets=samples(dict(start=2042,frames=296,internal_cuts=[2049,2055]),4,preserve_rate=True)
        self.assertTrue(set(h3_offsets)|{6,7,12,13}<=set(cut_offsets))
        frames=[np.full((100,130,3),n,dtype=np.uint8) for n in range(10)]
        grid=source_shots.sample_grid(frames,range(10))
        self.assertEqual(grid.shape,(369,520,3))
        self.assertEqual((int(grid[24,0,0]),int(grid[147,0,0])),(0,4))

    def test_storyboard_continuity_uses_boundary_frame_and_reaches_h3(self):
        from video_studio import source_shots

        clips=[dict(start=n*4,frames=4) for n in range(3)]
        job=dict(start=0,frames=12,duration=3,shots=[0,1,2],asset_ids=[],real_time=True)
        ep=dict(id="episode",position=1,clips=clips,jobs=[job])
        run=dict(country="US",locale="en",video_family="minimax-h3",episodes=[ep],
                 board=dict(images={}),agent=dict(assets=[],staging=[]))
        transitions={1:"continuous",2:"cut",3:"continuous"}
        batches={}

        def ask(config,instructions,payload,pictures,schema):
            rows=payload["shot_list"]
            self.assertEqual(payload["description_language"],"English")
            self.assertIn("MiniMax H3 Ref2VA",instructions)
            batches[rows[0]["shot"]]=(rows,[caption for caption,_ in pictures])
            return schema.model_validate(dict(shots=[dict(shot=row["shot"],
                transition_from_previous=transitions[row["shot"]],camera="The camera tracks left with the subject.",
                change="The subject turns beside the door. The sign reads “入口”." if row["shot"]==1 else "The subject quickly exits frame.")
                for row in rows]),context=payload)

        with TemporaryDirectory() as tmp:
            directory=Path(tmp)
            (directory/ep["id"]).mkdir()
            make_source(directory/ep["id"]/"source.mp4",False,duration=1)
            with patch.object(source_shots,"MAX_BATCH_SAMPLES",8):
                source_shots.prepare(None,run,directory,None,ask,checkpoint=False,sample_fps=4)
            editor,_=native_av.job_request(run,ep,directory,job,0,[],preview=True)
            prompt=native_av.submission_prompt(run,ep,job,editor,[])

        self.assertEqual([[row["shot"] for row in batches[n][0]] for n in sorted(batches)],[[1,2],[3]])
        self.assertFalse(batches[1][0][0]["compare_with_previous"])
        self.assertFalse(batches[1][0][1]["previous_frame_in_grid"])
        self.assertTrue(batches[3][0][0]["previous_frame_in_grid"])
        self.assertIn("PREV is the previous shot's last frame",batches[3][1][0])
        self.assertIsNone(clips[0]["source_reading"]["transition_from_previous"])
        self.assertIn("[Shot 2] At ",prompt)
        self.assertTrue(any(line.startswith("At ") for line in prompt.splitlines()))
        self.assertNotIn("[Shot 3]",prompt)
        self.assertNotIn("切到下一镜",prompt)
        self.assertIn("The camera tracks left with the subject.",prompt)
        self.assertIn("The sign reads “入口”.",prompt)
        self.assertNotIn("<d>",prompt)
        self.assertFalse(source_shots.needs_reading(clips[0],"minimax-h3"))
        old_clip=dict(source_reading={"sections":[{"camera":"左移跟随人物"}]})
        self.assertTrue(source_shots.needs_reading(old_clip,"minimax-h3"))
        self.assertFalse(source_shots.needs_reading(old_clip,"wan3"))

    def test_storyboard_text_recovers_optional_fields_and_checks_shot_numbers(self):
        from video_studio.source_shots import SourceShots

        context=dict(description_language="English",
                     shot_list=[dict(shot=38,seconds=[0,.25,.5,.75],possible_assets=[{"number":1},{"number":2}])])
        reading=SourceShots.parse_model_text(
            "## Shot 38\n**Transition:** continuous\n"
            "### Section 1\nVisible assets：<Asset 1>, <Asset 2>, <Asset 99>\n"
            "**Opening**: <Asset 1> holds <Asset 2>.\n"
            "Asset 1: A customer walking to the door.\n"
            "- Asset 2: the ceramic cup shown in {reference}\n"
            "Asset 99: the candidate shown in {reference}\n"
            "Section 3\nChange: <Asset 1> sets <Asset 2> on the counter.\n"
            "The cup remains still after release.\n"
            "Hard cut: yes\n"
            "Section 9\nOpening: Invalid sample position.\n",context)
        shot,=reading.shots
        self.assertEqual(shot.transition_from_previous,"continuous")
        first,second=shot.sections
        self.assertEqual(first.visible_assets,[1,2])
        self.assertEqual([(definition.asset,definition.description) for definition in first.subject_definitions],
                         [(2,"the ceramic cup shown in {reference}")])
        self.assertEqual((second.first_sample,second.hard_cut,second.visible_assets),(3,True,[1,2]))
        self.assertTrue(second.change.endswith("The cup remains still after release."))
        inline=SourceShots.parse_model_text("1. Shot 38: The cup remains on the counter.\nClosing: none",context)
        self.assertEqual(inline.shots[0].change,"The cup remains on the counter.")
        self.assertEqual(inline.shots[0].closing,"")
        with self.assertRaisesRegex(ValueError,"shots 38"):
            SourceShots.parse_model_text("Shot 39\nOpening: This is a different shot.",context)

    def test_h3_dense_storyboard_sheets_preserve_frame_numbers_across_pages(self):
        from video_studio import source_shots

        clips=[dict(start=i*96,frames=96) for i in range(2)]
        ep=dict(id="episode",position=1,clips=clips)
        run=dict(video_family="minimax-h3",episodes=[ep],agent=dict(assets=[]))
        captions={}

        def ask(_config,instructions,context,pictures,schema):
            self.assertEqual(len(context["shot_list"]),1)
            shot=context["shot_list"][0]
            self.assertEqual(len(shot["seconds"]),17)
            self.assertIn("continuous cell numbers",instructions)
            captions[shot["shot"]]=[caption for caption,_ in pictures]
            return schema.model_validate({"shots":[dict(shot=shot["shot"],sections=[
                dict(first_sample=1,opening="The clerk holds a cup."),
                dict(first_sample=13,change="The clerk sets the cup on the counter."),
            ])]},context=context)

        with TemporaryDirectory() as tmp:
            directory=Path(tmp)
            (directory/ep["id"]).mkdir()
            make_source(directory/ep["id"]/"source.mp4",False,duration=8)
            with patch.object(source_shots,"MAX_BATCH_SHOTS",3):
                source_shots.prepare(None,run,directory,None,ask,checkpoint=False,sample_fps=4)

        self.assertIn("cells 1–12 of 17",captions[1][0])
        self.assertIn("cells 13–17 of 17",captions[1][1])
        self.assertIn("cells 1–11 of 17",captions[2][0])
        self.assertIn("PREV is the previous shot's last frame",captions[2][0])
        self.assertIn("cells 12–17 of 17",captions[2][1])
        for clip in clips:
            self.assertEqual(clip["source_reading"]["sections"][1]["start"],
                             clip["start"]+source_shots.sample_offsets(clip,4)[12])

    def test_h3_long_shot_keeps_sampling_and_combines_request_windows(self):
        from video_studio import source_shots

        clip=dict(start=0,frames=96)
        ep=dict(id="episode",position=1,clips=[clip])
        run=dict(video_family="minimax-h3",episodes=[ep],agent=dict(assets=[]))
        calls=[]

        def ask(_config,instructions,context,pictures,schema):
            row,=context["shot_list"]
            calls.append((row,[caption for caption,_ in pictures]))
            self.assertIn("one sentence for each distinct visible beat",instructions)
            self.assertLessEqual(len(row["seconds"])+int(row["previous_frame_in_grid"]),13)
            if len(calls)==1:
                observed=dict(opening="A cup sits on the counter.",sections=[
                    dict(first_sample=1,opening="A cup sits on the counter."),
                    dict(first_sample=4,change="Someone moves the cup to the right."),
                ])
            else:
                observed=dict(transition_from_previous="continuous",change="The cup stops at the edge.",
                              closing="The cup rests on the counter edge.")
            return schema.model_validate(dict(shots=[dict(shot=1,**observed)]),context=context)

        with TemporaryDirectory() as tmp:
            directory=Path(tmp)
            (directory/ep["id"]).mkdir()
            make_source(directory/ep["id"]/"source.mp4",False,duration=4)
            with patch.object(source_shots,"MAX_BATCH_SAMPLES",13):
                source_shots.prepare(None,run,directory,None,ask,checkpoint=False,sample_fps=4)

        offsets=source_shots.sample_offsets(clip,4,preserve_rate=True)
        self.assertEqual([t for row,_ in calls for t in row["seconds"]],
                         [round(offset/24,3) for offset in offsets])
        self.assertIn("PREV is the preceding frame within the same shot",calls[1][1][0])
        self.assertIsNone(clip["source_reading"]["transition_from_previous"])
        sections=clip["source_reading"]["sections"]
        self.assertEqual([part["start"] for part in sections],[0,offsets[3],offsets[9]])
        self.assertFalse(sections[-1]["hard_cut"])
        self.assertEqual(sections[-1]["change"],"The cup stops at the edge.")

    def test_video_prompt_preserves_a_verified_cut_inside_an_existing_shot(self):
        reading=dict(camera="同一场景的两个角度",after_cut_camera="背后反打",
                     opening="老人坐在画面左侧",change="老人离座，起身后从背后反打",closing="老人站定")
        clip=dict(start=0,frames=96,internal_cuts=[72],source_reading=reading)
        job=dict(start=0,frames=96,duration=4,shots=[0],asset_ids=[],real_time=True)
        ep=dict(id="episode",clips=[clip],jobs=[job])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",
                 board=dict(images={}),agent=dict(assets=[],staging=[]))
        prompt,_=native_av.job_request(run,ep,Path("unused"),job,0,[],preview=True)
        self.assertIn("本镜在约 3 秒切到另一机位，直接硬切。",prompt)
        self.assertIn("老人离座，起身后从背后反打",prompt)
        tail=dict(job,start=72,frames=24)
        self.assertEqual(native_av.timeline(ep,tail)[0]["camera"],"背后反打")

    def test_self_hosted_h3_submits_the_formatted_prompt_with_only_pictures(self):
        run=dict(video_family="minimax-h3",board=dict(images={}),segment_request=dict(h3_depth_guide=True))
        episode=dict(width=1344,height=768,clips=[{}])
        job=dict(shots=[0],duration=4,h3_prompt_model="old-rewriter",submitted_motion_guide=dict(kind="h3_depth_aligned"))
        path=Path("reference.png")
        manager=SimpleNamespace(
            submit_once=lambda run,job,field,send:job.update({field:send()}),
        )
        service=SimpleNamespace(
            profile=SimpleNamespace(uses_seedance_asset_library=lambda:False,video_protocol=lambda:"h3-comfyui",
                                    h3_motion_mode="aligned"),
            submit_video=Mock(return_value="h3-task"),
            await_video=Mock(side_effect=RuntimeError("provider mocked after submission")),
        )
        with patch.object(native_av,"job_request",return_value=("Editor draft",[path])), \
                patch.object(native_av,"reference_entries",return_value=[{"label":"<Picture 1>"}]), \
                patch.object(native_av,"submission_prompt",return_value="Original H3 prompt"), \
                patch.object(native_av,"job_shot_assets",return_value=[]), \
                self.assertRaisesRegex(RuntimeError,"provider mocked"):
            native_av.render_job(manager,run,episode,Path("."),job,0,[],service)
        service.submit_video.assert_called_once_with("Original H3 prompt",[path],4,"16:9",audio="generate")
        self.assertEqual(job["submitted_audio"],"generate")
        self.assertEqual(job["submitted_prompt"],"Original H3 prompt")
        self.assertEqual(job["prompt"],"Editor draft")
        self.assertNotIn("h3_prompt_model",job)
        self.assertNotIn("submitted_motion_guide",job)

    def test_h3_identical_submissions_use_fresh_seeds(self):
        from video_studio import h3_comfyui

        seeds=[1234,5678]
        with patch.object(h3_comfyui,"randbits",side_effect=seeds):
            requests=[h3_comfyui.workflow("Same shot",["ref.png"],4,"9:16") for _ in seeds]
        payloads=[json.loads(request["prompt"]["14"]["inputs"]["request"]) for request in requests]
        self.assertEqual([payload.pop("seed") for payload in payloads],seeds)
        self.assertEqual(payloads[0],payloads[1])

    def test_h3_poll_reports_outages_recovers_and_limits_retries(self):
        profile = MediaProfile(video_family="minimax-h3", minimax_protocol="h3-comfyui",
                               minimax_model="MiniMax-H3", minimax_base="http://127.0.0.1:18188")
        service = MediaServices(profile, {"minimax":"test-key"})
        task = str(uuid4())
        updates = []
        success = {task:{"status":{"status_str":"success"}, "outputs":{"14":{"images":[
            dict(type="output",filename="dramashift_h3_tela_"+"b"*32+".mp4")]}}}}
        with (patch("video_studio.render_services.httpx.Client") as client,
              patch("video_studio.render_services.time.sleep")):
            get = client.return_value.__enter__.return_value.get
            get.side_effect = [httpx.Response(502), httpx.ConnectError("offline"),
                               httpx.Response(200,json={}), httpx.Response(200,json={"queue_running":[[1,task]]},
                                   request=httpx.Request("GET","http://localhost/queue")),
                               httpx.Response(200,json=success)]
            url = service.await_video(task,on_poll=lambda *args:updates.append(args))
            self.assertIn("/view?",url)
            self.assertEqual([item[0] for item in updates],["retry","retry","running","succeeded"])
            self.assertEqual(updates[1][2],2)
            get.side_effect = [httpx.Response(502)]*5
            with self.assertRaisesRegex(ServiceFailure,"连续 5 次.*原任务"):
                service.await_video(task,on_poll=lambda *args:updates.append(args))

    def test_h3_local_upload_bypasses_proxy_and_distinguishes_pre_submit_errors(self):
        profile = MediaProfile(video_family="minimax-h3", minimax_protocol="h3-comfyui",
                               minimax_model="MiniMax-H3", minimax_base="http://127.0.0.1:18188")
        service = MediaServices(profile, {"minimax":"test-key"})
        with (patch("video_studio.h3_comfyui.png_reference", return_value=("ref.png", b"image")),
              patch("video_studio.render_services.httpx.post", return_value=httpx.Response(502)) as post):
            with self.assertRaisesRegex(ServiceFailure, "502.*SSH.*尚未提交"):
                service.submit_video("街道", [Path("ref.png")], 5, "9:16")
            self.assertEqual(post.call_count, 1)
            self.assertFalse(post.call_args.kwargs["trust_env"])

    def test_h3_depth_guide_uploads_exact_silent_segment_separately_from_pictures(self):
        from video_studio import h3_comfyui

        profile=MediaProfile(video_family="minimax-h3",minimax_protocol="h3-comfyui",
                             minimax_model="MiniMax-H3",minimax_base="http://127.0.0.1:8188")
        service=MediaServices(profile,{"minimax":"test-key"})
        requests=[]
        task=str(uuid4())

        def respond(url,**kwargs):
            if url.endswith("/upload/image"):
                name,content,media_type=kwargs["files"]["image"]
                requests.append((name,media_type))
                if media_type=="video/mp4":
                    self.assertEqual(content.read(),guide.read_bytes())
                return httpx.Response(200,json=dict(name=name,subfolder=""))
            node=kwargs["json"]["prompt"]["14"]
            requests.append((node["class_type"],json.loads(node["inputs"]["request"])))
            return httpx.Response(200,json=dict(prompt_id=task))

        with TemporaryDirectory() as tmp,patch("video_studio.render_services.httpx.post",side_effect=respond):
            folder=Path(tmp)
            source=folder/"source.mp4"
            guide=folder/"guide.mp4"
            picture=folder/"ref.png"
            make_source(source,True,duration=2)
            cv2.imwrite(str(picture),np.zeros((16,16,3),dtype=np.uint8))
            h3_comfyui.cut_motion_guide(source,guide,start=9,frames=30)
            streams=render_media.probe(guide,"-show_streams")["streams"]
            self.assertEqual([(s["codec_type"],s.get("nb_frames")) for s in streams],[("video","30")])
            self.assertEqual(streams[0]["duration"],"1.250000")
            prompt=h3_comfyui.motion_prompt("detailed_description:\n[Shot 1] A curtain moves.")
            self.assertEqual(service.submit_video(prompt,[picture],4,"9:16",motion_guide=guide,audio="none"),task)
            self.assertEqual([entry[1] for entry in requests[:2]],["image/png","video/mp4"])
            node,payload=requests[2]
            self.assertEqual(node,"DramaShiftH3Depth")
            self.assertEqual(payload["version"],"vda-vits-tela4-v2")
            self.assertEqual(payload["images"],[requests[0][0]])
            self.assertEqual(payload["clip"],requests[1][0])
            self.assertEqual(payload["prompt"],prompt)
            self.assertEqual(payload["audio"],"none")
            self.assertEqual(service.submit_video(prompt,[picture],4,"9:16",motion_guide=guide,aligned_motion=True),task)
            self.assertEqual(requests[-1][0],"DramaShiftH3AlignedDepth")
            self.assertEqual(requests[-1][1]["clip"],requests[1][0])
            self.assertEqual(requests[-1][1]["audio"],"generate")
            aligned=folder/"aligned.mp4"
            expected=h3_comfyui.output_frames(4)
            self.assertEqual(h3_comfyui.cut_motion_guide(source,aligned,start=9,frames=30,aligned_duration=4,
                time_points=[(9/24,0),(24/24,3),(39/24,4)]),expected)
            aligned_stream,=render_media.probe(aligned,"-show_streams")["streams"]
            self.assertEqual((aligned_stream["nb_frames"],aligned_stream["avg_frame_rate"]),(str(expected),"24/1"))
            self.assertEqual(service.submit_video("Same shot",[picture],4,"9:16"),task)
            self.assertEqual(requests[-1][0],"DramaShiftH3References")
            self.assertNotIn("clip",requests[-1][1])

    def test_legacy_h3_motion_modes_are_ignored_by_presets_and_task_snapshots(self):
        from video_studio import media_presets

        preset=PresetSave(kind="video",family="minimax-h3",name="H3",
                          connection=dict(model="MiniMax-H3",base_url="http://127.0.0.1:8188",
                                          video_protocol="h3-comfyui",h3_motion_mode="aligned"))
        configured=preset.connection_profile()
        fields,_=media_presets.snapshot(configured,"video","minimax-h3")
        self.assertNotIn("h3_motion_mode",fields)
        old_fields=dict(fields,h3_motion_mode="aligned")
        old_profile=MediaProfile.model_validate(old_fields)
        selected=old_profile.for_production(dict(video_family="minimax-h3",video_configuration=dict(settings=old_fields)))
        snapshot=selected.video_snapshot()
        self.assertNotIn("h3_motion_mode",snapshot)
        restored=selected.for_video_task(dict(snapshot,h3_motion_mode="reference"))
        self.assertEqual(restored.video_snapshot(),snapshot)
        self.assertNotIn("h3_motion_mode",vars(restored))

    def test_h3_dialogue_uses_marked_cues_even_when_the_same_text_is_visible(self):
        from video_studio import video_prompt

        visual='镜头 1：At the entrance, “开门” is visible in the corner of the glass.'
        tag=video_prompt.h3_dialogue_tag("开门","zh")
        prompt=video_prompt.h3_submission(f"{visual}\nThe host says, {tag}")
        self.assertIn('“开门” is visible',prompt)
        self.assertEqual(prompt.count(tag),1)

        legacy=f'{visual}\nThe host says, “开门”'
        self.assertEqual(video_prompt.tag_h3_dialogue(legacy,"zh",("开门",)),legacy)
        unambiguous=f'{visual}\nThe host responds, “请进”'
        migrated=video_prompt.tag_h3_dialogue(unambiguous,"zh",("请进",))
        cues=[{"text":"原台词"}]
        self.assertTrue(native_av.sync_prompt_dialogue(migrated,cues,h3=True))
        self.assertEqual(cues[0]["text"],"请进")

        match,=video_prompt.spoken_quotes(migrated,h3=True)
        revised=video_prompt.replace_spoken_quote(migrated,match,"A & B")
        self.assertIn('“开门” is visible',revised)
        self.assertTrue(native_av.sync_prompt_dialogue(revised,cues,h3=True))
        self.assertEqual(cues[0]["text"],"A & B")

    def test_source_asset_labels_are_bound_in_h3_actions_and_summary(self):
        from video_studio import source_shots

        assets=[dict(candidate=key,name=name,kind=kind,status="approved",version=str(uuid4()))
                for key,name,kind in (("visitor","访客","characters"),("host","主人","characters"),
                                      ("hall","前厅","settings"))]
        images={item["candidate"]:item for item in assets}
        clip=dict(start=0,frames=24,asset_ids=["visitor","host","hall"])
        job=dict(start=0,frames=24,duration=3,shots=[0],asset_ids=["hall","host","visitor"],real_time=True)
        episode=dict(id="episode",position=1,clips=[clip],jobs=[job])
        run=dict(country="US",locale="en",video_family="minimax-h3",episodes=[episode],
                 agent=dict(assets=assets,staging=[]),board=dict(images=images))

        def ask(config,instructions,context,pictures,schema):
            self.assertIn("For subject_definitions",instructions)
            self.assertIn("the side occupied by the camera",instructions)
            self.assertIn("amplitude when meaningful",instructions)
            self.assertIn("accelerating, or decelerating movement when visible",instructions)
            self.assertIn("focal-length changes",instructions)
            return schema.parse_model_text(
                "Shot 1\nVisible assets: 1, 2, 3\n"
                "Camera: The camera slowly tracks forward with <Asset 1> from the entrance of <Asset 3>, tightening from a wide shot to a medium shot.\n"
                "Opening: <Asset 1> stands on screen left. <Asset 2> stands on screen right.\n"
                "Change: <Asset 1> follows <Asset 2> into <Asset 3>.\n"
                "Story: <Asset 1> follows <Asset 2> into <Asset 3>.\n"
                "Asset 1: the visitor whose appearance and clothing come from {reference}\n"
                "Asset 2: the host whose appearance comes from {reference}\n"
                "Asset 3: the shop entrance whose layout comes from {reference}\n"
                "Asset 4: An unused candidate.\n",context)

        with TemporaryDirectory() as tmp:
            directory=Path(tmp)
            folder=directory/episode["id"]
            folder.mkdir()
            make_source(folder/"source.mp4",False,duration=1)
            source_shots.prepare(None,run,directory,None,ask,checkpoint=False,sample_fps=4)
            editor,_=native_av.job_request(run,episode,folder,job,0,[],preview=True)
            references=native_av.reference_entries(run,episode,folder,job,0)
            prompt=native_av.submission_prompt(run,episode,job,editor,references)

        self.assertEqual(clip["source_reading"]["reference_text"]["change"],
                         "<AssetID visitor> follows <AssetID host> into <AssetID hall>.")
        self.assertEqual(clip["source_reading"]["subject_definitions"]["visitor"],
                         "the visitor whose appearance and clothing come from {reference}")
        definitions=prompt.split("\nsummary:",1)[0].splitlines()[1:]
        self.assertEqual(definitions,[
            "<Subject 1> is the shop entrance whose layout comes from <Picture 1>.",
            "<Subject 2> is the host whose appearance comes from <Picture 2>.",
            "<Subject 3> is the visitor whose appearance and clothing come from <Picture 3>.",
        ])
        self.assertIn("summary:\n[reference generation] <Subject 3> follows <Subject 2> into <Subject 1>.",prompt)
        self.assertIn("<Subject 2> (appears in [Shot 1]): fully_preserved",prompt)
        self.assertIn("The camera slowly tracks forward with <Picture 3> from the entrance of <Picture 1>, "
                      "tightening from a wide shot to a medium shot.",prompt)
        self.assertIn("<Picture 3> follows <Picture 2> into <Picture 1>.",prompt)
        self.assertIn("Use location references for the layout and set dressing.",prompt)
        self.assertIn("Follow each shot's camera placement and framing.",prompt)
        self.assertIn("Keep frame-edge entrances within the established space.",prompt)
        self.assertNotIn("<Asset",prompt)
        self.assertNotIn("本镜使用",prompt)
        self.assertNotIn("画内现场人物只限",prompt)
        self.assertNotIn("目标市场",prompt)
        self.assertIn("overall_soundscape: N/A",prompt)
        self.assertNotIn("Scene ambience and sounds synchronized with visible actions",prompt)
        self.assertIn("non_diegetic_music: N/A",prompt)

        cues=[dict(start=.15,end=.8,text="Come in.",speaker="主人")]
        spoken,_=native_av.job_request(run,episode,folder,job,0,cues,preview=True)
        spoken_prompt=native_av.submission_prompt(run,episode,job,spoken,references)
        self.assertIn("<d>[English] Come in.</d>",spoken_prompt)
        self.assertIn("overall_soundscape: N/A",spoken_prompt)
        self.assertNotIn("目标市场",spoken_prompt)
        self.assertIn("Speak only the scripted lines within their marked time windows.",spoken_prompt)
        self.assertNotIn("No dialogue",spoken_prompt)

        clip["source_reading"]=dict(camera="固定机位。",change="访客回头并走到右边。")
        legacy,_=native_av.job_request(run,episode,folder,job,0,[],preview=True)
        legacy_prompt=native_av.submission_prompt(run,episode,job,legacy,references)
        self.assertIn("<Picture 3>回头并走到右边。",legacy_prompt)
        self.assertNotIn("subject_definitions:",legacy_prompt)

    def test_h3_legacy_shot_with_bound_cast_keeps_characters_in_frame(self):
        assets=[dict(candidate="clerk",name="Jordan Rivera",kind="characters"),
                dict(candidate="cup",name="Cup",kind="props")]
        images={asset["candidate"]:dict(asset,status="approved",version=str(uuid4())) for asset in assets}
        clips=[
            dict(start=0,frames=48,asset_ids=["clerk"],
                 source_reading=dict(camera="Wide full-body shot.",change="A person walks across the shop.")),
            dict(start=48,frames=48,asset_ids=["cup"],
                 source_reading=dict(camera="Hands only, at the counter.",change="The cup is placed on the counter.")),
        ]
        job=dict(start=0,frames=96,duration=4,shots=[0,1],asset_ids=["clerk","cup"],real_time=True)
        ep=dict(id="episode",clips=clips,jobs=[job])
        run=dict(country="US",locale="en",video_family="minimax-h3",board=dict(images=images),
                 agent=dict(assets=assets,staging=[]))
        folder=Path("unused")
        editor,_=native_av.job_request(run,ep,folder,job,0,[],preview=True)
        refs=native_av.reference_entries(run,ep,folder,job,0)
        prompt=native_av.submission_prompt(run,ep,job,editor,refs)
        walk,_,detail=prompt.partition("[Shot 2]")
        self.assertIn("Character references for this shot: <Picture 1>.",walk)
        self.assertIn("A person walks across the shop.",walk)
        self.assertNotIn("no full characters appear",walk)
        self.assertIn("no full characters appear",detail)

    def test_h3_segment_prompt_keeps_motion_in_short_trailing_shot_and_submits_verbatim(self):
        from video_studio import h3_segment
        from video_studio.model_text import ModelTextError

        image=dict(kind="characters",name="Visitor",version="visitor-v1",status="approved")
        asset=dict(image,candidate="visitor")
        run=dict(country="US",locale="en",video_family="minimax-h3",
                 character_names={"visitor":dict(name="Avery Chen",aliases={"访客甲":"full"}),
                                  "owner":dict(name="Jordan Wu",aliases={"房主乙":"full"})},
                 board=dict(images={"visitor":image}),agent=dict(assets=[asset],staging=[]))
        opening=dict(start=0,frames=78,asset_ids=["visitor"])
        trailing=dict(start=78,frames=42,asset_ids=["visitor"],
                      source_reading=dict(sections=[dict(start=78,change="The visitor crosses the entire room.")]))
        job=dict(start=0,frames=96,duration=4,shots=[0,1],asset_ids=["visitor"])
        episode=dict(id="ep",clips=[opening,trailing],jobs=[job])
        rendered=("subject_definitions:\n<Subject 1> is the visitor shown in <Picture 1>.\n"
                  "detailed_description:\n[Shot 1] The camera holds on the doorway. "
                  "A lower third reads “Avery Chen — Jordan Wu’s former tenant.”\n"
                  "[Shot 2] At 00:03.250, <Subject 1> takes a step toward the doorway.\n"
                  "overall_soundscape: N/A\nnon_diegetic_music: N/A")

        def ask(_config,instructions,context,pictures,schema):
            self.assertIn("short last shot",instructions)
            self.assertIn("specific sides",instructions)
            self.assertIn("Omit ambient sound, sound effects, and music throughout the prompt.",instructions)
            self.assertIn("overall_soundscape: N/A",instructions)
            self.assertIn("non_diegetic_music: N/A",instructions)
            self.assertIn("quote the exact text to render in the supplied target locale",instructions)
            self.assertEqual((context["country"],context["locale"]),("US","en"))
            self.assertEqual(context["character_name_aliases"],{"访客甲":"Avery Chen","房主乙":"Jordan Wu"})
            self.assertEqual(context["references"][0]["label"],"<Picture 1>")
            self.assertEqual(pictures[0][0],"<Picture 1> approved reference")
            self.assertEqual((context["shots"][-1]["first_frame"],context["shots"][-1]["last_frame"]),(78,95))
            self.assertEqual(context["shots"][-1]["heading"],"[Shot 2] At 00:03.250,")
            tail=[n for n in h3_segment.source_frames(context["shots"],None) if n>=78]
            self.assertGreater(len(tail),6)
            self.assertEqual(tail[-1],95)
            self.assertNotIn("crosses the entire room",str(context))
            with self.assertRaisesRegex(ModelTextError,"exact cut time"):
                schema.parse_model_text(rendered.replace("03.250","03.500"),context)
            with self.assertRaisesRegex(ModelTextError,"Unknown"):
                schema.parse_model_text(rendered.replace("<Picture 1>","<Picture 7>"),context)
            with self.assertRaisesRegex(ModelTextError,"Missing: <Subject 7>"):
                schema.parse_model_text(rendered.replace("<Subject 1> takes","Subject 7 takes"),context)
            model_output=rendered.replace("<Subject 1>","Subject 1").replace(
                "overall_soundscape: N/A","overall_soundscape:\nFootsteps and room tone.").replace(
                "non_diegetic_music: N/A","non_diegetic_music:\nNone")
            return schema.parse_model_text(model_output,context)

        with TemporaryDirectory() as tmp:
            folder=Path(tmp)/episode["id"]
            folder.mkdir()
            make_source(folder/"source.mp4",False,duration=5)
            cv2.imwrite(str(folder.parent/"design-visitor-v1.jpg"),np.zeros((16,16,3),dtype=np.uint8))
            native_av.analyze_h3_segment(run,episode,folder,job,0,[],None,ask)
            text,refs=native_av.job_request(run,episode,folder,job,0,[])
            entries=native_av.reference_entries(run,episode,folder,job,0)
            self.assertEqual(len(refs),1)
            self.assertEqual(job["h3_segment_draft"]["prompt"],rendered)
            self.assertEqual(native_av.submission_prompt(run,episode,job,text,entries),job["prompt"])
            self.assertEqual(text.partition("[Shot 1]")[2],rendered.partition("[Shot 1]")[2])
            self.assertEqual(text.count("Remove real-world brand names and logos."),1)
            self.assertIn("When a brand is essential to the story, use",text)
            self.assertIn("Keep the camera and subjects on the indicated sides of physical boundaries.",text)
            self.assertIn("Omit ambient sound, sound effects, and background music.",text)
            self.assertIn("Render the specified story-relevant on-screen text in en for the US market.",text)
            self.assertIn("A lower third reads “Avery Chen — Jordan Wu’s former tenant.”",text)
            obsolete=next(rule for rule in native_av.LEGACY_H3_OVERLAY_RULES if rule.startswith("Omit"))
            self.assertEqual(native_av.direct_h3_submission(
                run,text.replace("[Shot 1]",obsolete+"\n[Shot 1]"),entries),text)
            image["version"]="visitor-v2"
            with self.assertRaisesRegex(ServiceFailure,"请重新解析分镜"):
                native_av.job_request(run,episode,folder,job,0,[])

    def test_self_hosted_h3_times_dialogue_to_actual_frames_and_excludes_next_speakers_lead_in(self):
        job=dict(start=94,frames=247,duration=14,shots=[0],asset_ids=[],dialogue_timing=True)
        following=dict(start=341,frames=126,duration=6,shots=[0],asset_ids=[])
        sections=[dict(start=94,asset_ids=[]),dict(start=341,hard_cut=True,asset_ids=[])]
        line=dict(start=12.16,end=13.92,speaker="Son",text="Don't keep Auntie Mei from moving in and living it up.")
        next_line=dict(start=13.84,end=15.04,speaker="Mother",text="But they forgot.")
        episode=dict(id="episode",jobs=[job,following],lines=[line,next_line],
                     clips=[dict(start=94,frames=373,asset_ids=[],source_reading=dict(sections=sections))])
        run=dict(country="CN",locale="en",video_family="minimax-h3",board=dict(images={}),
                 agent=dict(assets=[],staging=[]))
        first,later=native_av.dialogue_by_job(episode)
        self.assertEqual((first,later),([line],[next_line]))
        legacy,_=native_av.h3_segment_inputs(run,episode,job,first,[])
        current,at=native_av.h3_segment_inputs(run,episode,job,first,[],self_hosted=True)
        self.assertEqual((legacy["duration_seconds"],legacy["shots"][-1]["last_frame"]),(14,340))
        self.assertEqual((current["output_frames"],current["shots"][-1]["last_frame"]),(328,331))
        self.assertEqual(current["shots"][-1]["end"],"00:13.667")
        self.assertAlmostEqual(at(332),328/24)
        self.assertLess(current["dialogue"][0]["end"],328/24)
        self.assertEqual((job["frames"],following["start"]),(247,341))
        sections[1]["hard_cut"]=False
        current,_=native_av.h3_segment_inputs(run,episode,job,first,[],self_hosted=True)
        self.assertEqual(current["shots"][-1]["last_frame"],340)

    def test_h3_segment_sampling_scales_uniform_and_edge_density(self):
        from video_studio.h3_segment import source_frames

        shots=[dict(first_frame=left,last_frame=right) for left,right in ((0,65),(66,187),(188,299))]
        expected_middle={4:22,8:42,12:62}
        expected_opening={4:[0,3,6,9,12,15],8:[0,1,3,4,6,7,9,10,12,13,15,16],12:list(range(18))}
        self.assertEqual(source_frames(shots,None),source_frames(shots,4))
        for fps,middle_count in expected_middle.items():
            with self.subTest(fps=fps):
                samples=source_frames(shots,fps)
                self.assertEqual(sum(66<=frame<=187 for frame in samples),middle_count)
                self.assertEqual([frame for frame in samples if frame<18],expected_opening[fps])
                self.assertTrue({0,65,66,187,188,299}.issubset(samples))

    def test_h3_subject_tags_leave_spoken_and_on_screen_text_verbatim(self):
        from video_studio import h3_segment

        prompt=('subject_definitions:\nSubject 1 is the visitor shown in <Picture 1>.\n'
                'summary:\nSubject 1 reads the sign.\nretention_analysis:\nSubject 1 retains its appearance.\n'
                'detailed_description:\n[Shot 1] Subject 1 reads a sign marked "Subject 2" '
                'and says <d>[English] Subject 2.</d>\n'
                'overall_soundscape:\nRoom tone and dialogue.\nnon_diegetic_music:\nNone')
        context=dict(references=[dict(label="<Picture 1>")],
                     dialogue=[dict(tag="<d>[English] Subject 2.</d>")])
        tagged=h3_segment.H3SegmentPrompt.parse_model_text(prompt,context).text
        self.assertEqual(tagged.count("<Subject 1>"),4)
        self.assertIn('"Subject 2" and says <d>[English] Subject 2.</d>',tagged)
        self.assertIn("overall_soundscape: N/A",tagged)
        self.assertNotIn("Room tone and dialogue.",tagged)
        self.assertTrue(tagged.endswith("non_diegetic_music: N/A"))
        self.assertEqual(h3_segment.normalize_subject_labels(tagged),tagged)

    def test_h3_dialogue_binding_uses_the_character_identity_and_contact_sheet_tile(self):
        from video_studio import h3_segment
        from video_studio.model_text import ModelTextError

        run=dict(board=dict(images={
            "visitor-look":dict(kind="characters",parent="visitor"),
            "host-look":dict(kind="characters",parent="host"),
        }))
        refs=[dict(label="<Picture 1>",asset_ids=["visitor-look","host-look"],
                   tiles={"visitor-look":1,"host-look":2})]
        cues=[dict(speaker="Avery Chen",speaker_id="visitor"),dict(speaker="Jordan Rivera",speaker_id="host")]
        dialogue=[dict(cue,tag="<d>[English] Hello.</d>") for cue in cues]
        roles=native_av.h3_reference_roles(run,refs)
        bound=native_av.h3_dialogue_bindings(run,cues,refs,dialogue,roles)
        self.assertEqual([cue["speaker_references"] for cue in bound],
                         [[dict(label="<Picture 1>",tile=1)],[dict(label="<Picture 1>",tile=2)]])
        text=("subject_definitions:\n<Subject 1> is the visitor in <Picture 1>, tile 1.\n"
              "<Subject 2> is the host in <Picture 1>, tile 2.\n"
              "detailed_description:\n[Shot 1] <Subject 1> says <d>[English] Hello.</d> "
              "At 00:01.000, <Subject 2> says <d>[English] Hello.</d>\n"
              "overall_soundscape: N/A\nnon_diegetic_music: N/A")
        context=dict(references=refs,dialogue=bound)
        self.assertEqual(h3_segment.H3SegmentPrompt.parse_model_text(text,context).text,text)
        wrong=text.replace("[Shot 1] <Subject 1> says","[Shot 1] <Subject 2> says")
        with self.assertRaisesRegex(ModelTextError,"line 1 belongs to Avery Chen"):
            h3_segment.H3SegmentPrompt.parse_model_text(wrong,context)
        with self.assertRaisesRegex(ModelTextError,"line 1 belongs to Avery Chen"):
            h3_segment.validate_dialogue_speakers(wrong,bound)
        with self.assertRaisesRegex(ModelTextError,"line 1 belongs to Avery Chen"):
            h3_segment.H3SegmentPrompt.parse_model_text(text.replace("<Subject 1> says","he says"),context)

    def test_h3_long_shot_requires_interior_time_landmarks_in_its_own_window(self):
        from video_studio import h3_segment
        from video_studio.model_text import ModelTextError

        context=dict(references=[],shots=[
            dict(time="00:00.000",end="00:02.000",required_interior_times=0),
            dict(time="00:02.000",end="00:10.000",required_interior_times=2),
        ])
        prompt=("detailed_description:\n[Shot 1] The camera holds on the window.\n"
                "[Shot 2] At 00:02.000, the curtain starts to sway. By 00:04.200 it passes the window frame, "
                "then drifts back until 00:08.500. The timer display shows \"09:41.000\".\n"
                "overall_soundscape: N/A\nnon_diegetic_music: N/A")
        for music in ("non_diegetic_music: N/A","non_diegetic_music:","non_diegetic_music: None"):
            with self.subTest(music=music):
                model_output=prompt.replace("overall_soundscape: N/A","overall_soundscape: None").replace(
                    "non_diegetic_music: N/A",music)
                self.assertEqual(h3_segment.H3SegmentPrompt.parse_model_text(model_output,context).text,prompt)
        with self.assertRaisesRegex(ModelTextError,"2 distinct interior"):
            h3_segment.H3SegmentPrompt.parse_model_text(prompt.replace("00:08.500","00:04.200"),context)
        with self.assertRaisesRegex(ModelTextError,"within 00:02.000"):
            h3_segment.H3SegmentPrompt.parse_model_text(prompt.replace("00:08.500","00:10.500"),context)

    def test_h3_dialogue_uses_the_planned_output_window_even_across_a_cut(self):
        from video_studio import h3_segment
        from video_studio.model_text import ModelTextError

        tag="<d>[English] Wait for me.</d>"
        context=dict(references=[dict(label="<Picture 1>")],shots=[
            dict(time="00:00.000",end="00:06.000",required_interior_times=2),
            dict(time="00:06.000",end="00:10.000",required_interior_times=0),
        ],dialogue=[dict(speaker="Alex",start="00:05.200",end="00:06.400",tag=tag,
                         speaker_references=[dict(label="<Picture 1>")])])
        prompt=("subject_definitions:\n<Subject 1> is the visitor in <Picture 1>.\n"
                "detailed_description:\n[Shot 1] The visitor reaches the door by 00:04.200. "
                f"From 00:05.200 to 00:06.400, <Subject 1> says {tag}\n"
                "[Shot 2] At 00:06.000, their voice continues over a view of the hallway.\n"
                "overall_soundscape: N/A\nnon_diegetic_music: N/A")
        self.assertEqual(h3_segment.H3SegmentPrompt.parse_model_text(prompt,context).text,prompt)
        for prefix in ("","From 00:05.200 to 00:06.300, "):
            with self.assertRaisesRegex(ModelTextError,"From 00:05.200 to 00:06.400"):
                h3_segment.H3SegmentPrompt.parse_model_text(
                    prompt.replace("From 00:05.200 to 00:06.400, ",prefix),context)

    def test_h3_subject_definitions_use_only_model_text_from_the_bound_time_range(self):
        images={
            "clerk":dict(kind="characters",name="Store clerk"),
            "apron":dict(kind="characters",name="Apron",parent="clerk"),
            "raincoat":dict(kind="characters",name="Raincoat",parent="clerk"),
            "store":dict(kind="settings",name="Corner shop"),
            "keys":dict(kind="props",name="Cabinet keys"),
            "photo":dict(kind="props",name="Family photograph",version="approved",
                         localized_design=dict(version="approved",continuity="A keepsake displayed by the register.")),
        }
        run=dict(video_family="minimax-h3",country="US",locale="en-US",board=dict(images=images),
                 character_names={"clerk":{"name":"Avery Chen"}})
        ep=dict(clips=[
            dict(start=0,frames=48,asset_ids=["apron","store","keys","photo"],source_reading=dict(
                subject_definitions={
                    "apron":"the shop attendant whose apron appears in {reference}",
                    "store":"the shop interior whose layout comes from {reference}",
                    "keys":"the checkout keys shown in {reference}",
                    "photo":"The photograph is placed on the counter.",
                })),
            dict(start=48,frames=72,asset_ids=["raincoat","keys"],source_reading=dict(sections=[
                dict(start=48,asset_ids=["raincoat"],subject_definitions={
                    "raincoat":"the shop attendant whose raincoat appears in {reference}",
                    "keys":"the cabinet keys shown in {reference}",
                }),
                dict(start=72,asset_ids=["keys"],subject_definitions={
                    "keys":"the metal keys shown in {reference}",
                }),
                dict(start=96,asset_ids=["keys"],subject_definitions={
                    "keys":"the back-door keys shown in {reference}",
                }),
            ])),
        ])
        job=dict(start=0,frames=96,duration=4,shots=[0,1],asset_ids=["apron","raincoat","store","keys","photo"])
        refs=[
            dict(label="<Picture 1>",asset_ids=["apron","store"],tiles={"apron":1,"store":2}),
            dict(label="<Picture 2>",asset_ids=["raincoat"]),
            dict(label="<Picture 3>",asset_ids=["keys"]),
            dict(label="<Picture 4>",asset_ids=["photo"]),
            dict(label="<Picture 5>",asset_ids=[],name="修订构图"),
        ]
        editor=(
            "镜头 1（0–2 秒）：本镜使用<Picture 1>第2格、<Picture 4>。"
            "<Picture 3> is visible beside the register. "
            "<Picture 1>第1格 puts <Picture 3> down on the counter.\n"
            "镜头 2（2–4 秒）：<Picture 2> waits by the entrance."
        )
        result=native_av.submission_prompt(run,ep,job,editor,refs)
        definitions=result.partition("\nsummary:")[0]
        self.assertEqual(definitions.splitlines(),[
            "subject_definitions:",
            "<Subject 1> is the shop attendant whose apron appears in tile 1 of <Picture 1>. "
            "The same subject is the shop attendant whose raincoat appears in <Picture 2>.",
            "<Subject 2> is the shop interior whose layout comes from tile 2 of <Picture 1>.",
            "<Subject 3> is the checkout keys shown in <Picture 3>.",
        ])
        self.assertNotIn("source role",result)
        self.assertNotIn("A keepsake displayed by the register.",result)
        self.assertNotIn("Avery Chen",definitions)
        self.assertIn("Render the specified story-relevant on-screen text in en-US for the US market.",result)
        self.assertEqual(native_av.h3_job_subject_definitions(run,ep,dict(job,start=48,frames=24),refs),
                         {"raincoat":"the shop attendant whose raincoat appears in {reference}"})
        first_shot=result.split("[Shot 1] ",1)[1].split("\n[Shot 2]",1)[0]
        self.assertIn("<Picture 1>, tile 1 puts <Picture 3> down on the counter.",first_shot)
        self.assertIn("[Shot 2] At 00:02.000, <Picture 2> waits by the entrance.",result)

    def test_segments_use_visible_cast_and_carry_forward_the_same_physical_photo(self):
        assets=[dict(candidate=key,name=name,kind=kind,status="approved",version=str(uuid4()))
                for key,name,kind in (("young","年轻男子","characters"),("elder","老人","characters"),
                                      ("wife","夫人","characters"),("photo","旧照片","props"),("room","书房","settings"))]
        images={item["candidate"]:item for item in assets}
        images["photo"]["photo_people"]=[{"role_id":"portrait-only"}]
        sections=[
            dict(start=0,asset_ids=["young","elder","photo","room"],camera="只有年轻男子的手入画",
                 opening="年轻男子伸手递出旧照片",change="老人接过旧照片",closing="年轻男子的手退出画面"),
            dict(start=48,asset_ids=["elder","photo","room"],camera="老人面向书架",
                 opening="老人已接过旧照片",continuation="老人侧身手持旧照片，交接已完成",
                 change="老人把旧照片举向书架",closing="老人把旧照片放到书架上"),
            dict(start=72,asset_ids=["wife","room"],hard_cut=True,camera="正对门口，只有夫人入画",
                 opening="夫人推门进入",change="夫人关门",closing="夫人站定"),
        ]
        clips=[dict(start=0,frames=120,asset_ids=list(images),
                    source_reading=dict(camera="先拍老人再拍夫人",opening="年轻男子递出纸张",
                                        change="老人放下照片",closing="夫人进门",sections=sections))]
        jobs=[dict(start=start,frames=60,duration=4,shots=[0],asset_ids=list(images)) for start in (0,60)]
        ep=dict(id="episode",clips=clips,jobs=jobs)
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",board=dict(images=images),
                 agent=dict(assets=assets,staging=[]))
        self.assertEqual(native_av.job_assets(run,ep,jobs[0]),["young","elder","photo","room"])
        self.assertEqual(native_av.job_assets(run,ep,jobs[1]),["elder","wife","photo","room"])
        first,_=native_av.job_request(run,ep,Path("episode"),jobs[0],0,[],preview=True)
        second,_=native_av.job_request(run,ep,Path("episode"),jobs[1],1,[],preview=True)
        self.assertIn("伸手递出@图片3",first)
        self.assertNotIn("推门进入",first)
        self.assertNotIn("伸手递出",second)
        self.assertIn("手持@图片3，交接已完成",second)
        self.assertIn("切到新机位",second)
        self.assertIn("交接和放置始终使用同一张照片",second)

    def test_same_shot_lines_share_available_time_in_the_prompt(self):
        reading=dict(camera="固定近景",opening="老人坐着",change="转头说话",closing="保持坐姿")
        lines=[dict(start=2.88,end=4.56,speaker="老人",text="Look at the mess the two of you made,"),
               dict(start=5.68,end=7.68,speaker="老人",text="You've shamed the whole Grant family!")]
        job=dict(start=0,frames=189,duration=8,shots=[0,1],asset_ids=[],real_time=True,
                 prompt_format=native_av.VIDEO_PROMPT_FORMAT)
        ep=dict(id="e1",jobs=[job],lines=lines,clips=[dict(start=0,frames=53,source_reading=reading),
                                                   dict(start=53,frames=136,source_reading=reading)])
        family="seedance-2.0"
        run=dict(country="US",locale="en-US",video_family=family,agent=dict(assets=[],staging=[]),board=dict(images={}))
        job["prompt"],_=native_av.job_request(run,ep,Path("unused"),job,0,lines,preview=True)
        self.assertIn("镜头 2 对白（2.243–7.75 秒）",job["prompt"])
        self.assertNotIn("秒开口，最晚在",job["prompt"])
        self.assertLess(job["prompt"].index(lines[0]["text"]),job["prompt"].index(lines[1]["text"]))
        dialogue=native_av.dialogue_by_job(ep,include_source=True,locale="en-US",family=family)
        self.assertFalse(dialogue[0][0]["speech_fit"]["fits"])
        self.assertTrue(dialogue[0][0]["dialogue_window"]["fits"])
        self.assertLess(dialogue[0][0]["dialogue_window"]["seconds"],dialogue[0][0]["dialogue_window"]["available_seconds"])
        self.assertEqual(native_av.dialogue_issue_details(ep,dialogue),[])
        self.assertEqual(job["frames"],189)

        lines[1]["start"]=4.4
        self.assertFalse(native_av.flexible_dialogue(ep,job,lines,"en-US"))
        lines[1]["start"]=5.68
        lines[0]["start"]=2.1
        prompt,_=native_av.job_request(run,ep,Path("unused"),job,0,lines,preview=True)
        self.assertIn("从镜头 1说到镜头 2，切镜处保持对白连续",prompt)
        lines[0]["start"]=-.1
        self.assertEqual(native_av.flexible_dialogue(ep,job,lines,"en-US")[0]["indices"],[1])

    def test_draft_dialogue_changes_output_duration_and_keeps_overlapping_lines_complete(self):
        reading=dict(camera="固定近景",opening="老人坐着",change="转头说话",closing="保持坐姿")
        lines=[dict(start=.5,end=3,speaker="老人",text="Someone sent these photos to make sure we finally find out what happened."),
               dict(start=2.92,end=5,speaker="老人",text="Only she has the motive to send these photos."),
               dict(start=5.6,end=7.5,speaker="助理",text="She's finally willing to face what happened years ago.")]
        job=dict(start=0,frames=144,duration=6,shots=[0,1],asset_ids=[])
        episode=dict(id="episode",jobs=[job],lines=lines,
                     clips=[dict(start=0,frames=72,source_reading=reading),
                            dict(start=72,frames=72,source_reading=reading)])
        run=dict(country="US",locale="en-US",video_family="seedance-2.0",
                 agent=dict(assets=[],staging=[]),board=dict(images={}))
        native_av.prepare_episode_prompts(run,episode,Path("unused"))
        self.assertEqual(job["duration"],10)
        self.assertEqual(job["frames"],144)
        groups=native_av.dialogue_by_job(episode,include_source=True,locale=run["locale"],family=run["video_family"])
        self.assertEqual(native_av.dialogue_issue_details(episode,groups),[])
        first,second,last=[line["timing"] for line in groups[0]]
        self.assertLess(first["finish_by"],second["at"])
        self.assertLessEqual(last["finish_by"],job["duration"]-.25)
        self.assertTrue(last["crosses_cut"])
        self.assertIn("本段 10 秒",job["prompt"])
        self.assertIn(lines[-1]["text"],job["prompt"])
        plan=native_av.output_timing(job,groups[0],run["locale"],full_timing=True)
        first_shot,second_shot=native_av.timeline(episode,plan)
        self.assertEqual(first_shot["segment_seconds"][1],second_shot["segment_seconds"][0])
        self.assertNotEqual(second_shot["segment_seconds"][0],5)
        self.assertEqual(second_shot["segment_seconds"][1],10)

    def test_draft_dialogue_splits_at_cue_boundary_when_model_duration_is_insufficient(self):
        lines=[dict(start=1,end=4,text="Keep speaking until every one of these words has been said out loud. "*3),
               dict(start=6,end=10,text="The other speaker has just as much to say and should finish the entire line. "*3)]
        base=dict(start=0,frames=288,duration=12,shots=[0,1],asset_ids=["first","second"])
        episode=dict(jobs=[base],lines=lines,clips=[dict(start=0,frames=96,asset_ids=["first"]),
                                                  dict(start=96,frames=192,asset_ids=["second"])])
        run=dict(video_family="seedance-2.0",locale="en-US")
        native_av.plan_draft_dialogue(run,episode)
        first,second=episode["jobs"]
        self.assertEqual([first["asset_ids"],second["asset_ids"]],[["first"],["second"]])
        self.assertEqual([first["frames"],second["start"]],[96,96])
        self.assertEqual(first["frames"]+second["frames"],288)
        self.assertTrue(all(4<=job["duration"]<=15 for job in episode["jobs"]))
        self.assertEqual(native_av.dialogue_by_job(episode),[[lines[0]],[lines[1]]])
        saved=dict(episode,jobs=[dict(base,done=True)])
        native_av.plan_draft_dialogue(run,saved)
        self.assertEqual(saved["jobs"],[dict(base,done=True)])

    def test_pending_dialogue_is_retimed_alongside_saved_video_segments(self):
        reading=dict(camera="固定近景",opening="人物站立",change="开口说话",closing="保持站姿")
        family="wan3"
        text="Maya, the shop never had a valid business permit at all. That contract is completely fake."
        jobs=[dict(start=n*54,frames=54,duration=3,shots=[n],asset_ids=[],real_time=True,
                   prompt="当前提示词",prompt_format=native_av.VIDEO_PROMPT_FORMAT) for n in range(4)]
        jobs[0]["task"]="submitted-task"
        edited_slot=native_av.prompt_slot(family,jobs[1])
        saved_slot=native_av.prompt_slot(family,jobs[2])
        previous_slot=native_av.prompt_slot("seedance-2.0-mini",dict(jobs[3],duration=6))
        versions={slot:{"items":[{"id":slot}]} for slot in (saved_slot,previous_slot)}
        episode=dict(id="episode",jobs=jobs,segment_versions=versions,prompt_edits={edited_slot:"手工提示词"},
            clips=[dict(start=job["start"],frames=54,source_reading=reading) for job in jobs],
            lines=[dict(start=job["start"]/24+.2,end=(job["start"]+54)/24,speaker="角色",text=text) for job in jobs])
        run=dict(country="US",locale="en-US",video_family=family,agent=dict(assets=[],staging=[]),board=dict(images={}))
        self.assertTrue(native_av.prepare_episode_prompts(run,episode,Path("unused"),refresh_durations=True))
        self.assertEqual([job["duration"] for job in jobs],[3,3,3,6])
        self.assertEqual([job["prompt"] for job in jobs[:3]],["当前提示词"]*3)
        self.assertIn("本段 6 秒",jobs[3]["prompt"])
        self.assertIn(text,jobs[3]["prompt"])
        self.assertEqual(set(episode["segment_versions"]),{saved_slot,previous_slot})
        self.assertFalse(native_av.prepare_episode_prompts(run,episode,Path("unused"),refresh_durations=True))

        rebuilt=dict(episode,jobs=[dict(start=jobs[3]["start"],frames=54,duration=4,shots=[3],asset_ids=[])])
        native_av.plan_draft_dialogue(dict(run,video_family="seedance-2.0-mini"),rebuilt)
        self.assertEqual(native_av.prompt_slot("seedance-2.0-mini",rebuilt["jobs"][0]),previous_slot)

    def test_short_draft_merges_across_a_shot_boundary_and_keeps_each_look(self):
        assets=[dict(candidate=key,kind="characters",parent="role") for key in ("blue","gray","red")]
        clips=[dict(start=0,frames=97,look_spans=[dict(start=0,asset_ids=["blue"]),dict(start=96,asset_ids=["gray"])]),
               dict(start=97,frames=120,asset_ids=["red"])]
        episode=dict(clips=clips)
        run=dict(video_family="wan3",locale="en-US",agent=dict(assets=assets))
        episode["jobs"]=native_av.plan_jobs(episode,"wan3",assets)
        self.assertEqual([job["duration"] for job in episode["jobs"]],[4,2,5])
        native_av.plan_draft_dialogue(run,episode)
        first,merged=episode["jobs"]
        self.assertEqual((first["duration"],merged["start"],merged["frames"],merged["duration"]),(4,96,121,6))
        self.assertEqual(native_av.shot_asset_ids(clips[0],merged),["gray"])
        self.assertEqual(native_av.shot_asset_ids(clips[1],merged),["red"])

        clips[1]["frames"]=720
        episode["jobs"]=native_av.plan_jobs(episode,"wan3",assets)
        native_av.plan_draft_dialogue(run,episode)
        self.assertEqual([job["duration"] for job in episode["jobs"]],[4,2,30])

        episode=dict(clips=[dict(start=0,frames=120),dict(start=120,frames=192)],jobs=[
            dict(start=0,frames=120,duration=5,shots=[0],asset_ids=[]),
            dict(start=120,frames=192,duration=8,shots=[1],asset_ids=[])])
        native_av.plan_draft_dialogue(run,episode)
        self.assertEqual([(job["shots"],job["duration"]) for job in episode["jobs"]],[([0,1],13)])

        episode=dict(clips=[dict(start=0,frames=48)],jobs=[dict(start=0,frames=48,duration=2,shots=[0],asset_ids=[])])
        native_av.plan_draft_dialogue(dict(run,video_family="minimax-h3"),episode)
        self.assertEqual(episode["jobs"][0]["duration"],4)

    def test_model_switch_recovers_old_segment_boundaries_and_restores_saved_plans(self):
        pid,rid,eid,version=[str(uuid4()) for _ in range(4)]
        reading=dict(camera="固定近景",opening="人物站立",change="开口说话",closing="保持站姿")
        text="Maya, the shop never had a valid business permit at all. That contract is completely fake."
        take=dict(id=version,number=1,frames=168)
        episode=dict(id=eid,position=1,stage="prepared",audio=True,frames=132,
            clips=[dict(start=0,frames=54,source_reading=reading),dict(start=54,frames=78,source_reading=reading)],
            lines=[dict(start=.6,end=2.05,speaker="角色",text=text)],
            jobs=[dict(start=0,frames=132,duration=8,shots=[0,1],asset_ids=[],prompt=text)],
            segment_versions={"seedance-2.0-mini/54/78/7":dict(items=[take],selected=version,last_number=1)})
        run=dict(id=rid,project_id=pid,state="storyboard_review",pipeline="native_av",video_confirmed=False,
            country="US",locale="en-US",video_family="wan3",storyboard_format=native_av.STORYBOARD_FORMAT,
            board=dict(released=True,revision=1,images={}),agent=dict(phase="production",assets=[],staging=[],events=[]),
            episodes=[episode])
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            client.post("/api/projects",json=dict(id=pid,title="分段编排")).raise_for_status()
            with ProjectStore(Path(tmp)).connect() as conn:
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
            path=f"/api/projects/{pid}/productions/{rid}/video-model"
            revision=1
            for family in ("seedance-2.0-mini","wan3","seedance-2.0-mini"):
                result=client.post(path,json=dict(family=family,revision=revision)).raise_for_status().json()
                revision=result["board"]["revision"]
                jobs=result["episodes"][0]["jobs"]
                plan=[(job["start"],job["frames"],job["duration"]) for job in jobs]
                if family=="wan3":
                    self.assertEqual(plan,[(0,132,8)])
                else:
                    self.assertEqual(plan,[(0,54,6),(54,78,7)])
                    self.assertEqual(jobs[1]["versions"]["selected"],version)
                    self.assertFalse(jobs[1]["needs_video_generation"])
                    self.assertIn("本段 6 秒",jobs[0]["prompt"])

    def test_manual_prompt_and_dialogue_edits_stay_in_sync_in_a_completed_episode(self):
        pid,rid,eid,version=[str(uuid4()) for _ in range(4)]
        line="Isn't that Zhao Meixia?"
        prompt='镜头 1：门牌写着“图书室”。\n1 秒开口说：“'+line+'”'
        job=dict(start=0,frames=96,duration=4,shots=[0],asset_ids=[],done=True,prompt=prompt)
        family="seedance-2.0"
        take=dict(id=version,prompt=prompt,number=1)
        episode=dict(id=eid,position=1,stage="completed",audio=True,frames=96,jobs=[job],
                     clips=[dict(start=0,frames=96,source_reading=dict(camera="近景",opening="转头",
                                 change="说话",closing="停下"))],
                     lines=[dict(start=1,end=2,speaker="对白",text=line)],
                     segment_versions={native_av.prompt_slot(family,job):dict(items=[take],selected=version,last_number=1)})
        run=dict(id=rid,project_id=pid,state="completed",pipeline="native_av",country="US",locale="en-US",
                 video_family=family,storyboard_format=native_av.STORYBOARD_FORMAT,
                 board=dict(revision=1,released=True,shared=True,images={}),
                 agent=dict(phase="completed",assets=[],staging=[],events=[]),episodes=[episode])
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            with TestClient(create_app(),base_url="http://localhost") as client,patch.object(Production,"launch") as launch:
                self.bind_test_video(Production(ProjectStore(Path(tmp))),run)
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn,conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
                base=f"/api/projects/{pid}/productions/{rid}"
                ep_path=base+f"/episodes/{eid}"
                changed="Isn't that Meixia Zhao?"
                saved=client.post(ep_path+"/jobs/0/prompt",json=dict(revision=1,
                    prompt=prompt.replace(line,changed),editable_body=True)).raise_for_status().json()
                self.assertEqual(saved["episodes"][0]["jobs"][0]["dialogue"][0]["text"],changed)
                self.assertTrue(all(issue["cause"]=="duration" for issue in saved["episodes"][0]["dialogue_issue_details"]))
                revised="Is that Meixia Zhao?"
                saved=client.post(ep_path+"/lines/0",json=dict(revision=saved["board"]["revision"],
                    text=revised)).raise_for_status().json()
                current=saved["episodes"][0]["jobs"][0]
                self.assertEqual(current["dialogue"][0]["text"],revised)
                self.assertIn("“"+revised+"”",current["prompt"])
                self.assertIn("门牌写着“图书室”",current["prompt"])
                self.assertEqual(current["versions"]["items"],[take])
                self.assertTrue(all(issue["cause"]=="duration" for issue in saved["episodes"][0]["dialogue_issue_details"]))
                client.post(base+"/agent",json=dict(action="regenerate_episode",episode_ids=[eid],
                    revision=saved["board"]["revision"])).raise_for_status()
                launch.assert_called_once()

    def test_idle_segment_drafts_survive_adjacent_video_checkpoints(self):
        pid,rid,eid,request_id=[str(uuid4()) for _ in range(4)]
        jobs=[dict(start=i*96,frames=96,duration=4,shots=[i],asset_ids=[],prompt=f"镜头 {i+1}：靠墙站着。")
              for i in range(2)]
        jobs[0].update(task="video-task",generation_phase="running")
        reading=dict(camera="近景",opening="靠墙站着",change="垂下手",closing="站定")
        episode=dict(id=eid,position=1,stage="prepared",audio=False,frames=192,jobs=jobs,
                     clips=[dict(start=i*96,frames=96,asset_ids=[],source_reading=dict(reading)) for i in range(2)])
        run=dict(id=rid,project_id=pid,state="running",pipeline="native_av",country="US",locale="en-US",
                 video_family="minimax-h3",storyboard_format=native_av.STORYBOARD_FORMAT,
                 board=dict(revision=1,released=True,shared=True,images={}),
                 segment_mode=True,segment_workers=[dict(episode=eid,start=0,id=request_id,status="running")],
                 agent=dict(phase="production",assets=[],staging=[],events=[]),episodes=[episode])
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            with TestClient(create_app(),base_url="http://localhost") as client:
                manager=Production(ProjectStore(Path(tmp)))
                self.bind_test_video(manager,run)
                with manager.store.connect() as conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
                base=f"/api/projects/{pid}/productions/{rid}/episodes/{eid}/jobs"
                self.assertEqual(client.get(base+"/0/prompt").status_code,409)
                client.get(base+"/96/prompt").raise_for_status()
                response=client.post(base+"/96/prompt",json=dict(revision=1,prompt="镜头 2：手动修改。")).raise_for_status().json()
                batch=video_work.Checkpoints(manager,run)
                batch.commit(lambda _: jobs[0].update(generation_phase="running"))
                self.assertIn("手动修改",jobs[1]["prompt"])
                self.assertEqual(jobs[0]["task"],"video-task")
                self.assertEqual(run["board"]["revision"],response["board"]["revision"])

                direct_prompt=("detailed_description:\n[Shot 1] The person slowly raises a hand.\n"
                               "overall_soundscape: N/A\nnon_diegetic_music: N/A")
                effective=native_av.direct_h3_submission(run,direct_prompt,[])

                def parse(draft,parsed_episode,_folder,job,index,cues,_config,_ask,**_options):
                    self.assertEqual((parsed_episode["id"],index),(eid,1))
                    inputs,_=native_av.h3_segment_inputs(draft,parsed_episode,job,cues,[])
                    job.update(prompt=effective,prompt_format=native_av.VIDEO_PROMPT_FORMAT,
                               h3_preview_format=native_av.H3_PREVIEW_FORMAT,
                               h3_segment_draft=dict(prompt=direct_prompt,inputs=inputs))
                    # The other video finishes while the provider is analyzing this segment.
                    batch.commit(lambda _: run["board"].update(revision=run["board"]["revision"]+1))

                with patch.object(Production,"model_config"),patch.object(native_av,"analyze_h3_segment",side_effect=parse):
                    response=client.post(base+"/96/reparse-storyboard",
                                         json=dict(revision=run["board"]["revision"])).raise_for_status().json()
                batch.commit(lambda _: None)
                self.assertTrue(response["episodes"][0]["jobs"][1]["can_edit_references"])
                self.assertFalse(response["episodes"][0]["jobs"][0]["can_edit_references"])
                self.assertEqual(jobs[1]["prompt"],effective)
                self.assertEqual(jobs[1]["h3_segment_draft"]["prompt"],direct_prompt)
                self.assertEqual(client.get(base+"/96/prompt").raise_for_status().json()["prompt"],effective)
                self.assertNotIn(native_av.prompt_slot(run["video_family"],jobs[1]),episode["prompt_edits"])
                self.assertEqual(jobs[0]["task"],"video-task")

    def test_estimates_refresh_for_existing_episodes_without_writing_drafts(self):
        from video_studio import speech_fit

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            pid,rid,first,second=[str(uuid4()) for _ in range(4)]
            def episode(eid,position):
                return dict(id=eid,position=position,stage="prepared",audio=True,
                            clips=[dict(start=0,frames=48,asset_ids=[])],
                            lines=[dict(start=.2,end=1.5,speaker="角色",text="Where is it from?",
                                        speech_fit=dict(start=.2,end=1.5,seconds=4,fits=False))],
                            jobs=[dict(start=0,frames=48,duration=4,shots=[0],asset_ids=[],
                                       prompt="Where is it from?")])
            run=dict(id=rid,project_id=pid,state="review",pipeline="native_av",video_confirmed=True,
                     country="US",locale="en-US",video_family="seedance-2.0",agent=dict(assets=[],staging=[]),
                     board=dict(released=True,revision=1,images={}),episodes=[episode(first,1),episode(second,2)])
            url=f"/api/projects/{pid}/productions/{rid}/episodes/{second}/dialogue/remeasure"
            with TestClient(create_app(),base_url="http://localhost") as client, \
                    patch.object(speech_fit,"estimate_seconds",return_value=.9) as measure:
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn,conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test","review",json.dumps(run)))
                result=client.post(url,json=dict(revision=1)).raise_for_status().json()
                self.assertEqual(result["state"],"review")
                self.assertEqual(result["board"]["revision"],1)
                for ep in result["episodes"]:
                    self.assertFalse(ep["dialogue_issues"])
                    self.assertEqual(ep["jobs"][0]["prompt"],"Where is it from?")
                    self.assertEqual(ep["jobs"][0]["dialogue"][0]["speech_fit"]["seconds"],.9)
                self.assertEqual(measure.call_count,2)
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn:
                    self.assertEqual(json.loads(conn.execute("SELECT document FROM productions").fetchone()[0]),run)

    def test_visual_shot_bindings_filter_false_appearances_and_correct_wardrobe(self):
        from video_studio.source_shots import candidate_assets

        assets=[dict(candidate="lead",kind="characters"),dict(candidate="white",parent="lead",kind="characters"),
                dict(candidate="blue",parent="lead",kind="characters"),dict(candidate="doctor",kind="characters")]
        first=dict(start=0,frames=24,confirmed_asset_ids=["doctor"])
        second=dict(start=24,frames=24,confirmed_asset_ids=["blue"])
        ep=dict(id="episode",clips=[first,second])
        appearances=[dict(episode="episode",index=i,sample=i*24,identity="lead",look="white") for i in range(2)]
        appearances.append(dict(episode="episode",index=0,sample=0,identity="doctor",look=None))
        catalog={a["candidate"]:a for a in assets}
        self.assertEqual(candidate_assets({"asset_ids":["lead","white","doctor"]},catalog),["white","doctor","blue"])
        run=dict(episodes=[ep],agent=dict(assets=assets,appearances=appearances),video_family="seedance-2.0")
        native_av.refresh_jobs(run)
        self.assertEqual([c["asset_ids"] for c in ep["clips"]],[["doctor"],["white"]])
        self.assertEqual(ep["jobs"][0]["asset_ids"],["doctor","white"])

        # An old prepared segment can keep its boundaries and replace a misbound look in its original slot.
        ep["id"]="episode"
        run["board"]={"images":{a["candidate"]:a for a in assets}}
        second.update(asset_ids=["blue"],look_spans=[dict(start=24,asset_ids=["blue"])])
        job=dict(start=0,frames=48,duration=4,shots=[0,1],asset_ids=["doctor","blue"])
        self.assertEqual(native_av.job_assets(run,ep,job),["doctor","white"])
        self.assertEqual(native_av.job_shot_assets(run,ep,job,1),["white"])
        slot=native_av.prompt_slot(run["video_family"],job)
        ep["shot_reference_edits"]={slot:{"1":["blue"]}}
        self.assertEqual(native_av.job_shot_assets(run,ep,job,1),["blue"])

    def test_manual_shot_assets_control_provider_order_and_preserve_prior_takes(self):
        pid,rid,eid,wrong,doctor,scene,correct,take=[str(uuid4()) for _ in range(8)]
        images={key:dict(id=key,version=str(uuid4()),episode=eid,name=name,kind=kind,status="approved")
                for key,name,kind in ((wrong,"白色造型","characters"),(doctor,"医生","characters"),
                                      (scene,"医院","settings"),(correct,"蓝色造型","characters"))}
        reading=dict(opening="站在门前",change="转向室内",closing="停在门口",camera="中景",story="走到病房门前")
        job=dict(start=0,frames=48,duration=4,shots=[0,1],asset_ids=[wrong,doctor],done=True,prompt="预览")
        slot=native_av.prompt_slot("seedance-2.0",job)
        old_take=dict(id=take,prompt="历史提示词")
        ep=dict(id=eid,position=1,stage="prepared",audio=False,frames=48,
                clips=[dict(start=i*24,frames=24,source_reading=reading,asset_ids=[key])
                       for i,key in enumerate((wrong,doctor))],jobs=[job],
                segment_versions={slot:dict(items=[old_take],selected=take,last_number=1)},
                prompt_edits={slot:"镜头 1（0–2 秒）：本镜使用@图片1 白色造型。缓慢推进。\n保持 @图片2 到画面右侧。"})
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="storyboard_review",country="CN",locale="zh-Hans",
                 video_family="seedance-2.0",art_direction={},storyboard_format=3,video_confirmed=False,
                 board=dict(revision=5,shared=True,released=True,images=images),
                 agent=dict(phase="production",vision=True,brief="",events=[],staging=[],assets=[]),episodes=[ep])
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            with TestClient(create_app(),base_url="http://localhost") as client:
                project="/api/projects/"+pid
                client.post("/api/projects",json=dict(id=pid,title="逐镜引用测试")).raise_for_status()
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn, conn:
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"bindings",run["state"],json.dumps(run)))
                url=f"{project}/productions/{rid}/episodes/{eid}/jobs/0/references"
                request=dict(revision=5,shot=1,asset_ids=[scene,correct,correct])
                self.assertEqual(client.post(url,json=dict(request,asset_ids=[str(uuid4())])).status_code,409)
                current=client.post(url,json=request).raise_for_status().json()
                first=current["episodes"][0]["jobs"][0]
                self.assertEqual(first["asset_ids"],[scene,correct,doctor])
                self.assertEqual([ref["asset_ids"] for ref in first["reference_images"]],[[scene],[correct],[doctor]])
                self.assertEqual([s["asset_ids"] for s in first["source_shots"]],[[scene,correct],[doctor]])
                self.assertIn("保持 @图片3 到画面右侧",first["prompt"])
                self.assertNotIn("白色造型",first["prompt"])
                self.assertEqual(first["versions"]["items"],[old_take])
                self.assertEqual(client.post(url,json=request).status_code,409)
                restored=client.post(url,json=dict(revision=current["board"]["revision"],shot=1,asset_ids=None)).raise_for_status().json()
                self.assertEqual(restored["episodes"][0]["jobs"][0]["asset_ids"],[wrong,doctor])
                prompt_url=url.removesuffix("/references")+"/prompt"
                draft=client.get(prompt_url).raise_for_status().json()
                self.assertNotIn("定稿参考：",draft["prompt"])
                self.assertIn("缓慢推进",draft["prompt"])
                self.assertEqual([ref["asset_ids"] for ref in draft["references"]["reference_images"]],[[wrong],[doctor]])
                late=dict(shot=2,asset_id=correct)
                early=dict(shot=1,asset_id=scene)
                revision=draft["revision"]
                preview=lambda **fields: client.post(prompt_url+"/mention",json=dict(revision=revision,**fields))
                first=preview(addition=late,before="镜头 2：使用",after="保持 @图片2 在右侧。",
                              reference_layout=draft["references"]["layout"]).raise_for_status().json()
                self.assertEqual(first["token"],"@蓝色造型")
                self.assertEqual(first["references"]["reference_images"][2]["asset_ids"],[correct])
                second=preview(mentions=[late],addition=early,before="镜头 1：经过",
                               reference_layout=first["references"]["layout"],
                               after="。\n"+first["before"]+first["token"]+first["after"]).raise_for_status().json()
                self.assertEqual(second["token"],"@医院")
                self.assertIn("@蓝色造型",second["after"])
                self.assertIn("保持 @图片3 在右侧",second["after"])
                self.assertEqual([(ref["label"],ref["asset_ids"]) for ref in second["references"]["reference_images"]],
                                 [("@图片1",[wrong]),("@图片2",[scene]),("@图片3",[doctor]),("@图片4",[correct])])
                self.assertEqual(second["references"]["shot_assets"],{"1":[wrong,scene],"2":[doctor,correct]})
                self.assertEqual(preview(addition=dict(shot=7,asset_id=scene),before="",after="").status_code,409)
                self.assertEqual(preview(mentions=[late],addition=early,before="",after="",
                                         reference_layout=draft["references"]["layout"]).status_code,409)
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn:
                    untouched=Production.read(conn,rid,pid)
                self.assertFalse(untouched["episodes"][0].get("shot_reference_edits"))
                self.assertEqual(untouched["board"]["revision"],revision)
                request=dict(revision=revision,prompt=second["before"]+second["token"]+second["after"],
                             mentions=[late,early],editable_body=True,reference_layout=second["references"]["layout"])
                self.assertEqual(client.post(prompt_url,json=dict(request,reference_layout=draft["references"]["layout"])).status_code,409)
                committed=client.post(prompt_url,json=request).raise_for_status().json()
                final=committed["episodes"][0]["jobs"][0]
                self.assertEqual([s["asset_ids"] for s in final["source_shots"]],[[wrong,scene],[doctor,correct]])
                self.assertEqual(final["reference_images"],second["references"]["reference_images"])
                self.assertIn("镜头 1：经过@图片2",final["prompt"])
                self.assertIn("镜头 2：使用@图片4",final["prompt"])
                self.assertNotIn("蓝色造型",final["prompt"])
                reopened=client.get(prompt_url).raise_for_status().json()
                self.assertIn("镜头 2：使用@蓝色造型",reopened["prompt"])
                self.assertEqual(final["versions"]["items"],[old_take])
                self.assertEqual(client.post(prompt_url,json=request).status_code,409)
                self.assertIn("本镜参考 @白色造型",reopened["prompt"])
                preview_url=prompt_url+"/preview"
                untouched=client.post(preview_url,json=dict(revision=reopened["revision"],
                                                            prompt=reopened["prompt"])).raise_for_status().json()
                self.assertEqual(untouched["reference_images"],final["reference_images"])
                edited=reopened["prompt"].replace("本镜参考 @白色造型。","")
                edited="通用说明 @白色造型\n"+edited
                prepared=client.post(preview_url,json=dict(revision=reopened["revision"],prompt=edited)).raise_for_status().json()
                self.assertEqual(prepared["shot_assets"],{"1":[scene],"2":[doctor,correct]})
                self.assertEqual([ref["asset_ids"] for ref in prepared["reference_images"]],[[scene],[doctor],[correct]])
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn:
                    self.assertEqual(Production.read(conn,rid,pid)["board"]["revision"],reopened["revision"])
                saved=client.post(prompt_url,json=dict(revision=reopened["revision"],prompt=edited,editable_body=True,
                    sync_shot_references=True,reference_layout=prepared["layout"])).raise_for_status().json()
                current=saved["episodes"][0]["jobs"][0]
                self.assertEqual(current["reference_images"],prepared["reference_images"])
                self.assertEqual([s["asset_ids"] for s in current["source_shots"]],[[scene],[doctor,correct]])
                self.assertEqual([s["source_asset_ids"] for s in current["source_shots"]],[[wrong],[doctor]])
                self.assertNotIn("白色造型",current["prompt"])
                self.assertEqual(current["versions"]["items"],[old_take])

    def test_restarting_a_released_stage_requires_confirmation_and_clears_dependents(self):
        pid,rid,eid,other,asset,version=[str(uuid4()) for _ in range(6)]
        scan=dict(assets=[],processed=1)
        def episode(ident,position):
            return dict(id=ident,position=position,filename="source.mp4",stage="completed",audio=True,frames=24,
                        clips=[dict(start=0,frames=24,source_reading=dict(opening="站着",change="转身",
                                    closing="坐下",camera="中景"),done=True)],
                        scan_complete=True,scan_inventory=scan,scanned_shots=1,
                        jobs=[dict(start=0,frames=24,duration=4,shots=[0],asset_ids=[],done=True)],
                        source_lines=[dict(text="Original")],
                        lines=[dict(text="翻译",start=0,end=1,speaker="旁白",speech_fit={"fits":True})],
                        generation=str(uuid4()),prompt_edits={"old":"此前修改"},segment_versions={"old":{"items":[]}})
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="completed",country="CN",locale="zh-Hans",
                 video_family="seedance-2.0",art_direction={},storyboard_format=3,video_confirmed=True,
                 board=dict(revision=7,shared=True,released=True,images={
                     asset:dict(id=asset,version=version,kind="props",name="手机",episode=eid,index=0,
                                refs=[],status="approved")}),
                 agent=dict(phase="completed",vision=True,brief="简报",events=[],assets=[],
                            inventory_strategy="independent",inventory_complete=True),
                 episodes=[episode(eid,1),episode(other,2)])
        with (TemporaryDirectory() as tmp,
              patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}),
              patch.object(Production,"launch") as launch):
            with TestClient(create_app(),base_url="http://localhost") as client:
                project="/api/projects/"+pid
                client.post("/api/projects",json=dict(id=pid,title="返工确认测试")).raise_for_status()
                path=f"{project}/productions/{rid}"
                db=Path(tmp)/"projects.sqlite3"
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"restart",run["state"],json.dumps(run)))
                requests=(
                    ("agent",dict(action="restart_inventory",episode_ids=[eid])),
                    ("design",dict(action="redraw_selected",image_ids=[asset])),
                    ("agent",dict(action="restart_storyboard")),
                )
                for route,params in requests:
                    with self.subTest(action=params["action"]):
                        with closing(sqlite3.connect(db)) as conn, conn:
                            Production.write(conn,run)
                        request=dict(params,revision=7)
                        self.assertEqual(client.post(f"{path}/{route}",json=request).status_code,409)
                        self.assertEqual(client.post(f"{path}/{route}",json=dict(request,revision=6,reset_downstream=True)).status_code,409)
                        with closing(sqlite3.connect(db)) as conn:
                            self.assertEqual(Production.read(conn,rid,pid),run)
                        if route=="design":
                            request_wrong=dict(request,image_ids=[str(uuid4())],reset_downstream=True)
                            self.assertEqual(client.post(f"{path}/{route}",json=request_wrong).status_code,409)
                            with closing(sqlite3.connect(db)) as conn:
                                self.assertEqual(Production.read(conn,rid,pid),run)
                        client.post(f"{path}/{route}",json=dict(request,reset_downstream=True)).raise_for_status()
                        with closing(sqlite3.connect(db)) as conn:
                            updated=Production.read(conn,rid,pid)
                        self.assertEqual(updated["state"],"queued")
                        for ep in updated["episodes"]:
                            self.assertEqual(ep["stage"],"prepared")
                            self.assertEqual(ep["clips"],[dict(start=0,frames=24)] if params["action"]!="restart_storyboard"
                                             else [dict(start=0,frames=24,asset_ids=[],look_spans=[dict(start=0,asset_ids=[])])])
                            self.assertNotIn("segment_versions",ep)
                            self.assertNotIn("prompt_edits",ep)
                        if params["action"]=="restart_inventory":
                            self.assertFalse(updated["board"]["images"])
                            self.assertNotIn("scan_inventory",updated["episodes"][0])
                            self.assertEqual(updated["episodes"][1]["scan_inventory"],scan)
                            self.assertNotIn("lines",updated["episodes"][0])
                        else:
                            self.assertEqual(updated["board"]["images"][asset]["version"]==version,route!="design")
                            self.assertEqual(updated["episodes"][0]["lines"][0]["text"],"翻译")
                            self.assertNotIn("speech_fit",updated["episodes"][0]["lines"][0])
                        if route=="design":
                            self.assertEqual(updated["redraw_batch_ids"],[asset])
                            self.assertFalse(updated["board"]["released"])
                self.assertEqual(launch.call_count,3)
                with closing(sqlite3.connect(db)) as conn, conn:
                    Production.write(conn,run)
                response=client.post(f"{path}/design",json=dict(action="redraw",image_id=asset,
                                     image_version=version,revision=7))
                response.raise_for_status()
                with closing(sqlite3.connect(db)) as conn:
                    redrawing=Production.read(conn,rid,pid)
                self.assertTrue(redrawing["board"]["released"])
                self.assertEqual(redrawing["episodes"],run["episodes"])
                candidate=redrawing["image_redraw"]["item"]
                candidate["status"]="ready"
                storyboard.finish_redraw(redrawing)
                self.assertEqual(redrawing["state"],"completed")
                self.assertEqual(redrawing["episodes"],run["episodes"])
                approved=redrawing["board"]["images"][asset]
                self.assertEqual((approved["version"],approved["status"],approved["previous_version"]),
                                 (version,"approved",candidate["version"]))
                with closing(sqlite3.connect(db)) as conn, conn:
                    Production.write(conn,redrawing)
                response=client.post(f"{path}/agent",json=dict(action="read_source_shots",
                                     revision=redrawing["board"]["revision"]))
                response.raise_for_status()
                with closing(sqlite3.connect(db)) as conn:
                    reading=Production.read(conn,rid,pid)
                self.assertEqual(reading["episodes"],run["episodes"])
                self.assertEqual(reading["state"],"queued")

    def test_switch_asset_version_restores_matching_photo_without_restarting_video(self):
        pid,rid,eid,actor,photo,old_cast,new_cast,old_photo,new_photo=[str(uuid4()) for _ in range(9)]
        actor_item=dict(id=actor,kind="characters",name="许宁",status="approved",refs=[],version=new_cast,
                        provider_asset="asset://new-cast",casting_profile=dict(version=new_cast,grooming="short"),
                        asset_versions=[dict(version=old_cast,refs=[],provider_asset="asset://old-cast",
                                             casting_profile=dict(version=old_cast,grooming="long"))])
        people=[dict(role_id=actor,direction="Looking at the camera",life_stage="儿童")]
        photo_item=dict(id=photo,kind="props",name="童年照片",status="approved",version=new_photo,refs=[actor],
                        reference_versions={actor:new_cast},photo_people=people,photo_composition="new print",
                        asset_versions=[dict(version=old_photo,refs=[actor],reference_versions={actor:old_cast},
                                             photo_people=people,photo_composition="old print")])
        episode=dict(id=eid,position=1,filename="source.mp4",stage="completed",audio=False,
                     clips=[],jobs=[],generation=str(uuid4()),segment_versions={"kept":{"items":[]}})
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="completed",country="US",locale="en-US",
                 video_family="seedance-2.0",art_direction={},episodes=[episode],
                 board=dict(revision=7,shared=True,released=True,images={actor:actor_item,photo:photo_item}),
                 agent=dict(phase="completed",vision=True,events=[],assets=[]))
        with (TemporaryDirectory() as tmp,
              patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}),
              patch.object(Production,"launch") as launch,
              TestClient(create_app(),base_url="http://localhost") as client):
            client.post("/api/projects",json=dict(id=pid,title="资产版本测试")).raise_for_status()
            db=Path(tmp)/"projects.sqlite3"
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"versions",run["state"],json.dumps(run)))
            folder=Path(tmp)/"productions"/rid
            folder.mkdir(parents=True)
            for version in (old_cast,new_cast,old_photo,new_photo):
                (folder/f"image-result-{version}.bin").write_bytes(b"\xff\xd8\xff"+version.encode())
            base=f"/api/projects/{pid}/productions/{rid}"
            def switch(key,version,revision):
                return client.post(base+"/design",json=dict(action="activate_version",image_id=key,
                                                            image_version=version,revision=revision))

            self.assertEqual(client.get(base+"/images/"+old_photo).status_code,200)
            self.assertEqual(switch(photo,old_photo,7).status_code,409)
            self.assertEqual(switch(actor,old_cast,6).status_code,409)
            picked=switch(actor,old_cast,7).raise_for_status().json()
            assets=picked["board"]["images"]
            self.assertNotIn("provider_asset",assets[actor])
            self.assertEqual(assets[actor]["casting_profile"]["grooming"],"long")
            self.assertEqual(assets[actor]["status"],"approved")
            self.assertEqual(assets[photo]["status"],"pending")
            self.assertEqual({v["version"] for v in assets[photo]["alternative_versions"]},{new_photo,old_photo})
            self.assertEqual(switch(photo,new_photo,8).status_code,409)
            picked=switch(photo,old_photo,8).raise_for_status().json()
            self.assertEqual(picked["board"]["images"][photo]["photo_composition"],"old print")
            self.assertEqual(picked["board"]["images"][photo]["status"],"approved")
            picked=switch(actor,new_cast,9).raise_for_status().json()
            self.assertNotIn("provider_asset",picked["board"]["images"][actor])
            switch(photo,new_photo,10).raise_for_status()
            deleted=client.post(base+"/design",json=dict(action="delete_version",image_id=photo,
                                                        image_version=old_photo,revision=11)).raise_for_status().json()
            self.assertEqual([v["version"] for v in deleted["board"]["images"][photo]["version_history"]],[new_photo])
            self.assertEqual(client.get(base+"/images/"+old_photo).status_code,200)
            self.assertEqual(switch(photo,old_photo,12).status_code,409)
            with closing(sqlite3.connect(db)) as conn:
                updated=Production.read(conn,rid,pid)
            self.assertNotIn("provider_asset",updated["board"]["images"][actor])
            self.assertEqual(updated["episodes"],[episode])
            self.assertEqual(updated["state"],"completed")
            launch.assert_not_called()

    def test_asset_edit_uses_selected_image_and_a_local_edit_prompt(self):
        eid, asset, old_version = [str(uuid4()) for _ in range(3)]
        actor = dict(id=asset, kind="characters", name="医生", note="角色描述", episode=eid, index=0,
                     version=old_version, refs=[], status="approved", design_format=storyboard.CHARACTER_TURNAROUND)
        run = dict(state="design", episodes=[dict(id=eid, clips=[{}])], agent={},
                   board=dict(revision=0, images={asset:actor}, released=False))
        args = dict(action="redraw", redraw_mode="edit", image_id=asset, image_version=old_version, revision=0)
        manager = SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services = TestServices()
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / f"design-{old_version}.jpg"
            services.image(None,None,"", (96,64),source)
            with self.assertRaisesRegex(HTTPException, "请填写图片修改要求"):
                storyboard.edit(run, storyboard.DesignEdit(**args), folder=folder)
            with self.assertRaisesRegex(HTTPException, "这张图已更新"):
                storyboard.edit(run, storyboard.DesignEdit(**{**args,"image_version":str(uuid4())},note="改衣领"), folder=folder)
            storyboard.edit(run, storyboard.DesignEdit(**args,note="仅将衣领改为深蓝色"), folder=folder)
            candidate = run["image_redraw"]["item"]
            self.assertEqual(storyboard.redraw_status(run)["mode"],"edit")
            self.assertEqual(run["board"]["images"][asset]["version"],old_version)
            with patch.object(services,"image",wraps=services.image) as image:
                storyboard.generate(manager,run,folder,services,candidate)
            original, secondary, prompt, size, _ = image.call_args.args
            self.assertEqual((original,secondary,size),(source,None,(96,64)))
            self.assertIn("Apply only the changes specified below.",prompt)
            self.assertIn("仅将衣领改为深蓝色",prompt)
            self.assertNotIn("Cast a new fictional performer",prompt)
            storyboard.finish_redraw(run)
            self.assertEqual(candidate["status"],"ready")
            self.assertEqual(actor["version"],old_version)
            self.assertEqual(actor["status"],"approved")
            self.assertEqual(candidate["edited_from_version"],old_version)
            self.assertEqual(candidate["design_format"],storyboard.CHARACTER_TURNAROUND)
            self.assertTrue(source.is_file())
            self.assertNotIn("edit_source_version",candidate)
            storyboard.edit(run, storyboard.DesignEdit(action="redraw",image_id=asset,revision=run["board"]["revision"]))
            self.assertNotIn("edit_source_version",run["image_redraw"]["item"])

    def test_asset_history_keeps_candidates_and_can_delete_or_edit_an_older_version(self):
        eid,asset,first=[str(uuid4()) for _ in range(3)]
        room=dict(id=asset,kind="settings",name="书房",note="门朝向走廊",episode=eid,index=0,version=first,refs=[],status="pending")
        run=dict(country="US",locale="en-US",art_direction={},state="design",
                 episodes=[dict(id=eid,width=720,height=1280,clips=[{}])],
                 board=dict(revision=0,images={asset:room},released=False))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services=TestServices()
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            def choose(action, **values):
                storyboard.edit(run,storyboard.DesignEdit(action=action,image_id=asset,
                    revision=run["board"]["revision"],**values),folder=folder)

            def redraw(**values):
                choose("redraw",**values)
                candidate=run["image_redraw"]["item"]
                storyboard.generate(manager,run,folder,services,candidate)
                storyboard.finish_redraw(run)
                return candidate["version"]

            storyboard.generate(manager,run,folder,services,room)
            choose("approve")
            second,third,fourth,fifth=[redraw() for _ in range(4)]
            self.assertEqual((room["version"],room["status"]),(first,"approved"))
            self.assertEqual([v["version"] for v in storyboard.retained_versions(room)],[fifth,fourth,third,second,first])
            with patch.object(services,"image",wraps=services.image) as image:
                sixth=redraw(redraw_mode="edit",image_version=second,note="只修改台灯颜色")
            self.assertEqual(image.call_args.args[0],storyboard.image_file(folder,{"version":second}))
            self.assertEqual(room["version"],first)

            with self.assertRaisesRegex(HTTPException,"请先切换核准版"):
                choose("delete_version",image_version=first)
            choose("delete_version",image_version=second)
            self.assertTrue(storyboard.image_file(folder,{"version":second}).is_file())
            with self.assertRaisesRegex(HTTPException,"备选版已更新"):
                choose("activate_version",image_version=second)

            choose("activate_version",image_version=third)
            versions=storyboard.public(run["board"])["images"][asset]["version_history"]
            self.assertEqual([v["version"] for v in versions],[sixth,fifth,fourth,third,first])
            self.assertEqual([v["number"] for v in versions],[6,5,4,3,1])
            self.assertEqual(versions[0]["source_number"],2)
            self.assertEqual(versions[0]["generation_mode"],"edit")
            self.assertEqual((room["version"],room["status"],room["previous_version"]),(third,"approved",sixth))
            self.assertEqual(room["design_format"],storyboard.LOCALIZED_LOCATION)
            self.assertEqual(services.image_count,6)

    def test_cut_dialogue_uses_one_window_and_split_shot_keeps_action_order(self):
        from video_studio.source_shots import timeline
        jobs=[dict(start=0,frames=60,duration=4,shots=[0]),dict(start=60,frames=36,duration=4,shots=[0])]
        reading=dict(opening="站在入口",change="转向桌边",closing="停在桌边",camera="中景",story="来访")
        ep=dict(clips=[dict(start=0,frames=96,source_reading=reading)],jobs=jobs,
                lines=[dict(start=2,end=3.5,text="请坐",speaker="医生")])
        first,second=native_av.dialogue_by_job(ep,include_source=True)
        self.assertFalse(first)
        self.assertEqual(second[0]["timing"],dict(at=0,finish_by=2.667,screen_seconds=1,characters_per_second=2,crosses_cut=True))
        left,right=(timeline(ep,j)[0] for j in jobs)
        self.assertIn("opening",left)
        self.assertNotIn("closing",left)
        self.assertNotIn("opening",right)
        self.assertIn("closing",right)
        self.assertEqual(right["source_seconds"],[2.5,4])
        self.assertEqual(right["segment_seconds"],[0,4])

    def test_native_minimum_duration_leaves_a_silent_tail_outside_the_cut(self):
        from video_studio.source_shots import timeline
        job=dict(start=24,frames=24,duration=4,shots=[0],real_time=True)
        cue=dict(start=1.2,end=1.8,text="你好")
        reading=dict(opening="入画",change="挥手",closing="落手",camera="中景",story="打招呼")
        self.assertEqual(native_av.speech_window(cue,job)["finish_by"],.8)
        self.assertEqual(timeline(dict(clips=[dict(start=24,frames=24,source_reading=reading)]),job)[0]["segment_seconds"],[0,1])

    def test_last_line_moves_earlier_within_its_shot_to_clear_the_cut(self):
        ep=dict(clips=[dict(start=0,frames=160),dict(start=160,frames=106)])
        job=dict(start=0,frames=266,duration=12,real_time=True)
        last=dict(text="嗨，宝贝，你顺利到家了吗？",start=8.197,end=11.077)
        timing=native_av.planned_dialogue(ep,job,[last])[0]
        self.assertGreaterEqual(timing["at"],6.667)
        self.assertLess(timing["at"],last["start"])
        self.assertEqual(timing["finish_by"],10.483)
        self.assertGreaterEqual(timing["screen_seconds"],2.821)
        last["speech_fit"]=dict(start=7,end=11,seconds=20,fits=False)
        self.assertEqual(native_av.planned_dialogue(ep,job,[last])[0],timing)
        previous=dict(text="你好",start=8,end=8.5)
        self.assertEqual(native_av.planned_dialogue(ep,job,[previous,last])[-1]["at"],last["start"])

    def test_qwen_transcription_protocol_and_timeline(self):
        host="https://maas.qianwenaiapi.com"
        endpoint=host+"/api/v1/services/aigc/multimodal-generation/generation"
        profile=MediaProfile(speech_base=host+"/compatible-mode/v1",speech_model="qwen-audio-3.1-asr-flash")
        self.assertEqual(profile.speech_endpoint(),endpoint)
        self.assertEqual(MediaProfile(speech_base=endpoint).speech_endpoint(),endpoint)
        self.assertEqual(MediaProfile().speech_endpoint(),"https://api.openai.com/v1/audio/transcriptions")
        svc=MediaServices(profile,{"speech":"test-key"})
        with TemporaryDirectory() as tmp,patch("video_studio.render_services.httpx.post") as post:
            audio=Path(tmp)/"audio.mp3"
            audio.write_bytes(b"test")
            rows=[dict(begin_time=200,end_time=1900,text="第一句"),dict(begin_time=2400,end_time=3700,text="第二句")]
            post.return_value=httpx.Response(200,json={"output":{"sentences":rows,"sentence":rows[-1],"text":"第一句第二句"}})
            self.assertEqual(svc.transcribe(audio),[dict(start=.2,end=1.9,text="第一句"),dict(start=2.4,end=3.7,text="第二句")])
            self.assertEqual(post.call_args.args,(endpoint,))
            payload=post.call_args.kwargs["json"]
            self.assertEqual(payload["input"]["messages"][0]["content"][0]["input_audio"]["data"],"data:audio/mpeg;base64,dGVzdA==")
            self.assertTrue(payload["parameters"]["speaker_diarization_enabled"])
            post.return_value=httpx.Response(200,json={"output":{"text":"第一句第二句","sentence":rows[-1]}})
            with self.assertRaisesRegex(ServiceFailure,"完整的句级时间戳"):
                svc.transcribe(audio)
            post.return_value=httpx.Response(404,json={"code":"ModelNotFound","request_id":"req-test"})
            with self.assertRaisesRegex(Rejected,"ModelNotFound.*req-test"):
                svc.transcribe(audio)

    def test_bulk_redraw_requeues_assets_once_and_waits_for_base_approval(self):
        from fastapi import HTTPException
        images = {key: dict(id=key, version=key, kind=kind, status="approved", parent=parent,
                            refs=[parent] if parent else [], image_task="old", provider_asset="old")
                  for key,kind,parent in [("actor","characters",None),("look","characters","actor"),
                                          ("room","settings",None),("letter","props",None),("photo","props",None)]}
        images["photo"]["refs"]=["actor"]
        board = dict(released=False, revision=2, images=images)
        run = dict(state="design", episodes=[], agent={"phase":"art"}, board=board)
        action = storyboard.DesignEdit(action="redraw_all", revision=2)
        storyboard.edit(run, action)
        self.assertEqual((run["state"],run["agent"]["phase"],board["revision"]),("queued","identities",3))
        for key,item in images.items():
            self.assertEqual(item["status"], "waiting_base" if key in {"look","photo"} else "pending")
            self.assertNotEqual(item["version"],key)
            self.assertEqual(item["previous_version"],key)
            self.assertNotIn("provider_asset",item)
            self.assertNotIn("image_task",item)
        with self.assertRaises(HTTPException):
            storyboard.edit(run,action)

    def test_selected_batch_processes_only_chosen_ready_dependencies(self):
        from unittest.mock import MagicMock
        from fastapi import HTTPException
        actor,look,room,prop,other=[str(uuid4()) for _ in range(5)]
        images={key:dict(id=key,kind=kind,parent=parent,status=status,version=key,refs=[parent] if parent else [])
                for key,kind,parent,status in [(actor,"characters",None,"ready"),(look,"characters",actor,"waiting_base"),
                    (room,"settings",None,"ready"),(prop,"props",None,"pending"),(other,"props",None,"approved")]}
        run=dict(id="run",pipeline="native_av",video_family="seedance-2.0",episodes=[],state="design",
                 board=dict(released=False,revision=1,images=images),agent={"phase":"identities"})
        def select(ids,parents=()):
            storyboard.edit(run,storyboard.DesignEdit(action="redraw_selected",revision=run["board"]["revision"],
                            image_ids=ids,approve_parents=parents))
        with self.assertRaises(HTTPException):
            select([look])
        select([actor,look,room])
        self.assertEqual(set(run["redraw_batch_ids"]),{actor,room})
        self.assertEqual(run["redraw_waiting_ids"],[look])
        self.assertEqual(images[look]["status"],"waiting_base")
        self.assertEqual((images[other]["version"],images[prop]["version"]),(other,prop))
        manager=MagicMock()
        manager.profile.return_value=MediaProfile(seedream_model="image-test")
        manager.video_profile_for.return_value=manager.profile.return_value
        manager.keys.return_value={"ark":"test"}
        manager.settings.return_value.public_llm.return_value=None
        def finish(_manager,_run,_folder,_svc,item):
            item["status"]="ready"
        with patch.object(storyboard,"generate",side_effect=finish) as generate:
            Production.execute(manager,run,Path("."))
            self.assertEqual({call.args[-1]["id"] for call in generate.call_args_list},{actor,room})
        self.assertEqual(run["state"],"design")
        self.assertEqual(images[prop]["status"],"pending")
        select([look],[actor])
        self.assertEqual(images[actor]["status"],"approved")
        self.assertEqual(run["redraw_batch_ids"],[look])
        self.assertFalse(run.get("redraw_waiting_ids"))
        self.assertEqual(images[look]["status"],"pending")

    def test_recast_preserves_story_without_copying_source_hairstyles(self):
        run=dict(country="CN",locale="zh-Hans",art_direction={},agent={"assets":[]},
                 episodes=[dict(id="episode",width=720,height=1280,clips=[{}])],board=dict(revision=0,images={}))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services=TestServices()
        with TemporaryDirectory() as tmp, patch.object(services,"image",wraps=services.image) as request:
            for key in ("parent","first","second"):
                item=dict(id=key,candidate=key,kind="characters",name=key,note="角色",refs=[],
                          version=str(uuid4()),episode="episode",index=0)
                run["board"]["images"][key]=item
                if key=="parent":
                    run["agent"]["assets"]=[dict(candidate=key,reason="在医院探视女儿"),dict(
                        candidate="look",parent=key,name="白色正装",direction="棕色盘发")]
                storyboard.generate(manager,run,Path(tmp),services,item)
                source,_,prompt,_,_=request.call_args.args
                self.assertIsNone(source)
                self.assertIsNone(request.call_args.args[1])
                self.assertNotIn("casting_profile",item)
                if key=="parent":
                    self.assertIn("在医院探视女儿",prompt)
                    self.assertNotIn("盘发",prompt)
                    self.assertNotIn("棕色",prompt)
                else:
                    self.assertNotIn("在医院探视女儿",prompt)

    def test_old_keep_face_job_cannot_reuse_its_cached_result(self):
        run=dict(episodes=[dict(id="ep",clips=[{}])],board=dict(revision=1))
        item=dict(kind="characters",version="cached",episode="ep",index=0,status="pending",identity_reference="old")
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/"image-result-cached.bin").write_bytes(b"saved")
            with self.assertRaisesRegex(ServiceFailure,"上一版脸部参考"):
                storyboard.generate(None,run,folder,None,item)
        self.assertEqual(item["status"],"pending")

    def test_character_requests_project_source_text_and_lock_only_the_localized_face(self):
        run=dict(country="JP",locale="ja",art_direction={},agent={"assets":[]},
                 episodes=[dict(id="ep",width=720,height=1280,clips=[{}])],board=dict(revision=0,images={}))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services=TestServices()
        actor=dict(id="actor",candidate="actor",kind="characters",name="鹰钩鼻医生",note="35岁，杏眼，干练",
                   refs=[],version="base",episode="ep",index=0)
        look=dict(id="look",candidate="look",kind="characters",name="薄唇护士服",note="高颧骨，藏青色西装，低马尾，auburn pigtails",
                  parent="actor",refs=["actor"],version="outfit",episode="ep",index=0)
        other_look=dict(look,id="other_look",name="深红西装",note="深红色西装",version="other-outfit")
        run["board"]["images"].update(actor=actor,look=look,other_look=other_look)
        run["agent"]["assets"]=[dict(candidate="actor",reason="方下巴，在医院探望母亲",direction="照原演员的脸",
                                     appearance=dict(build="敦实",presence="质朴自然",life_stage="中年")),
                               dict(candidate="look",parent="actor",name=look["name"],direction=look["note"])]
        with TemporaryDirectory() as tmp, patch.object(services,"image",wraps=services.image) as request:
            folder=Path(tmp)
            look["localized_design"]=dict(version=look["version"],design="浅灰羊毛西装",continuity="")
            other_look["localized_design"]=dict(version=other_look["version"],design="白色短夹克",continuity="")
            for item in (actor,look,other_look):
                storyboard.generate(manager,run,folder,services,item)
                source,reference,prompt,_,_=request.call_args.args
                self.assertIsNone(source)
                for original in ("鹰钩鼻","杏眼","高颧骨","方下巴","照原演员的脸","薄唇","低马尾","auburn","pigtails"):
                    self.assertNotIn(original,prompt)
                if item is actor:
                    self.assertNotIn("藏青色西装",prompt)
                    self.assertIn("locally produced drama in Japan (JP)",prompt)
                    self.assertIn("Source body build: 敦实",prompt)
                    self.assertIn("Source screen presence: 质朴自然",prompt)
                    self.assertIn("Apparent life stage in the source: 中年",prompt)
                    self.assertIsNone(reference)
                    for cue in ("35岁","医生","在医院探望母亲","干练"):
                        self.assertIn(cue,prompt)
                    actor["status"]="approved"
                else:
                    self.assertNotIn("藏青",prompt)
                    self.assertNotIn("深红",prompt)
                    self.assertIn(item["localized_design"]["design"],prompt)
                    self.assertIn("Use precisely the same face",prompt)
                    self.assertEqual(reference,storyboard.image_file(folder,actor))

    def test_recast_distinguishes_the_named_subject_from_people_in_scene_evidence(self):
        from video_studio.casting_context import casting_sex
        run=dict(country="CN",locale="zh-Hans",art_direction={},agent={"assets":[]},
                 episodes=[dict(id="ep",width=720,height=1280,clips=[{}])],board=dict(revision=0,images={}))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services=TestServices()
        with TemporaryDirectory() as tmp, patch.object(services,"image",wraps=services.image) as request:
            for name,reason,hair,sex,other in (
                ("富家男Lucas","开车拦截女学生","深卷发","male","女学生"),
                ("蓝领结女学生","被富家男骚扰","浅金发双马尾","female","富家男"),
                ("保镖","向女主汇报","短发","","女主"),
            ):
                key=str(uuid4())
                actor=dict(id=key,version=key,candidate=key,kind="characters",refs=[],episode="ep",index=0,
                           name=name,note="Design the stable facial identity for "+name)
                run["agent"]["assets"]=[dict(candidate=key,reason=reason),
                                        dict(candidate="look",parent=key,name="校服",direction=hair)]
                run["board"]["images"][key]=actor
                storyboard.generate(manager,run,Path(tmp),services,actor)
                source,ref,prompt,_,_=request.call_args.args
                self.assertIsNone(source)
                self.assertIsNone(ref)
                self.assertNotIn(other,prompt)
                self.assertNotIn(hair,prompt)
                if sex:
                    self.assertIn("character being cast is "+sex,prompt)
                else:
                    self.assertNotIn("character being cast is",prompt)
        self.assertEqual(casting_sex("女主的司机"),"")
        self.assertEqual(casting_sex("女主的父亲"),"male")

    def test_recast_and_wardrobe_use_gender_from_saved_inventory_without_source_images(self):
        actor=dict(candidate="actor",name="家族掌权老人",episode="ep",sample=72,reference_kind="frame",
                   direction="年长家族掌权人，企业管理者，家庭权威长辈，鹰钩鼻",
                   appearance=dict(life_stage="年长",build="匀称",presence="硬朗威严",gender="male"))
        base=dict(id="actor",candidate="actor",kind="characters",name=actor["name"],note="",
                  version="base",episode="ep",index=0,refs=[])
        look=dict(base,id="look",candidate="look",name="正装",version="look",parent="actor",refs=["actor"])
        run=dict(country="US",locale="en-US",art_direction={},agent={"assets":[actor]},
                 episodes=[dict(id="ep",width=720,height=1280,clips=[{}])],
                 board=dict(revision=0,images={"actor":base,"look":look}))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services=TestServices()
        with TemporaryDirectory() as tmp, patch.object(services,"image",wraps=services.image) as request:
            folder=Path(tmp)
            storyboard.generate(manager,run,folder,services,base)
            shot,reference,prompt,_,_=request.call_args.args
            self.assertIsNone(shot)
            self.assertIsNone(reference)
            self.assertIn("Cast a male performer in the portrait and all three full-body views.",prompt)
            self.assertIn("Cast a new fictional performer",prompt)
            self.assertIn("locally produced drama in United States (US)",prompt)
            for role_cue in ("家族掌权人","企业管理者","家庭权威长辈"):
                self.assertIn(role_cue,prompt)
            self.assertNotIn("鹰钩鼻",prompt)
            base["status"]="approved"
            storyboard.generate(manager,run,folder,services,look)
            shot,reference,prompt,_,_=request.call_args.args
            self.assertIsNone(shot)
            self.assertEqual(reference,storyboard.image_file(folder,base))
            self.assertIn("Cast a male performer in the portrait and all three full-body views.",prompt)

    def test_photo_prop_uses_localized_role_and_never_sends_source_portrait_to_image_provider(self):
        from video_studio.photo_props import PhotoReading

        eid="episode"
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send(),save=lambda _:None,
                                model_config=lambda:object())
        services=TestServices()
        other=dict(candidate="different-person",kind="characters",name="另一名研究员",episode=eid)
        board=dict(revision=1,images={other["candidate"]:dict(kind="characters",name=other["name"],status="approved")})
        run=dict(id=str(uuid4()),country="US",locale="en-US",art_direction={},board=board,
                 episodes=[dict(id=eid,position=2,width=720,height=1280,clips=[dict(start=0,frames=24)])],
                 agent=dict(assets=[other],appearances=[]))
        reading=PhotoReading(composition="A dated print shows a woman in a laboratory.",
                             evidence_index=1,print_box=[0.1,0.1,0.8,0.8],
                             people=[dict(role_id=other["candidate"],source_name="某位研究员",role="研究员",
                             pose_and_wardrobe="Seated in a lab coat.",appearance=dict(gender="female",life_stage="中年"))])
        with TemporaryDirectory() as tmp, patch.object(services,"image",wraps=services.image) as request, \
                patch("video_studio.director.ask",return_value=reading) as ask:
            folder=Path(tmp)
            source=folder/"inventory"/"episode-12.jpg"
            source.parent.mkdir()
            source.touch()
            for n in (1,2):
                item=dict(id=f"photo-{n}",kind="props",episode=eid,index=0,sample=12,status="pending",
                          name=f"实验室照片 {n}",note="",refs=[],version=f"photo-{n}")
                board["images"][item["id"]]=item
                storyboard.generate(manager,run,folder,services,item)
                role,=[role for role in run["agent"]["assets"] if role.get("photo_only")]
                self.assertTrue(role["photo_only"])
                self.assertEqual(item["crop"],[0.1,0.1,0.8,0.8])
                self.assertEqual(item["refs"],[role["candidate"]])
                localized=board["images"][role["candidate"]]
                if n==1:
                    self.assertEqual(item["status"],"waiting_base")
                    request.assert_not_called()
                    storyboard.generate(manager,run,folder,services,localized)
                    storyboard.generate(manager,run,folder,services,item)
                    self.assertEqual(item["status"],"waiting_base")
                    request.assert_called_once()
                    localized["status"]="approved"
                    storyboard.generate(manager,run,folder,services,item)
                shot,sheet,prompt,_,_=request.call_args.args
                self.assertIsNone(shot)
                self.assertEqual(sheet,storyboard.image_file(folder,localized))
                self.assertIn("Pictured person 1 uses performer sheet 1",prompt)
                self.assertIn("A dated print shows a woman in a laboratory.",prompt)
                self.assertIn(storyboard.STANDALONE_PROP,prompt)
                self.assertTrue(prompt.endswith("Confine the specified pictured people to the physical image area of the prop."))
                self.assertEqual(request.call_count,n+1)
            self.assertEqual(ask.call_count,2)
            self.assertEqual(ask.call_args_list[0].args[3],[("照片道具原片证据 1",source)])
            self.assertEqual(request.call_args_list[0].args[:2],(None,None))
            self.assertIn("The character being cast is female",request.call_args_list[0].args[2])

    def test_childhood_photo_waits_for_two_roles_and_uses_localized_identity_at_the_pictured_age(self):
        from video_studio.photo_props import PhotoReading

        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send(),save=lambda _:None)
        services=TestServices()
        photo=dict(id="photo",kind="props",name="童年合影",note="",episode="ep",index=0,refs=[],version="print",status="pending")
        first=dict(id="first",kind="characters",name="女主许宁",status="approved",version="first-cast")
        second=dict(id="second",kind="characters",name="养母",status="ready",version="second-cast")
        images={i["id"]:i for i in (photo,first,second)}
        assets=[dict(candidate=i["id"],kind=i["kind"],name=i["name"]) for i in (first,second)]
        run=dict(id=str(uuid4()),state="design",country="US",locale="en-US",art_direction={},agent=dict(assets=assets),
                 episodes=[dict(id="ep",width=720,height=1280,clips=[{}])],board=dict(revision=0,images=images,released=False))
        reading=PhotoReading(composition="Two people outside their home.",evidence_index=1,print_box=[0.1,0.1,0.8,0.8],
            people=[dict(role_id="first",source_name="宁宁",match_basis="story",role="女主小时候",
                         pose_and_wardrobe="Standing near the doorway.",appearance={"life_stage":"儿童"}),
                    dict(role_id="second",role="养母",appearance={"life_stage":"青年"})])
        with TemporaryDirectory() as tmp, patch("video_studio.photo_props.read",return_value=(reading,("ep",0,12))), \
                patch.object(services,"image",wraps=services.image) as request:
            folder=Path(tmp)
            storyboard.start_redraw(run,dict(photo,version="new-print"))
            queued=run["image_redraw"]["item"]
            storyboard.generate(manager,run,folder,services,queued)
            storyboard.finish_redraw(run)
            photo=images["photo"]
            self.assertEqual(photo["refs"],["first","second"])
            self.assertEqual(photo["status"],"waiting_base")
            self.assertEqual(storyboard.redraw_status(run)["state"],"waiting_base")
            self.assertEqual(run["agent"]["phase"],"identities")
            request.assert_not_called()
            second["status"]="approved"
            sheet=folder/"local-cast.jpg"
            cv2.imwrite(str(sheet),np.full((64,96,3),235,dtype=np.uint8))
            with patch.object(storyboard,"ref_sheet",return_value=sheet) as combine:
                storyboard.generate(manager,run,folder,services,photo)
            self.assertEqual(combine.call_args.args[0],[storyboard.image_file(folder,i) for i in (first,second)])
            source,reference,prompt,_,_=request.call_args.args
            self.assertIsNone(source)
            self.assertEqual(reference,sheet)
            self.assertIn("photo: 儿童",prompt)
            self.assertIn("age-appropriate facial and body proportions",prompt)
            self.assertIn("photo: 青年",prompt)
            self.assertEqual(photo["status"],"ready")
            self.assertEqual(storyboard.redraw_status(run)["state"],"completed")

    def test_existing_image_waiting_for_inspection_becomes_ready_without_any_model_call(self):
        run=dict(agent=dict(vision=True),episodes=[dict(id="ep",clips=[{}])],board=dict(revision=3))
        item=dict(kind="characters",version="saved",episode="ep",index=0,status="pending",design_rejections=2)
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            raw=folder/"image-result-saved.bin"
            original=cv2.imencode(".png",np.array([[[12,4,16,0],[18,24,32,255]]],dtype=np.uint8))[1].tobytes()
            raw.write_bytes(original)
            storyboard.generate(None,run,folder,None,item)
            self.assertEqual(storyboard.image_file(folder,item).read_bytes(),original)
            self.assertEqual(list(folder.iterdir()),[raw])
        self.assertEqual((item["status"],item["version"],run["board"]["revision"]),("ready","saved",4))
        self.assertNotIn("design_rejections",item)

    def test_resume_pending_images_uses_active_preset_and_preserves_approved_images(self):
        from video_studio.image_work import ImageWork
        from video_studio.productions import Resume

        base="https://images.example/api/v3"
        old_profiles=(
            dict(image_provider="gpt-image",gpt_image_model="old-model",openai_base=base+"/chat/completions"),
            dict(image_provider="gpt-image",gpt_image_model="old-model",openai_base=base),
            dict(image_provider="seedream",seedream_model="old-model",ark_base="https://ark.example/api/v3"),
        )
        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp))
            manager=Production(store)
            preset=manager.save_media_preset(PresetSave(kind="image",name="New image preset",connection=dict(
                model="new-model",base_url=base,api_key="new-key",image_provider="gpt-image")))
            manager.activate_media_preset(preset["id"])
            approved=dict(id="approved",kind="settings",status="approved",version="saved-version")

            def render_pending(work,items):
                self.assertEqual([item["id"] for item in items],["pending"])
                self.assertEqual(work.services.profile.openai_base,base)
                self.assertEqual(work.services.profile.image_model(),"new-model")
                self.assertEqual(work.services.keys["openai"],"new-key")
                items[0]["status"]="ready"

            for old_profile in old_profiles:
                with self.subTest(old_profile=old_profile):
                    pid,rid=str(uuid4()),str(uuid4())
                    run=dict(id=rid,project_id=pid,state="failed",pipeline="native_av",video_family="seedance-2.0",
                             episodes=[],agent=dict(phase="plan",assets=[]),image_profile=old_profile,
                             board=dict(released=False,revision=1,images={"approved":approved.copy(),
                                 "pending":dict(id="pending",kind="props",status="pending",version="pending-version")}))
                    with store.connect() as conn:
                        conn.execute("INSERT INTO projects (id,title) VALUES (?,?)",(pid,"Retry images"))
                        conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"retry","failed",json.dumps(run)))
                    with patch.object(manager,"launch"):
                        manager.resume(pid,rid,Resume())
                    with store.connect() as conn:
                        resumed=manager.read(conn,rid,pid)
                    with patch.object(ImageWork,"render_pending",autospec=True,side_effect=render_pending):
                        manager.execute(resumed,manager.root/rid)
                    self.assertEqual(resumed["state"],"design",resumed.get("note"))
                    self.assertEqual(resumed["image_profile"],dict(
                        image_provider="gpt-image",gpt_image_model="new-model",openai_base=base))
                    self.assertEqual(resumed["board"]["images"]["approved"],approved)
                    self.assertEqual(resumed["board"]["images"]["pending"]["status"],"ready")

    def test_localized_scene_and_prop_have_separate_reference_requirements(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            episode=folder/"episode"
            episode.mkdir()
            original=episode/"source-0.jpg"
            cv2.imwrite(str(original),np.full((64,96,3),235,dtype=np.uint8))
            run=dict(country="CN",locale="zh-Hans",art_direction={"settings":"保留病区双向走廊","props":"金额可读"},
                     episodes=[dict(id="episode",width=720,height=1280,clips=[{}])],board=dict(revision=0,images={}))
            services=TestServices()
            def submit_once(_run,item,field,submit):
                item[field]=submit()
            manager=SimpleNamespace(submit_once=submit_once)
            for kind,name,note,output,size in (
                ("settings","医院走廊","玻璃门连接病区",storyboard.LOCALIZED_LOCATION,(1536,1024)),
                ("props","赔偿协议","赔偿条款印有55000美元",storyboard.LOCALIZED_PROP,(1024,1024)),
            ):
                item=dict(id=kind,version=str(uuid4()),kind=kind,name=name,note=note,
                          episode="episode",index=0,refs=[],status="pending")
                with (
                    patch.object(services,"image",wraps=services.image) as request,
                    patch.object(currency,"fetch_rate",return_value={"rate":"6.6555","date":"2026-12-04","provider":"Frankfurter"}) as fx,
                ):
                    storyboard.generate(manager,run,folder,services,item)
                source,approved,prompt,requested_size,_=request.call_args.args
                self.assertIsNone(source)
                self.assertIsNone(approved)
                self.assertNotIn("@Shot",prompt)
                self.assertNotIn("@Assets",prompt)
                self.assertEqual(requested_size,size)
                self.assertEqual(item["design_format"],output)
                self.assertTrue(storyboard.image_file(folder,item).is_file())
                self.assertIn("mainland China (CN)",prompt)
                self.assertIn("zh-Hans",prompt)
                self.assertIn(run["art_direction"][kind],prompt)
                if kind=="settings":
                    self.assertIn(note,prompt)
                    self.assertIn("one wide landscape establishing view",prompt)
                    self.assertIn("entrances",prompt)
                    self.assertNotIn("#FFFFFF",prompt)
                    fx.assert_not_called()
                else:
                    self.assertIn("Remove real-world brand names",prompt)
                    self.assertIn("dates and amounts",prompt)
                    self.assertIn("one square",prompt)
                    self.assertIn("pure white (#FFFFFF)",prompt)
                    self.assertIn("cast shadows",prompt)
                    self.assertIn(storyboard.STANDALONE_PROP,prompt)
                    self.assertTrue(prompt.endswith("Exclude all human figures, portraits and human imagery from the prop and its surroundings."))
                    self.assertNotIn(note,prompt)
                    self.assertIn("USD 55000 becomes ¥366,052.50 (CNY)",prompt)
                    fx.assert_called_once_with("USD","CNY")
                    self.assertEqual(item["currency_conversions"][0]["target_amount"],"366052.50")

    def test_model_designs_scenes_and_props_for_an_arbitrary_market(self):
        from video_studio.localized_art import AssetDesigns, prepare_asset_designs

        run=dict(country="PT",locale="pt-PT",art_direction={},agent=dict(assets=[]),
                 episodes=[dict(id="ep",width=720,height=1280,clips=[{}])],board=dict(revision=0,images={}))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send(),save=lambda _:None,
                                settings=lambda:SimpleNamespace(public_llm=lambda:True),model_config=lambda _:object())
        services=TestServices()
        assets=(
            ("settings","中式传统书房","采光良好，陈列有古董瓷器摆件","推门进入书房",
             "里斯本住宅书房，暖白石灰墙与浅橡木书架","保留书房入口和日间采光，学生坐在书桌旁",("中式","古董瓷器")),
            ("props","竹纹镂空金属书签","刻有竹子图样，配祥云挂坠","被放到信封上压住封口",
             "带葡式瓷砖几何纹的窄黄铜片","须足够重以压住信封封口",("竹纹","竹子","祥云","镂空")),
            ("props","棕色封面老旧线装书","书页泛黄，书脊有线装装订痕迹","从书架掉落的旧书",
             "磨旧的葡文布面精装书","保留泛黄书页和磨损感",("棕色","线装")),
            ("props","竹纹镂空金属书签","竹纹刻痕是用来辨认失物的关键线索","书签压住信封封口",
             "旧黄铜书签，保留竹纹刻痕","靠刻痕辨认失物，书签压住信封封口",("镂空",)),
        )
        items=[]
        plans=[]
        for kind,name,note,evidence,design,continuity,_ in assets:
            key=str(uuid4())
            item=dict(id=key,candidate=key,kind=kind,name=name,note=note,episode="ep",index=0,
                      refs=[],version=str(uuid4()),status="pending")
            items.append(item)
            plans.append(dict(asset_id=key,design=design,continuity=continuity))
            run["agent"]["assets"].append(dict(candidate=key,name=name,reason=evidence))
            run["board"]["images"][key]=item
        with (TemporaryDirectory() as tmp,
              patch.object(services,"image",wraps=services.image) as request,
              patch("video_studio.director.ask",return_value=AssetDesigns(designs=plans)) as ask):
            prepare_asset_designs(manager,run,Path(tmp),items)
            prepare_asset_designs(manager,run,Path(tmp),items)
            ask.assert_called_once()
            self.assertIn("completely unoccupied set",ask.call_args.args[1])
            self.assertEqual(ask.call_args.args[2]["target_market"],"Portugal (PT)")
            self.assertEqual(ask.call_args.args[3],[])
            self.assertIn("中式传统书房",str(ask.call_args.args[2]))
            for item,(_,name,_,evidence,design,continuity,removed) in zip(items,assets):
                with self.subTest(name=name,evidence=evidence):
                    storyboard.generate(manager,run,Path(tmp),services,item)
                    source,approved,prompt,_,_=request.call_args.args
                    self.assertIsNone(source)
                    self.assertIsNone(approved)
                    self.assertIn(design,prompt)
                    self.assertIn(continuity,prompt)
                    if kind=="settings":
                        self.assertTrue(prompt.endswith(storyboard.EMPTY_LOCATION))
                    for text in removed:
                        self.assertNotIn(text,prompt)

    def test_asset_designs_run_in_parallel_and_start_images_before_later_designs_return(self):
        from threading import Barrier, Event
        from video_studio.llm_usage import run_scope
        from video_studio.localized_art import current_design, prepare_asset_designs

        items=[dict(id=str(n),kind="props",name=f"物件 {n}",note="剧情线索",episode="ep",index=0,
                    refs=[],version=str(uuid4()),status="pending") for n in range(11)]
        run=dict(country="US",locale="en-US",art_direction={},agent=dict(assets=[]),episodes=[],
                 board=dict(revision=0,images={item["id"]:item for item in items}))
        manager=SimpleNamespace(save=lambda r:json.dumps(r),model_config=lambda _:object(),
                                settings=lambda:SimpleNamespace(public_llm=lambda:True))
        design_started=Barrier(3)
        first_image=Event()
        generated=[]

        def ask(_config,_prompt,context,_pictures,schema):
            self.assertEqual(run_scope.get(),"asset-pipeline")
            ids=[row["asset_id"] for row in context["assets"]]
            design_started.wait(timeout=5)
            if "0" not in ids:
                self.assertTrue(first_image.wait(timeout=5),"first image waited for all designs")
            return schema.model_validate(dict(designs=[dict(asset_id=key,design="本地化图稿",continuity="") for key in ids]),
                                         context=context)

        def image(item):
            self.assertTrue(current_design(item))
            if not generated:
                self.assertEqual(sum(bool(current_design(art)) for art in items),5)
                first_image.set()
            generated.append(item["id"])

        token=run_scope.set("asset-pipeline")
        try:
            with TemporaryDirectory() as tmp,patch("video_studio.director.ask",side_effect=ask) as requests:
                prepare_asset_designs(manager,run,Path(tmp),items,on_ready=image)
                self.assertEqual(requests.call_count,3)
        finally:
            run_scope.reset(token)
        self.assertCountEqual(generated,[item["id"] for item in items])

    def test_prop_text_defaults_to_blank_and_preserves_only_evidenced_inscriptions(self):
        from pydantic import ValidationError
        from video_studio.localized_art import AssetDesigns

        context={"assets":[dict(asset_id="letter",kind="props")]}
        echoed=dict(asset_id="letter",kind="props",design="信封",continuity="")
        brief=AssetDesigns.model_validate(dict(designs=[echoed]),context=context)
        self.assertNotIn("kind",brief.designs[0].model_dump())
        with self.assertRaises(ValidationError):
            AssetDesigns.model_validate(dict(designs=[dict(echoed,kind="settings")]),context=context)

        run=dict(country="US",locale="en-US",art_direction={},agent={"assets":[dict(candidate="letter",
                 kind="props",name="纸信封",reason="小女孩抱着信封出镜")]},
                 episodes=[dict(id="ep",width=720,height=1280,clips=[{}])],board=dict(revision=0,images={}))
        item=dict(id="letter",candidate="letter",kind="props",name="纸信封",note="普通信封",refs=[],episode="ep",index=0,
                  version="old-policy",status="pending",localized_design=dict(version="old-policy",
                  design="Handwritten FOR GRANDPA on the front",continuity=""))
        manager=SimpleNamespace(submit_once=lambda run,item,field,send:send())
        services=TestServices()
        required=dict(asset_id="letter",design="磨损的浅褐色信封",continuity="双手抱住信封",
                      inscriptions=[dict(evidence="小女孩抱着信封出镜",source_text="写给爷爷",text="For Grandpa")])
        with self.assertRaisesRegex(ValidationError,"Unsupported inscription"):
            AssetDesigns.model_validate(dict(designs=[required]),context={"assets":[dict(asset_id="letter",
                inscription_evidence=["小女孩抱着信封出镜"])]})

        with TemporaryDirectory() as tmp, patch.object(services,"image",wraps=services.image) as request:
            folder=Path(tmp)
            storyboard.generate(manager,run,folder,services,item)
            prompt=request.call_args.args[2]
            self.assertIn("Keep the entire prop blank and unmarked",prompt)
            self.assertIn("No visible writing",prompt)
            self.assertNotIn("FOR GRANDPA",prompt)
            self.assertNotIn("Depict money",prompt)
            self.assertNotIn("Otherwise, if a brand is essential",prompt)

            source="信封上的题字“写给爷爷”是剧情线索"
            required["inscriptions"][0]["evidence"]=source
            approved=AssetDesigns.model_validate(dict(designs=[required]),context={"assets":[dict(asset_id="letter",
                inscription_evidence=[source])]}).designs[0]
            item.update(version="inscribed",status="pending",localized_design=dict(version="inscribed",
                design=approved.design,continuity=approved.continuity,inscriptions=[i.model_dump() for i in approved.inscriptions]))
            storyboard.generate(manager,run,folder,services,item)
            prompt=request.call_args.args[2]
            self.assertIn('exactly these confirmed inscriptions, one time each: ["For Grandpa"]',prompt)
            self.assertIn("Leave all other surfaces blank",prompt)
            self.assertNotIn("Keep the entire prop blank",prompt)

    def test_currency_uses_target_market_minor_units_and_reuses_rate(self):
        run=dict(country="JP",locale="ja")
        asset=dict(source_money=[dict(currency="USD",amount="52.5")])
        with patch.object(currency,"fetch_rate",return_value={"rate":"151.75","date":"2026-12-04","provider":"Frankfurter"}) as fx:
            _,target,amounts=currency.localize_visual_money(run,asset,"$ is ambiguous")
            _,_,other=currency.localize_visual_money(run,{},"USD 100")
            _,_,ambiguous=currency.localize_visual_money(run,{},"$75")
        self.assertEqual(target,"JPY")
        self.assertEqual(amounts[0]["target_amount"],"7967")
        self.assertEqual(other[0]["target_amount"],"15175")
        self.assertEqual(ambiguous,[])
        fx.assert_called_once_with("USD","JPY")

    def test_gpt_image_rejection_keeps_provider_diagnostics_without_credentials(self):
        service=MediaServices(MediaProfile(image_provider="gpt-image",gpt_image_model="test-image"),
                              {"openai":"test-credential"})
        response=httpx.Response(400,headers={"x-request-id":"req-image-test"},json={"error":{
            "message":"Unsupported output size. Authorization: Bearer test-credential",
            "code":"invalid_parameter","param":"size"}})
        with TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.jpg"
            source.write_bytes(b"image")
            with patch("video_studio.render_services.httpx.post",return_value=response) as post:
                with self.assertRaises(ImageRejected) as caught:
                    service.image(source,None,"prompt",(1024,1536),Path(tmp)/"result")
        failure=caught.exception.diagnostic
        self.assertEqual(str(caught.exception),"test-image 生图请求被拒绝（HTTP 400）")
        self.assertEqual(str(ImageRejected(dict(failure,model=""))),"生图请求被拒绝（HTTP 400）")
        self.assertEqual((failure["http_status"],failure["code"],failure["param"],failure["request_id"]),
                         (400,"invalid_parameter","size","req-image-test"))
        self.assertTrue(failure["detail"].startswith("Unsupported output size."))
        self.assertNotIn("test-credential",json.dumps(failure))
        self.assertEqual(post.call_args.args[0],"https://api.openai.com/v1/images/edits")
        self.assertEqual((failure["size"],failure["images"]),("1024x1536",1))

    def test_compatible_image_edit_404_retries_generations_with_original_references(self):
        base="https://images.example/api/v3"
        profile=MediaProfile(image_provider="gpt-image",gpt_image_model="custom-image-model",openai_base=base)
        service=MediaServices(profile,{"openai":"test-key"})
        responses=[httpx.Response(404),httpx.Response(200,json={"data":[{"b64_json":"b3V0cHV0"}]})]
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            source,approved,dest=(folder/name for name in ("source.png","approved.jpg","result.png"))
            source.write_bytes(b"\x89PNG reference")
            approved.write_bytes(b"approved reference")
            with patch("video_studio.render_services.httpx.post",side_effect=responses) as post:
                service.image(source,approved,"Use @Shot and @Assets",(1536,1024),dest)
            self.assertEqual(dest.read_bytes(),b"output")
            edit,fallback=post.call_args_list
            self.assertEqual(edit.args[0],base+"/images/edits")
            self.assertEqual(fallback.args[0],base+"/images/generations")
            self.assertEqual(fallback.kwargs["headers"],edit.kwargs["headers"])
            self.assertNotIn("files",fallback.kwargs)
            payload=fallback.kwargs["json"]
            self.assertEqual(payload["model"],"custom-image-model")
            self.assertEqual(payload["prompt"],"Use reference image 1 and reference image 2")
            self.assertEqual(payload["size"],"1536x1024")
            for uri,path,mime in zip(payload["image"],(source,approved),("image/png","image/jpeg"),strict=True):
                prefix,encoded=uri.split(",",1)
                self.assertEqual(prefix,f"data:{mime};base64")
                self.assertEqual(base64.b64decode(encoded),path.read_bytes())

    def test_compatible_image_route_fallback_stops_after_one_edit_404(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            reference=folder/"reference.jpg"
            reference.write_bytes(b"reference")
            cases=[
                ("gpt-image",reference,[404,404],["edits","generations"]),
                ("gpt-image",reference,[403],["edits"]),
                ("gpt-image",None,[404],["generations"]),
                ("seedream",reference,[404],["generations"]),
            ]
            for provider,source,statuses,paths in cases:
                with self.subTest(provider=provider,source=source,statuses=statuses):
                    profile=MediaProfile(image_provider=provider,gpt_image_model="custom-image-model",seedream_model="native-model")
                    service=MediaServices(profile,{"openai":"test-key","ark":"test-key"})
                    responses=[httpx.Response(status,headers={"x-request-id":f"attempt-{n}"})
                               for n,status in enumerate(statuses,1)]
                    with patch("video_studio.render_services.httpx.post",side_effect=responses) as post:
                        with self.assertRaises(ImageRejected) as caught:
                            service.image(source,None,"Test image",(1024,1024),folder/"unused.png")
                    self.assertEqual([entry.args[0].rsplit("/",1)[-1] for entry in post.call_args_list],paths)
                    failure=caught.exception.diagnostic
                    self.assertEqual(failure["http_status"],statuses[-1])
                    self.assertEqual(failure["endpoint"],"/images/"+paths[-1])
                    self.assertEqual(failure["request_id"],f"attempt-{len(statuses)}")

    def test_video_submission_rejection_preserves_safe_gateway_details(self):
        service=MediaServices(MediaProfile(video_family="seedance-2.0-mini",seedance_mini_model="relay-mini"),
                              {"ark":"test-credential"})
        cases=[
            (httpx.Response(400,json={"error":{"code":"BadInput","param":"duration",
                "message":"Unsupported duration. token=test-credential"}},headers={"x-request-id":"r123"}),
             ("BadInput","Unsupported duration","参数 duration","请求 ID r123")),
            (httpx.Response(400,text="Unsupported reference format"),("Unsupported reference format",)),
            (httpx.Response(400,html="<html>gateway</html>"),("接口未提供错误说明",)),
            (httpx.Response(408,json={"error":{"code":"request_timeout","message":"Generation timed out"}}),
             ("request_timeout","Generation timed out")),
            (httpx.Response(502,text="Bad gateway"),("Bad gateway",))]
        for response,expected in cases:
            with self.subTest(expected=expected),patch("video_studio.render_services.httpx.post",return_value=response):
                manager=SimpleNamespace(save=lambda _:None)
                job={}
                with self.assertRaises(Rejected) as caught:
                    Production.submit_once(manager,{},job,"task",lambda:service.submit_video("prompt",[],5,"9:16"))
                self.assertNotIn("submitting",job)
                message=str(caught.exception)
                for value in (f"HTTP {response.status_code}","relay-mini",*expected):self.assertIn(value,message)
                self.assertNotIn("test-credential",message)
                self.assertNotIn("<html>",message)

    def test_model_profiles_merge_short_shots_and_split_long_timeline(self):
        ep=dict(lines=[],clips=[dict(start=i*72,frames=72,asset_ids=["uniform"]) for i in range(10)])
        assets=[dict(candidate="uniform",parent="role")]
        self.assertEqual([j["duration"] for j in native_av.plan_jobs(ep,"seedance-2.0",assets)],[15,15])
        self.assertEqual([j["duration"] for j in native_av.plan_jobs(ep,"seedance-2.5",assets)],[30])
        ep["clips"]=[dict(start=0,frames=24*31,asset_ids=["uniform"])]
        jobs=native_av.plan_jobs(ep,"seedance-2.0",assets)
        self.assertEqual(sum(j["frames"] for j in jobs),31*24)
        self.assertTrue(all(4<=j["duration"]<=15 for j in jobs))

    def test_costume_boundary_keeps_different_outfits_apart(self):
        ep=dict(clips=[dict(start=0,frames=48,look_spans=[dict(start=0,asset_ids=["actor","A"]),
            dict(start=24,asset_ids=["actor","B"])])],lines=[dict(start=.8,end=1.5,text="One line")])
        ep["jobs"]=native_av.plan_jobs(ep,"seedance-2.0",[dict(candidate="A",parent="actor"),dict(candidate="B",parent="actor")])
        self.assertEqual([j["asset_ids"] for j in ep["jobs"]],[["A"],["B"]])
        self.assertEqual([len(x) for x in native_av.dialogue_by_job(ep)],[0,1])

    def test_wire_requests_for_both_image_models_and_native_video(self):
        with TemporaryDirectory() as d:
            folder=Path(d); img=folder/"ref.jpg";img.write_bytes(b"reference")
            for provider in ("seedream","gpt-image"):
                cfg=MediaProfile(image_provider=provider,seedream_model="seedream-endpoint",gpt_image_model="gpt-image-1.5",seedance_20_model="video-endpoint")
                svc=MediaServices(cfg,{"openai":"open-key","ark":"ark-key"})
                with patch("video_studio.render_services.httpx.post",return_value=httpx.Response(200,json={"data":[{"b64_json":base64.b64encode(b"output").decode()}]})) as post:
                    dest=folder/"output.png";svc.image(img,img,"use @Shot and @Assets",(720,1280),dest)
                    self.assertEqual(dest.read_bytes(),b"output")
                    url=post.call_args.args[0]; args=post.call_args.kwargs
                    if provider=="seedream":
                        self.assertTrue(url.endswith("/images/generations"))
                        self.assertEqual(len(args["json"]["image"]),2)
                    else:
                        self.assertTrue(url.endswith("/images/edits"))
                        self.assertEqual([x[0] for x in args["files"]],["image[]","image[]"])
                    svc.image(None,None,"original local casting",(1536,1024),dest)
                    self.assertTrue(post.call_args.args[0].endswith("/images/generations"))
                    self.assertNotIn("files",post.call_args.kwargs)
                    self.assertNotIn("image",post.call_args.kwargs["json"])
                    svc.image(None,img,"keep face from @Assets",(1536,1024),dest)
                    if provider=="seedream":
                        self.assertEqual(len(post.call_args.kwargs["json"]["image"]),1)
                        self.assertIn("reference image 1",post.call_args.kwargs["json"]["prompt"])
                    else:
                        self.assertEqual(len(post.call_args.kwargs["files"]),1)
                        self.assertIn("reference image 1",post.call_args.kwargs["data"]["prompt"])
                with patch("video_studio.render_services.httpx.post",return_value=httpx.Response(200,json={"id":"cgt-test"})) as post:
                    self.assertEqual(svc.submit_video('speak Spanish',[img,'asset://look'],5,"9:16"),"cgt-test")
                    payload=post.call_args.kwargs["json"]
                    self.assertTrue(payload["generate_audio"])
                    self.assertEqual(payload["content"][-1]["image_url"]["url"],"asset://look")
                    self.assertTrue(post.call_args.args[0].endswith("/contents/generations/tasks"))
                with self.assertRaises(Rejected):svc.submit_video("",[],16,"9:16")

    def test_missing_generated_audio_is_rejected(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);clip=root/"silent.mp4";make_source(clip,False,4)
            with self.assertRaises(ValueError):
                native_av.conform_av(clip,root/"out.mp4",dict(width=360,height=640),48,4)

    def test_video_only_takes_preserve_audio_absence_and_dialogue_offsets_in_delivery(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            episode=dict(width=360,height=640)
            sources=[root/"silent.mp4",root/"spoken.mp4"]
            make_source(sources[0],False,1)
            make_source(sources[1],True,1)
            silent,spoken=[root/f"take-{i}.mp4" for i in range(2)]
            native_av.conform_av(sources[0],silent,episode,24,1,keep_duration=True,audio_mode="none")
            native_av.conform_av(sources[1],spoken,episode,24,1,keep_duration=True)
            with self.assertRaisesRegex(ValueError,"unexpected generated audio"):
                native_av.conform_av(sources[1],root/"unexpected.mp4",episode,24,1,audio_mode="none")

            silent_delivery=root/"silent-delivery.mp4"
            native_av.assemble_takes([(silent,24),(silent,24)],episode,silent_delivery)
            video,=render_media.probe(silent_delivery,"-show_streams")["streams"]
            self.assertEqual((video["codec_type"],video["nb_frames"]),("video","48"))

            mixed=root/"mixed.mp4"
            native_av.assemble_takes([(silent,24),(spoken,24),(silent,24),(spoken,24),(silent,24)],episode,mixed)
            video,audio=render_media.probe(mixed,"-show_streams")["streams"]
            self.assertEqual((video["nb_frames"],audio["codec_type"]),("120","audio"))
            packets=render_media.probe(mixed,"-select_streams","a:0","-show_packets","-show_entries","packet=pts_time")["packets"]
            times=[float(packet["pts_time"]) for packet in packets]
            self.assertTrue(any(.95<time<1.1 for time in times))
            self.assertTrue(any(2.95<time<3.1 for time in times))
            self.assertFalse(any(time<.9 or 2.1<time<2.9 or time>4.1 for time in times))

    def test_keep_generated_duration_preserves_the_final_seconds_of_audio_and_video(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"source.mp4"
            make_source(source,True,4)
            out=root/"out.mp4"
            frames=native_av.conform_av(source,out,dict(width=360,height=640),48,4,
                                        real_time=True,keep_duration=True)
            self.assertEqual(frames,96)
            streams=render_media.probe(out,"-show_streams")["streams"]
            self.assertEqual(int(streams[0]["nb_frames"]),96)
            self.assertAlmostEqual(float(streams[1]["duration"]),4,places=2)
            result=subprocess.run(["ffmpeg","-nostdin","-ss","3","-i",str(out),"-vn","-af","volumedetect",
                                   "-f","null","-"],capture_output=True,text=True,check=True)
            self.assertRegex(result.stderr,r"max_volume: -[0-9]{1,2}\.\d dB")

    def test_custom_video_gateway_submission_polling_and_pinning(self):
        host="https://relay.example/private/prefix"
        video="https://cdn.example/take.mp4"
        families=[
            ("seedance-2.0-mini","video","seedance_mini_model","ark"),
            ("seedance-2.5-flash","video","seedance_flash_model","ark"),
            ("minimax-h3","minimax","minimax_model","minimax"),
            ("wan3","wan","wan_model","wan"),
            ("wan3","wan","wan_model","ark"),
        ]
        for family,service,field,protocol in families:
            with self.subTest(family=family,protocol=protocol):
                fields={"video_family":family,field:"vendor/model-alias",service+"_base":host+"/"}
                if service!="video":fields[service+"_protocol"]=protocol
                cfg=MediaProfile(**fields)
                svc=MediaServices(cfg,{service:"video-secret","ark":"separate-image-key"})
                result={"id":"task-1"}
                poll={"status":"succeeded","content":{"video_url":video}}
                create_path=query_path="/contents/generations/tasks"
                if protocol=="minimax":
                    create_path,query_path="/video_generation","/query/video_generation"
                    result={"task_id":"task-1"}
                    poll={"task":{"status":"succeeded","content":{"url":video}}}
                if protocol=="wan":
                    create_path,query_path="/services/aigc/video-generation/video-synthesis","/tasks"
                    result={"output":{"task_id":"task-1"}}
                    poll={"output":{"task_status":"SUCCEEDED","video_url":video}}
                ref="data:image/png;base64,aW1hZ2U="
                with patch("video_studio.render_services.httpx.post",return_value=httpx.Response(200,json=result)) as post:
                    self.assertEqual(svc.submit_video("原片分镜",[ref],5,"9:16"),"task-1")
                    self.assertEqual(post.call_args.args[0],host+create_path)
                    call=post.call_args.kwargs
                    self.assertEqual(call["headers"]["Authorization"],"Bearer video-secret")
                    self.assertEqual(call["json"]["model"],"vendor/model-alias")
                    if protocol=="wan":
                        self.assertEqual(call["json"]["input"]["media"],[{"type":"reference_image","url":ref}])
                        self.assertEqual(call["headers"]["X-DashScope-Async"],"enable")
                        self.assertTrue(call["json"]["parameters"]["audio"])
                        self.assertEqual(call["json"]["parameters"]["resolution"],"480P")
                    else:
                        self.assertEqual(call["json"]["content"][1]["image_url"]["url"],ref)
                        self.assertTrue(call["json"]["generate_audio"])
                        self.assertEqual(call["json"]["resolution"],"480P" if protocol=="minimax" else "480p")
                with patch("video_studio.render_services.httpx.Client") as client:
                    get=client.return_value.__enter__.return_value.get
                    get.return_value=httpx.Response(200,json=poll)
                    self.assertEqual(svc.await_video("task-1"),video)
                    get.assert_called_once_with(host+query_path+"/task-1",headers={"Authorization":"Bearer video-secret"})
                snapshot=cfg.video_snapshot()
                self.assertEqual(cfg.model_copy(update={field:"updated"}).for_video_task(snapshot).video_model(),"vendor/model-alias")
                with self.assertRaises(ServiceFailure):
                    cfg.model_copy(update={service+"_base":"https://another.example"}).for_video_task(snapshot)

    def test_openrouter_video_submits_references_and_polls_the_configured_endpoint(self):
        model="bytedance/seedance-2.0-mini"
        for base,endpoint,protocol in (
            ("https://relay.example","https://relay.example/v1/videos","openrouter"),
            ("https://another.example/service/api/v1","https://another.example/service/api/v1/videos","openrouter"),
            ("https://legacy.example/v1/videos","https://legacy.example/v1/videos",None),
        ):
            with self.subTest(base=base), TemporaryDirectory() as tmp:
                profile=MediaProfile(video_family="seedance-2.0-mini",video_base=base,seedance_mini_model=model,
                                     seedance_protocol=protocol)
                service=MediaServices(profile,{"video":"test-key"})
                self.assertEqual(profile.for_video_task(profile.video_snapshot()).video_protocol(),"openrouter")
                self.assertFalse(profile.uses_seedance_asset_library())
                local=Path(tmp)/"character.png"
                image=b"\x89PNG-reference"
                local.write_bytes(image)
                scene="https://images.example/scene.jpg"
                with patch("httpx.post",return_value=httpx.Response(202,json={"id":"job-1","status":"pending"})) as post:
                    self.assertEqual(service.submit_video("分镜",[local,scene],8,"9:16"),"job-1")
                    post.assert_called_once_with(endpoint,headers={"Authorization":"Bearer test-key"},timeout=180,json={
                        "model":model,"prompt":"分镜","generate_audio":True,"duration":8,"resolution":"480p","aspect_ratio":"9:16",
                        "input_references":[{"type":"image_url","image_url":{"url":"data:image/png;base64,"+base64.b64encode(image).decode()}},
                                            {"type":"image_url","image_url":{"url":scene}}],
                    })
                usage={}
                service.ledger=SimpleNamespace(video_call=lambda *_:dict(id=1,status="pending",requested_seconds=8),
                                               finish_media=lambda _,values:usage.update(values))
                mirror="https://cdn.example/output.mp4"
                upstream="https://upstream.example/output.mp4"
                with patch("httpx.Client") as client, patch("video_studio.render_services.time.sleep"):
                    get=client.return_value.__enter__.return_value.get
                    get.side_effect=[httpx.Response(200,json={"status":"queued"}),httpx.Response(200,json={
                        "status":"completed","mirror_urls":[mirror],"unsigned_urls":[upstream],
                        "usage":{"video_tokens":12345,"video_seconds":6},
                    })]
                    self.assertEqual(service.await_video("job-1"),mirror)
                    self.assertEqual(get.call_count,2)
                    self.assertEqual(get.call_args.args,(endpoint+"/job-1",))
                    self.assertEqual(get.call_args.kwargs["headers"],{"Authorization":"Bearer test-key"})
                    self.assertEqual((usage["total_tokens"],usage["media_seconds"],usage["status"]),(12345,6,"success"))
                    get.side_effect=None
                    get.return_value=httpx.Response(200,json={"status":"completed","mirror_urls":[],"unsigned_urls":[upstream]})
                    self.assertEqual(service.await_video("job-2"),upstream)
                    get.return_value=httpx.Response(200,json={"status":"failed","error":{"code":"expired","message":"Generation timed out"}})
                    with self.assertRaisesRegex(Rejected,"expired.*Generation timed out"):
                        service.await_video("job-3")
                with patch("httpx.stream") as stream:
                    stream.return_value.__enter__.return_value=httpx.Response(200,content=b"video")
                    target=Path(tmp)/"download.mp4"
                    service.download(endpoint+"/job-1/content",target)
                    self.assertEqual(stream.call_args.kwargs["headers"],{"Authorization":"Bearer test-key"})
                    service.download(upstream,target)
                    self.assertIsNone(stream.call_args.kwargs["headers"])
        self.assertEqual(profile.model_copy(update={"seedance_protocol":"ark"}).video_protocol(),"ark")

    def test_fzyinghe_registers_only_characters_and_reuses_uploaded_public_references(self):
        from botocore.exceptions import ClientError
        from video_studio.seedance_gateway import GatewayReference, SeedanceAssetLibrary

        host="https://api-aigc.fzyinghe.com"
        profile=MediaProfile(video_family="seedance-2.0-mini",video_base=host+"/api/v3",
                             seedance_mini_model="mini",storage_base="https://objects.example.test",
                             storage_bucket="media-assets",storage_access_key_id="storage-id")
        services=MediaServices(profile,{"video":"gateway-key","storage":"storage-key"})
        signed="https://objects.example.test/media-assets/refs/image?signature=temp"
        responses=[
            {"data":{"groupId":"test-group"}},{"data":{"id":"ref-1"}},
            {"data":{"status":"Processing"}},{"data":{"status":"Active"}},{"id":"task-1"},
        ]
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            character=root/"character.png"
            character.write_bytes(b"\x89PNG-character")
            scenery=root/"scene.png"
            scenery.write_bytes(b"\x89PNG-scene")
            prop=root/"prop.png"
            prop.write_bytes(b"\x89PNG-prop")
            with patch("boto3.client") as cos,patch("video_studio.seedance_gateway.time.sleep"),patch(
                "httpx.post",side_effect=[httpx.Response(200,json=body) for body in responses]
            ) as post:
                cos.return_value.generate_presigned_url.return_value=signed
                missing=ClientError({"ResponseMetadata":{"HTTPStatusCode":404},"Error":{"Code":"NotFound"}},"HeadObject")
                cos.return_value.head_object.side_effect=[missing,missing,{}]
                with self.assertRaisesRegex(Rejected,"HTTPS 公网地址"):
                    services.submit_video("prompt",[character],13,"9:16")
                library=SeedanceAssetLibrary(services,root)
                with self.assertRaisesRegex(Rejected,"需要本地图片或 HTTPS 公网地址"):
                    library.prepare([GatewayReference("asset://manual",True)])
                references=[GatewayReference(character,True),GatewayReference(scenery,False),
                            GatewayReference(prop,False)]
                refs=library.prepare(references)
                self.assertEqual(refs,["asset://ref-1",signed,signed])
                self.assertEqual(SeedanceAssetLibrary(services,root).prepare(references),refs)
                self.assertEqual(services.submit_video("prompt",refs,13,"9:16"),"task-1")
            self.assertEqual(cos.return_value.put_object.call_count,2)
            self.assertEqual(cos.return_value.put_object.call_args.kwargs["Bucket"],"media-assets")
            self.assertEqual(cos.return_value.head_object.call_count,3)
            self.assertEqual(cos.return_value.generate_presigned_url.call_count,5)
            paths=[call.args[0] for call in post.call_args_list]
            self.assertEqual(paths,[host+"/v3"+p for p in (
                "/asset-groups","/assets","/assets/detail","/assets/detail"
            )]+[host+"/api/v3/contents/generations/tasks"])
            registration=post.call_args_list[1].kwargs
            self.assertEqual((registration["headers"]["group_id"],registration["json"]["url"]),("test-group",signed))
            self.assertEqual(registration["json"]["assetType"],"Image")
            payload=post.call_args.kwargs["json"]
            self.assertEqual([c["image_url"]["url"] for c in payload["content"][1:]],refs)
            self.assertEqual((payload["duration"],payload["resolution"],payload["generate_audio"]),(13,"480p",True))
            self.assertNotIn("base64",json.dumps(payload))
            self.assertFalse(profile.model_copy(update={"video_base":"https://fzyinghe.com.example"}).uses_seedance_asset_library())

    def test_video_reference_plan_ignores_legacy_asset_bindings(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)/"episode"
            roles=["characters","props","settings"]
            images={str(i):dict(kind=role,status="approved",name=role,provider_asset=f"asset://{role}",
                               version=str(uuid4())) for i,role in enumerate(roles)}
            run=dict(video_family="seedance-2.0-mini",board=dict(images=images))
            job=dict(asset_ids=list(images),shots=[])
            paths=[storyboard.image_file(folder.parent,image) for image in images.values()]
            direct_refs,_,_,_=native_av.video_reference_plan(run,{},folder,job,0)
            self.assertEqual(direct_refs,paths)
            gateway_refs,_,_,_=native_av.video_reference_plan(run,{},folder,job,0,gateway=True)
            self.assertEqual([ref.character for ref in gateway_refs],[True,False,False])
            self.assertEqual([ref.source for ref in gateway_refs],paths)

    def test_gateway_bulk_prepares_scope_before_starting_any_new_video(self):
        from threading import Lock
        from video_studio import video_work
        from video_studio.seedance_gateway import GatewayReference

        profile=MediaProfile(video_base="https://api-aigc.fzyinghe.com/api/v3",seedance_20_model="test-model")
        with TemporaryDirectory() as tmp:
            directory=Path(tmp)
            person=GatewayReference(directory/"person.jpg",True)
            scene=GatewayReference(directory/"scene.jpg",False)
            episode=dict(id="episode",stage="prepared",jobs=[{}, {}, dict(done=True), dict(task="already-submitted")])
            run=dict(state="running",episodes=[episode])
            prepared=[]
            lock=Lock()
            def prepare(refs):
                with lock:
                    prepared.extend(refs)
            def render(*_):
                self.assertCountEqual(prepared,[person,scene])
            with (patch("video_studio.seedance_gateway.SeedanceAssetLibrary") as library,
                  patch.object(native_av,"video_reference_plan",return_value=([person,scene],[],[],[])) as plan,
                  patch.object(video_work,"VideoTake") as take):
                library.return_value.prepare.side_effect=prepare
                take.return_value.render.side_effect=render
                manager=SimpleNamespace(root=directory,save=lambda _:None,video_concurrency=lambda:5)
                video_work.render_scope(manager,run,directory,[episode],SimpleNamespace(profile=profile))
                self.assertEqual(plan.call_count,2)
                self.assertEqual(take.return_value.render.call_count,3)
                self.assertNotIn("video_preparing_references",run)

    def test_resolution_is_pinned_and_matches_the_model(self):
        profile=MediaProfile(minimax_model="MiniMax-H3")
        self.assertEqual(profile.for_production({"video_family":"minimax-h3"}).generation_resolution,"768p")
        run={"video_family":"wan3","video_resolutions":{"wan3":"1080p"}}
        selected=profile.for_production(run)
        with patch("video_studio.render_services.httpx.post",return_value=httpx.Response(200,json={"output":{"task_id":"one"}})) as post:
            MediaServices(selected,{"wan":"test"}).submit_video("分镜",[],7,"9:16")
            self.assertEqual(post.call_args.kwargs["json"]["parameters"]["resolution"],"1080P")
        self.assertEqual(profile.for_video_task(selected.video_snapshot()).generation_resolution,"1080p")
        self.assertEqual(profile.for_production({"video_family":"seedance-2.5-flash"}).resolution_options(),("480p","720p"))

    def test_assembly_retains_larger_take_and_normalizes_a_smaller_selected_take(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            make_source(folder/"native-0.mp4",True,1)
            render_media.ffmpeg(["-i",str(folder/"native-0.mp4"),"-vf","scale=180:320","-c:v","libx264","-c:a","copy"],folder/"native-1.mp4")
            jobs=[dict(start=i*24,frames=24,duration=4,done=True) for i in range(2)]
            ep=dict(frames=48,jobs=jobs,lines=[],width=180,height=320)
            native_av.render(SimpleNamespace(save=lambda _:None),dict(video_family="seedance-2.0"),ep,folder,None)
            streams=render_media.probe(folder/"final.mp4","-show_streams")["streams"]
            self.assertEqual((streams[0]["width"],streams[0]["height"],int(streams[0]["nb_frames"])),(360,640,48))
            self.assertTrue(any(stream["codec_type"]=="audio" for stream in streams))

    def test_episode_export_uses_selected_takes_before_full_drama_delivery(self):
        from video_studio import segment_versions

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            with TestClient(create_app(),base_url="http://localhost") as client:
                store=ProjectStore(Path(tmp))
                pid,rid,eid,incomplete_id=(str(uuid4()) for _ in range(4))
                jobs=[dict(start=n*24,frames=24,duration=4) for n in range(2)]
                ep=dict(id=eid,position=1,frames=48,jobs=jobs,stage="prepared")
                run=dict(title="短剧",id=rid,pipeline="native_av",video_family="seedance-2.0",state="storyboard_review",
                         country="MX",locale="es-MX",episodes=[ep,dict(id=incomplete_id,jobs=jobs)])
                folder=Path(tmp)/"productions"/rid/eid
                folder.mkdir(parents=True)
                make_source(folder/"source.mp4",True,2)
                variants=[str(uuid4()) for _ in jobs]
                for i,(job,version) in enumerate(zip(jobs,variants)):
                    library=segment_versions.history(run,ep,job)
                    take={"id":version}
                    if i==0:take["frames"]=72
                    library.update(items=[take],selected=version)
                    make_source(segment_versions.file_for(folder,version),True,3 if i==0 else 1)
                self.assertEqual(segment_versions.source_time_in_output(run,ep,.5),1.5)
                self.assertEqual(segment_versions.source_time_in_output(run,ep,1.5),3.5)
                with store.connect() as conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"export",run["state"],json.dumps(run)))

                base=f"/api/projects/{pid}/productions/{rid}/episodes/{eid}"
                partial=client.get(base+"/source-video",headers={"Range":"bytes=0-31"})
                self.assertEqual((partial.status_code,len(partial.content)),(206,32))
                self.assertEqual(client.post(base.replace(eid,incomplete_id)+"/export").status_code,409)
                result=client.post(base+"/export").raise_for_status().json()
                self.assertEqual(client.post(base+"/export").raise_for_status().json(),result)
                url=base+"/export/"+result["signature"]
                downloaded=client.get(url).raise_for_status()
                self.assertIn("attachment",downloaded.headers["content-disposition"])
                saved=folder/"test-download.mp4"
                saved.write_bytes(downloaded.content)
                streams=render_media.probe(saved,"-show_streams")["streams"]
                self.assertEqual(int(streams[0]["nb_frames"]),96)
                self.assertTrue(any(stream["codec_type"]=="audio" for stream in streams))
                library=segment_versions.history(run,ep,jobs[0])
                replacement=str(uuid4())
                library.update(items=[{"id":replacement}],selected=replacement)
                with store.connect() as conn:
                    conn.execute("UPDATE productions SET document=? WHERE id=?",(json.dumps(run),rid))
                self.assertEqual(client.get(url).status_code,404)

    def test_episodes_complete_independently_without_manual_review(self):
        from video_studio import director, video_work

        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp))
            manager=Production(store)
            pid,rid,first,second=(str(uuid4()) for _ in range(4))
            def episode(episode_id,position):
                reading=dict(camera="固定",story="离开房间",opening="站立",change="走向门口",closing="离开")
                return dict(id=episode_id,position=position,stage="prepared",audio=False,
                            clips=[dict(start=0,frames=24,source_reading=reading)],
                            jobs=[dict(start=0,frames=24,duration=4,shots=[0],asset_ids=[],prompt=native_av.final_video_prompt("走向门口"))])
            run=dict(id=rid,project_id=pid,pipeline="native_av",state="storyboard_review",country="MX",locale="es-MX",
                     video_family="seedance-2.0",storyboard_format=native_av.STORYBOARD_FORMAT,
                     episodes=[episode(first,1),episode(second,2)],board=dict(released=True,shared=True,revision=1,images={}),
                     agent=dict(phase="production",vision=True,assets=[],events=[]))
            self.bind_test_video(manager,run)
            with store.connect() as conn:
                conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"scope",run["state"],json.dumps(run)))
            seen=[]
            def render(_manager,_run,ep,_folder,_services):
                seen.append(ep["id"])
                ep.update(stage="completed",generation=str(uuid4()))
            with (patch.object(manager,"launch") as launch,patch.object(video_work,"render_scope"),
                  patch.object(native_av,"render",side_effect=render),patch.object(director,"ask") as model):
                queued=manager.command(pid,rid,director.AgentCommand(action="confirm_storyboard",revision=1,episode_ids=[second]))
                self.assertEqual(queued["video_episode_id"],second)
                with store.connect() as conn: saved=manager.read(conn,rid,pid)
                manager.execute(saved,manager.root/rid)
                self.assertEqual(seen,[second])
                self.assertEqual(saved["state"],"storyboard_review")
                self.assertNotIn("video_episode_id",saved)
                self.assertEqual([ep["stage"] for ep in saved["episodes"]],["prepared","completed"])
                manager.command(pid,rid,director.AgentCommand(action="confirm_storyboard",
                    revision=saved["board"]["revision"],episode_ids=[first]))
                with store.connect() as conn: saved=manager.read(conn,rid,pid)
                manager.execute(saved,manager.root/rid)
                self.assertEqual(seen,[second,first])
                self.assertEqual([ep["stage"] for ep in saved["episodes"]],["completed","completed"])
                self.assertEqual(launch.call_count,2)
                self.assertEqual(saved["state"],"completed")
                self.assertNotIn("video_episode_id",saved)
                model.assert_not_called()

    def test_regenerate_episode_submits_only_selected_episode_and_keeps_old_video_versions(self):
        from video_studio import director, segment_versions

        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp))
            manager=Production(store)
            pid,rid,first,second=(str(uuid4()) for _ in range(4))
            run=dict(id=rid,project_id=pid,pipeline="native_av",state="completed",country="US",locale="en-US",
                     video_family="seedance-2.0",storyboard_format=native_av.STORYBOARD_FORMAT,
                     board=dict(released=True,shared=True,revision=1,images={}),
                     agent=dict(phase="completed",vision=False,assets=[],staging=[],events=[]),episodes=[])
            reading=dict(camera="固定",story="离开房间",opening="站立",change="走向门口",closing="离开")
            root=manager.root/rid
            for position,eid in enumerate((first,second),1):
                folder=root/eid
                folder.mkdir(parents=True)
                clips=[dict(start=n*24,frames=24,source_reading=reading,done=True,approval={}) for n in range(2)]
                jobs=[dict(start=n*24,frames=24,duration=4,shots=[n],asset_ids=[],prompt="走向门口",
                           done=True,task="old",real_time=True) for n in range(2)]
                ep=dict(id=eid,position=position,stage="completed",audio=False,width=360,height=640,frames=48,
                        generation=str(uuid4()),clips=clips,jobs=jobs)
                for job in jobs:
                    old=str(uuid4())
                    segment_versions.history(run,ep,job).update(selected=old,last_number=1,items=[dict(id=old,number=1)])
                    make_source(segment_versions.file_for(folder,old),True,1)
                run["episodes"].append(ep)
            self.bind_test_video(manager,run)
            with store.connect() as conn:
                conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"redo",run["state"],json.dumps(run)))
            services=TestServices()
            def submit(_prompt,_refs,duration,_ratio):
                key=str(uuid4())
                services.jobs[key]=duration
                return key
            with patch.object(manager,"launch"),patch.object(manager,"video_services",return_value=services), \
                    patch.object(services,"submit_video",side_effect=submit) as submitted:
                queued=manager.command(pid,rid,director.AgentCommand(action="regenerate_episode",revision=1,episode_ids=[second]))
                self.assertEqual(queued["video_episode_id"],second)
                self.assertTrue(all(j["needs_video_generation"] for j in queued["episodes"][1]["jobs"]))
                with store.connect() as conn:
                    saved=manager.read(conn,rid,pid)
                manager.execute(saved,root)
                self.assertEqual(saved["state"],"completed")
                self.assertEqual(saved["episodes"][0],run["episodes"][0])
                episode=saved["episodes"][1]
                for job,original in zip(episode["jobs"],run["episodes"][1]["jobs"]):
                    versions=segment_versions.history(saved,episode,job)
                    old=segment_versions.selected_take(run,run["episodes"][1],original)
                    self.assertEqual(versions["items"][0],old)
                    self.assertEqual(len(versions["items"]),2)
                    self.assertNotEqual(versions["selected"],old["id"])
                    self.assertTrue(segment_versions.file_for(root/second,old["id"]).is_file())
                self.assertEqual(submitted.call_count,2)

    def test_abandoning_a_cancelled_h3_batch_releases_the_project_and_preserves_takes(self):
        pid,rid,eid,task,version,request_id=[str(uuid4()) for _ in range(6)]
        job=dict(start=0,frames=96,duration=4,shots=[0],asset_ids=[],task=task,done=True)
        slot=native_av.prompt_slot("minimax-h3",job)
        ep=dict(id=eid,position=1,stage="prepared",audio=False,clips=[dict(start=0,frames=96)],jobs=[job],
                segment_versions={slot:dict(items=[dict(id=version,number=1)],selected=version,last_number=1)})
        run=dict(id=rid,project_id=pid,title="短剧",state="cancelled",pipeline="native_av",
                 country="US",locale="en-US",video_family="minimax-h3",board=dict(revision=4,images={},released=True),
                 segment_mode=True,segment_return_state="storyboard_review",episodes=[ep])
        calls=[]

        def respond(request):
            calls.append((request.url.path,json.loads(request.content)))
            return httpx.Response(200)

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            with TestClient(create_app(),base_url="http://localhost") as client:
                manager=Production(ProjectStore(Path(tmp)))
                preset=manager.save_media_preset(PresetSave(kind="video",name="自部署 H3",family="minimax-h3",
                    connection=dict(model="MiniMax-H3",base_url="http://127.0.0.1:8188",api_key="tunnel",video_protocol="h3-comfyui")))
                run["video_configuration"]=dict(id=preset["id"])
                run["segment_workers"]=[dict(id=request_id,episode=eid,start=0,status="cancelled",started=True)]
                with manager.store.connect() as conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
                base=f"/api/projects/{pid}/productions/{rid}"
                self.assertEqual(client.post(base+"/resume",json={}).status_code,409)
                provider_client=httpx.Client(transport=httpx.MockTransport(respond))
                with patch("video_studio.render_services.httpx.Client",return_value=provider_client):
                    result=client.post(base+"/cancel",json={}).raise_for_status().json()
                self.assertEqual(calls,[("/queue",{"delete":[task]}),("/interrupt",{"prompt_id":task})])
                self.assertEqual(result["state"],"storyboard_review")
                self.assertFalse(result["segment_mode"])
                self.assertEqual(result["episodes"][0]["jobs"][0]["versions"]["selected"],version)
                with manager.store.connect() as conn:
                    saved=manager.read(conn,rid,pid)
                self.assertNotIn("task",saved["episodes"][0]["jobs"][0])

    def test_manual_worker_abandons_queued_video_requests_on_explicit_stop(self):
        pid,rid,eid,active,queued=[str(uuid4()) for _ in range(5)]
        job=dict(start=0,frames=96,duration=4,shots=[0],asset_ids=[],task="submitted",generation_phase="running")
        run=dict(id=rid,project_id=pid,state="running",pipeline="native_av",video_family="minimax-h3",
                 board=dict(revision=8),segment_mode=True,segment_return_state="storyboard_review",
                 segment_workers=[dict(id=active,episode=eid,start=0,status="running",started=True)],
                 segment_queue=[dict(id=queued,episode=eid,start=96)],episodes=[dict(id=eid,jobs=[job])])
        with TemporaryDirectory() as tmp:
            manager=Production(ProjectStore(Path(tmp)))
            with manager.store.connect() as conn:
                conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
                conn.execute("INSERT INTO production_stop_requests VALUES (?)",(rid,))
            with patch.object(video_work,"cancel_manual_provider_tasks",return_value=False) as cancel:
                video_work.render_requests(manager,run,manager.root/rid)
            cancel.assert_called_once_with(manager,run)
            with manager.store.connect() as conn:
                state,document=conn.execute("SELECT state,document FROM productions WHERE id=?",(rid,)).fetchone()
                self.assertIsNone(conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",(rid,)).fetchone())
        saved=json.loads(document)
        self.assertEqual(state,"storyboard_review")
        self.assertFalse(video_work.manual(saved))
        self.assertEqual(saved["segment_queue"],[])
        self.assertNotIn("task",saved["episodes"][0]["jobs"][0])

    def test_can_delete_archived_video_versions_in_a_cancelled_production(self):
        from video_studio import segment_versions

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            pid,rid,eid,first,second,third=(str(uuid4()) for _ in range(6))
            job=dict(start=0,frames=24,duration=4,shots=[0],asset_ids=[],done=True)
            slot=native_av.prompt_slot("seedance-2.0",job)
            episode=dict(id=eid,position=1,stage="review",audio=False,
                         clips=[dict(start=0,frames=24)],jobs=[job],
                         segment_versions={slot:dict(items=[dict(id=key,number=n) for n,key in
                             enumerate((first,second,third),1)],selected=third,last_number=3)})
            run=dict(id=rid,project_id=pid,title="短剧",state="cancelled",pipeline="native_av",
                     country="US",locale="en-US",video_confirmed=True,video_family="seedance-2.0",
                     board=dict(revision=4,images={},released=True),episodes=[episode])
            base=f"/api/projects/{pid}/productions/{rid}/episodes/{eid}/jobs/0/versions"
            with TestClient(create_app(),base_url="http://localhost") as client:
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn,conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test","cancelled",json.dumps(run)))
                folder=Path(tmp)/"productions"/rid/eid
                folder.mkdir(parents=True)
                for version in (first,second,third):
                    segment_versions.file_for(folder,version).write_bytes(b"archived video")
                result=client.post(f"{base}/{second}/delete",json=dict(revision=4)).raise_for_status().json()
                self.assertTrue(result["can_manage_video_versions"])
                self.assertEqual(result["state"],"cancelled")
                self.assertFalse(segment_versions.file_for(folder,second).exists())
                stale=client.post(f"{base}/{third}/delete",json=dict(revision=4))
                self.assertEqual((stale.status_code,stale.json()["detail"]),(409,"分镜已更新，请刷新后重试"))
                result=client.post(f"{base}/{third}/delete",json=dict(revision=5)).raise_for_status().json()
                self.assertEqual(result["episodes"][0]["jobs"][0]["versions"]["selected"],first)
                self.assertEqual((result["state"],result["board"]["revision"]),("cancelled",6))
                self.assertTrue(segment_versions.file_for(folder,first).exists())
                self.assertFalse(segment_versions.file_for(folder,third).exists())

    def test_can_delete_unselected_video_version_during_render(self):
        from copy import deepcopy
        from video_studio import segment_versions

        pid,rid,eid,old,selected,new=(str(uuid4()) for _ in range(6))
        job=dict(start=0,frames=96,duration=4,shots=[0],asset_ids=[],task="active-task",generation_phase="running")
        episode=dict(id=eid,position=1,stage="visual",audio=False,clips=[dict(start=0,frames=96)],jobs=[job])
        request=dict(episode=eid,start=0,id=new,status="running")
        run=dict(id=rid,project_id=pid,state="running",pipeline="native_av",country="US",locale="en-US",
                 video_family="minimax-h3",board=dict(revision=4,images={},released=True),
                 segment_mode=True,segment_workers=[request],episodes=[episode])
        segment_versions.history(run,episode,job).update(
            items=[dict(id=old,number=1),dict(id=selected,number=2)],selected=selected,last_number=2)
        base=f"/api/projects/{pid}/productions/{rid}/episodes/{eid}/jobs/0/versions"
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            with TestClient(create_app(),base_url="http://localhost") as client:
                manager=Production(ProjectStore(Path(tmp)))
                self.bind_test_video(manager,run)
                with manager.store.connect() as conn:
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
                folder=manager.root/rid/eid
                folder.mkdir(parents=True)
                for version in (old,selected):
                    segment_versions.file_for(folder,version).write_bytes(b"archived video")
                (folder/"native-0.mp4").write_bytes(b"new video")
                batch=video_work.Checkpoints(manager,run)
                worker=video_work.VideoTake(batch,episode,0,request)
                stale_run=deepcopy(run)

                for version,action in ((selected,"delete"),(old,"use")):
                    self.assertEqual(client.post(f"{base}/{version}/{action}",json=dict(revision=4)).status_code,409)
                result=client.post(f"{base}/{old}/delete",json=dict(revision=4)).raise_for_status().json()
                self.assertTrue(result["can_delete_unselected_video_versions"])
                self.assertEqual(result["episodes"][0]["jobs"][0]["versions"]["selected"],selected)
                self.assertFalse(segment_versions.file_for(folder,old).exists())
                self.assertTrue(segment_versions.file_for(folder,selected).exists())

                manager.save(stale_run)
                stale_episode=stale_run["episodes"][0]
                library=segment_versions.history(stale_run,stale_episode,stale_episode["jobs"][0])
                self.assertEqual([take["id"] for take in library["items"]],[selected])
                segment_versions.archive(worker.run,worker.episode,worker.job,folder,0,new)
                worker.save(worker.run)
                self.assertEqual(run["board"]["revision"],5)
                library=segment_versions.history(run,episode,job)
                self.assertEqual([take["id"] for take in library["items"]],[selected,new])
                self.assertEqual((library["selected"],library["last_number"]),(new,3))
                self.assertEqual(job["task"],"active-task")
                client.get(f"{base}/{new}/file").raise_for_status()
                self.assertEqual(client.get(f"{base}/{old}/file").status_code,404)

    def test_duration_warning_does_not_block_any_video_generation_scope(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            pid,rid,eid=[str(uuid4()) for _ in range(3)]
            text="I have been waiting here for the last two hours."
            ep=dict(id=eid,position=1,stage="prepared",audio=True,
                    clips=[dict(start=0,frames=24,source_reading=dict(camera="固定",story="对话",opening="站立",
                                                                   change="转头",closing="站定"))],
                    lines=[dict(start=.1,end=.8,speaker="角色",text=text,speech_fit=dict(fits=False))],
                    jobs=[dict(start=0,frames=24,duration=4,shots=[0],asset_ids=[],prompt=text)])
            run=dict(id=rid,project_id=pid,state="storyboard_review",pipeline="native_av",
                     country="US",locale="en-US",video_family="seedance-2.0",storyboard_format=native_av.STORYBOARD_FORMAT,
                     board=dict(released=True,shared=True,revision=1,images={}),agent=dict(phase="production",assets=[],events=[]),
                     episodes=[ep])
            base=f"/api/projects/{pid}/productions/{rid}"
            with TestClient(create_app(),base_url="http://localhost") as client,patch.object(Production,"launch") as launch:
                self.bind_test_video(Production(ProjectStore(Path(tmp))),run)
                with closing(sqlite3.connect(Path(tmp)/"projects.sqlite3")) as conn:
                    with conn:
                        conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"短剧"))
                        conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"test",run["state"],json.dumps(run)))
                    for path,body in ((f"/episodes/{eid}/jobs/0/versions",{}),("/agent",dict(action="confirm_storyboard",
                                      episode_ids=[eid])),("/agent",dict(action="confirm_storyboard",episode_ids=[]))):
                        with self.subTest(path=path,body=body):
                            before=client.get(base.rsplit("/",1)[0]).raise_for_status().json()
                            self.assertEqual(before[0]["episodes"][0]["dialogue_issue_details"][0]["cause"],"duration")
                            result=client.post(base+path,json=dict(revision=1,**body))
                            self.assertLess(result.status_code,300,result.text)
                            self.assertEqual(result.json()["state"],"queued")
                            with conn:
                                conn.execute("UPDATE productions SET state=?,document=? WHERE id=?",
                                             (run["state"],json.dumps(run),rid))
                    # A missing approved reference is returned before any worker can start.
                    prop=str(uuid4())
                    ep["jobs"][0]["asset_ids"]=[prop]
                    run["board"]["images"][prop]=dict(id=prop,kind="props",name="冲印旧照片",status="waiting_base")
                    with conn:
                        Production.write(conn,run)
                    for route,body in ((f"/episodes/{eid}/jobs/0/versions",{}),
                                       ("/agent",dict(action="confirm_storyboard",episode_ids=[eid]))):
                        response=client.post(base+route,json=dict(revision=1,**body))
                        self.assertEqual(response.status_code,409)
                        self.assertIn("冲印旧照片",response.json()["detail"])
                    self.assertEqual(Production.read(conn,rid,pid),run)
                self.assertEqual(launch.call_count,3)

    def test_saved_keys_are_encrypted_and_bound_to_endpoint(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp}):
            with TestClient(create_app(),base_url="http://localhost") as c:
                url="/api/production/services"
                config=c.get(url).json()["profile"]
                first=c.put(url,json={**config,"ark_key":"private-test-key","seedream_model":"ep-image"}).raise_for_status().json()
                self.assertTrue(first["configured"]["ark"])
                self.assertNotIn("private-test-key",json.dumps(first))
                self.assertNotIn(b"private-test-key",(Path(tmp)/"projects.sqlite3").read_bytes())
                saved=c.put(url,json={**first["profile"],"ark_base":"https://example.test/v3"}).json()
                self.assertFalse(saved["configured"]["ark"])

    def test_global_video_concurrency_settings_and_shared_slots(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event,Lock
        from video_studio.video_work import video_slot

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            root=Path(tmp)
            manager=Production(ProjectStore(root))
            legacy=MediaProfile(seedance_20_model="old-model")
            legacy.video_concurrency_limits[legacy.concurrency_key()]=3
            with manager.store.connect() as conn:
                conn.execute("DELETE FROM video_generation_settings")
                conn.execute("INSERT INTO media_profile (id,document) VALUES (1,?)",(legacy.model_dump_json(),))
            with TestClient(create_app(),base_url="http://localhost") as client:
                path="/api/production/video-generation-settings"
                self.assertEqual(client.get(path).json()["limit"],3)
                self.assertEqual(client.put(path,json={"limit":0}).status_code,422)
                services="/api/production/services"
                saved=client.patch(services,json={"seedance_20_model":"new-model"}).raise_for_status().json()
                self.assertEqual(set(saved["video_concurrency"]["limits"].values()),{3})

                release,full,another=Event(),Event(),Event()
                lock=Lock()
                entered=[]
                def task(model):
                    with video_slot(root,manager.video_concurrency):
                        with lock:
                            entered.append(model)
                            if len(entered)==3:full.set()
                            if model=="another-model":another.set()
                        if not release.wait(8):raise RuntimeError("test video release timed out")

                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures=[pool.submit(task,"new-model") for _ in range(3)]
                    try:
                        self.assertTrue(full.wait(4))
                        futures.append(pool.submit(task,"another-model"))
                        self.assertFalse(another.wait(.4))
                        self.assertEqual(client.put(path,json={"limit":4}).raise_for_status().json()["limit"],4)
                        self.assertTrue(another.wait(4))
                    finally:
                        release.set()
                    for future in futures:future.result()
                self.assertEqual(Production(manager.store).video_concurrency(),4)

    def test_one_interrupted_manual_take_resumes_without_resubmitting_other_takes(self):
        from threading import Lock
        from video_studio import segment_versions, video_work
        from video_studio.productions import Resume

        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp))
            manager=Production(store)
            pid,rid,eid,first,second=(str(uuid4()) for _ in range(5))
            ep=dict(id=eid,position=1,stage="prepared",clips=[dict(start=i*24,frames=24) for i in range(2)],
                    jobs=[dict(start=i*24,frames=24,duration=4,shots=[i],asset_ids=[]) for i in range(2)])
            run=dict(id=rid,project_id=pid,state="queued",pipeline="native_av",video_family="seedance-2.0",
                     country="MX",locale="es-MX",board=dict(released=True,revision=1,images={}),episodes=[ep],
                     segment_mode=True,segment_queue=[dict(id=key,episode=eid,start=i*24)
                                                     for i,key in enumerate((first,second))])
            self.bind_test_video(manager,run)
            with store.connect() as conn:
                conn.execute("INSERT INTO projects (id,title) VALUES (?,?)",(pid,"短剧"))
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"takes",run["state"],json.dumps(run)))
            attempts=[]
            lock=Lock()
            def fake_render(checkpoint,local_run,local_ep,_folder,job,index,_cues,_services):
                with lock:
                    attempts.append((index,bool(job.get("task"))))
                first_call=not job.get("task")
                if first_call:
                    checkpoint.submit_once(local_run,job,"task",lambda:f"provider-{index}")
                if index==0 and first_call:
                    raise ServiceFailure("暂时无法查询")
                library=segment_versions.history(local_run,local_ep,job)
                key=local_run["segment_request"]["id"]
                library.update(items=[dict(id=key,number=1)],selected=key,last_number=1)
                job["done"]=True
            with patch.object(native_av,"render_job",side_effect=fake_render),patch.object(manager,"launch"):
                video_work.render_requests(manager,run,manager.root/rid)
                self.assertEqual(run["state"],"failed")
                self.assertEqual(ep["jobs"][0]["task"],"provider-0")
                self.assertEqual(segment_versions.history(run,ep,ep["jobs"][1])["selected"],second)
                manager.resume(pid,rid,Resume())
                with store.connect() as conn:
                    resumed=manager.read(conn,rid,pid)
                video_work.render_requests(manager,resumed,manager.root/rid)
            self.assertEqual(resumed["state"],"storyboard_review")
            self.assertCountEqual(attempts,[(0,False),(1,False),(0,True)])
            ep=resumed["episodes"][0]
            self.assertEqual([segment_versions.history(resumed,ep,job)["selected"] for job in ep["jobs"]],[first,second])

    def test_scene_cut_shorter_than_two_seconds(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);raw=root/"test.mp4";work=root/"work";work.mkdir()
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=black:s=128x96:r=24:d=1",
                "-f","lavfi","-i","color=white:s=128x96:r=24:d=1","-filter_complex","[0:v][1:v]concat=n=2:v=1:a=0",
                "-c:v","libx264",str(raw)],check=True)
            ep=render_media.prepare(raw,work)
            self.assertEqual(ep["clips"],[dict(start=0,frames=24),dict(start=24,frames=24)])

    def test_submit_timeout_releases_the_submission_checkpoint(self):
        from types import SimpleNamespace
        checkpoints=[]
        job={}
        manager=SimpleNamespace(save=lambda _:checkpoints.append(job.copy()))
        def fail():raise httpx.ReadTimeout("lost receipt")
        with self.assertRaisesRegex(SubmissionFailure,"视频生成请求超时"):
            Production.submit_once(manager,{},job,"task",fail)
        self.assertEqual(checkpoints,[{"submitting":"task"},{}])

    def test_legacy_video_timeout_unblocks_manual_generation(self):
        job=dict(start=0,submitting="task")
        run=dict(state="uncertain",episodes=[dict(id="episode",jobs=[job])],
                 segment_mode=True,segment_return_state="storyboard_review",
                 segment_workers=[dict(episode="episode",start=0,status="uncertain")])
        Production.recover_uncertain(run)
        self.assertEqual(run["state"],"storyboard_review")
        self.assertFalse(video_work.manual(run))
        self.assertNotIn("submitting",job)
        self.assertIn("重新生成",job["segment_error"])

    def test_bulk_video_timeout_does_not_stop_the_next_segment(self):
        from types import SimpleNamespace

        run=dict(state="running",episodes=[dict(stage="prepared",jobs=[{},{}])])
        attempts=[]
        def render(take,_directory,_services):
            attempts.append(take.index)
            if take.index==0:
                raise SubmissionFailure("视频生成请求超时")
            take.original["jobs"][take.index]["done"]=True
        services=SimpleNamespace(profile=SimpleNamespace(uses_seedance_asset_library=lambda:False))
        with patch.object(video_work.VideoTake,"render",autospec=True,side_effect=render):
            with self.assertRaisesRegex(SubmissionFailure,"视频生成请求超时"):
                video_work.render_scope(SimpleNamespace(root=Path("."),video_concurrency=lambda:1),
                                        run,None,run["episodes"],services)
        self.assertEqual(attempts,[0,1])
        self.assertTrue(run["episodes"][0]["jobs"][1]["done"])

    def test_release_requires_approved_design(self):
        run={"state":"design","episodes":[],"board":{"shared":True,"revision":2,"images":{
            "a":{"kind":"characters","status":"ready"}}}}
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            storyboard.edit(run,storyboard.DesignEdit(revision=2,action="release"))

    def test_saved_assets_waiting_for_speech_move_to_image_planning(self):
        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp))
            manager=Production(store)
            pid,rid,eid=(str(uuid4()) for _ in range(3))
            run=dict(id=rid,project_id=pid,pipeline="native_av",state="needs_services",missing=["speech"],
                locale="es-MX",country="MX",video_family="seedance-2.0",
                episodes=[dict(id=eid,audio=True,clips=[dict(start=0,frames=24)],source_lines=[])],
                board=dict(released=False,revision=2,shared=True,images={}),
                agent=dict(phase="planning",inventory_complete=True,assets=[dict(candidate="room")]))
            with store.connect() as c:
                c.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"test"))
                c.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"old",run["state"],json.dumps(run)))
            Production(store)
            Production(store)
            with store.connect() as c:
                saved=manager.read(c,rid,pid)
            self.assertEqual((saved["state"],saved["agent"]["phase"]),("design","plan"))
            self.assertEqual(saved["agent"]["assets"],run["agent"]["assets"])
            self.assertEqual(saved["missing"],[])
            self.assertEqual(saved["board"]["revision"],3)
            self.assertEqual(saved["episodes"][0]["source_lines"],[])
            self.assertFalse(saved.get("dialogue_plan_pending"))

    def test_unsubmitted_local_plan_is_replaced_and_archived_without_a_model_call(self):
        from video_studio.art_direction import ArtDirection
        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp)); manager=Production(store)
            pid,rid,eid=(str(uuid4()) for _ in range(3))
            run=dict(id=rid,project_id=pid,state="needs_services",locale="es-MX",country="MX",art_direction=ArtDirection().model_dump(),
                episodes=[dict(id=eid,clips=[dict(start=0,frames=24)])],board=dict(released=False,revision=2,shared=True,images={
                    "fake":{"status":"pending"}}),agent=dict(vision=False,phase="art"))
            with store.connect() as c:
                c.execute("INSERT INTO projects(id,title) VALUES (?,?)",(pid,"test"))
                c.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"old",run["state"],json.dumps(run)))
            Production(store);Production(store)
            with store.connect() as c:
                new=manager.read(c,rid,pid)
                self.assertEqual(new["state"],"needs_model")
                self.assertTrue(new["agent"]["vision"])
                self.assertEqual(new["board"]["images"],{})
                self.assertEqual(json.loads(c.execute("select document from prior_production_plans").fetchone()[0]),run)
