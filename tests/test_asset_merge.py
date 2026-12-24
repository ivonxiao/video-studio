import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import cv2
import numpy as np

from video_studio import asset_merge, episode_scan, visual_inventory
from video_studio.llm import LLMConfig
from video_studio.llm_usage import run_scope


def asset(key,episode,name="红章信封",kind="props",parent=None):
    return dict(candidate=key,episode=episode,index=0,sample=12,name=name,kind=kind,parent=parent,rect=[0,0,1,1])


def observation(episode,key,look=None):
    return dict(episode=episode,index=0,sample=12,identity=key,look=look,box=[0,0,1,1],uncertain=False)


class MergeTests(TestCase):
    def test_full_episode_keeps_prepared_video_for_url_upload(self):
        with TemporaryDirectory() as tmp,patch("video_studio.episode_scan.media.ffmpeg") as ffmpeg:
            folder=Path(tmp)
            source=folder/"episode"/"source.mp4"
            source.parent.mkdir()
            with source.open("wb") as file:
                file.truncate(41_000_000)
            ep=dict(id="episode",clips=[dict(start=0,frames=240)])
            with episode_scan.video_input(folder,ep,0,1,0,10) as chosen:
                self.assertEqual(chosen,source)
            ffmpeg.assert_not_called()

    def test_new_asset_inventory_defaults_to_video_and_resumes_the_saved_input_mode(self):
        args=dict(protocol="chat_completions",base_url="https://example.test",model="vision-test",
                  api_key="test",version=1)
        cases=[
            ({},{}, "video"),
            ({"inventory_mode":"auto"},{}, "video"),
            ({"inventory_mode":"frames"},{}, "frames"),
            ({},{"scan_mode":"frames","processed":1}, "frames"),
        ]
        for options,checkpoint,expected in cases:
            with self.subTest(options=options,checkpoint=checkpoint), \
                    patch.object(episode_scan,"independent_inventory") as video, \
                    patch.object(visual_inventory,"scan_samples") as frames:
                config=LLMConfig(**args,**options)
                self.assertEqual(config.inventory_mode,"frames" if options.get("inventory_mode")=="frames" else "video")
                run=dict(agent=dict({"processed":0},**checkpoint),
                         episodes=[dict(id="episode",clips=[dict(start=0,frames=24)])])
                visual_inventory.inventory(None,run,None,config,Mock())
                self.assertEqual(run["agent"]["scan_mode"],expected)
                self.assertEqual(video.call_count,int(expected=="video"))
                self.assertEqual(frames.call_count,int(expected=="frames"))

    def test_link_pending_candidates_requires_unique_local_evidence(self):
        from video_studio.candidate_links import link_pending_candidates
        catalog=[asset("person","ep","许律师","characters"),
                 asset("suit","ep","许律师／灰色商务西装","characters","person"),
                 asset("p1","ep","黑色手机"),asset("p2","ep","黑色手机")]
        catalog[1]["direction"]="深灰正装西装"
        sightings=[observation("ep","person","suit"),observation("ep","p1"),observation("ep","p2")]
        def candidate(name,kind,**fields):
            return dict(dict(episode="ep",index=0,sample=12,name=name,kind=kind),**fields)
        pending=[candidate("许律师／深灰商务正装造型","characters",sample=14),
                 candidate("许律师／白色商务西装造型","characters"),
                 candidate("黑色手机","props"),candidate("黑色手机","props",episode="other"),
                 candidate("许律师／灰色商务西装","characters",sample=80),
                 candidate("许律师／灰色商务西装","characters",resolved=True,disposition="omitted")]
        agent=dict(assets=catalog,appearances=sightings,video_candidates=pending)
        self.assertEqual(link_pending_candidates(agent),1)
        self.assertEqual((pending[0]["asset_id"],pending[0]["reference"]["sample"]),("suit",12))
        self.assertFalse(any(row.get("resolved") for row in pending[1:5]))
        self.assertEqual(pending[-1]["disposition"],"omitted")
        self.assertEqual(link_pending_candidates(agent),0)
        sightings[-1]["ignored"]=True
        self.assertEqual(link_pending_candidates(agent),1)
        self.assertEqual(pending[2]["asset_id"],"p1")

    def test_selected_episode_rescan_adds_missed_assets_without_replacing_designs(self):
        import os
        import sqlite3
        from time import sleep
        from fastapi.testclient import TestClient
        from video_studio.admin import create_app
        from test_production import make_source

        pid,rid,eid,other,role,look,version=[str(uuid4()) for _ in range(7)]
        episodes=[dict(id=ident,position=i,frames=60,clips=[dict(start=n,frames=20) for n in (0,20,40)],
                       audio=False,stage="prepared") for i,ident in enumerate((other,eid),1)]
        untouched_job=dict(start=0,frames=60,duration=8,shots=[0,1,2],asset_ids=[look])
        episodes[0]["jobs"]=[untouched_job]
        pending=dict(candidate=eid+"/old",episode=eid,kind="characters",name="旧称律师",reason="旧解析",
                     pending_evidence=True)
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="design",country="CN",locale="zh-Hans",
                 video_family="seedance-2.0",episodes=episodes,art_direction={},board=dict(revision=0,shared=True,
                 released=False,images={role:dict(id=role,status="approved",version=str(uuid4())),
                                       look:dict(id=look,status="approved",version=version)}),
                 agent=dict(phase="art",vision=True,inventory_complete=True,events=[],assets=[
                     asset(role,other,"已有律师","characters"),asset(look,other,"已有律师／正装","characters",role)],
                     appearances=[observation(other,role,look)],video_candidates=[pending]))

        def ask(_config,_prompt,ctx,pictures,schema):
            self.assertIs(schema,episode_scan.EpisodeScan)
            self.assertEqual(ctx["episode"],2)
            self.assertEqual([path.parent.name for _,path in pictures],[eid])
            known=dict(name="旧称律师",identity=role,look=look,look_name="正装",evidence_seconds=.3,
                       design="原有造型",evidence="律师出场",kind="characters",uncertain=False,
                       appearance={"presence":"沉稳儒雅"})
            missed=dict(name="鉴证官",identity="new:detective",look_name="实验室制服",evidence_seconds=1.2,
                        evidence_box=[.2,.1,.6,.7],design="蓝色制服",evidence="新出场角色",
                        kind="characters",uncertain=False)
            return schema.model_validate(dict(story_background={"period":{"value":"当代","evidence":"电子屏显示在线案卷"}},assets=[known,missed],beats=[
                dict(seconds=.3,end_seconds=2.1,visible_character_count=1,visible=[dict(key=look)]),
            ]),context=ctx)

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                patch("video_studio.director.ask",side_effect=ask) as model:
            with TestClient(create_app(),base_url="http://localhost") as client:
                project="/api/projects/"+pid
                client.post("/api/projects",json=dict(id=pid,title="分集补漏测试")).raise_for_status()
                client.put("/api/llm",json=dict(expected_version=0,protocol="chat_completions",
                    model="test",base_url="https://example.test",api_key="test")).raise_for_status()
                folder=Path(tmp)/"productions"/rid/eid
                folder.mkdir(parents=True)
                make_source(folder/"source.mp4",False)
                with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                    db.execute("INSERT INTO productions VALUES (?,?,?,?,?)",
                               (rid,pid,"episode-rescan-test","design",json.dumps(run)))
                path=project+"/productions"
                def reparse(revision):
                    queued=client.post(f"{path}/{rid}/agent",json=dict(
                        action="reparse_episodes",revision=revision,episode_ids=[eid])).raise_for_status().json()
                    self.assertTrue(queued["reparsing_episodes"])
                    for _ in range(120):
                        current=client.get(path).raise_for_status().json()[0]
                        if not current["reparsing_episodes"]:
                            return current
                        sleep(.05)
                    self.fail("episode rescan did not finish")
                current=reparse(0)
                self.assertEqual(current["story_summary"]["period"][0]["episodes"],[dict(position=2,evidence="电子屏显示在线案卷")])
                details=current["episode_reparse_result"]
                self.assertEqual((details["episodes"],details["completed"],details["added"],details["error"]),([2],1,2,None))
                self.assertEqual(current["board"]["images"][look]["version"],version)
                self.assertEqual(current["board"]["images"][look]["status"],"approved")
                from video_studio.storyboard import character_context
                self.assertIn("沉稳儒雅",character_context(current,dict(id=role,name="已有律师",note="")))
                self.assertEqual(current["episodes"][0]["jobs"][0]["duration"],untouched_job["duration"])
                self.assertFalse(current["pending_asset_evidence"])
                new=next(a for a in current["agent"]["assets"] if a["name"]=="鉴证官")
                costume=next(a for a in current["agent"]["assets"] if a.get("parent")==new["candidate"])
                self.assertEqual(current["board"]["images"][costume["candidate"]]["status"],"waiting_base")
                self.assertTrue(any(costume["candidate"] in job["asset_ids"] for job in current["episodes"][1]["jobs"]))
                repeated=reparse(current["board"]["revision"])
                self.assertEqual(repeated["episode_reparse_result"]["added"],0)
                self.assertEqual(repeated["episode_reparse_result"]["appearances"],0)
                self.assertEqual(set(repeated["board"]["images"]),set(current["board"]["images"]))
                self.assertEqual(model.call_count,2)

    def test_reparse_only_pending_episode_and_reuse_approved_look(self):
        import os
        import sqlite3
        from time import sleep
        from fastapi.testclient import TestClient
        from video_studio.admin import create_app
        from video_studio.pending_scan import PendingScan
        from test_production import make_source

        pid,rid,eid,other,role,look,version=[str(uuid4()) for _ in range(7)]
        old_candidates=[dict(candidate=f"{eid}/{name}",episode=eid,kind="characters",name=name,reason="旧解析只有文字",
                             pending_evidence=True) for name in ("旧角色","新角色","仍不明确")]
        episodes=[dict(id=ident,position=i,frames=60,clips=[dict(start=n,frames=20) for n in (0,20,40)],
                       audio=False,stage="prepared") for i,ident in enumerate((other,eid),1)]
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="design",country="CN",locale="zh-Hans",
                 video_family="seedance-2.0",episodes=episodes,art_direction={},board=dict(revision=0,shared=True,
                 released=False,images={role:dict(id=role,status="approved",version=str(uuid4())),
                                       look:dict(id=look,status="approved",version=version)}),
                 agent=dict(phase="art",vision=True,events=[],assets=[
                     asset(role,other,"已有角色","characters"),asset(look,other,"已有角色／正装","characters",role)],
                     appearances=[observation(other,role,look)],video_candidates=old_candidates))

        def ask(_config,_prompt,ctx,pictures,schema):
            self.assertIs(schema,PendingScan)
            self.assertEqual(ctx["episode"],2)
            self.assertEqual([path.parent.name for _,path in pictures],[eid])
            return schema.model_validate(dict(findings=[
                dict(candidate=old_candidates[0]["candidate"],target=look,evidence_seconds=.4,
                     appearances=[dict(start_seconds=.2,end_seconds=2.3)]),
                dict(candidate=old_candidates[1]["candidate"],look_name="深色工作服",evidence_seconds=1.25),
            ]),context=ctx)

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                patch("video_studio.director.ask",side_effect=ask) as model:
            with TestClient(create_app(),base_url="http://localhost") as client:
                project="/api/projects/"+pid
                client.post("/api/projects",json=dict(id=pid,title="待定位测试")).raise_for_status()
                client.put("/api/llm",json=dict(expected_version=0,protocol="chat_completions",
                    model="test",base_url="https://example.test",api_key="test")).raise_for_status()
                folder=Path(tmp)/"productions"/rid/eid
                folder.mkdir(parents=True)
                make_source(folder/"source.mp4",False)
                with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                    db.execute("INSERT INTO productions VALUES (?,?,?,?,?)",
                               (rid,pid,"reparse-test","design",json.dumps(run)))
                path=project+"/productions"
                queued=client.post(f"{path}/{rid}/agent",json=dict(action="reparse_candidates",revision=0)).raise_for_status().json()
                self.assertTrue(queued["reparsing_evidence"])
                for _ in range(120):
                    current=client.get(path).raise_for_status().json()[0]
                    if not current["reparsing_evidence"]:
                        break
                    sleep(.05)
                result=current["evidence_reparse_result"]
                self.assertTrue(result["finished_at"].endswith("+00:00"))
                self.assertEqual({key:result[key] for key in ("located","total","error")},dict(located=2,total=3,error=None))
                self.assertEqual(current["state"],"design")
                self.assertEqual(current["board"]["images"][look]["version"],version)
                self.assertEqual(current["board"]["images"][look]["status"],"approved")
                self.assertEqual([a["name"] for a in current["pending_asset_evidence"]],["仍不明确"])
                match=next(a for a in current["agent"]["assets"] if a["candidate"]==look)
                self.assertEqual([v["index"] for v in match["sightings"] if v["episode"]==eid],[0,1,2])
                self.assertTrue(visual_inventory.frame_path(folder.parent,eid,9).is_file())
                new=next(a for a in current["agent"]["assets"] if a["name"]=="新角色")
                self.assertEqual(current["board"]["images"][new["candidate"]]["status"],"pending")
                model.assert_called_once()

    def test_video_asset_with_own_evidence_joins_cross_episode_inventory_without_timeline(self):
        from test_production import make_source

        episodes=[dict(id=f"ep-{i}",position=i,frames=60,clips=[dict(start=0,frames=60)]) for i in (1,2)]
        run=dict(id=str(uuid4()),episodes=episodes,agent=dict(assets=[],processed=0,brief=""),
                 country="CN",locale="zh-Hans",art_direction={})
        config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="doubao-seed-test",
                         api_key="token",version=1)
        result=episode_scan.EpisodeScan(assets=[dict(kind="characters",identity="patient",
            name="病人",look_name="蓝色病号服",design="蓝白条纹",evidence="正脸与病号服可见",uncertain=False,
            evidence_seconds=.75,evidence_box=[.2,.1,.6,.7])],beats=[])
        ask=Mock(return_value=result)
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            original=folder/"source.mp4"
            make_source(original,False)
            for ep in episodes:
                path=folder/ep["id"]
                path.mkdir()
                (path/"source.mp4").write_bytes(original.read_bytes())
            episode_scan.independent_inventory(SimpleNamespace(save=lambda _:None),run,folder,config,ask)
            self.assertTrue(all(visual_inventory.frame_path(folder,e["id"],18).is_file() for e in episodes))
        self.assertEqual(ask.call_count,2)
        self.assertTrue(all(call.args[-1] is episode_scan.EpisodeScan for call in ask.call_args_list))
        assets=run["agent"]["assets"]
        self.assertEqual([asset["name"] for asset in assets],["病人","病人／蓝色病号服"])
        self.assertFalse(run["agent"]["video_candidates"])
        sightings=visual_inventory.appearance_index(run["agent"])
        self.assertTrue(all(len(sightings[a["candidate"]])==2 for a in assets))

    def test_parallel_episode_requests_use_only_local_inputs_and_resume_after_failure(self):
        episodes=[dict(id=f"ep-{n}",position=n,frames=40,clips=[dict(start=0,frames=40)]) for n in (1,2,3)]
        run=dict(id=str(uuid4()),episodes=episodes,agent=dict(assets=[],processed=0,brief=""),country="MX",locale="es-MX",art_direction={})
        config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="doubao-seed-test",api_key="token",version=1)
        started=Barrier(3)
        seen=[]
        lock=Lock()
        first=True

        def ask(_config,instructions,context,pictures,schema):
            self.assertEqual(run_scope.get(),"production-id")
            if schema is episode_scan.EpisodeScan:
                n=context["episode"]
                self.assertEqual(context["catalog"],[])
                self.assertEqual(len(pictures),1)
                self.assertEqual(pictures[0][1].parent.name,f"ep-{n}")
                with lock:
                    seen.append(n)
                if first:
                    started.wait(timeout=3)
                    if n==2:
                        raise RuntimeError("episode stopped")
                item=dict(kind="props",identity="new:item",name=f"道具{n}",look="",look_name="",design=f"道具{n}",
                          box=[0,0,1,1],evidence="特写",uncertain=False)
                return schema(story_background={"environment":{"value":"城镇","evidence":f"第{n}集镇中心街牌"}},assets=[item],
                    beats=[dict(seconds=.5,staging="展示道具",visible_character_count=0,
                        visible=[dict(key="new:item",box=[0,0,1,1])],doubt="")])
            return schema(frames=[dict(frame=f["frame"],staging="展示道具",observations=[],unresolved="") for f in context["frames"]])

        with TemporaryDirectory() as tmp,patch.object(visual_inventory,"prepare_frames"),patch.object(visual_inventory,"catalog_refs",side_effect=lambda *_:[]):
            folder=Path(tmp)
            for episode in episodes:
                (folder/episode["id"]).mkdir()
                (folder/episode["id"]/"source.mp4").write_bytes(b"video")
            token=run_scope.set("production-id")
            try:
                manager=SimpleNamespace(save=lambda r:json.dumps(r))
                with self.assertRaisesRegex(RuntimeError,"episode stopped"):
                    visual_inventory.inventory(manager,run,folder,config,ask)
                self.assertEqual(sorted(seen),[1,2,3])
                self.assertEqual(run["agent"]["assets"],[])
                first=False
                visual_inventory.inventory(manager,run,folder,config,ask)
            finally:
                run_scope.reset(token)
        from video_studio import story_context
        clues=story_context.summary(episodes)["environment"]
        self.assertEqual([e["position"] for e in clues[0]["episodes"]],[1,2,3])
        self.assertIn("城镇",story_context.render_context(run,episodes[1]["id"]))
        self.assertEqual(seen.count(1),1)
        self.assertEqual(seen.count(2),2)
        self.assertEqual(seen.count(3),1)
        self.assertEqual(len({a["candidate"] for a in run["agent"]["assets"]}),3)
        self.assertTrue(all(ep["scan_complete"] for ep in episodes))

    def test_exact_source_evidence_merges_locally_and_remaps_sightings(self):
        agent=dict(assets=[asset("a","ep1"),asset("b","ep2")],issues=[],
                   appearances=[observation("ep1","a"),observation("ep2","b")])
        run={"agent":agent}
        ask=Mock()
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/"inventory").mkdir()
            image=np.random.default_rng(7).integers(0,255,(120,160,3),dtype=np.uint8)
            for ep in ("ep1","ep2"):
                self.assertTrue(cv2.imwrite(str(visual_inventory.frame_path(folder,ep,12)),image))
            asset_merge.reconcile(SimpleNamespace(save=lambda _:None),run,folder,None,ask)
        ask.assert_not_called()
        self.assertEqual(agent["asset_aliases"]["b"]["target"],"a")
        self.assertEqual([(o["episode"],o["identity"]) for o in agent["appearances"]],[("ep1","a"),("ep2","a")])

    def test_matching_names_and_similar_faces_still_require_identity_review(self):
        left=asset("a","ep1","同一称呼","characters")
        right=asset("b","ep2","同一称呼","characters")
        face=np.array([1.0,0.0])
        score,strong=asset_merge.match_strength(left,right,(b"a",None,face),(b"b",None,face))
        self.assertGreater(score,0)
        self.assertFalse(strong)

    def test_episode_story_identity_links_a_side_view_without_merging_wardrobe(self):
        from video_studio.native_av import refresh_jobs

        episode_ids=[str(uuid4()),str(uuid4())]
        episodes=[dict(id=key,position=i,frames=96,clips=[dict(start=0,frames=96)])
                  for i,key in enumerate(episode_ids,1)]
        agent=dict(assets=[],appearances=[],issues=[])
        run=dict(id=str(uuid4()),agent=agent,episodes=episodes,video_family="seedance-2.0")

        def scan(name,look,proof,beat_uncertain=False):
            return episode_scan.EpisodeScan.model_validate(dict(assets=[
                dict(kind="characters",identity="new:role",name=name,look="new:look",look_name=look,
                     design=look,evidence=proof,evidence_seconds=1,uncertain=True,
                     story_identity=dict(name="苏宁",evidence=proof))],
                beats=[dict(seconds=1,visible_character_count=1,visible=[dict(key="new:look",uncertain=beat_uncertain)])]))

        ask=Mock(side_effect=AssertionError("story-confirmed identities should be merged locally"))
        manager=SimpleNamespace(save=lambda r:json.dumps(r))
        with TemporaryDirectory() as tmp,patch.object(visual_inventory,"prepare_frames"):
            root=Path(tmp)
            episode_scan.apply_episode(run,episodes[0],0,1,scan("苏宁","制服","点名后该人转身应答"),root)
            episode_scan.apply_episode(run,episodes[1],0,1,scan("侧身女子","礼裙","他喊苏宁，侧身女子停步回话"),root)
            asset_merge.reconcile(manager,run,root,None,ask)
        roles=[a for a in agent["assets"] if not a["parent"]]
        self.assertEqual([a["name"] for a in roles],["苏宁"])
        self.assertEqual({a["name"] for a in agent["assets"] if a["parent"]},{"苏宁／制服","苏宁／礼裙"})
        self.assertEqual({row["episode"] for row in agent["appearances"]},set(episode_ids))
        self.assertTrue(all(row["identity"]==roles[0]["candidate"] and not row["uncertain"] for row in agent["appearances"]))
        refresh_jobs(run)
        looks={a["candidate"]:a["name"] for a in agent["assets"] if a["parent"]}
        self.assertEqual([[looks[key] for key in ep["jobs"][0]["asset_ids"]] for ep in episodes],
                         [["苏宁／制服"],["苏宁／礼裙"]])
        ask.assert_not_called()

    def test_following_story_match_waits_for_evidence_to_transfer_to_the_canonical_asset(self):
        first=asset("a","ep1","苏宁","characters")
        second=dict(asset("b","ep2","苏宁","characters"),story_identities={"苏宁":"收到点名后应答"})
        third=dict(asset("c","ep3","侧身女子","characters"),story_identities={"苏宁":"答复时对方直呼姓名"})
        catalog={a["candidate"]:a for a in (first,second,third)}
        signatures={"a":(b"same",None,None),"b":(b"same",None,None),"c":(None,None,None)}
        order=list(catalog)
        dependencies=asset_merge.comparison_dependencies({},catalog,signatures,order,list(range(len(order))))
        self.assertEqual(dependencies[2],{1})
        run=dict(agent=dict(assets=[first,second,third],issues=[],appearances=[observation(a["episode"],a["candidate"])
                     for a in (first,second,third)]))
        ask=Mock()
        with TemporaryDirectory() as tmp,patch.object(asset_merge.LocalEvidence,"signature",
                                                    side_effect=lambda a:signatures[a["candidate"]]):
            asset_merge.reconcile(SimpleNamespace(save=lambda r:json.dumps(r)),run,Path(tmp),None,ask)
        self.assertEqual(list(asset_merge.asset_catalog(run["agent"])),["a"])
        self.assertEqual({o["identity"] for o in run["agent"]["appearances"]},{"a"})
        ask.assert_not_called()

    def test_independent_asset_groups_overlap_without_speculative_requests(self):
        keys=("a","b","c","d","e")
        agent=dict(assets=[asset(key,key) for key in keys],issues=[],
                   appearances=[observation(key,key) for key in keys])
        run=dict(agent=agent,episodes=[dict(id=key,position=i,frames=100) for i,key in enumerate(keys,1)])
        manager=SimpleNamespace(save=lambda value: json.dumps(value))
        ready=Barrier(2)
        calls={}

        def score(left,right,*_):
            if {left["candidate"],right["candidate"]} in ({"a","b"},{"b","c"},{"d","e"}):
                return 1.0,False

        def extract(_folder,episode,_asset,_radius,path):
            path.write_bytes(b"evidence")
            return dict(episode=episode["position"],start_seconds=0,asset_seconds=.5)

        def ask(_config,_prompt,ctx,_pictures,schema):
            self.assertEqual(run_scope.get(),"merge-test")
            source=ctx["source"]
            calls[source]=[row["id"] for row in ctx["candidates"]]
            ready.wait(timeout=5)
            return schema(action="merge",target=calls[source][0],reason="原片证据一致")

        token=run_scope.set("merge-test")
        try:
            with TemporaryDirectory() as tmp,patch.object(asset_merge,"match_strength",side_effect=score), \
                    patch.object(asset_merge,"extract_evidence",side_effect=extract):
                asset_merge.reconcile(manager,run,Path(tmp),None,ask)
        finally:
            run_scope.reset(token)
        self.assertEqual(calls,{"b":["a"],"e":["d"]})
        self.assertEqual(agent["asset_merge_cursor"],len(keys))
        self.assertEqual(set(asset_merge.asset_catalog(agent)),{"a","c","d"})

    def test_uncertain_cases_send_only_short_clips_and_keep_state_at_limit(self):
        agent=dict(assets=[asset("a","ep1"),asset("b","ep2")],issues=[],max_attempts=2,
                   appearances=[observation("ep1","a"),observation("ep2","b")])
        run=dict(agent=agent,episodes=[dict(id=ep,position=n,frames=100) for n,ep in enumerate(("ep1","ep2"),1)])
        saved=[]
        manager=SimpleNamespace(save=lambda r:saved.append(json.dumps(r)))
        def extract(_folder,ep,_asset,_radius,path):
            path.write_bytes(b"fragment")
            return dict(episode=ep["position"],start_seconds=0,asset_seconds=.5)
        def ask(_config,_prompt,ctx,pictures,schema):
            self.assertEqual(len(pictures),2)
            self.assertTrue(all(p.suffix==".mp4" for _,p in pictures))
            self.assertEqual([c["id"] for c in ctx["candidates"]],["a"])
            return schema(action="inspect",target="",reason="印章被遮挡")
        with TemporaryDirectory() as tmp,patch.object(asset_merge,"extract_evidence",side_effect=extract):
            asset_merge.reconcile(manager,run,Path(tmp),None,ask)
            restored=json.loads(saved[-1])
            asset_merge.investigate_pending(manager,restored,Path(tmp),None,Mock(side_effect=AssertionError("budget exceeded")))
        case=restored["agent"]["issues"][0]
        self.assertEqual(len(case["attempts"]),2)
        self.assertFalse(case.get("resolved"))
        self.assertFalse(asset_merge.resolve_case(restored["agent"],case,"missing","人工确认"))
        self.assertTrue(asset_merge.resolve_case(restored["agent"],case,"keep","人工确认"))
        self.assertFalse(asset_merge.can_merge(restored["agent"],asset_merge.asset_catalog(restored["agent"]),"a","b"))

    def test_series_merge_request_limit_includes_model_retries(self):
        import httpx
        from openai import APIStatusError
        from video_studio.llm_usage import request_with_retries

        case=dict(type="asset_merge",asset="b",candidates=["a"])
        agent=dict(assets=[asset("a","ep1"),asset("b","ep2")],issues=[case],appearances=[],events=[],
                   asset_merge_request_limit=1)
        run=dict(agent=agent,episodes=[dict(id=ep,position=i,frames=100) for i,ep in enumerate(("ep1","ep2"),1)])
        manager=SimpleNamespace(save=lambda r:json.dumps(r))
        config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="test",api_key="test",version=1)
        response=httpx.Response(503,request=httpx.Request("POST","https://example.test"))
        invoke=Mock(side_effect=APIStatusError("busy",response=response,body=None))

        def extract(_folder,episode,_asset,_radius,path):
            return dict(episode=episode["position"],start_seconds=0,asset_seconds=.5)

        def ask(*_):
            return request_with_retries(config,asset_merge.REVIEW_STAGE,invoke,retry_server=True)

        with TemporaryDirectory() as tmp, \
                patch.object(asset_merge,"extract_evidence",side_effect=extract),patch("video_studio.llm_usage.sleep"):
            asset_merge.investigate_case(manager,run,Path(tmp),config,ask,case)
            asset_merge.retain_unconfirmed(manager,run)
        invoke.assert_called_once()
        self.assertEqual(agent["asset_merge_requests"],1)
        self.assertEqual(case["attempts"][0]["action"],"budget_exhausted")
        self.assertTrue(case["resolved"])
        self.assertEqual(case["decision"],"unconfirmed")
        self.assertEqual(len(agent["assets"]),2)

    def test_role_merge_keeps_costume_bindings_and_rechecks_new_siblings(self):
        agent=dict(inventory_complete=True,assets=[asset("a","ep1","甲","characters"),asset("b","ep2","医生","characters"),
            asset("old","ep1","甲／制服","characters","a"),asset("new","ep2","医生／制服","characters","b")],
            appearances=[observation("ep1","a","old"),observation("ep2","b","new")],issues=[])
        case=dict(type="asset_merge",asset="b",candidates=["a"])
        self.assertTrue(asset_merge.resolve_case(agent,case,"a","人工确认"))
        self.assertEqual(asset_merge.asset_catalog(agent)["new"]["parent"],"a")
        self.assertEqual(agent["appearances"][1]["identity"],"a")
        self.assertEqual(agent["appearances"][1]["look"],"new")
        self.assertEqual(agent["look_recheck"],["new"])

    def test_manual_role_merge_requires_correcting_same_frame_binding_then_updates_jobs(self):
        import os
        import sqlite3
        from fastapi.testclient import TestClient
        from video_studio.admin import create_app

        pid,rid,eid,main,duplicate,other,wrong_look,duplicate_look,alias=(str(uuid4()) for _ in range(9))
        wrong=dict(observation(eid,main,wrong_look),box=[.55,0,.45,1])
        raw=dict(wrong,identity=alias)
        roles=[asset(main,eid,"主角","characters"),asset(duplicate,eid,"主角别名","characters"),
               asset(other,eid,"另一人","characters"),asset(duplicate_look,eid,"主角别名／蓝衣","characters",duplicate),
               asset(wrong_look,eid,"主角／白衣","characters",main)]
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="design",country="US",locale="en-US",
                 video_family="seedance-2.0",art_direction={},board=dict(revision=0,shared=True,released=False,images={}),
                 episodes=[dict(id=eid,position=1,frames=60,audio=False,stage="prepared",clips=[dict(start=0,frames=60)],
                                scan_inventory=dict(assets=[asset(alias,eid,"另一人别名","characters"),
                                                            dict(roles[-1],parent=alias),roles[1],roles[3]],
                                                    appearances=[raw,dict(raw,identity=duplicate,look=duplicate_look)]))],
                 agent=dict(phase="plan",vision=True,events=[],inventory_complete=True,assets=roles,
                            appearances=[wrong,dict(observation(eid,duplicate,duplicate_look),box=[0,0,.45,1])],
                            asset_aliases={alias:dict(name="另一人别名",target=main)},issues=[
                                dict(type="asset_merge",asset=duplicate,candidates=[main],resolved=True,decision="keep"),
                                dict(type="asset_merge",asset=main,candidates=[duplicate]),
                            ]))
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                patch("video_studio.director.ask") as model,TestClient(create_app(),base_url="http://localhost") as client:
            client.post("/api/projects",json=dict(id=pid,title="角色归集测试")).raise_for_status()
            with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                db.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"manual-merge","design",json.dumps(run)))
            endpoint=f"/api/projects/{pid}/productions/{rid}"
            def command(action,revision,source,target,**fields):
                return client.post(endpoint+"/agent",json=dict(action=action,revision=revision,
                    source=source,target=target,**fields))
            agent=client.get(endpoint.rsplit("/",1)[0]).raise_for_status().json()[0]["agent"]
            self.assertEqual(agent["character_review_pairs"],[
                dict(source=duplicate,target=main,episode=eid,sample=12,count=1,previously_separate=True)])
            check=endpoint+f"/characters/{duplicate}/appearances?against={main}"
            preview=client.get(check).raise_for_status().json()
            self.assertEqual([row["identity"] for row in preview["conflicts"][0]],[duplicate,main])
            self.assertEqual(preview["conflicts"][0][1]["original_name"],"另一人别名")
            self.assertEqual(command("merge_characters",0,duplicate,main).status_code,409)
            rows=client.get(endpoint+f"/characters/{wrong_look}/appearances").raise_for_status().json()
            corrected=command("reassign_appearances",rows["revision"],wrong_look,other,
                              appearance_rows=[row["row"] for row in rows["appearances"]]).raise_for_status().json()
            look=next(a for a in corrected["agent"]["assets"] if a["candidate"]==wrong_look)
            self.assertEqual((look["name"],look["parent"]),("另一人／白衣",other))
            self.assertEqual(corrected["agent"]["character_review_pairs"],[])
            self.assertEqual(command("merge_characters",0,duplicate,main).status_code,409)
            self.assertEqual(client.get(check).raise_for_status().json()["conflicts"],[])
            merged=command("merge_characters",1,duplicate,main).raise_for_status().json()
            self.assertEqual(merged["state"],"design")
            self.assertEqual(merged["board"]["revision"],2)
            self.assertEqual(set(merged["episodes"][0]["jobs"][0]["asset_ids"]),{duplicate_look,wrong_look})
            merged_assets={a["candidate"]:a for a in merged["agent"]["assets"]}
            self.assertEqual(set(merged_assets),{main,other,wrong_look,duplicate_look})
            self.assertEqual(merged_assets[duplicate_look]["parent"],main)
            self.assertTrue(all(c["resolved"] for c in merged["agent"]["issues"]))
            with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                agent=json.loads(db.execute("SELECT document FROM productions WHERE id=?",(rid,)).fetchone()[0])["agent"]
            self.assertEqual(asset_merge.active_id(agent,alias),other)
            self.assertEqual(asset_merge.active_id(agent,duplicate),main)
            model.assert_not_called()

    def test_model_character_review_requires_approval_and_rejects_unresolved_conflicts(self):
        import os
        import sqlite3
        from time import sleep
        from fastapi.testclient import TestClient
        from video_studio.admin import create_app
        from video_studio.character_recheck import CharacterRecheck

        pid,rid,eid,main,duplicate,other,wrong_look=(str(uuid4()) for _ in range(7))
        people=[asset(main,eid,"主角","characters"),asset(duplicate,eid,"主角别名","characters"),
                asset(other,eid,"另一人","characters"),asset(wrong_look,eid,"主角／白衣","characters",main)]
        wrong=dict(observation(eid,main,wrong_look),box=[.55,0,.45,1])
        run=dict(id=rid,project_id=pid,pipeline="native_av",state="design",country="US",locale="en-US",
                 video_family="seedance-2.0",art_direction={},board=dict(revision=0,shared=True,released=False,images={}),
                 episodes=[dict(id=eid,position=1,frames=60,audio=False,stage="prepared",clips=[dict(start=0,frames=60)])],
                 agent=dict(phase="plan",vision=True,events=[],assets=people,appearances=[
                     wrong,dict(observation(eid,duplicate),box=[0,0,.45,1])]))
        results=iter([False,True])
        def ask(_config,_prompt,context,pictures,schema):
            self.assertIs(schema,CharacterRecheck)
            self.assertEqual(context["target"],main)
            self.assertTrue(all(path.is_file() for _,path in pictures))
            group=next(g for g in context["groups"] if g["current_role"]==main)
            move=next(results)
            def frame(key):
                return next(ref["id"] for ref in context["references"] if ref["role"]==key and ref["group"] is None)
            return schema.model_validate(dict(decision="merge",reason="白衣人物属于另一人，蓝衣角色身份相同。",
                grounding=dict(basis="same_identity",source_frame=frame(duplicate),target_frame=frame(main)),
                moves=[dict(group=group["id"],role=other)] if move else [],
                retained=[g["id"] for g in context["groups"] if not move or g["id"]!=group["id"]]))

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                patch("video_studio.director.ask",side_effect=ask) as model,TestClient(create_app(),base_url="http://localhost") as client:
            client.post("/api/projects",json=dict(id=pid,title="角色模型复核")).raise_for_status()
            client.put("/api/llm",json=dict(expected_version=0,protocol="chat_completions",model="test-vision",
                base_url="https://example.test",api_key="test",inventory_mode="frames")).raise_for_status()
            frame=visual_inventory.frame_path(Path(tmp)/"productions"/rid,eid,12)
            frame.parent.mkdir(parents=True)
            self.assertTrue(cv2.imwrite(str(frame),np.zeros((64,64,3),np.uint8)))
            with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                db.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"model-role-review","design",json.dumps(run)))
            route=f"/api/projects/{pid}/productions"
            endpoint=f"{route}/{rid}/agent"
            def review(revision):
                queued=client.post(endpoint,json=dict(action="review_characters",revision=revision,
                    source=duplicate,target=main)).raise_for_status().json()
                self.assertTrue(queued["character_rechecking"])
                for _ in range(80):
                    current=client.get(route).raise_for_status().json()[0]
                    if not current["character_rechecking"]:
                        return current
                    sleep(.05)
                self.fail("Character review did not finish")
            first=review(0)
            self.assertEqual(first["character_recheck_result"]["decision"],"unclear")
            self.assertEqual(client.post(endpoint,json=dict(action="accept_character_review",
                revision=first["board"]["revision"])).status_code,409)
            second=review(first["board"]["revision"])
            proposal=second["character_recheck_result"]
            self.assertEqual(proposal["decision"],"merge")
            self.assertEqual([(move["role"],move["count"]) for move in proposal["moves"]],[(other,1)])
            self.assertEqual({a["candidate"] for a in second["agent"]["assets"]},{main,other,wrong_look,duplicate})
            applied=client.post(endpoint,json=dict(action="accept_character_review",
                revision=second["board"]["revision"])).raise_for_status().json()
            self.assertEqual({a["candidate"] for a in applied["agent"]["assets"]},{main,other,wrong_look})
            self.assertIsNone(applied.get("character_recheck_result"))
            self.assertEqual(model.call_count,2)

    def test_character_review_same_frame_must_show_the_two_nominated_characters(self):
        from video_studio.character_recheck import CharacterRecheck,grounded_identity

        evidence={
            1:dict(role="a",episode=1,sample=24,box=[0,0,.4,1],group=None,foreign_origin=False),
            2:dict(role="b",episode=4,sample=24,box=[.6,0,.4,1],group=None,foreign_origin=False),
            3:dict(role="third",episode=4,sample=24,box=[0,0,.4,1],group=1,foreign_origin=True),
            4:dict(role="a",episode=4,sample=24,box=[0,0,.4,1],group=1,foreign_origin=True),
            5:dict(role="a",episode=4,sample=24,box=[0,0,.4,1],group=None,foreign_origin=False),
        }
        def review(source_frame,target_frame):
            return CharacterRecheck(decision="separate",reason="同框",moves=[],
                grounding=dict(basis="same_frame",source_frame=source_frame,target_frame=target_frame))
        self.assertFalse(grounded_identity(review(1,2),evidence,"a","b"))
        self.assertFalse(grounded_identity(review(3,2),evidence,"a","b"))
        self.assertFalse(grounded_identity(review(4,2),evidence,"a","b"))
        self.assertTrue(grounded_identity(review(5,2),evidence,"a","b"))

    def test_character_recheck_lists_cross_episode_homonyms_with_prior_separation(self):
        from video_studio import character_recheck, character_review

        roles=[asset("a","ep1","同名角色","characters"),asset("b","ep2","同名角色","characters")]
        agent=dict(assets=roles,appearances=[observation("ep1","a"),observation("ep2","b")],events=[],issues=[
            dict(type="asset_merge",asset="b",candidates=["a"],decision="keep",resolved=True)])
        run=dict(agent=agent,episodes=[dict(id="ep1",position=1),dict(id="ep2",position=2)])
        self.assertEqual(character_review.review_pairs(run),[
            dict(source="b",target="a",episode="ep2",sample=12,count=0,previously_separate=True)])
        character_recheck.keep_separate(agent,dict(source="b",target="a",reason="原片显示两人身份不同。"))
        self.assertEqual(character_review.review_pairs(run),[])

    def test_asset_planning_applies_consistent_automatic_character_review_only(self):
        import os
        import sqlite3
        from time import sleep
        from fastapi.testclient import TestClient
        from video_studio.admin import create_app

        for second_result,result_count in (("merge",1),("separate",0),("same_evidence",0)):
            with self.subTest(second_result=second_result):
                pid,rid,eid,main,duplicate=(str(uuid4()) for _ in range(5))
                people=[asset(main,eid,"主角","characters"),asset(duplicate,eid,"主角别名","characters")]
                run=dict(id=rid,project_id=pid,pipeline="native_av",state="cancelled",country="US",locale="en-US",
                         video_family="seedance-2.0",art_direction={},board=dict(revision=0,shared=True,released=False,images={}),
                         episodes=[dict(id=eid,position=1,frames=60,audio=False,stage="prepared",clips=[dict(start=0,frames=60)])],
                         agent=dict(phase="planning",vision=True,events=[],assets=people,inventory_complete=True,
                                    auto_character_review=dict(attempts_per_pair=2,total_attempts=2),
                                    appearances=[observation(eid,main),dict(observation(eid,duplicate),sample=16)]))

                def propose(_run,_folder,_config,_ask,source,target,*,variant,seen_evidence):
                    self.assertEqual((source,target),(duplicate,main))
                    self.assertEqual(seen_evidence,set() if variant==0 else {"original"})
                    decision="merge" if variant==0 or second_result=="same_evidence" else second_result
                    evidence="original" if variant==0 or second_result=="same_evidence" else "alternate"
                    return dict(decision=decision,reason="测试原片结论",moves=[],source=source,target=target,evidence_hash=evidence)

                with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                        patch("video_studio.character_recheck.propose",side_effect=propose) as model, \
                        TestClient(create_app(),base_url="http://localhost") as client:
                    client.post("/api/projects",json=dict(id=pid,title="自动复核测试")).raise_for_status()
                    client.put("/api/llm",json=dict(expected_version=0,protocol="chat_completions",model="test-vision",
                        base_url="https://example.test",api_key="test",inventory_mode="frames")).raise_for_status()
                    with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                        db.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"auto-role-review","cancelled",json.dumps(run)))
                    route=f"/api/projects/{pid}/productions"
                    client.post(f"{route}/{rid}/resume",json={}).raise_for_status()
                    for _ in range(80):
                        current=client.get(route).raise_for_status().json()[0]
                        if current["state"] not in ("queued","running"):
                            break
                        sleep(.05)
                    self.assertEqual(current["state"],"design",current.get("note"))
                    self.assertEqual(current["agent"]["phase"],"plan")
                    self.assertEqual(model.call_count,2)
                    self.assertEqual(current["agent"]["auto_character_summary"]["used"],2)
                    self.assertEqual(current["agent"]["auto_character_summary"]["merged"],result_count)
                    self.assertEqual(len(current["agent"]["assets"]),2-result_count)
                    if not result_count:
                        self.assertEqual(current["agent"]["character_review_pairs"][0]["attempts"],2)

    def test_video_observation_notes_do_not_gate_asset_design(self):
        import os
        import sqlite3
        from fastapi.testclient import TestClient
        from video_studio.admin import create_app
        from video_studio.productions import Production

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client,patch.object(Production,"launch"):
            pid,rid,eid,prop,other=[str(uuid4()) for _ in range(5)]
            client.post("/api/projects",json=dict(id=pid,title="原片识别备注测试")).raise_for_status()
            route=f"/api/projects/{pid}/productions"
            note=dict(episode=eid,index=0,sample=12,reason="背影，面部不可见")
            merge=dict(note,type="asset_merge",asset=prop,candidates=[other],reason="需要确认是否同一件物品")
            sighting=observation(eid,prop)
            assets=[dict(asset(key,eid,name),direction="工作室用信封",reason="手持信封")
                    for key,name in ((prop,"红章信封"),(other,"纸信封"))]
            run=dict(id=rid,project_id=pid,pipeline="native_av",state="design",country="US",locale="en-US",
                     video_family="seedance-2.0",art_direction={},board=dict(revision=0,shared=True,released=False,images={}),
                     episodes=[dict(id=eid,position=1,frames=60,audio=False,stage="prepared",clips=[dict(start=0,frames=60)])],
                     agent=dict(phase="plan",vision=True,events=[],assets=assets,appearances=[sighting]))

            for mode,issues,flags,status in (
                ("video",[note,merge],[False,True],409),
                ("frames",[note],[True],409),
                ("video",[note,dict(merge,resolved=True)],[False,False],200),
            ):
                with self.subTest(mode=mode,flags=flags):
                    run["agent"].update(scan_mode=mode,issues=issues)
                    with sqlite3.connect(Path(tmp)/"projects.sqlite3") as db:
                        db.execute("INSERT OR REPLACE INTO productions VALUES (?,?,?,?,?)",
                                   (rid,pid,"notes-test","design",json.dumps(run)))
                    current=client.get(route).raise_for_status().json()[0]
                    self.assertEqual([i["requires_review"] for i in current["agent"]["issues"]],flags)
                    response=client.post(f"{route}/{rid}/agent",json=dict(action="execute",revision=0))
                    self.assertEqual(response.status_code,status,response.text)
                    if status==200:
                        result=response.json()
                        self.assertEqual(set(result["board"]["images"]),{prop})
                        self.assertEqual(result["agent"]["issues"][0],dict(note,requires_review=False))

    def test_workbench_retains_screenshots_when_automatic_merge_is_inconclusive(self):
        import os
        from time import sleep
        from fastapi.testclient import TestClient
        from test_production import make_source
        from video_studio.admin import create_app

        def prop(key):
            return dict(kind="props",identity=key,name="红章信封",look="",look_name="",design="信封",
                        box=[0,0,1,1],evidence="红章",uncertain=False)

        def ask(_config,_prompt,ctx,pics,schema):
            if schema is episode_scan.EpisodeScan:
                return schema(assets=[prop("new:item")],beats=[dict(seconds=.25,staging="展示信封",visible_character_count=0,
                    visible=[dict(key="new:item",box=[0,0,1,1])],doubt="")])
            if schema is asset_merge.MergeDecision:
                self.assertEqual(len(pics),2)
                self.assertTrue(all(p.is_file() for _,p in pics))
                return schema(action="inspect",target="",reason="看不清印章")
            key=ctx["catalog"][0]["candidate"]
            return schema(frames=[dict(frame=f["frame"],staging="展示信封",observations=[prop(key)],unresolved="")
                                  for f in ctx["frames"]])

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                patch("video_studio.director.ask",side_effect=ask), \
                patch.object(asset_merge.LocalEvidence,"signature",return_value=(None,None,None)):
            pid=str(uuid4())
            eids=[str(uuid4()),str(uuid4())]
            with TestClient(create_app(),base_url="http://localhost") as client:
                source=Path(tmp)/"source.mp4"
                make_source(source,False)
                client.post("/api/projects",json={"id":pid,"title":"归并证据"}).raise_for_status()
                project=f"/api/projects/{pid}"
                client.put(project+"/target",json={"country":"MX","locale":"es-MX"}).raise_for_status()
                for eid in eids:
                    client.put(project+"/videos/"+eid,params={"filename":"test.mp4"},content=source.read_bytes()).raise_for_status()
                client.put("/api/llm",json=dict(expected_version=0,base_url="https://example.test",
                    protocol="chat_completions",model="doubao-seed-test",api_key="test")).raise_for_status()
                jobs=project+"/productions"
                client.post(jobs,json={"max_attempts":1}).raise_for_status()
                for _ in range(200):
                    run=client.get(jobs).json()[0]
                    if run["state"] in {"design","failed"}:
                        break
                    sleep(.05)
                self.assertEqual(run["state"],"design",run.get("note"))
                agent=run["agent"]
                self.assertEqual(len(agent["assets"]),2)
                base=f"{jobs}/{run['id']}"
                case=next(c for c in agent["issues"] if c.get("type")=="asset_merge")
                self.assertEqual(len(case["attempts"]),1)
                self.assertEqual(case["decision"],"unconfirmed")
                self.assertFalse(case["requires_review"])
                target=case["candidates"][0]
                self.assertEqual({s["episode"] for a in agent["assets"] for s in a["sightings"]},set(eids))
                self.assertEqual(client.get(f"{base}/episodes/{eids[1]}/evidence/1").status_code,200)
                edited=client.post(base+"/agent",json=dict(action="annotate",revision=run["board"]["revision"],target=target,
                    annotation=dict(episode=eids[1],frame=1,kind="props",box=[.1,.1,.5,.4],replace_reference=True))).raise_for_status().json()
                canonical=next(a for a in edited["agent"]["assets"] if a["candidate"]==target)
                self.assertEqual(canonical["rect"],[.1,.1,.5,.4])
                self.assertEqual(canonical["episode"],eids[1])
