import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
from pydantic import ValidationError

from video_studio.admin import create_app
from video_studio.h3_segment import H3SegmentPrompt
from video_studio.llm_usage import check_run_active
from video_studio.model_errors import schema_details
from video_studio.model_text import read_model_text
from video_studio.projects import ProjectStore
from video_studio import script_versions
from video_studio.render_media import probe
from video_studio.render_services import MediaServices, ServiceFailure
from video_studio.script_drama import ScriptDrama, ScriptImport, ShotEdit
from video_studio.script_segments import arrange_shots
from video_studio.script_plan import ScriptBreakdown, ShootingPlan, ShootingSequence, read_script, relevant_assets, slice_script


SCRIPT = """第1集
1–1 夜 外 街道/住处
人物：林夕
△街灯逐盏熄灭。
林夕：（VO）夜已经深了。
第2集
2-1 清晨 外 街道
△林夕推开街边的门。
"""

FIRST_PLAN = """[assets.1]
name: 林夕
kind: character
description: 短发，穿深蓝风衣。
[shots.1]
title: 街灯熄灭
end_line: 4
seconds: 4
references: 林夕
direction: 夜间空街，固定机位望向逐盏熄灭的路灯。
[shots.1.dialogue.1]
speaker: 林夕
text: 夜已经深了。
mode: voiceover
"""

GUIDED_PLAN = """[staging]
camera: 路口平视远景，路灯沿左侧纵深排列。
movement: 固定机位，焦点保持在街道中段。
ending: 远处最后一盏灯熄灭，空街入暗。
[staging.beats.1]
at: 0
action: 前景路灯熄灭。
[staging.beats.2]
at: 1.8
action: 暗区沿街道向远处延伸。
[dialogue.1]
speaker: 林夕
text: 夜已经深了。
mode: voiceover
start: 0.5
end: 2.6
delivery: 低声缓慢
"""

SECOND_PLAN = """assets: none
[shots.1]
title: 清晨的门
end_line: 2
seconds: 4
references: 林夕
dialogue: none
direction: 近景，林夕推开街边的门，晨光照亮门廊。
"""


class ScriptImportTests(unittest.TestCase):
    def test_docx_and_text_preserve_scene_and_voiceover(self):
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            paragraphs = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in SCRIPT.splitlines())
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                             f"<w:body>{paragraphs}</w:body></w:document>")
        self.assertEqual(read_script("剧本.docx", data.getvalue()), SCRIPT.strip())
        self.assertEqual(read_script("剧本.txt", SCRIPT.encode("gb18030")), SCRIPT.strip())
        episodes = slice_script(SCRIPT)
        self.assertEqual([ep["title"] for ep in episodes], ["第1集", "第2集"])
        context = dict(source_lines=[dict(text=line) for line in episodes[0]["chunks"][0]], assets=[])
        plan = read_model_text(ScriptBreakdown, FIRST_PLAN, context)
        self.assertEqual(plan.shots[0].dialogue[0].mode, "voiceover")
        with self.assertRaises(ValidationError):
            read_model_text(ScriptBreakdown, FIRST_PLAN.replace("mode: voiceover", "mode: onscreen"), context)
        with self.assertRaises(ValidationError):
            read_model_text(ScriptBreakdown, FIRST_PLAN.replace("end_line: 4", "end_line: 3"), context)
        with self.assertRaises(ValueError):
            read_script("剧本.docx", b"invalid")

    def test_long_unlabelled_script_is_one_episode_with_all_passages(self):
        lines = [f"△镜头跟随林夕穿过第 {number} 个地点。" for number in range(260)]
        episodes = slice_script("\n".join(lines))
        self.assertEqual(len(episodes), 1)
        self.assertEqual(len(episodes[0]["chunks"]), 1)
        self.assertEqual([line for chunk in episodes[0]["chunks"] for line in chunk], lines)
        plan = "\n".join(
            SECOND_PLAN.split("\n",1)[1].replace("shots.1",f"shots.{number}").replace("end_line: 2",f"end_line: {number}")
            .replace("references: 林夕","references: none")
            for number in range(1,41)
        )
        self.assertEqual(len(read_model_text(ScriptBreakdown, plan,
            dict(source_lines=[dict(text=line) for line in lines[:40]], assets=[])).shots), 40)

    def test_multi_beat_actions_can_be_assigned_to_distinct_shots(self):
        episodes = slice_script("第1集\n1–1 夜 外 街道/屋外\n△公交车驶过街道。镜头抬高，停在窗外。")
        self.assertEqual(episodes[0]["chunks"], [
            ["1–1 夜 外 街道/屋外", "△公交车驶过街道。", "镜头抬高，停在窗外。"],
        ])

    def test_staging_and_cue_times_are_required_and_ordered(self):
        context = dict(seconds=4,dialogue=[dict(speaker="林夕",mode="voiceover",text="夜已经深了。")])
        for before, after in [("at: 1.8", "at: 0"), ("at: 1.8","at: 4"), ("end: 2.6","end: 0.5"),
                              ("end: 2.6","end: 4.5"), ("movement:", "direction:"), ("voiceover","onscreen"),
                              ("林夕","他"), ("夜已经深了。","天黑了。")]:
            with self.assertRaises(ValidationError):
                read_model_text(ShootingPlan, GUIDED_PLAN.replace(before,after), context)
        edited = read_model_text(ShootingPlan, GUIDED_PLAN, context).model_dump(exclude={"visual_style"})
        edited["seconds"] = 4
        self.assertIn("1.8–4 秒", ShotEdit(**edited).staging.describe(4))
        edited["dialogue"][0]["end"] = 5
        with self.assertRaises(ValidationError):
            ShotEdit(**edited)

    def test_h3_directed_single_take_binds_costumes_and_shared_speech(self):
        shot = dict(seconds=5, source="△两人站起来。", staging=dict(
            camera="过道低机位，赵雨在左，马忠在右。", movement="随两人起身上仰，站稳后停住。",
            beats=[dict(at=0,action="赵雨和马忠同时前倾。"),dict(at=1.2,action="两人同时站起。"),
                   dict(at=3.4,action="眉头收紧，视线定住。")], ending="保持双人中景。"),
            dialogue=[dict(start=3.6,end=4.5,speaker="赵雨、马忠",mode="onscreen",text="到了！",delivery="低声齐说")])
        run = dict(video_family="minimax-h3",language="zh-CN",style="电影感",ratio="9:16")
        assets = [dict(name="公交车车厢",kind="location"), dict(name="赵雨／外套",kind="outfit"),
                  dict(name="马忠",kind="character")]
        prompt = ScriptDrama.make_prompt(run,shot,assets)
        self.assertNotIn(shot["source"],prompt)
        self.assertIn("<Subject 1> is 赵雨 from <Picture 2>",prompt)
        self.assertIn("<Subject 2> is 马忠 from <Picture 3>",prompt)
        self.assertIn("<Subject 1>在左，<Subject 2>在右",prompt)
        self.assertIn("From 00:01.200 to 00:03.400",prompt)
        self.assertIn("From 00:03.600 to 00:04.500, (低声齐说) <Subject 1> and <Subject 2> speak in unison",prompt)
        self.assertEqual(prompt.count("到了！"),1)
        context = dict(shots=[dict(time="00:00.000",end="00:05.000",required_interior_times=2)],
                       dialogue=[dict(tag="<d>[Chinese] 到了！</d>",start="00:03.600",end="00:04.500")],
                       references=[dict(label=f"<Picture {i}>") for i in range(1,4)])
        self.assertEqual(H3SegmentPrompt.parse_model_text(prompt,context).text,prompt)
        shot["dialogue"][0].update(speaker="赵雨")
        context["dialogue"][0].update(speaker="赵雨", speaker_references=[context["references"][1]])
        single = ScriptDrama.make_prompt(run,shot,assets)
        self.assertEqual(H3SegmentPrompt.parse_model_text(single,context).text,single)
        shot["dialogue"][0].update(speaker="王诚",mode="voiceover",text="马忠到了！")
        vo = ScriptDrama.make_prompt(run,shot,assets[:1])
        self.assertNotIn("<Subject",vo)
        self.assertIn("王诚 (voice-over narration, no lip motion)",vo)
        self.assertIn("<d>[Chinese] 马忠到了！</d>",vo)
        seedance = ScriptDrama.make_prompt(dict(run,video_family="seedance-2.0"),shot,assets)
        self.assertIn("@图片2在左，@图片3在右",seedance)
        self.assertIn("镜头 1（0–5 秒）",seedance)
        self.assertIn("王诚（旁白，低声齐说）说",seedance)
        self.assertIn("“马忠到了！”",seedance)
        self.assertNotIn("<Subject", seedance)

    def test_accepts_500000_characters_without_truncation(self):
        script = "剧" * 500_000
        imported = read_script("剧本.txt", script.encode())
        edit = ScriptImport(id=uuid4(), title="长剧本", script=imported)
        episodes = slice_script(edit.script)
        self.assertEqual("".join(line for chunk in episodes[0]["chunks"] for line in chunk), script)
        too_long = script + "剧"
        with self.assertRaisesRegex(ValueError, "500,000"):
            read_script("剧本.txt", too_long.encode())
        with self.assertRaises(ValidationError):
            ScriptImport(id=edit.id, title=edit.title, script=too_long)

    def test_storyboarding_passes_only_named_assets_and_current_scene_continuity(self):
        assets = [dict(id=1, name="林夕", kind="character", description="蓝风衣"),
                  dict(id=2, name="蓝灯", kind="prop", description="玻璃台灯"),
                  dict(id=3, name="公交总站", kind="location", description="候车厅")]
        previous = dict(references=[2])
        matching = relevant_assets(assets, ["林夕接起电话。"], previous)
        self.assertEqual([asset["name"] for asset in matching], ["林夕","蓝灯"])
        new_scene = relevant_assets(assets, ["2-2 夜 内 客厅","林夕接起电话。"], previous)
        self.assertEqual([asset["name"] for asset in new_scene], ["林夕"])


class ScriptLookTests(unittest.TestCase):
    def test_character_and_outfit_templates_use_project_art_style(self):
        for kind in ("character", "outfit"):
            for style, photographic in [
                ("真人实拍，电影感", True), ("Cinematic live action", True),
                ("二维手绘动画，真人比例", False), ("非真人实拍，电影感", False), ("电影感", False),
            ]:
                with self.subTest(kind=kind, style=style):
                    prompt = ScriptDrama.asset_template({"style":style}, kind)
                    self.assertTrue(prompt.startswith(f"Visual style: {style}\n"))
                    self.assertIn("EXACTLY FOUR views", prompt)
                    self.assertIn("pure white", prompt)
                    self.assertEqual("photographic character turnaround" in prompt, photographic)
                    self.assertEqual("realistic skin texture" in prompt, photographic)

    def test_progress_save_preserves_edits_to_future_shots(self):
        with TemporaryDirectory() as folder:
            manager = ScriptDrama(ProjectStore(Path(folder)),None)
            key = str(uuid4())
            worker = dict(id=key,state="running",phase="render",active_shot=dict(episode=1,shot=1),
                          episodes=[dict(shots=[dict(number=1),dict(number=2)])])
            saved = json.loads(json.dumps(worker))
            saved["episodes"][0]["shots"][1].update(prompt_revision=1,custom_prompt="新提示词")
            with manager.store.connect() as conn:
                conn.execute("INSERT INTO script_dramas(id,title,state,script,document) VALUES(?,?,?,?,?)",
                             (key,"剧本","running","test",json.dumps(saved)))
            manager.save(worker)
            first,second = worker["episodes"][0]["shots"]
            self.assertFalse(manager.can_edit_video(worker,1,first))
            self.assertTrue(manager.can_edit_video(worker,1,second))
            self.assertEqual(second["custom_prompt"],"新提示词")


    def test_default_outfit_is_reused_and_manual_outfit_only_replaces_selected_shots(self):
        key = str(uuid4())
        url = "/api/script-dramas/" + key
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch.object(ScriptDrama, "launch"),
              TestClient(create_app(), base_url="http://localhost") as client):
            client.post("/api/script-dramas", json=dict(id=key, title="测试", script=SCRIPT))
            with ProjectStore(Path(folder)).connect() as conn:
                run = json.loads(ScriptDrama.record(conn, key)["document"])
                run.update(state="review", assets=[dict(id=1, kind="character", name="林夕", description="短发")])
                for episode in run["episodes"]:
                    episode["shots"] = [dict(number=1, references=[1], dialogue=[])]
                ScriptDrama.finalize_looks(run)
                self.assertEqual([e["shots"][0]["references"] for e in run["episodes"]], [[2],[2]])
                self.assertEqual(run["assets"][1]["parent"], 1)
                ScriptDrama.write(conn, run)
            edit = dict(name="夜行装", description="黑色外套", shots=[[2,1]])
            changed = client.post(url+"/assets/1/outfits", json=edit).json()
            self.assertEqual([e["shots"][0]["references"] for e in changed["episodes"]], [[2],[3]])
            self.assertEqual(changed["assets"][2]["parent"], 1)
            self.assertEqual(client.post(url+"/assets/1/outfits", json=edit).status_code, 409)
            self.assertEqual(client.post(url+"/prepare-assets", json={"asset_id":3}).status_code, 409)


class ScriptDeletionTests(unittest.TestCase):
    def test_cancelling_a_paused_run_keeps_finished_work_and_disables_resume(self):
        key = str(uuid4())
        url = "/api/script-dramas/" + key
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch.object(ScriptDrama, "launch"),
              TestClient(create_app(), base_url="http://localhost") as client):
            client.post("/api/script-dramas", json=dict(id=key, title="剧本", script=SCRIPT))
            store = ProjectStore(Path(folder))
            saved = store.path / "script-dramas" / key / "episode-1" / "shot-1.mp4"
            saved.parent.mkdir(parents=True)
            saved.write_bytes(b"fixture")
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn,key)["document"])
                run.update(state="stopped", phase="render")
                run["episodes"][0]["shots"] = [dict(number=1,frames=96,references=[],dialogue=[],task="finished")]
                run["episodes"][1]["shots"] = [dict(number=1,references=[],dialogue=[],task="pending")]
                ScriptDrama.write(conn,run)
            response = client.post(url+"/cancel")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["state"], "cancelled")
            self.assertTrue(saved.is_file())
            self.assertEqual(client.get(url+"/source").status_code, 200)
            self.assertEqual(client.post(url+"/resume").status_code, 409)
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn,key)["document"])
                self.assertEqual(run["episodes"][0]["shots"][0]["task"], "finished")
                self.assertNotIn("task",run["episodes"][1]["shots"][0])
                self.assertEqual(run["abandoned_video_tasks"], ["pending"])

    def test_missing_images_block_resume_and_new_asset_work_does_not_revive_cancelled_render(self):
        key = str(uuid4())
        url = "/api/script-dramas/" + key
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch.object(ScriptDrama, "launch"),
              TestClient(create_app(), base_url="http://localhost") as client):
            client.post("/api/script-dramas", json=dict(id=key, title="剧本", script=SCRIPT))
            store = ProjectStore(Path(folder))
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn, key)["document"])
                run.update(state="stopped", phase="render", render_scope=dict(episode=1),
                           assets=[dict(id=1, name="街道", ready=True, approved=True)])
                run["episodes"][0]["shots"] = [dict(number=1, references=[1], dialogue=[])]
                ScriptDrama.write(conn, run)
            asset = client.get(url).json()["assets"][0]
            self.assertFalse(asset["ready"] or asset["approved"])
            self.assertEqual(client.post(url+"/resume").status_code, 409)
            self.assertEqual(client.post(url+"/cancel").status_code, 200)
            self.assertEqual(client.post(url+"/prepare-assets", json=dict(episode=1)).status_code, 200)
            with store.connect() as conn:
                self.assertNotIn("asset_return", json.loads(ScriptDrama.record(conn, key)["document"]))

    def test_can_delete_paused_drama_without_removing_another_project(self):
        project, other = str(uuid4()), str(uuid4())
        started = Event()
        release = Event()
        url = "/api/script-dramas/" + project

        def plan(_manager, run):
            if run["id"] == project:
                started.set()
                if not release.wait(5):
                    raise AssertionError("The paused job was not released")
                check_run_active()

        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch.object(ScriptDrama, "plan", plan),
              TestClient(create_app(), base_url="http://localhost") as client):
            try:
                for identifier in (project, other):
                    response = client.post("/api/script-dramas", json=dict(id=identifier, title="剧本", script=SCRIPT))
                    self.assertEqual(response.status_code, 201)
                self.assertTrue(started.wait(5))
                directory = Path(folder) / "script-dramas" / project
                (directory / "asset-1.image").write_bytes(b"fixture")
                self.assertEqual(client.delete(url).status_code, 409)
                self.assertEqual(client.post(url+"/stop").status_code, 200)
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = client.get(url).json()["state"]
                if state == "stopped" and client.delete(url).status_code == 204:
                    break
                time.sleep(.02)
            else:
                self.fail("Paused project was not deleted")
            self.assertFalse(directory.exists())
            self.assertFalse((Path(folder) / "script-drama-trash" / project).exists())
            self.assertEqual(client.get(url+"/source").status_code, 404)
            self.assertEqual(client.post(url+"/resume").status_code, 404)
            self.assertEqual(client.delete(url).status_code, 204)
            self.assertEqual([item["id"] for item in client.get("/api/script-dramas").json()], [other])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
class ScriptWorkflowTests(unittest.TestCase):
    def wait_for(self, client, project, state):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            run = client.get(project).json()
            if run["state"] == state:
                return run
            if run["state"] not in {"queued", "running"}:
                break
            time.sleep(.04)
        self.fail(f"Expected {state}, got {run['state']}: {run.get('error') or run.get('message')}")

    def test_active_render_accepts_other_segments_and_resume_keeps_queue(self):
        key, preset = str(uuid4()), str(uuid4())
        url = "/api/script-dramas/" + key
        started, release = Event(), Event()
        attempts = []
        settings = dict(video_family="seedance-2.0", video_configuration={"id": preset}, video_snapshot={},
                        video_model="test-video", video_resolution="480p")

        def render(_manager, run, shot, destination, *_args):
            attempts.append(shot["number"])
            if len(attempts) == 1:
                started.set()
                self.assertTrue(release.wait(8))
                raise ServiceFailure("模拟连接中断")
            destination.write_bytes(b"mock video")
            shot.update(task=f"mock-{shot['number']}", frames=96)
            if shot.get("retaking"):
                script_versions.finish_retake(run, run["episodes"][0], shot)
            _manager.save(run)

        profile = Mock()
        profile.uses_seedance_asset_library.return_value = False
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch("video_studio.productions.Production.video_services"),
              patch.object(ScriptDrama,"generation_connections",return_value=(profile, {})),
              patch.object(ScriptDrama,"video_settings",return_value=settings),
              patch.object(ScriptDrama,"render_shot",render),
              TestClient(create_app(),base_url="http://localhost") as client):
            with patch.object(ScriptDrama,"launch"):
                self.assertEqual(client.post("/api/script-dramas",json=dict(id=key,title="测试",script=SCRIPT)).status_code,201)
            store = ProjectStore(Path(folder))
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn,key)["document"])
                run.update(state="review", **settings)
                run["episodes"][0]["shots"] = [
                    dict(number=i,title=f"第{i}段",source="原文",direction="调度",seconds=4,dialogue=[],
                         references=[],no_reference_confirmed=True,prompt_prepared=i<4)
                    for i in range(1,6)]
                run["episodes"][0]["shots"][4]["frames"] = 96
                ScriptDrama.write(conn,run)
            old_video = Path(folder) / "script-dramas" / key / "episode-1" / "shot-5.mp4"
            old_video.parent.mkdir(parents=True)
            old_video.write_bytes(b"original version")
            def generate(number):
                return client.post(url+"/generate",json=dict(episode=1,shot=number,preset_id=preset,resolution="480p"))
            try:
                self.assertEqual(generate(1).status_code,200)
                self.assertTrue(started.wait(5))
                self.assertFalse(client.get(url).json()["episodes"][0]["shots"][0]["can_queue_video"])
                self.assertEqual(generate(4).status_code,409)
                self.assertEqual(generate(2).status_code,200)
                self.assertEqual(generate(2).json()["render_queue"],[dict(episode=1,shot=2)])
            finally:
                release.set()
            failed = self.wait_for(client,url,"failed")
            self.assertEqual(failed["render_queue"],[dict(episode=1,shot=2)])
            self.assertEqual(generate(3).status_code,200)
            retry = dict(episode=1,shot=5,preset_id=preset,resolution="480p",retake=True,revision=0)
            self.assertEqual(client.post(url+"/generate",json=retry).status_code,200)
            self.assertEqual(client.post(url+"/resume").status_code,200)
            done = self.wait_for(client,url,"review")
            self.assertEqual([s.get("frames") for s in done["episodes"][0]["shots"]],[96,96,96,None,96])
            self.assertEqual(done["episodes"][0]["shots"][4]["versions"]["selected"],2)
            self.assertEqual(old_video.read_bytes(),b"original version")
            self.assertEqual(attempts,[1,1,2,3,5])

    def test_ready_segment_renders_while_other_prompts_are_running(self):
        key, preset = str(uuid4()), str(uuid4())
        url = "/api/script-dramas/" + key
        writing, release, video_saved = Event(), Event(), Event()
        video_started, release_video, queued_video_saved = Event(), Event(), Event()
        video_calls = []
        settings = dict(video_family="seedance-2.0", video_configuration={"id": preset},
                        video_snapshot={}, video_model="test-video", video_resolution="480p")

        def analyze(_manager, _config, _run, shot, _assets, _folder, _previous):
            writing.set()
            self.assertTrue(release.wait(8))
            if shot["number"] == 3:
                raise ServiceFailure("第三段提示词失败")
            return dict(direction="新调度")

        def render(_manager, run, shot, destination, *_args, save=None):
            video_calls.append(shot["number"])
            if shot["number"] == 1:
                video_started.set()
                self.assertTrue(release_video.wait(8))
            shot.update(task=f"mock-{shot['number']}", sent_prompt="已提交的提示词", frames=96)
            destination.write_bytes(b"mock video")
            save(run)
            video_saved.set()
            if shot["number"] == 4:
                queued_video_saved.set()

        video_profile = Mock()
        video_profile.uses_seedance_asset_library.return_value = False
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch("video_studio.productions.Production.model_config"),
              patch("video_studio.productions.Production.video_services"),
              patch.object(ScriptDrama, "video_settings", return_value=settings),
              patch.object(ScriptDrama, "generation_connections", return_value=(video_profile, {})),
              patch.object(ScriptDrama, "analyze_prompt", analyze),
              patch.object(ScriptDrama, "render_shot", render),
              TestClient(create_app(), base_url="http://localhost") as client):
            with patch.object(ScriptDrama, "launch"):
                self.assertEqual(client.post("/api/script-dramas", json=dict(id=key, title="测试", script=SCRIPT)).status_code, 201)
            with ProjectStore(Path(folder)).connect() as conn:
                run = json.loads(ScriptDrama.record(conn, key)["document"])
                run.update(state="review", **settings)
                run["episodes"][0].update(arranged_family="seedance-2.0", shots=[
                    dict(number=i,title=f"第{i}段",dialogue=[],source="原文",direction="调度",
                         seconds=4,references=[],no_reference_confirmed=True,prompt_prepared=i in {1,4})
                    for i in range(1,5)])
                ScriptDrama.write(conn, run)
            edit = dict(episode=1, shot=1, preset_id=preset, resolution="480p")
            try:
                self.assertEqual(client.post(url+"/prepare-prompts",json=dict(episode=1)).status_code,200)
                self.assertTrue(writing.wait(5))
                result = client.get(url).json()
                self.assertTrue(result["episodes"][0]["shots"][0]["can_generate_during_prompts"])
                self.assertEqual(client.post(url+"/generate",json={**edit,"shot":2}).status_code,409)
                self.assertEqual(client.post(url+"/generate",json=edit).status_code,200)
                self.assertTrue(video_started.wait(5))
                queued = client.post(url+"/generate",json={**edit,"shot":4})
                self.assertEqual(queued.status_code,200,queued.text)
                self.assertEqual(queued.json()["prompt_video_queue"],[dict(episode=1,shot=4)])
                release_video.set()
                self.assertTrue(queued_video_saved.wait(5))
                self.assertEqual(client.get(url+"/episodes/1/shots/1/video").content,b"mock video")
                self.assertEqual(client.get(url).json()["prompt_done"],0)
            finally:
                release_video.set()
                release.set()
            failed = self.wait_for(client, url, "failed")
            self.assertEqual(failed["error"],"第三段提示词失败")
            self.assertEqual(failed["prompt_done"],1)
            self.assertEqual(failed["episodes"][0]["shots"][0]["frames"],96)
            self.assertEqual(failed["prompt_video"]["state"],"complete")
            # A failed prompt batch can keep its checkpoint while another ready clip renders.
            video_saved.clear()
            self.assertEqual(client.post(url+"/generate",json={**edit,"shot":2}).status_code,200)
            self.assertTrue(video_saved.wait(5))
            final = self.wait_for(client, url, "failed")
            self.assertEqual(final["prompt_done"],1)
            self.assertEqual(final["error"],"第三段提示词失败")
            self.assertEqual(final["episodes"][0]["shots"][1]["frames"],96)
            self.assertEqual(video_calls,[1,4,2])

    def test_edit_asset_versions_pin_source_and_preserve_approved_references(self):
        key = str(uuid4())
        url = "/api/script-dramas/" + key
        changes = "只将上衣改为蓝色"
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR":folder}),
              TestClient(create_app(), base_url="http://localhost") as client):
            preset = client.put("/api/production/media-presets", json=dict(kind="image", name="fixture",
                connection=dict(base_url="https://example.com/v1", api_key="fake", image_provider="gpt-image", model="test")))
            client.post("/api/production/media-presets/"+preset.json()["id"]+"/activate").raise_for_status()
            with patch.object(ScriptDrama, "launch"):
                client.post("/api/script-dramas", json=dict(id=key, title="测试剧", script=SCRIPT)).raise_for_status()
            store = ProjectStore(Path(folder))
            directory = store.path / "script-dramas" / key
            directory.mkdir(exist_ok=True)
            original = directory / "asset-1.image"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=96x64",
                            "-frames:v", "1", str(original.with_suffix(".jpg"))], check=True)
            original.with_suffix(".jpg").rename(original)
            shutil.copyfile(original, directory / "asset-2.image")
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn, key)["document"])
                actor = dict(id=1, kind="character", name="林夕", description="短发", prompt="生成角色",
                             ready=True, approved=True, image_revision=1)
                outfit = dict(id=2, kind="outfit", name="风衣", description="灰色", parent=1,
                              ready=True, approved=True, image_revision=1)
                run.update(state="review", assets=[actor,outfit])
                run["episodes"][0]["shots"] = [dict(number=1, references=[2], dialogue=[], custom_prompt="旧分镜")]
                ScriptDrama.write(conn, run)

            def change(action, version, revision, note="", number=1):
                return client.post(f"{url}/assets/{number}/versions",
                    json=dict(action=action, revision=revision, image_revision=version, note=note))

            def generate(source, reference, prompt, size, destination):
                self.assertEqual((source, size), (None, (96,64)))
                self.assertIn(changes, prompt)
                self.assertIn("Apply only the changes", prompt)
                self.assertNotIn("生成角色", prompt)
                destination.write_bytes(reference.read_bytes() + b"edited")

            self.assertEqual(change("edit",1,0).status_code,422)
            self.assertEqual(change("edit",99,0,changes).status_code,409)
            with patch.object(MediaServices, "image", side_effect=generate) as draw:
                for version in (1,2):
                    change("edit",version,version-1,changes).raise_for_status()
                    result = self.wait_for(client, url, "review")
                    current, look = result["assets"]
                    self.assertTrue(current["approved"] and look["approved"])
                    self.assertEqual(current["image_revision"], 1)
                    self.assertFalse(result["episodes"][0]["shots"][0].get("prompt_stale"))
                self.assertEqual(draw.call_count,2)
            self.assertEqual(current["version_history"][0]["source_number"], 2)
            self.assertEqual(client.get(url+"/assets/1?v=3").content, original.read_bytes()+b"editededited")
            self.assertEqual(change("activate",3,0).status_code,409)
            switched = change("activate",3,2).raise_for_status().json()
            self.assertTrue(switched["episodes"][0]["shots"][0]["prompt_stale"])
            self.assertTrue(switched["assets"][1]["stale"])
            self.assertEqual(change("activate",1,1,number=2).status_code,409)
            self.assertEqual(change("delete",3,3).status_code,409)
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn, key)["document"])
            manager = ScriptDrama(store, Mock())
            manager.snapshot_references(directory, [run["assets"][0]])
            change("activate",1,3).raise_for_status()
            change("delete",3,4).raise_for_status()
            self.assertEqual(client.get(url+"/assets/1?v=3").status_code,404)
            self.assertEqual(client.get(url+"/assets/1/references/3").content,original.read_bytes()+b"editededited")
            restored = change("activate",1,2,number=2).raise_for_status().json()
            self.assertTrue(restored["assets"][1]["approved"])

    def test_independent_asset_edits_and_queued_redraws_survive_worker_writes(self):
        key = str(uuid4())
        url = "/api/script-dramas/" + key
        started, release = Event(), Event()
        calls = []

        def draw(_manager, services, destination, prompt, size, source):
            calls.append(prompt)
            if len(calls) == 1:
                started.set()
                self.assertTrue(release.wait(8))
            if "fail" in prompt:
                raise ServiceFailure("出图失败")
            destination.write_bytes(b"new")

        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}),
              patch.object(ScriptDrama, "render_image", draw),
              TestClient(create_app(), base_url="http://localhost") as client):
            preset = client.put("/api/production/media-presets", json=dict(kind="image", name="fixture",
                connection=dict(base_url="https://example.com/v1", api_key="fake", image_provider="gpt-image", model="test")))
            self.assertEqual(client.post("/api/production/media-presets/"+preset.json()["id"]+"/activate").status_code, 200)
            with patch.object(ScriptDrama, "launch"):
                client.post("/api/script-dramas", json=dict(id=key, title="剧本", script=SCRIPT))
            store = ProjectStore(Path(folder))
            directory = store.path / "script-dramas" / key
            directory.mkdir(exist_ok=True)
            with store.connect() as conn:
                run = json.loads(ScriptDrama.record(conn, key)["document"])
                run.update(state="review", assets=[dict(id=i, kind="prop", name=str(i), description="提示", ready=True)
                                                   for i in range(1, 5)])
                for i in range(1, 5):
                    (directory / f"asset-{i}.image").write_bytes(b"old")
                run["episodes"][0]["shots"] = [dict(number=1, references=[1,2,3,4], dialogue=[])]
                ScriptDrama.write(conn, run)

            def edit(number, prompt, generate=False, revision=0):
                return client.put(f"{url}/assets/{number}/prompt",
                                  json=dict(prompt=prompt, generate=generate, revision=revision))

            try:
                self.assertEqual(edit(1, "新版一", True).status_code, 200)
                self.assertTrue(started.wait(5))
                self.assertEqual(edit(1, "重复", True).status_code, 409)
                self.assertEqual(edit(2, "新版二", True).json()["asset_queue"], [1, 2])
                self.assertEqual(edit(3, "仅保存").status_code, 200)
                self.assertEqual(edit(3, "旧页面").status_code, 409)
                self.assertEqual(client.post(url+"/confirm-assets", json=dict(asset_id=4)).status_code, 200)
                self.assertEqual(client.post(url+"/confirm-assets", json=dict(asset_id=1)).status_code, 409)
                self.assertEqual((directory / "asset-1.image").read_bytes(), b"old")
            finally:
                release.set()
            result = self.wait_for(client, url, "review")
            self.assertEqual(result["asset_queue"], [])
            self.assertEqual(calls, ["新版一","新版二"])
            self.assertEqual(result["assets"][2]["prompt"], "仅保存")
            self.assertTrue(result["assets"][3]["approved"])
            self.assertEqual(client.post(url+"/confirm-assets", json=dict(asset_id=1, image_revision=0)).status_code, 409)
            self.assertEqual(edit(4, "fail", True).status_code, 200)
            failed = self.wait_for(client, url, "failed")
            self.assertTrue(failed["assets"][3]["approved"])
            self.assertEqual((directory / "asset-4.image").read_bytes(), b"old")
            self.assertEqual(client.post(url+"/cancel").json()["state"], "cancelled")

    def test_upload_review_resume_and_export_with_shared_asset(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"STUDIO_DATA_DIR": folder}):
            root = Path(folder)
            clip = root / "fixture.mp4"
            still = root / "fixture.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=90x160:r=24:d=4",
                            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-c:v", "libx264",
                            "-c:a", "aac", "-t", "4", str(clip)], check=True)
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-frames:v", "1", str(still)], check=True)
            model_calls = []
            submissions = []
            queries = []
            generated_assets = []
            resumed = Event()
            release_query = Event()
            extra_assets = [f"道具{number}" for number in range(2, 11)]
            expanded_plan = FIRST_PLAN.replace("references: 林夕", "references: 林夕／旧夹克 | " + " | ".join(extra_assets))
            expanded_plan += "".join(
                f"\n[assets.{number}]\nname: {name}\nkind: prop\ndescription: 街头道具。\n"
                for number, name in enumerate(extra_assets, 2)
            )
            expanded_plan += "\n[assets.11]\nname: 林夕／旧夹克\nkind: outfit\ncharacter: 林夕\ndescription: 黑色旧夹克。"
            second_plan = SECOND_PLAN.replace("assets: none", "").replace("references: 林夕", "references: 林夕／灰风衣")
            second_plan += "\n[assets.1]\nname: 林夕／灰风衣\nkind: outfit\ncharacter: 林夕\ndescription: 灰色风衣。"

            def breakdown(_config, _instructions, context, _pictures, schema):
                model_calls.append(context)
                if schema is ShootingPlan:
                    self.assertEqual(len(_pictures), 1)
                    self.assertTrue(_pictures[0][1].is_file())
                    if context["dialogue"]:
                        self.assertIn("旧夹克",_pictures[0][0])
                        return read_model_text(schema, GUIDED_PLAN, context)
                    self.assertIn("灰风衣",_pictures[0][0])
                    return read_model_text(schema, GUIDED_PLAN.partition("[dialogue.1]")[0].replace(
                        "前景路灯熄灭。","林夕缓慢推门。"),context)
                return read_model_text(schema, expanded_plan if len(model_calls) == 1 else second_plan, context)

            def image(_self, source, approved, prompt, size, destination):
                self.assertIn("EXACTLY FOUR views", prompt)
                self.assertIn("pure white", prompt)
                self.assertEqual(size, (1536,1024))
                generated_assets.append((approved, prompt))
                shutil.copyfile(still, destination)

            def submit(_self, prompt, references, seconds, ratio):
                self.assertEqual(len(references), 1)
                self.assertTrue(references[0].is_file())
                self.assertEqual((seconds, ratio), (4, "9:16"))
                submissions.append(prompt)
                return str(len(submissions))

            def await_video(_self, task, **kwargs):
                queries.append(task)
                if task == "2" and queries.count("2") == 1:
                    raise ServiceFailure("模拟查询中断")
                if task == "2" and queries.count("2") == 2:
                    resumed.set()
                    self.assertTrue(release_query.wait(5))
                    check_run_active()
                return task

            def download(_self, url, destination):
                shutil.copyfile(clip, destination)

            with (patch("video_studio.director.ask", side_effect=breakdown),
                  patch.object(MediaServices, "image", image),
                  patch.object(MediaServices, "submit_video", submit),
                  patch.object(MediaServices, "await_video", await_video),
                  patch.object(MediaServices, "download", download)):
                key = str(uuid4())
                url = "/api/script-dramas/" + key
                with TestClient(create_app(), base_url="http://localhost") as client:
                    text = dict(protocol="chat_completions", base_url="https://example.com/v1", expected_version=0,
                                model="fixture-text", api_key="fixture-key")
                    self.assertEqual(client.put("/api/llm", json=text).status_code, 200)
                    for kind, connection in [
                        ("image", dict(image_provider="gpt-image", model="fixture-image")),
                        ("video", dict(model="fixture-video")),
                    ]:
                        response = client.put("/api/production/media-presets", json=dict(
                            kind=kind, name=kind, family="seedance-2.0" if kind == "video" else None,
                            connection=dict(base_url="https://example.com/v1", api_key="fixture-key", **connection)))
                        self.assertEqual(response.status_code, 200, response.text)
                        preset = response.json()["id"]
                        self.assertEqual(client.post(f"/api/production/media-presets/{preset}/activate").status_code, 200)
                    models = client.get("/api/script-dramas/video-models").json()
                    self.assertEqual(models["default"], preset)
                    self.assertIn("480p", models["options"][0]["resolutions"])
                    self.assertEqual(client.post("/api/script-dramas/import",
                        params={"filename":"bad.docx"}, content=b"invalid").status_code, 422)
                    imported = client.post("/api/script-dramas/import", params={"filename":"短剧.md"},
                                           content=SCRIPT.encode("utf-8"))
                    self.assertEqual(imported.status_code, 200)
                    created = client.post("/api/script-dramas", json=dict(id=key, title="原创样片", **imported.json()))
                    self.assertEqual(created.status_code, 201, created.text)
                    review = self.wait_for(client, url, "review")
                    self.assertEqual(len(review["episodes"]), 2)
                    first = review["episodes"][0]["shots"][0]
                    self.assertEqual(first["dialogue"][0]["mode"], "voiceover")
                    self.assertIn("△街灯逐盏熄灭", first["source"])
                    self.assertEqual(len(first["references"]), 10)
                    self.assertEqual(client.get(url+"/source").json()["script"], SCRIPT.strip())
                    self.assertEqual(client.get("/api/projects").json(), [])
                    self.assertEqual([asset["name"] for asset in model_calls[-1]["assets"]], ["林夕","林夕／旧夹克"])
                    self.assertTrue(model_calls[-1]["assets"][-1]["last_used"])
                    outfits = {asset["name"]:asset for asset in review["assets"] if asset["kind"]=="outfit"}
                    self.assertEqual({asset["parent"] for asset in outfits.values()}, {1})
                    coat, jacket = outfits["林夕／灰风衣"]["id"], outfits["林夕／旧夹克"]["id"]
                    edited = client.put(url+"/episodes/2/shots/1", json=dict(
                        direction="近景，林夕缓慢推门，晨光照亮门廊。", seconds=4, dialogue=[]))
                    self.assertEqual(edited.status_code, 200)
                    self.assertEqual(edited.json()["episodes"][1]["shots"][0]["references"], [coat])
                    bare = dict(direction="近景，林夕缓慢推门。", seconds=4, dialogue=[], references=[])
                    self.assertEqual(client.put(url+"/episodes/2/shots/1", json=bare).status_code, 200)
                    sample_scope = dict(episode=2, shot=1)
                    sample_edit = dict(preset_id=preset,resolution="480p",**sample_scope)
                    self.assertEqual(client.post(url+"/generate", json=sample_edit).status_code, 409)
                    self.assertEqual(client.post(url+"/prepare-prompts",json=sample_scope).status_code,409)
                    confirmed = client.post(url+"/confirm-assets", json=dict(**sample_scope,confirm_empty=True))
                    self.assertEqual(confirmed.status_code, 200)
                    self.assertTrue(confirmed.json()["episodes"][1]["shots"][0]["no_reference_confirmed"])
                    bare.update(direction="近景，林夕缓慢推门，晨光照亮门廊。", references=[coat])
                    self.assertEqual(client.put(url+"/episodes/2/shots/1", json=bare).status_code, 200)
                    rejected = client.post(url+"/generate", json=dict(preset_id=preset, resolution="480p"))
                    self.assertEqual(rejected.status_code, 422)
                    self.assertIn("第 1 集镜头 1 引用 10 项资产", rejected.json()["detail"])
                    self.assertEqual(generated_assets, [])
                    self.assertEqual(submissions, [])
                    self.assertEqual(client.post(url+"/generate", json=sample_edit).status_code, 409)
                    self.assertEqual(client.post(url+"/prepare-assets", json=sample_scope).status_code, 200)
                    casting = self.wait_for(client, url, "review")
                    self.assertEqual([item["id"] for item in casting["assets"] if item.get("ready")], [1])
                    self.assertEqual(client.post(url+"/confirm-assets", json=dict(**sample_scope,asset_id=1)).status_code, 200)
                    self.assertEqual(client.post(url+"/prepare-assets", json=sample_scope).status_code, 200)
                    dressing = self.wait_for(client, url, "review")
                    self.assertEqual([item["id"] for item in dressing["assets"] if item.get("ready")], [1,coat])
                    self.assertEqual(client.post(url+"/generate", json=sample_edit).status_code, 409)
                    self.assertEqual(client.post(url+"/confirm-assets", json=dict(**sample_scope,confirm_empty=True)).status_code, 200)
                    self.assertEqual(client.post(url+"/generate", json=sample_edit).status_code, 409)
                    self.assertEqual(client.post(url+"/confirm-assets", json=sample_scope).status_code, 200)
                    self.assertEqual(client.post(url+"/generate", json=sample_edit).status_code,409)
                    self.assertEqual(client.post(url+"/prepare-prompts",json=sample_scope).status_code,200)
                    prepared = self.wait_for(client, url, "review")
                    self.assertEqual(submissions,[])
                    self.assertTrue(prepared["episodes"][1]["shots"][0]["prompt_ready"])
                    self.assertFalse(prepared["episodes"][0]["shots"][0]["prompt_ready"])
                    self.assertEqual(client.post(url+"/prepare-prompts",json=sample_scope).status_code,409)
                    prompt_url = url+"/episodes/2/shots/1/prompt"
                    prompt = client.get(prompt_url).json()
                    custom = prompt["templates"]["seedance-2.0"]+" 自定义光线"
                    config = dict(preset_id=preset, resolution="480p", revision=prompt["revision"], prompt=custom)
                    self.assertEqual(client.put(prompt_url,json=dict(**config,references=[1,coat])).status_code,422)
                    self.assertEqual(client.put(prompt_url,json=dict(**config,references=[coat,coat])).status_code,422)
                    config["references"] = [coat]
                    updated = client.put(prompt_url,json=config)
                    self.assertEqual(updated.status_code,200,updated.text)
                    self.assertNotIn("video_snapshot",updated.text)
                    self.assertEqual(client.put(prompt_url,json=config).status_code,409)
                    rewrite = dict(**sample_scope,regenerate=True)
                    self.assertEqual(client.post(url+"/prepare-prompts",json=rewrite).status_code,200)
                    self.wait_for(client,url,"review")
                    revised = client.get(prompt_url).json()
                    self.assertEqual(revised["previous_prompt"], custom)
                    self.assertIsNone(revised["custom"])
                    self.assertFalse(submissions)
                    config["revision"] = revised["revision"]
                    self.assertEqual(client.put(prompt_url,json=config).status_code,200)
                    sample = client.post(url+"/generate", json=sample_edit)
                    self.assertEqual(sample.status_code, 200, sample.text)
                    sampled = self.wait_for(client, url, "review")
                    self.assertEqual(len(sampled["episodes"][0]["shots"][0]["references"]), 10)
                    details = client.get(prompt_url).json()
                    self.assertEqual(details["submitted_prompt"],custom)
                    self.assertEqual(details["reference_versions"],[{"id":coat,"revision":1}])
                    self.assertEqual(client.get(f"{url}/assets/{coat}/references/1").content,still.read_bytes())
                    self.assertEqual(client.get(f"{url}/assets/{coat}/references/2").status_code,404)
                    self.assertEqual(client.put(prompt_url,json=config).status_code,409)
                    self.assertEqual(submissions,[custom])
                    self.assertFalse(sampled["episodes"][0]["complete"])
                    self.assertTrue(sampled["episodes"][1]["complete"])
                    self.assertEqual(client.get(url+"/episodes/2/shots/1/video").status_code, 200)
                    self.assertEqual(client.get(url+"/video").status_code, 404)
                    self.assertEqual(len(generated_assets), 2)
                    self.assertIsNone(generated_assets[0][0])
                    self.assertEqual(generated_assets[1][0].name, "asset-1.image")
                    self.assertEqual(len(submissions), 1)
                    reselected = client.put(url+"/episodes/1/shots/1", json=dict(
                        direction=first["direction"], seconds=first["seconds"], dialogue=first["dialogue"], references=[jacket]))
                    self.assertEqual(reselected.status_code, 200)
                    self.assertEqual(client.post(url+"/prepare-assets", json=dict(episode=1)).status_code, 200)
                    self.wait_for(client, url, "review")
                    self.assertEqual(client.post(url+"/confirm-assets", json=dict(episode=1)).status_code, 200)
                    self.assertEqual(client.post(url+"/prepare-prompts",json={}).status_code,200)
                    prepared = self.wait_for(client, url, "review")
                    self.assertEqual(prepared["prompt_done"],1)
                    self.assertEqual(len(model_calls),5)
                    generation = client.post(url+"/generate", json=dict(preset_id=preset, resolution="480p", episode=1))
                    self.assertEqual(generation.status_code, 200, generation.text)
                    failed = self.wait_for(client, url, "failed")
                    self.assertEqual(failed["error"], "模拟查询中断")
                    self.assertTrue(failed["episodes"][1]["complete"])
                    self.assertEqual(client.get(url+"/video").status_code, 404)
                    self.assertEqual(client.get(url+"/episodes/2/video").status_code, 200)
                    self.assertEqual(client.get(url+"/assets/1").headers["content-type"], "image/jpeg")
                with TestClient(create_app(), base_url="http://localhost") as client:
                    self.assertEqual(client.post(url+"/resume").status_code, 200)
                    self.assertTrue(resumed.wait(5))
                    try:
                        stopping = client.post(url+"/stop")
                        self.assertEqual(stopping.status_code, 200)
                        self.assertTrue(stopping.json()["stopping"])
                    finally:
                        release_query.set()
                    stopped = self.wait_for(client, url, "stopped")
                    self.assertFalse(stopped["stopping"])
                    self.assertFalse(stopped["can_choose_model"])
                    self.assertEqual(client.post(url+"/resume").status_code, 200)
                    delivered = self.wait_for(client, url, "review")
                    self.assertTrue(all(ep["complete"] for ep in delivered["episodes"]))
                    self.assertEqual(client.get(url+"/video").status_code, 404)
                    self.assertEqual(client.post(url+"/generate", json=dict(preset_id=preset, resolution="480p")).status_code, 200)
                    completed = self.wait_for(client, url, "complete")
                    self.assertEqual(completed["frames"], 192)
                    self.assertEqual(queries, ["1","2","2","2"])
                    self.assertEqual(len(submissions), 2)
                    self.assertIn("缓慢推门", submissions[0])
                    self.assertIn("（旁白，", submissions[1])
                    self.assertEqual(len(generated_assets), 3)
                    self.assertEqual(generated_assets[2][0].name, "asset-1.image")
                    response = client.get(url+"/video?download=true")
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.headers["content-disposition"].startswith("attachment"))
                    # Rewriting a finished project is independent of its submissions and files.
                    # Suspend at the second segment, then retry without paying for the first again.
                    def fail_second(config, instructions, context, pictures, schema):
                        if not context["dialogue"]:
                            raise ServiceFailure("第二段中断")
                        return breakdown(config,instructions,context,pictures,schema)

                    with patch("video_studio.director.ask",side_effect=fail_second):
                        self.assertEqual(client.post(url+"/prepare-prompts",json={"regenerate":True}).status_code,200)
                        interrupted = self.wait_for(client,url,"failed")
                    self.assertEqual((interrupted["prompt_done"],interrupted["prompt_total"]),(1,2))
                    self.assertEqual(client.get(url+"/video").content,response.content)
                    self.assertEqual(client.post(url+"/resume").status_code,200)
                    rewritten = self.wait_for(client,url,"complete")
                    self.assertEqual(rewritten["prompt_done"],2)
                    self.assertEqual(len(model_calls),7)
                    self.assertEqual(len(submissions),2)
                    draft = client.get(prompt_url).json()
                    self.assertEqual(draft["submitted_prompt"],custom)
                    self.assertIn("缓慢推门",draft["draft"]["prompt"])
                    edit = dict(draft_only=True,prompt="新稿",revision=draft["revision"])
                    self.assertEqual(client.put(prompt_url,json=edit).status_code,200)
                    self.assertEqual(client.put(prompt_url,json=edit).status_code,409)
                    after = client.get(prompt_url).json()
                    self.assertEqual(after["draft"]["prompt"],"新稿")
                    self.assertEqual(after["submitted_prompt"],custom)
                    self.assertEqual(client.get(url+"/video").content,response.content)
                    out = root / "download.mp4"
                    out.write_bytes(response.content)
                    streams = probe(out, "-show_streams")["streams"]
                    self.assertEqual({stream["codec_type"] for stream in streams}, {"video","audio"})
                    self.assertAlmostEqual(float(streams[0]["duration"]), 8, delta=.05)

                    # Retaking a single segment consumes its draft without replacing the old clip.
                    shot_url = prompt_url.removesuffix("/prompt")
                    retake = dict(**sample_edit,retake=True,revision=after["revision"],track="original")
                    res = client.post(url+"/generate",json=retake)
                    self.assertEqual(res.status_code,200,res.text)
                    result = self.wait_for(client,url,"review")
                    shot = result["episodes"][1]["shots"][0]
                    self.assertEqual(submissions,[custom,submissions[1],"新稿"])
                    self.assertEqual(shot["versions"]["selected"],2)
                    self.assertEqual(len(shot["versions"]["items"]),2)
                    self.assertFalse(shot["has_prompt_draft"])
                    self.assertEqual(client.get(prompt_url+"?version=1").json()["submitted_prompt"],custom)
                    self.assertEqual(client.get(prompt_url).json()["submitted_prompt"],"新稿")
                    self.assertEqual(client.get(shot_url+"/video?version=2").status_code,200)
                    self.assertEqual(client.get(shot_url+"/video?version=3").status_code,404)
                    self.assertEqual(client.get(url+"/video").status_code,404)
                    self.assertEqual(client.post(url+"/generate",json=retake).status_code,409)
                    back = client.post(shot_url+"/select-version",json=dict(number=1,track="original"))
                    self.assertEqual(back.status_code,200,back.text)
                    self.assertFalse(back.json()["episodes"][1]["complete"])
                    self.assertEqual(client.get(prompt_url).json()["submitted_prompt"],custom)
                    self.assertEqual(client.post(url+"/generate",json=dict(preset_id=preset,resolution="480p")).status_code,200)
                    self.wait_for(client,url,"complete")
                    self.assertEqual(len(submissions),3)
                    # A failed retake can be cancelled without losing the selected take or assembled output.
                    retake.update(revision=client.get(prompt_url).json()["revision"])
                    with patch.object(MediaServices,"await_video",side_effect=ServiceFailure("中断")):
                        self.assertEqual(client.post(url+"/generate",json=retake).status_code,200)
                        self.wait_for(client,url,"failed")
                    self.assertEqual(client.get(shot_url+"/video?version=1").status_code,200)
                    cancelled = client.post(url+"/cancel").json()
                    self.assertEqual(cancelled["state"],"complete")
                    self.assertEqual(cancelled["episodes"][1]["shots"][0]["versions"]["selected"],1)
                    self.assertEqual(client.get(prompt_url).json()["submitted_prompt"],custom)
                    self.assertEqual(client.get(url+"/video").status_code,200)
                    other = client.put("/api/production/media-presets",json=dict(kind="video",name="第二个配置",
                        family="seedance-2.0",connection=dict(base_url="https://example.com/v1",api_key="key",model="another")))
                    new_id = other.json()["id"]
                    switched = client.post(url+"/tracks",json=dict(track="original",preset_id=new_id,resolution="480p"))
                    self.assertEqual(switched.status_code,200,switched.text)
                    fresh = switched.json()
                    self.assertNotIn("video_snapshot",switched.text)
                    self.assertNotIn("新稿",switched.text)
                    self.assertNotIn("frames",fresh)
                    self.assertEqual(fresh["video_configuration"]["id"],new_id)
                    self.assertFalse(fresh["episodes"][1]["shots"][0]["versions"]["items"])
                    self.assertEqual(client.get(shot_url+"/video").status_code,404)
                    self.assertEqual(client.get(url+"/video").status_code,404)
                    self.assertEqual(client.post(url+"/generate",json=retake).status_code,409)
                    restored = client.post(url+"/tracks",json=dict(track=fresh["track_id"],target="original")).json()
                    self.assertEqual(restored["state"],"complete")
                    self.assertEqual(restored["episodes"][1]["shots"][0]["versions"]["selected"],1)
                    self.assertEqual(client.get(url+"/video").status_code,200)
                    self.assertEqual(client.get(shot_url+"/video?version=2").status_code,200)
                    self.assertEqual(client.get(prompt_url+"?version=2").json()["submitted_prompt"],"新稿")
                    self.assertEqual(len(submissions),4)


class ScriptSegmentTests(unittest.TestCase):
    def setUp(self):
        self.assets = [dict(id=1,kind="location",name="车厢"),dict(id=2,kind="location",name="站台"),
                       dict(id=3,kind="character",name="林夕"),dict(id=4,parent=3,kind="outfit",name="林夕 / 外衣"),
                       dict(id=5,parent=3,kind="outfit",name="林夕 / 西装")]
        self.shots = [dict(number=i,source="原文",direction="向前",seconds=5,
                           title=str(i),dialogue=[],references=[1]) for i in range(1,7)]

    def test_three_prompt_requests_overlap_and_resume_only_missing_segments(self):
        shots = self.shots[:3]
        for shot in shots:
            shot["source"] = str(shot["number"])
        run = dict(id=str(uuid4()), episodes=[dict(position=1,title="第1集",shots=shots)],
                   assets=self.assets, style="实拍", ratio="9:16", language="zh-CN",
                   prompt_jobs=[[1,1],[1,2],[1,3]], prompt_done=0)
        started = Barrier(3, timeout=3)
        calls = []

        def analyze(config, instructions, context, pictures, schema):
            number = int(context["source"])
            calls.append(number)
            if len(calls) <= 3:
                started.wait()
                if number == 1:
                    raise ServiceFailure("第一段失败")
            return Mock(staging=Mock(describe=Mock(return_value="推镜")), model_dump=Mock(return_value={}))

        with TemporaryDirectory() as folder:
            manager = ScriptDrama(ProjectStore(Path(folder)), Mock())
            with (patch.object(manager,"require_asset_review"), patch.object(manager,"save"),
                  patch("video_studio.director.ask",side_effect=analyze)):
                with self.assertRaisesRegex(ServiceFailure, "第一段失败"):
                    manager.prepare_prompts(run,Path(folder))
                self.assertEqual(run["prompt_done"],2)
                self.assertCountEqual(run["prompt_completed"],[[1,2],[1,3]])
                self.assertEqual([s.get("prompt_prepared",False) for s in shots],[False,True,True])
                manager.prepare_prompts(json.loads(json.dumps(run)),Path(folder))
            self.assertCountEqual(calls[:3],[1,2,3])
            self.assertEqual(calls[3:],[1])

    def test_plan_jobs_follow_model_and_protect_cuts(self):
        h3 = arrange_shots(self.shots,self.assets,"minimax-h3")
        self.assertEqual([s["seconds"] for s in h3],[15,15])
        self.assertEqual([s["number"] for s in h3],[1,4])
        longer = arrange_shots(h3,self.assets,"seedance-2.5")
        self.assertEqual(len(longer),1)
        self.assertEqual([part["number"] for part in longer[0]["parts"]],list(range(1,7)))
        restored = arrange_shots(longer,self.assets,"minimax-h3")
        self.assertEqual([s["seconds"] for s in restored],[15,15])
        self.assertGreater(restored[0]["prompt_revision"],h3[0]["prompt_revision"])
        h3[0]["prompt_prepared"] = True
        self.assertEqual(arrange_shots(h3,self.assets,"seedance-2.5")[0],h3[0])
        self.shots[0]["references"] = [4,1]
        self.shots[1]["references"] = [5,1]
        self.shots[2]["references"] = [2]
        self.shots[3]["custom_prompt"] = "manual"
        self.shots[4]["task"] = "submitted"
        self.assertEqual(arrange_shots(self.shots,self.assets,"seedance-2.5"),self.shots)
        self.shots[0]["references"] = [1,6,7,8,9,10,11,12,13]
        self.assertEqual(len(arrange_shots(self.shots[:2],self.assets,"minimax-h3")),2)

    def test_single_model_call_for_group_and_absolute_cut_times(self):
        self.shots[1].update(references=[4,1],dialogue=[dict(speaker="林夕",text="夜已经深了。",mode="voiceover")])
        group = arrange_shots(self.shots[:2],self.assets,"minimax-h3")
        self.assertEqual(len(group),1)
        run = dict(id=str(uuid4()),episodes=[dict(position=1,title="第1集",shots=group)],
                   assets=self.assets,video_family="minimax-h3",style="实拍",ratio="9:16",language="zh-CN",prompt_done=0)
        def analyze(config, instructions, context, pictures, schema):
            self.assertIs(schema, ShootingSequence)
            self.assertIn("dialogue delivery in natural English", instructions)
            self.assertEqual([label for label,_ in pictures],["Picture 1 · location · 车厢","Picture 2 · outfit · 林夕 / 外衣"])
            self.assertEqual([window["pictures"] for window in context["windows"]], [[1],[2,1]])
            english = GUIDED_PLAN
            for text, translation in (
                ("路口平视远景，路灯沿左侧纵深排列。", "Wide eye-level view down the street."),
                ("固定机位，焦点保持在街道中段。", "Lock the camera and hold focus on the middle of the street."),
                ("远处最后一盏灯熄灭，空街入暗。", "The last distant light goes out."),
                ("前景路灯熄灭。", "The foreground light goes out."),
                ("暗区沿街道向远处延伸。", "Darkness spreads along the street."),
                ("低声缓慢", "softly and slowly"),
            ):
                english = english.replace(text, translation)
            plan = ("visual_style: Live-action cinematography.\n"
                    + english.partition("[dialogue.1]")[0].replace("[staging","[shots.1.staging")
                    + english.replace("[staging","[shots.2.staging").replace("[dialogue","[shots.2.dialogue"))
            with self.assertRaises(ValidationError) as invalid:
                read_model_text(schema,plan.replace("The foreground light","The light by 林夕",1),context)
            self.assertIn("镜头 1（画面调度写入了角色「林夕」，该镜头没有绑定其参考图）",
                          schema_details(invalid.exception, ""))
            with self.assertRaises(ValidationError) as invalid:
                read_model_text(schema,plan.replace("Wide eye-level view down the street.", "街口平视远景。",1),context)
            self.assertIn("镜头 1（H3 的 camera 需要使用英文）", schema_details(invalid.exception, ""))
            return read_model_text(schema,plan,context)
        with TemporaryDirectory() as folder:
            manager = ScriptDrama(ProjectStore(Path(folder)),Mock())
            with (patch.object(manager,"require_asset_review"), patch.object(manager,"save"),
                  patch("video_studio.director.ask",side_effect=analyze) as asked):
                manager.prepare_prompts(run,Path(folder))
                manager.prepare_prompts(run,Path(folder))
            self.assertEqual(asked.call_count,1)
            self.assertEqual(run["prompt_done"],1)
            self.assertEqual(group[0]["dialogue"][0]["start"],5.5)
            prompt = manager.make_prompt(run,group[0],[self.assets[0],self.assets[3]])
            self.assertIn("Live-action cinematography.",prompt)
            self.assertIn("Wide eye-level view down the street.",prompt)
            self.assertIn("softly and slowly",prompt)
            self.assertIn("[Shot 2] At 00:05.000, cut directly.",prompt)
            self.assertEqual(prompt.count("<d>[Chinese] 夜已经深了。</d>"),1)
            self.assertIn("From 00:05.500 to 00:07.600",prompt)
            self.assertIn("From 00:06.800 to 00:10.000",prompt)
            self.assertEqual(manager.shot(run,1,1)["seconds"],10)
            for family, first_ref, second_ref in [("seedance-2.0-mini", "@图片1", "@图片2"), ("wan3", "图1", "图2")]:
                timed = manager.make_prompt(dict(run, video_family=family), group[0], [self.assets[0],self.assets[3]])
                first_cut, _, second_cut = timed.partition("镜头 2（5–10 秒）：切到新机位。")
                self.assertIn(f"镜头 1（0–5 秒）：\n本镜参考 {first_ref}。", first_cut)
                self.assertIn(f"本镜参考 {first_ref}、{second_ref}。", second_cut)
                self.assertIn("对白（5.5–7.6 秒） 林夕（旁白，", second_cut)
                self.assertEqual(timed.count("夜已经深了。"),1)
