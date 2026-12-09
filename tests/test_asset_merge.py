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
                dict(seconds=.3,end_seconds=2.1,visible=[dict(key=look)]),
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
                return schema(story_background={"environment":{"value":"城镇","evidence":f"第{n}集镇中心街牌"}},assets=[item],beats=[dict(seconds=.5,staging="展示道具",visible=[dict(key="new:item",box=[0,0,1,1])],doubt="")])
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

    def test_workbench_retains_screenshots_and_applies_manual_choice(self):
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
                return schema(assets=[prop("new:item")],beats=[dict(seconds=.25,staging="展示信封",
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
                revision=run["board"]["revision"]
                idx=next(i for i,c in enumerate(agent["issues"]) if c.get("type")=="asset_merge")
                case=agent["issues"][idx]
                self.assertEqual(len(case["attempts"]),1)
                target=case["candidates"][0]
                result=client.post(base+"/agent",json=dict(action="resolve",revision=revision,issue=idx,target=target))
                revised=result.raise_for_status().json()
                canonical=revised["agent"]["assets"][0]
                self.assertEqual(len(revised["agent"]["assets"]),1)
                self.assertEqual({s["episode"] for s in canonical["sightings"]},set(eids))
                self.assertEqual(client.get(f"{base}/episodes/{eids[1]}/evidence/1").status_code,200)
                edited=client.post(base+"/agent",json=dict(action="annotate",revision=revised["board"]["revision"],target=target,
                    annotation=dict(episode=eids[1],frame=1,kind="props",box=[.1,.1,.5,.4],replace_reference=True))).raise_for_status().json()
                self.assertEqual(edited["agent"]["assets"][0]["rect"],[.1,.1,.5,.4])
                self.assertEqual(edited["agent"]["assets"][0]["episode"],eids[1])
