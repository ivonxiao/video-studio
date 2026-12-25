import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from threading import Event, Lock
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from fastapi import HTTPException
from video_studio.admin import create_app
from video_studio.localized_art import AssetDesigns, prepare_asset_designs
from video_studio.director import AgentCommand, AssetDecision, annotate
from video_studio.productions import Production
from video_studio.projects import ProjectStore
from video_studio.render_services import ImageRejected
from video_studio.visual_inventory import Scan
from test_production import TestServices, make_source


class AgentTest(TestCase):
    def test_casting_brief_uses_target_market_and_text_only(self):
        from unittest.mock import MagicMock
        manager=MagicMock()
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/"inventory").mkdir()
            source=folder/"inventory"/"ep-12.jpg"
            source.touch()
            actor=dict(candidate="actor",kind="characters",name="男助理",episode="ep",sample=12,reference_kind="frame",
                       appearance=dict(life_stage="青年",gender="male"))
            item=dict(id="actor",kind="characters",name="蓝眼男助理",note="旧演员蓝眼",episode="ep",version="new")
            run=dict(country="US",locale="en-US",art_direction={},agent={"assets":[actor]},board={"images":{"actor":item}})
            reading=AssetDesigns(designs=[dict(asset_id="actor",design="自然卷发，温棕肤色",continuity="青年助理")])
            with patch("video_studio.director.ask",return_value=reading) as ask:
                prepare_asset_designs(manager,run,folder,[item])
                prepare_asset_designs(manager,run,folder,[item])
                ask.assert_called_once()
                self.assertEqual(ask.call_args.args[3],[])
                context=ask.call_args.args[2]
                self.assertEqual(context["target_market"],"United States (US)")
                self.assertIn("青年",context["assets"][0]["source"]["role"])
                self.assertNotIn("grooming",context["assets"][0])
                self.assertNotIn("face",context["assets"][0])
                self.assertNotIn("蓝眼",str(context))
                self.assertEqual(item["localized_design"]["design"],"自然卷发，温棕肤色")
                manager.save.assert_called_once_with(run)

    def test_pending_video_character_blocks_release(self):
        run=dict(pipeline="native_av",state="design",board=dict(images={"asset":{"status":"approved"}},
            shared=True,revision=2,released=False),agent=dict(phase="art",video_candidates=[dict(
                candidate="missing",kind="characters")]))
        with TemporaryDirectory() as tmp:
            manager=Production(ProjectStore(Path(tmp)))
            with patch.object(manager,"read",return_value=run):
                with self.assertRaisesRegex(HTTPException,"还有角色缺少"):
                    manager.command("project","run",AgentCommand(action="release",revision=2))
        self.assertFalse(run["board"]["released"])

    def test_locating_video_candidate_after_design_tasks_created(self):
        eid=str(uuid4())
        candidate=dict(candidate=f"{eid}/0/new:lawyer",episode=eid,kind="characters",name="助理")
        run=dict(state="failed",board={"images":{},"released":False},agent=dict(
            vision=True,phase="identities",assets=[],events=[],video_candidates=[candidate]),
            episodes=[dict(id=eid,position=2,frames=24,clips=[dict(start=0,frames=24)])])
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/"inventory").mkdir()
            (folder/"inventory"/f"{eid}-12.jpg").touch()
            annotate(run,folder,AgentCommand(action="annotate",revision=0,annotation=dict(
                episode=eid,frame=12,kind="characters",name="助理",look="衬衫西裤",
                box=[.1,.1,.6,.7],pending_candidate=candidate["candidate"])))
        self.assertFalse(Production.inventory_preview(run)[1])
        self.assertEqual(run["state"],"failed")
        base,look=run["agent"]["assets"]
        self.assertTrue(base["manual_reference"])
        self.assertEqual(look["parent"],base["candidate"])
        self.assertEqual(run["board"]["images"][look["candidate"]]["refs"],[base["candidate"]])
        self.assertEqual(run["board"]["images"][look["candidate"]]["status"],"waiting_base")

    def test_intake_can_delegate_without_configuring_models(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            pid,eid=str(uuid4()),str(uuid4())
            project="/api/projects/"+pid
            with TestClient(create_app(),base_url="http://localhost") as client, patch("video_studio.asset_discovery.discover",return_value={"items":[],"version":2}):
                client.post("/api/projects",json={"id":pid,"title":"整剧"}).raise_for_status()
                client.put(project+"/target",json={"country":"MX","locale":"es-MX"}).raise_for_status()
                source=Path(tmp)/"s.mp4"
                make_source(source,False)
                client.put(project+"/videos/"+eid,params={"filename":"s.mp4"},content=source.read_bytes()).raise_for_status()
                path=project+"/productions"
                first=client.post(path,json={"vision":True,"brief":"保留制服","asset_merge_request_limit":120}).raise_for_status().json()
                retry=client.post(path,json={"vision":True}).raise_for_status().json()
                self.assertEqual(first["id"],retry["id"])
                import time
                for _ in range(150):
                    run=client.get(path).json()[0]
                    if run["state"]=="needs_model":break
                    time.sleep(.05)
                self.assertEqual(run["state"],"needs_model")
                self.assertEqual(run["agent"]["brief"],"保留制服")
                self.assertEqual(run["agent"]["asset_merge_request_limit"],120)
                url=path+"/"+run["id"]+"/agent"
                result=client.post(url,json=dict(action="policy",revision=run["board"]["revision"],max_attempts=2)).raise_for_status().json()
                self.assertEqual(result["agent"]["max_attempts"],2)
                self.assertEqual(result["agent"]["asset_merge_request_limit"],120)
                self.assertEqual(result["state"],"needs_model")
                self.assertEqual(client.post(url,json=dict(action="policy",revision=run["board"]["revision"],max_attempts=5)).status_code,409)
                revision=result["board"]["revision"]
                self.assertEqual(client.post(url,json=dict(action="policy",revision=revision,asset_merge_request_limit=1001)).status_code,422)
                adjusted=client.post(url,json=dict(action="policy",revision=revision,asset_merge_request_limit=0)).raise_for_status().json()
                self.assertEqual(adjusted["agent"]["asset_merge_request_limit"],0)
                self.assertEqual(adjusted["agent"]["max_attempts"],2)

    def test_asset_image_queue_parallelizes_redraws_and_accepts_requests_during_initial_generation(self):
        import httpx
        import json
        from time import monotonic, sleep

        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            pid,rid,eid=[str(uuid4()) for _ in range(3)]
            items=[dict(id=str(uuid4()),name=f"独立道具 {i}",kind="props",version=str(uuid4()),
                        episode=eid,index=0,refs=[],note="剧情中的独立物件",status="pending") for i in range(4)]
            for item in items:
                item["localized_design"]=dict(version=item["version"],design=item["name"],continuity="",inscriptions=[])
            items[-1]["status"]="ready"
            ids=[item["id"] for item in items]
            run=dict(id=rid,project_id=pid,state="design",pipeline="native_av",country="US",locale="en-US",
                     video_family="seedance-2.0",art_direction={},agent=dict(phase="art",assets=[],events=[]),
                     episodes=[dict(id=eid,position=1,width=720,height=1280,audio=False,clips=[dict(start=0,frames=60)])],
                     board=dict(revision=0,shared=True,released=False,images={item["id"]:item for item in items}))
            client.post("/api/projects",json=dict(id=pid,title="图片队列测试")).raise_for_status()
            client.patch("/api/production/services",json=dict(ark_key="test",seedream_model="image-test")).raise_for_status()
            client.put("/api/llm",json=dict(expected_version=0,protocol="chat_completions",base_url="https://example.test",
                model="test-design",api_key="test")).raise_for_status()
            with ProjectStore(Path(tmp)).connect() as conn:
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(rid,pid,"image-queue","design",json.dumps(run)))
            route=f"/api/projects/{pid}/productions"
            base=f"{route}/{rid}"
            services=TestServices()
            initial_ready,redraw_started,redraw_ready=Event(),Event(),Event()
            release_initial,release_redraw=Event(),Event()
            lock=Lock()
            requests={False:[],True:[]}
            timed_out=set()

            def make_image(source,approved,prompt,size,dest):
                redo="Specific revision for this image:" in prompt
                with lock:
                    requests[redo].append(dest.name)
                    if redo:
                        redraw_started.set()
                    if len(requests[redo])==3:
                        (redraw_ready if redo else initial_ready).set()
                self.assertTrue((release_redraw if redo else release_initial).wait(8))
                if redo and "独立道具 3" in prompt and not timed_out:
                    timed_out.add(dest.name)
                    raise httpx.ReadTimeout("missing image response")
                dest.write_bytes(b"rendered image")

            def ask(_config,_instructions,context,_images,schema):
                return schema(designs=[dict(asset_id=row["asset_id"],design=row["source"]["label"],continuity="")
                                       for row in context["assets"]])

            def current():
                return client.get(route).raise_for_status().json()[0]

            def redraw(index):
                version=current()
                item=version["board"]["images"][ids[index]]
                return client.post(base+"/design",json=dict(action="redraw",revision=version["board"]["revision"],
                    image_id=item["id"],image_version=item["version"],note="局部修改"))

            with patch("video_studio.director.ask",side_effect=ask), \
                    patch.object(Production,"media_services",return_value=services), \
                    patch.object(services,"image",side_effect=make_image):
                client.post(base+"/agent",json=dict(action="execute",revision=0)).raise_for_status()
                try:
                    self.assertTrue(initial_ready.wait(5))
                    self.assertCountEqual(current()["generating_asset_ids"],ids[:3])
                    queued=redraw(3).raise_for_status().json()
                    self.assertEqual(queued["queued_redraw_ids"],[ids[3]])
                    self.assertEqual(redraw(3).status_code,409)
                    release_initial.set()
                    self.assertTrue(redraw_started.wait(5))
                    redraw(0).raise_for_status()
                    redraw(1).raise_for_status()
                    self.assertTrue(redraw_ready.wait(5))
                    self.assertCountEqual(current()["generating_asset_ids"],[ids[3],ids[0],ids[1]])
                finally:
                    release_initial.set()
                    release_redraw.set()

                def settled():
                    deadline=monotonic()+6
                    while monotonic()<deadline and current()["state"] in {"queued","running"}:
                        sleep(.05)
                    return current()

                interrupted=settled()
                self.assertEqual(interrupted["state"],"design",interrupted.get("note"))
                self.assertEqual(interrupted["active_redraw_ids"],[])
                self.assertEqual(interrupted["board"]["images"][ids[3]]["version"],items[3]["version"])
                self.assertEqual(interrupted["board"]["images"][ids[3]]["redraw_status"]["state"],"failed")
                self.assertIn("超时",interrupted["board"]["images"][ids[3]]["redraw_error"])
                for key in (ids[0],ids[1]):
                    self.assertEqual(interrupted["board"]["images"][key]["redraw_status"]["state"],"completed")
                self.assertEqual([len(reqs) for reqs in requests.values()],[3,3])
                redraw(3).raise_for_status()
                final=settled()
                self.assertEqual(final["state"],"design",final.get("note"))
                self.assertEqual(final["queued_redraw_ids"],[])
                self.assertEqual(final["active_redraw_ids"],[])
                self.assertEqual([len(reqs) for reqs in requests.values()],[3,4])
                self.assertEqual(len(timed_out),1)
                for key in (ids[0],ids[1],ids[3]):
                    self.assertEqual(final["board"]["images"][key]["redraw_status"]["state"],"completed")

    def test_model_later_two_looks_and_single_series_release(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            app=create_app()
            pid,eid=str(uuid4()),str(uuid4())
            project="/api/projects/"+pid
            with TestClient(app,base_url="http://localhost") as client, patch("video_studio.asset_discovery.discover",return_value={"items":[],"version":2}):
                client.post("/api/projects",json={"id":pid,"title":"test"}).raise_for_status()
                client.put(project+"/target",json={"country":"CN","locale":"zh-Hans"}).raise_for_status()
                src=Path(tmp)/"input.mp4"
                make_source(src,True)
                client.put(project+"/videos/"+eid,params={"filename":"episode.mp4"},content=src.read_bytes()).raise_for_status()
                path=project+"/productions"
                rid=client.post(path).json()["id"]
                base=path+"/"+rid
                def wait(state):
                    import time
                    for _ in range(400):
                        run=client.get(path).json()[0]
                        if run["state"]==state:return run
                        if run["state"]=="failed":self.fail(run["note"])
                        time.sleep(.05)
                    self.fail((run["state"],state))
                def command(run,action,**kw):
                    return client.post(base+"/agent",json={"action":action,"revision":run["board"]["revision"],**kw}).raise_for_status()
                self.assertEqual(client.post(path,json={"vision":False}).status_code,422)
                wait("needs_model")
                edit={"expected_version":0,"protocol":"chat_completions","base_url":"http://localhost:7070/v1",
                      "model":"mock-vision","api_key":"test","inventory_mode":"frames"}
                client.put("/api/llm",json=edit).raise_for_status()
                self.assertNotIn("api_key",client.get("/api/llm").json())
                services_path="/api/production/services"
                client.put(services_path,json={"ark_key":"test","seedream_model":"image-test","seedance_20_model":"video-test"}).raise_for_status()
                services=TestServices()
                def media_services(_profile,keys):
                    services.keys=keys
                    return services
                def ask(config,instructions,context,images,schema):
                    from video_studio.native_av import Translation
                    from video_studio.character_names import DialogueNames, LocalizedCast, LocalizedRole
                    from video_studio.source_shots import SourceShots
                    if schema is SourceShots:
                        self.assertEqual(len(images),len(context["shot_list"]))
                        self.assertTrue(all(file.is_file() for _,file in images))
                        return schema.model_validate(dict(shots=[dict(shot=s["shot"],opening="医生面向门口",
                            change="医生转向病人",closing="停在桌前",camera="平视中景",story="示意病人入座")
                            for s in context["shot_list"]]),context=context)
                    if schema is AssetDesigns:
                        self.assertEqual(images,[])
                        return AssetDesigns(designs=[dict(asset_id=s["asset_id"],continuity="",design=(
                            ("自然短卷发，暖棕肤色" if s["revision"] else "短直发，清晰眉线") if s["kind"]=="characters"
                            else s["source"]["label"] or "本地定稿")) for s in context["assets"]])
                    if schema is Translation:
                        return Translation(lines=[dict(index=l["index"],speaker="医生",text="请坐。") for l in context["lines"]])
                    if schema is DialogueNames:
                        return DialogueNames(names=[])
                    if schema is LocalizedCast:
                        return LocalizedCast(roles=[LocalizedRole(role_id=role["role_id"],name=f"林知{n+1}")
                                                    for n,role in enumerate(context["roles"])])
                    if schema is AssetDecision:
                        return AssetDecision(action="inspect",target="",look_name="",reason="标签仍然被遮挡",box=[0,0,1,1],next_frame=8)
                    def obs(k,key,name,look="",outfit=""):
                        return dict(kind=k,identity=key,name=name,look=look,look_name=outfit,design="本地造型",box=[0,0,1,1],evidence="原片可见",uncertain=False)
                    ids={a["name"]:a["candidate"] for a in context["catalog"]}
                    def observations(f):
                        uniform=f["seconds"]<1
                        outfit="制服" if uniform else "便服"
                        return [obs("settings",ids.get("诊所","new:clinic"),"诊所"),
                                obs("characters",ids.get("医生","new:doctor"),"医生",
                                    ids.get("医生／"+outfit,"new:uniform" if uniform else "new:casual"),outfit)]
                    return Scan(frames=[dict(frame=f["frame"],staging="医生转向病人",unresolved="标签模糊" if not ids and f["frame"]==0 else "",
                        observations=observations(f)) for f in context["frames"]])
                with patch("video_studio.director.ask",side_effect=ask) as model, \
                        patch("video_studio.productions.MediaServices",side_effect=media_services), \
                        patch("video_studio.image_work.IMAGE_CONCURRENCY",1):
                    client.post(base+"/resume",json={}).raise_for_status()
                    run=wait("design")
                    self.assertEqual(len(run["agent"]["issues"][0]["attempts"]),3)
                    self.assertEqual(client.post(base+"/agent",json={"action":"investigate","revision":run["board"]["revision"]}).status_code,409)
                    assets=run["agent"]["assets"]
                    self.assertEqual(len(assets),4)
                    parent=next(a for a in assets if a["name"]=="医生")
                    self.assertGreater(parent["sightings"][0]["count"],1)
                    self.assertEqual(sum(a.get("parent")==parent["candidate"] for a in assets),2)
                    self.assertEqual(client.post(base+"/agent",json={"action":"execute","revision":run["board"]["revision"]}).status_code,409)
                    command(run,"resolve",issue=0,target="ignore")
                    self.assertEqual(client.get(base+"/episodes/"+eid+"/evidence/7").status_code,200)
                    command(wait("design"),"annotate",annotation=dict(episode=eid,frame=7,kind="props",
                        name="藏在桌下的信",box=[.15,.1,.45,.5]))
                    run=wait("design")
                    prop=next(a for a in run["agent"]["assets"] if a["kind"]=="props")
                    self.assertEqual(prop["sightings"][0]["first"],7)
                    generate=services.image
                    entered,finish_image=Event(),Event()
                    def first_image(*args):
                        entered.set()
                        if not finish_image.wait(8):
                            raise TimeoutError("test did not release the image")
                        generate(*args)
                    with patch.object(services,"image",side_effect=first_image) as generation:
                        command(run,"execute")
                        try:
                            self.assertTrue(entered.wait(8))
                            stopping=client.post(base+"/cancel",json={}).raise_for_status().json()
                            self.assertTrue(stopping["stop_requested"])
                            self.assertTrue(client.get(path).json()[0]["stop_requested"])
                        finally:
                            finish_image.set()
                        run=wait("cancelled")
                        self.assertFalse(run["stop_requested"])
                        self.assertEqual(services.image_count,1)
                        generation.assert_called_once()
                    diagnostic=dict(provider="gpt-image",http_status=400,code="invalid_parameter",
                                    detail="Invalid image argument",request_id="req-test")
                    def interrupt_batch(source,approved,prompt,size,dest):
                        if "藏在桌下的信" in prompt:
                            raise ImageRejected(dict(diagnostic))
                        generate(source,approved,prompt,size,dest)
                    with patch.object(services,"image",side_effect=interrupt_batch):
                        client.post(base+"/resume",json={}).raise_for_status()
                        run=wait("failed")
                    self.assertEqual(services.image_count,2)
                    self.assertEqual(run["image_failure"]["asset_name"],"藏在桌下的信")
                    self.assertEqual(run["image_failure"]["request_id"],"req-test")
                    self.assertEqual(services.visual,0)
                    identity=run["board"]["images"][parent["candidate"]]
                    self.assertEqual(identity["design_format"],"character_turnaround")
                    image_version=identity["version"]
                    self.assertEqual(client.get(base+"/episodes/"+eid+"/evidence/9").status_code,200)
                    run=command(run,"annotate",target=parent["candidate"],annotation=dict(episode=eid,frame=9,
                        replace_reference=True,kind="characters",box=[.2,.1,.4,.5])).json()
                    corrected=run["board"]["images"][parent["candidate"]]
                    self.assertEqual((corrected["sample"],corrected["crop"]),(9,[.2,.1,.4,.5]))
                    self.assertTrue(corrected["reference_changed"])
                    self.assertEqual(corrected["version"],image_version)
                    self.assertEqual(client.get(base+"/images/"+image_version).status_code,200)
                    redraw=dict(action="redraw",image_id=parent["candidate"],identity="recast",note="把角色重新选成中国演员")
                    self.assertEqual(client.post(base+"/design",json=dict(redraw,identity="keep",
                        revision=run["board"]["revision"])).status_code,422)
                    with patch.object(services,"image",side_effect=ImageRejected(dict(diagnostic))):
                        queued=client.post(base+"/design",json=dict(redraw,revision=run["board"]["revision"])).raise_for_status().json()
                        self.assertEqual(queued["redrawing_image"],parent["candidate"])
                        self.assertEqual(queued["image_redraw_status"]["state"],"queued")
                        run=wait("failed")
                        self.assertEqual(run["image_redraw_status"]["state"],"failed")
                        self.assertEqual(run["board"]["images"][parent["candidate"]]["version"],image_version)
                        self.assertEqual(run["board"]["images"][parent["candidate"]]["redraw_failure"]["detail"],
                                         "Invalid image argument")
                        self.assertEqual(run["image_failure"]["asset_name"],"藏在桌下的信")
                        self.assertEqual(client.get(base+"/images/"+image_version).status_code,200)
                    with patch.object(services,"image",wraps=generate) as one_image:
                        client.post(base+"/design",json=dict(redraw,revision=run["board"]["revision"])).raise_for_status()
                        run=wait("failed")
                        one_image.assert_called_once()
                        source,approved,prompt,size,_=one_image.call_args.args
                        self.assertIsNone(source)
                        self.assertIsNone(approved)
                        self.assertIn("mainland China (CN)",prompt)
                        self.assertIn("new fictional performer",prompt)
                        self.assertIn("自然短卷发，暖棕肤色",prompt)
                        self.assertIn("zh-Hans",prompt)
                        self.assertIn("把角色重新选成中国演员",prompt)
                        self.assertEqual(size,(1536,1024))
                    new_cast=run["board"]["images"][parent["candidate"]]
                    self.assertNotEqual(new_cast["version"],image_version)
                    self.assertNotEqual(new_cast["localized_design"]["design"],identity["localized_design"]["design"])
                    self.assertNotIn("casting_profile",new_cast)
                    self.assertEqual(new_cast["previous_version"],image_version)
                    self.assertEqual(client.get(base+"/images/"+image_version).status_code,200)
                    status=run["image_redraw_status"]
                    self.assertEqual((status["image_id"],status["state"]),(parent["candidate"],"completed"))
                    self.assertTrue(status["finished_at"])
                    self.assertEqual(run["board"]["images"][prop["candidate"]]["status"],"pending")
                    client.post(base+"/resume",json={}).raise_for_status()
                    run=wait("design")
                    with patch.object(services,"image",wraps=generate) as looks:
                        command(run,"looks")
                        run=wait("design")
                        self.assertTrue(all(c.args[0] is None and c.args[1] is not None for c in looks.call_args_list))
                    self.assertEqual(services.image_count,6)
                    self.assertEqual(services.visual,0)
                    self.assertTrue(all(i.get("design_format")=="character_turnaround"
                                        for i in run["board"]["images"].values() if i["kind"]=="characters"))
                    self.assertFalse(run["dialogue_ready"])
                    room=next(item for item in run["board"]["images"].values() if item["kind"]=="settings")
                    letter=run["board"]["images"][prop["candidate"]]
                    started,release=Event(),Event()
                    def redraw_request(item):
                        return client.post(base+"/design",json=dict(action="redraw",image_id=item["id"],
                            image_version=item["version"],revision=run["board"]["revision"]))
                    def hold_first(source,approved,prompt,size,dest):
                        if not started.is_set():
                            started.set()
                            assert release.wait(10)
                            raise ImageRejected(dict(diagnostic))
                        generate(source,approved,prompt,size,dest)
                    with patch.object(services,"image",side_effect=hold_first):
                        redraw_request(room).raise_for_status()
                        try:
                            self.assertTrue(started.wait(10))
                            queued=redraw_request(letter).raise_for_status().json()
                            self.assertEqual(queued["queued_redraw_ids"],[letter["id"]])
                            self.assertEqual(redraw_request(letter).status_code,409)
                        finally:
                            release.set()
                        run=wait("design")
                    self.assertEqual(run["queued_redraw_ids"],[])
                    self.assertEqual(run["board"]["images"][room["id"]]["redraw_status"]["state"],"failed")
                    self.assertEqual(run["board"]["images"][letter["id"]]["redraw_status"]["state"],"completed")
                    command(run,"release")
                    run=wait("needs_services")
                    self.assertEqual(run["missing"],["speech"])
                    self.assertEqual(services.visual,0)
                    self.assertEqual(services.image_count,7)
                    client.patch(services_path,json={"speech_key":"test"}).raise_for_status()
                    client.post(base+"/resume",json={}).raise_for_status()
                    run=wait("storyboard_review")
                    self.assertEqual(services.visual,0)
                    self.assertTrue(any("转向病人" in j["prompt"] for j in run["episodes"][0]["jobs"]))
                    self.assertTrue(any("@图片" in j["prompt"] for j in run["episodes"][0]["jobs"]))
                    self.assertEqual(run["generation_resolution"],"480p")
                    original_prompts=[j["prompt"] for j in run["episodes"][0]["jobs"]]
                    run=client.post(base+"/video-resolution",json=dict(revision=run["board"]["revision"],resolution="720p")).raise_for_status().json()
                    self.assertEqual(run["generation_resolution"],"720p")
                    self.assertEqual([j["prompt"] for j in run["episodes"][0]["jobs"]],original_prompts)
                    self.assertEqual(run["source_shots_read"],len(run["episodes"][0]["clips"]))
                    self.assertTrue(all(j["prompt"] for e in run["episodes"] for j in e["jobs"]))
                    self.assertTrue(any(c.get("source_text") for e in run["episodes"] for j in e["jobs"] for c in j["dialogue"]))
                    self.assertEqual(client.post(base+"/resume",json={}).status_code,409)
                    first=run["episodes"][0]["jobs"][0]
                    prompt_url=f"{base}/episodes/{eid}/jobs/{first['start']}/prompt"
                    old_revision=run["board"]["revision"]
                    from video_studio.native_av import VIDEO_OUTPUT_RULE
                    self.assertTrue(all(j["prompt"].startswith(VIDEO_OUTPUT_RULE) for e in run["episodes"] for j in e["jobs"]))
                    from video_studio.native_av import LEGACY_OVERLAY_RULE, LEGACY_SUBTITLE_RULE, final_video_prompt
                    old=LEGACY_SUBTITLE_RULE+"\n"+LEGACY_OVERLAY_RULE+"\n演到门口停下"
                    self.assertEqual(final_video_prompt(old),VIDEO_OUTPUT_RULE+"\n演到门口停下")
                    self.assertEqual(final_video_prompt(final_video_prompt(old)),final_video_prompt(old))
                    self.assertIn("按分镜保留人物姓名与身份关系",VIDEO_OUTPUT_RULE)
                    self.assertIn("禁止背景音乐（BGM）和任何配乐",VIDEO_OUTPUT_RULE)
                    preview=first["prompt"]+"\n镜头最后停留在信封上。"
                    run=client.post(prompt_url,json=dict(revision=old_revision,prompt=preview.removeprefix(VIDEO_OUTPUT_RULE+"\n"))).raise_for_status().json()
                    self.assertTrue(run["episodes"][0]["jobs"][0]["prompt_edited"])
                    self.assertEqual(client.post(prompt_url,json=dict(revision=old_revision,prompt="过期修改")).status_code,409)
                    for family in ("seedance-2.5","seedance-2.0-mini","seedance-2.5-flash","minimax-h3","wan3","seedance-2.0"):
                        run=client.post(base+"/video-model",json=dict(revision=run["board"]["revision"],family=family)).raise_for_status().json()
                        first=run["episodes"][0]["jobs"][0]
                        self.assertEqual(first["prompt"]==preview,family=="seedance-2.0")
                        self.assertEqual(run["state"],"storyboard_review")
                    self.assertEqual(services.visual,0)
                    versions_url=prompt_url.rsplit("/",1)[0]+"/versions"
                    blocked=client.post(versions_url,json=dict(revision=run["board"]["revision"]))
                    self.assertEqual(blocked.status_code,409)
                    self.assertIn("配置视频接口",blocked.json()["detail"])
                    presets="/api/production/media-presets"
                    preset=client.put(presets,json=dict(kind="video",family="seedance-2.0",name="测试视频配置",
                        connection=dict(model="video-test",base_url="https://video.example/v3",api_key="test"))
                    ).raise_for_status().json()["id"]
                    run=client.post(base+"/video-model",json=dict(revision=run["board"]["revision"],
                        family="seedance-2.0",preset_id=preset)).raise_for_status().json()
                    held,release=Event(),Event()
                    both_held=Event()
                    awaiting=set()
                    video_lock=Lock()
                    def hold_video(task):
                        with video_lock:
                            awaiting.add(task)
                            held.set()
                            if len(awaiting)==2:
                                both_held.set()
                        if not release.wait(10):raise RuntimeError("test video release timed out")
                        return task
                    for number in (1,2):
                        revision={"revision":run["board"]["revision"]}
                        if number==1:
                            second=run["episodes"][0]["jobs"][1]
                            second_url=f"{base}/episodes/{eid}/jobs/{second['start']}/versions"
                            with patch.object(services,"await_video",side_effect=hold_video):
                                try:
                                    client.post(versions_url,json=revision).raise_for_status()
                                    self.assertTrue(held.wait(5))
                                    self.assertEqual(client.post(versions_url,json=revision).status_code,409)
                                    queued=client.post(second_url,json=revision).raise_for_status().json()
                                    self.assertEqual(queued["segment_queue"][0]["start"],second["start"])
                                    self.assertTrue(both_held.wait(5))
                                finally:
                                    release.set()
                                run=wait("storyboard_review")
                            self.assertEqual(len(run["episodes"][0]["jobs"][1]["versions"]["items"]),1)
                        else:
                            client.post(versions_url,json=revision).raise_for_status()
                            run=wait("storyboard_review")
                        take=run["episodes"][0]["jobs"][0]["versions"]
                        self.assertEqual([v["number"] for v in take["items"]],list(range(1,number+1)))
                        self.assertEqual(take["selected"],take["items"][-1]["id"])
                        self.assertEqual(take["items"][-1]["prompt"],preview)
                        self.assertEqual(services.visual,number+1)
                        self.assertEqual(client.get(versions_url+"/"+take["selected"]+"/file").status_code,200)
                    older,newer=[v["id"] for v in take["items"]]
                    run=client.post(versions_url+"/"+older+"/use",json={"revision":run["board"]["revision"]}).raise_for_status().json()
                    self.assertEqual(run["episodes"][0]["jobs"][0]["versions"]["selected"],older)
                    run=client.post(versions_url+"/"+newer+"/delete",json={"revision":run["board"]["revision"]}).raise_for_status().json()
                    self.assertEqual(client.get(versions_url+"/"+newer+"/file").status_code,404)
                    self.assertEqual(client.get(versions_url+"/"+older+"/file").status_code,200)
                    calls_before_generation=model.call_count
                    command(run,"confirm_storyboard",auto_video_reworks=2)
                    run=wait("completed")
                    self.assertEqual(model.call_count,calls_before_generation)
                    self.assertEqual(services.prompts[0],preview)
                    self.assertTrue(run["dialogue_ready"])
                    self.assertEqual(services.image_count,7)
                    expected_jobs=run["episodes"][0]["jobs"]
                    self.assertEqual(services.visual,len(expected_jobs)+1)
                    self.assertNotIn("video_rework_budget",run)
                    self.assertTrue(all("Remove real-world brand names" in text for text in services.prompts))
                    self.assertTrue(any("角色定稿中的不同视角属于同一人" in text for text in services.prompts))
                    self.assertGreaterEqual(sum("请坐。" in text for text in services.prompts),1)
                    import subprocess
                    from video_studio import render_media
                    import numpy as np
                    out=next(Path(tmp).glob("productions/*/*/final.mp4"))
                    pcm=subprocess.check_output(["ffmpeg","-v","error","-i",str(out),"-vn","-ac","1","-ar","8000","-f","f32le","-"])
                    samples=np.frombuffer(pcm,dtype="<f4")
                    tone=np.argmax(abs(np.fft.rfft(samples)))*8000/len(samples)
                    self.assertLess(abs(tone-880),15, "交付必须保留生成音轨，不得混回原片的440Hz音轨")
                    self.assertAlmostEqual(len(samples)/8000,sum(job["duration"] for job in expected_jobs),delta=.08)
                    self.assertEqual(client.get(base+"/episodes/"+eid+"/file?download=1").status_code,200)
                    old_generation=run["episodes"][0]["generation"]
                    client.post(base+"/episodes/"+eid+"/shots/0/review",json=dict(generation=old_generation,decision="rework",correction="调整句尾的口型")).raise_for_status()
                    run=wait("completed")
                    self.assertNotEqual(old_generation,run["episodes"][0]["generation"])
                    self.assertIn("调整句尾的口型",services.prompts[-1])
                    self.assertEqual(model.call_count,calls_before_generation)
                    self.assertEqual(client.get(base+"/episodes/"+eid+"/file").status_code,200)
                    run=wait("completed")
                    take=run["episodes"][0]["jobs"][0]["versions"]
                    while take["items"]:
                        removed=take["selected"]
                        run=client.post(versions_url+"/"+removed+"/delete",json={"revision":run["board"]["revision"]}).raise_for_status().json()
                        self.assertEqual(client.get(versions_url+"/"+removed+"/file").status_code,404)
                        take=run["episodes"][0]["jobs"][0]["versions"]
                        self.assertEqual(take["selected"],take["items"][-1]["id"] if take["items"] else None)
                    self.assertEqual(run["state"],"storyboard_review")
                    self.assertEqual(client.get(base+"/episodes/"+eid+"/file").status_code,404)



class InventoryTest(TestCase):
    def test_cross_episode_identity_and_costume_survive_batch_boundary(self):
        from video_studio import visual_inventory as vi
        run={"id":str(uuid4()),"country":"MX","locale":"es-MX","art_direction":{},
             "episodes":[{"id":str(uuid4()),"clips":[{"start":0,"frames":192}]} for _ in range(2)],
             "agent":{"processed":0,"brief":"","assets":[]}}
        calls=[]
        def ask(config,instructions,ctx,pics,schema):
            calls.append(len(ctx["frames"]))
            old={a["name"]:a["candidate"] for a in ctx["catalog"]}
            frames=[{"frame":f["frame"],"staging":"演员向前走","unresolved":"","observations":[{
                "kind":"characters","identity":old.get("主演","new:lead"),"name":"主演",
                "look":old.get("主演／外套","new:coat"),"look_name":"外套","design":"蓝色外套",
                "box":[0,0,1,1],"evidence":"可见蓝色外套","uncertain":False}]} for f in ctx["frames"]]
            if vi.VERIFY_INSTRUCTIONS in instructions:
                frames[0]["observations"].append(dict(kind="props",identity=old.get("信封","new:letter"),name="信封",
                    look="",look_name="",design="信封",box=[0,0,1,1],evidence="可见信封",uncertain=False))
            return Scan(frames=frames)
        with TemporaryDirectory() as tmp,patch.object(vi,"prepare_frames"),patch("video_studio.director.source_crop",return_value=Path(tmp)/"source.jpg"),patch("video_studio.storyboard.ref_sheet",return_value=Path(tmp)/"sheet.jpg"):
            vi.inventory(SimpleNamespace(save=lambda r:None),run,Path(tmp),None,ask)
        self.assertGreater(len(calls),1)
        self.assertEqual(len(run["agent"]["assets"]),3)
        self.assertEqual(len({o["look"] for o in run["agent"]["appearances"] if o["look"]}),1)
        self.assertEqual(len({o["episode"] for o in run["agent"]["appearances"]}),2)
