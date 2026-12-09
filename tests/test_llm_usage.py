import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
from openai import OpenAI
from fastapi.testclient import TestClient

from video_studio import director,episode_scan,visual_inventory
from video_studio.admin import create_app
from video_studio.llm import LLMConfig
from video_studio.projects import ProjectStore
from video_studio.productions import Production
from video_studio.llm_usage import run_scope
from video_studio.model_errors import ModelFailure


class ModelUsageTest(TestCase):
    def test_settings_limits_truncation_unknown_usage_and_historical_rates(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}),TestClient(create_app(),base_url="http://localhost") as client:
            edit=dict(expected_version=0,model="doubao-seed-test",base_url="https://example.test",protocol="chat_completions",
                      api_key="private-test",max_output_tokens=9123,input_rate=2,output_rate=8,currency="CNY")
            client.put("/api/llm",json=edit).raise_for_status()
            config=Production(ProjectStore(Path(tmp))).model_config()
            clip=Path(tmp)/"episode.mp4"
            clip.write_bytes(b"video-payload")
            def reply(req):
                body=json.loads(req.content)
                self.assertEqual(body["max_tokens"],9123)
                self.assertTrue(body["messages"][1]["content"][-1]["video_url"]["url"].startswith("data:video/mp4;base64,"))
                return httpx.Response(200,json=dict(id="abc",created=1,object="chat.completion",model=config.model,
                    usage=dict(prompt_tokens=1000,completion_tokens=400,total_tokens=1400),
                    choices=[dict(index=0,finish_reason="length",message=dict(role="assistant",content="{"))]))
            token=run_scope.set("run-a")
            try:
                with patch("video_studio.director.OpenAI",side_effect=lambda **kw: OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))),self.assertRaises(ModelFailure):
                    director.ask(config,"episode",{},[("video",clip)],episode_scan.EpisodeScan)
            finally:
                run_scope.reset(token)
            edit.update(expected_version=1,output_rate=20,protocol="responses")
            client.put("/api/llm",json=edit).raise_for_status()
            config=Production(ProjectStore(Path(tmp))).model_config()
            def responses(req):
                body=json.loads(req.content)
                self.assertEqual(body["max_output_tokens"],9123)
                self.assertEqual(body["input"][1]["content"][-1]["type"],"input_video")
                return httpx.Response(200,json=dict(id="b",object="response",status="completed",
                    output=[dict(type="message",role="assistant",status="completed",id="m",
                        content=[dict(type="output_text",text='{"assets":[],"beats":[]}',annotations=[])])]))
            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(responses)))):
                director.ask(config,"",{},[("video",clip)],episode_scan.EpisodeScan)
            summary=client.get("/api/llm/usage").json()
            self.assertEqual(summary["totals"],dict(calls=2,failed=1,metered=1,priced=1,input_tokens=1000,output_tokens=400,tokens=1400))
            self.assertAlmostEqual(summary["costs"][0]["cost"],.0052)
            self.assertEqual(summary["rows"][0]["status"],"success")
            self.assertIsNone(summary["rows"][0]["cost"])
            scoped=client.get("/api/llm/usage?run_id=run-a").json()
            self.assertEqual(scoped["rows"][0]["finish_reason"],"length")
            self.assertEqual(scoped["rows"][0]["output_rate"],8)
            self.assertNotIn("private-test",json.dumps(summary))
            self.assertNotIn("base64",json.dumps(summary))
            self.assertEqual(client.get("/api/llm/usage?page=2&size=1").json()["rows"][0]["status"],"failed")

    def test_episode_scan_checkpoints_without_submitting_still_images(self):
        run=dict(id=str(uuid4()),country="MX",locale="es-MX",art_direction={},
            agent=dict(assets=[],brief="",processed=0),episodes=[dict(id="ep",position=1,
            clips=[dict(start=0,frames=40),dict(start=40,frames=6)],frames=46)])
        config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="doubao-seed-test",api_key="abc",version=1)
        seen=[]
        def ask(config,instructions,ctx,pictures,schema):
            seen.append(schema)
            if schema is episode_scan.EpisodeScan:
                self.assertEqual([path.suffix for _,path in pictures],[".mp4"])
                self.assertNotIn("shots",ctx)
                self.assertNotIn("shot",episode_scan.Beat.model_fields)
                o=dict(kind="props",identity="new:ring",name="戒指",look="",look_name="",design="银戒",box=[0,0,1,1],evidence="戒面",uncertain=False)
                return schema(assets=[o],beats=[dict(seconds=.5,staging="戴上戒指",visible=[dict(key="new:ring",box=[0,0,1,1])],doubt="")])
            self.fail("Video mode should not submit a still-image verification request")
        with TemporaryDirectory() as tmp,patch.object(visual_inventory,"prepare_frames"),patch.object(visual_inventory,"catalog_refs",return_value=[]):
            folder=Path(tmp)
            (folder/"ep").mkdir()
            (folder/"ep"/"source.mp4").write_bytes(b"v")
            manager=SimpleNamespace(save=lambda run:None)
            visual_inventory.inventory(manager,run,folder,config,ask)
            visual_inventory.inventory(manager,run,folder,config,ask)
        self.assertEqual(seen.count(episode_scan.EpisodeScan),1)
        self.assertEqual(seen.count(visual_inventory.Scan),0)
        self.assertNotIn("verification_frames",run["agent"])
        self.assertEqual(run["agent"]["assets"][0]["name"],"戒指")

    def test_legacy_settings_without_budget_retain_key_and_get_default(self):
        from cryptography.fernet import Fernet
        from video_studio.local_models import LocalModels
        from video_studio.llm import LLMEdit
        with TemporaryDirectory() as tmp:
            store=ProjectStore(Path(tmp))
            cipher=Fernet(Fernet.generate_key())
            with store.connect() as conn:
                conn.execute("CREATE TABLE studio_model(id INTEGER PRIMARY KEY,version INTEGER,protocol TEXT,base_url TEXT,model TEXT,secret BLOB)")
                conn.execute("INSERT INTO studio_model VALUES(1,4,'chat_completions','https://example.test','test',?)",(cipher.encrypt(b'legacy'),))
            models=LocalModels(store,lambda:cipher)
            previous=models.public_llm()
            self.assertEqual(previous.max_output_tokens,8192)
            models.save_llm(LLMEdit(expected_version=4,protocol=previous.protocol,base_url=previous.base_url,model=previous.model,max_output_tokens=16000))
            self.assertEqual(models.current_llm().api_key.get_secret_value(),"legacy")
            self.assertEqual(models.current_llm().max_output_tokens,16000)

    def test_saved_models_route_stages_independently_and_keep_their_own_keys(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            legacy=dict(expected_version=0,protocol="chat_completions",base_url="https://first.example/v1",
                        model="doubao-seed",api_key="first-key",inventory_mode="video")
            client.put("/api/llm",json=legacy).raise_for_status()
            registry=client.get("/api/llm/profiles").raise_for_status().json()
            first=registry["routing"]["default"]
            fields=dict(expected_version=0,name="分镜专用",protocol="responses",base_url="https://second.example/v1",
                        model="story-model",api_key="second-key",max_output_tokens=16000,inventory_mode="frames")
            response=client.put("/api/llm/profiles",json=fields).raise_for_status()
            saved=response.json()
            second=saved["id"]
            self.assertEqual(len(saved["profiles"]),2)
            self.assertNotIn("first-key",response.text)
            self.assertNotIn("second-key",response.text)
            self.assertEqual(saved["routing"]["default"],first)

            def switch(stage,key,routing):
                return client.put("/api/llm/routing",json=dict(stage=stage,profile_id=key,
                                  expected_version=routing["version"]))

            routing=switch("storyboard",second,saved["routing"]).raise_for_status().json()["routing"]
            self.assertEqual(switch("assets",second,saved["routing"]).status_code,409)
            manager=Production(ProjectStore(Path(tmp)))
            self.assertEqual(manager.model_config("assets").model,"doubao-seed")
            self.assertEqual(manager.model_config("storyboard").max_output_tokens,16000)
            self.assertEqual(manager.model_config("storyboard").api_key.get_secret_value(),"second-key")

            fields.update(profile_id=second,expected_version=1,api_key=None)
            with patch("video_studio.admin.probe_vision") as probe:
                client.post("/api/llm/profiles/test?vision=true",json=fields).raise_for_status()
                self.assertEqual(probe.call_args.args[0].api_key.get_secret_value(),"second-key")
            self.assertEqual(client.put("/api/llm/profiles",json=dict(fields,base_url="https://changed.example/v1")).status_code,422)
            client.put("/api/llm/profiles",json=dict(fields,max_output_tokens=18000)).raise_for_status()
            self.assertEqual(client.put("/api/llm/profiles",json=fields).status_code,409)
            routing=switch("assets",first,routing).raise_for_status().json()["routing"]
            routing=switch("default",second,routing).raise_for_status().json()["routing"]
            self.assertEqual(client.get("/api/llm").json()["model"],"story-model")
            self.assertEqual(manager.model_config("assets").api_key.get_secret_value(),"first-key")
            switch("assets",None,routing).raise_for_status()
            self.assertEqual(manager.model_config("assets").model,"story-model")

    def test_video_uses_timestamp_for_shot_and_keeps_whole_frame_without_crop(self):
        run=dict(id=str(uuid4()),agent=dict(assets=[]),episodes=[])
        ep=dict(id="ep",position=1,frames=90,clips=[dict(start=0,frames=45),dict(start=45,frames=45)])
        run["episodes"]=[ep]
        def prop(key):
            return dict(kind="props",identity=key,name=key,design="本地道具",evidence="可见",uncertain=False,box=[0,0,0,0])
        result=episode_scan.EpisodeScan.model_validate(dict(assets=[prop("new:letter"),
            prop("new:seal"),dict(prop("new:folder"),evidence_seconds=3.0),
            dict(prop("new:key"),evidence_seconds=3.25,uncertain=True)],beats=[
            dict(seconds=.5,staging="递信",visible=[dict(key="new:letter",evidence_seconds=.5,box=[.2,.4,.2,.1])],doubt=""),
            dict(seconds=2.5,staging="看信",visible=[dict(key="new:letter",box=[25,40,20,30]),
                dict(key="new:seal",box=None)],doubt="")]))
        self.assertNotIn("box",episode_scan.EpisodeAsset.model_json_schema()["properties"])
        with TemporaryDirectory() as tmp,patch.object(visual_inventory,"prepare_frames") as extract:
            folder=Path(tmp)
            episode_scan.apply_episode(run,ep,0,2,result,folder)
        extract.assert_called_once_with(run,folder,[("ep",0,12),("ep",1,60),("ep",1,72),("ep",1,78)])
        letter,seal,folder_asset=run["agent"]["assets"]
        self.assertEqual(letter["rect"],[.2,.4,.2,.1])
        self.assertEqual(seal["reference_kind"],"frame")
        self.assertEqual((seal["index"],seal["sample"]), (1,60))
        self.assertEqual((folder_asset["sample"],folder_asset["reference_kind"]),(72,"frame"))
        candidate,=run["agent"]["video_candidates"]
        self.assertEqual((candidate["name"],candidate["sample"]),("new:key",78))
        self.assertFalse(run["agent"]["issues"])

    def test_video_retries_missing_or_out_of_range_asset_time_with_same_video(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            video=root/"source.mp4"
            video.write_bytes(b"fake-video")
            config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="test",api_key="test",version=1)
            asset=dict(kind="characters",identity="new:actor",look_name="西装",name="律师",design="深色西服",
                       evidence="2 秒出场",uncertain=False)
            times=[None,3,2]
            sent=[]
            def reply(request):
                payload=json.loads(request.content)
                sent.append(payload["messages"][1]["content"])
                reply_asset=dict(asset,evidence_seconds=times.pop(0))
                raw=json.dumps(dict(assets=[reply_asset],beats=[]))
                return httpx.Response(200,json=dict(id="test",object="chat.completion",created=1,model="test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=raw))]))
            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                scan=director.ask(config,"analyse",{"duration_seconds":3},[("video",video)],episode_scan.EpisodeScan)
            self.assertEqual(scan.assets[0].evidence_seconds,2)
            self.assertEqual(len(sent),3)
            self.assertTrue(all([piece["type"] for piece in request]==["text","text","video_url"] for request in sent))
            self.assertTrue(all("出场秒数" in json.loads(parts[0]["text"])["previous_schema_validation"] for parts in sent[1:]))

    def test_video_timeline_interval_binds_locally_across_shots(self):
        run=dict(id=str(uuid4()),agent=dict(assets=[]),episodes=[])
        ep=dict(id="ep",frames=144,clips=[dict(start=0,frames=48),dict(start=48,frames=48),dict(start=96,frames=48)])
        run["episodes"]=[ep]
        asset=dict(kind="props",identity="new:letter",name="信封",design="红章",evidence="女主持有",uncertain=False)
        result=episode_scan.EpisodeScan(assets=[asset],beats=[
            dict(seconds=.5,end_seconds=3,visible=[dict(key="new:letter",evidence_seconds=1,box=[.2,.2,.3,.3])])])
        with TemporaryDirectory() as tmp,patch.object(visual_inventory,"prepare_frames") as extract:
            folder=Path(tmp)
            episode_scan.apply_episode(run,ep,1,3,result,folder)
        extract.assert_called_once_with(run,folder,[("ep",1,60),("ep",1,72),("ep",2,96)])
        sightings=run["agent"]["appearances"]
        self.assertEqual(len({o["identity"] for o in sightings}),1)
        self.assertEqual({o["sample"]:o["box"] for o in sightings}, {
            60:[0,0,1,1],72:[.2,.2,.3,.3],96:[0,0,1,1]})
        self.assertEqual(run["agent"]["assets"][0]["sample"],72)

    def test_video_keeps_free_text_presence_and_recovers_only_optional_fields(self):
        from video_studio.cast_appearance import ScreenAppearance
        self.assertNotIn("enum",json.dumps(ScreenAppearance.model_json_schema()["properties"]["presence"]))
        config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="test",api_key="test",version=1)
        asset=dict(kind="characters",identity="new:a",look_name="正装",name="律师",design="西装",
                   evidence="发言席上",evidence_seconds=1.5,uncertain=False)
        appearances={"life_stage":"青年","build":"苗条","presence":"沉稳儒雅","gender":"男"}
        asset["appearance"]=appearances
        sent=[]

        def reply(request):
            sent.append(json.loads(request.content))
            raw=json.dumps(dict(assets=[asset],beats=[]))
            return httpx.Response(200,json=dict(id="test",object="chat.completion",created=1,model="test",
                choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=raw))]))

        def scan():
            sent.clear()
            return director.ask(config,"analyse",{"duration_seconds":3},[],episode_scan.EpisodeScan)

        with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
            appearance=scan().assets[0].appearance
            self.assertEqual(appearance.presence,"沉稳儒雅")
            self.assertEqual(appearance.gender,"male")
            self.assertEqual(len(sent),1)
            appearances["presence"]={"形容":"沉稳儒雅"}
            appearances["gender"]="无法判断"
            asset["source_money"]=[dict(amount=10,currency="CNY"),dict(amount=20,currency="?")]
            recovered,=scan().assets
            self.assertEqual(len(sent),3)
            self.assertEqual(recovered.appearance.model_dump(),dict(life_stage="青年",build="纤细",presence=None,gender=None))
            self.assertEqual((recovered.name,recovered.evidence_seconds),("律师",1.5))
            self.assertEqual([m.currency for m in recovered.source_money],["CNY"])
            asset["evidence_seconds"]=4
            with self.assertRaises(ModelFailure) as failure:
                scan()
            self.assertEqual(len(sent),3)
            self.assertIn("出场秒数",failure.exception.diagnostic["detail"])

    def test_schema_retries_are_bounded_and_record_each_request(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATABASE_URL":""}):
            models=Production(ProjectStore(Path(tmp))).settings()
            from video_studio.llm import LLMEdit
            models.save_llm(LLMEdit(expected_version=0,model="test",base_url="https://example.test",
                protocol="chat_completions",api_key="test-only"))
            config=models.current_llm()
            requests=[]
            succeed=True

            def reply(request):
                content=json.loads(request.content)["messages"][1]["content"][0]["text"]
                requests.append(json.loads(content))
                answer='{"colors":["red","blue","green"]}' if succeed and len(requests)==3 else '{"colors":[]}'
                return httpx.Response(200,json=dict(id=f"request-{len(requests)}",object="chat.completion",created=1,model="test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=answer))]))

            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                       OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                director.ask(config,"read colors",{},[],director.ColorReading)
                self.assertNotIn("previous_schema_validation",requests[0])
                self.assertTrue(all("colors" in request["previous_schema_validation"] for request in requests[1:]))
                rows=models.ledger.report(1,10,None)["rows"]
                self.assertEqual([row["status"] for row in rows],["success","failed","failed"])
                self.assertEqual(rows[-1]["finish_reason"],"stop")
                self.assertIn("colors",rows[-1]["failure_detail"])

                succeed=False
                requests.clear()
                with self.assertRaises(ModelFailure) as caught:
                    director.ask(config,"read colors",{},[],director.ColorReading)
                self.assertEqual(len(requests),3)
                self.assertEqual(caught.exception.diagnostic["validation_retries"],2)

    def test_still_scan_keeps_valid_assets_and_records_missing_geometry_per_asset(self):
        run_id=str(uuid4())
        agent=dict(assets=[],appearances=[])
        def prop(key,box):
            return dict(kind="props",identity="new:"+key,name=key,design=key,evidence="可见",uncertain=False,box=box)
        result=visual_inventory.Scan(frames=[dict(frame=0,staging={"shot":"特写","action":"交信"},unresolved="",
            observations=[prop("信封",dict(left=.2,top=.1,right=.5,bottom=.4)),
                          prop("钥匙",[95,30,50,43]),prop("印章",dict(left=.8,top=.1,right=.3,bottom=.9))])])
        visual_inventory.apply_scan(agent,run_id,[("ep",0,12)],result,0,True)
        self.assertEqual(agent["staging"][0]["note"],"特写；交信")
        self.assertEqual(agent["assets"][0]["rect"],[.2,.1,.3,.3])
        self.assertEqual([i["asset_name"] for i in agent["issues"]],["钥匙","印章"])
        self.assertTrue(all(i["type"]=="missing_box" for i in agent["issues"]))
        restored=dict(id=run_id,agent=json.loads(json.dumps(agent)))
        issue=restored["agent"]["issues"][0]
        key=director.locate_detected(restored,issue,[.1,.1,.3,.4])
        self.assertEqual(restored["agent"]["appearances"][-1]["identity"],key)
        self.assertEqual(restored["agent"]["assets"][-1]["name"],"钥匙")

    def test_video_reports_unlocalized_assets_in_preview(self):
        run=dict(id=str(uuid4()),agent=dict(inventory_stage="episodes"),episodes=[])
        inv=dict(assets=[],appearances=[],processed=0)
        ep=dict(id="ep",position=1,frames=90,clips=[dict(start=0,frames=90)],scan_inventory=inv)
        run["episodes"]=[ep]
        local=dict(run,agent=inv)
        item=dict(kind="props",identity="new:ring",name="戒指",design="银色戒指",evidence="演员持有",uncertain=False)
        result=episode_scan.EpisodeScan(assets=[item,dict(item,identity="new:seal",name="印章")],beats=[
            dict(seconds=4,staging="展示戒指",visible=[
                dict(key="new:ring",box=dict(left=.2,top=.3,right=.5,bottom=.7))],doubt="")])
        with TemporaryDirectory() as tmp,patch.object(visual_inventory,"prepare_frames"):
            episode_scan.apply_episode(local,ep,0,1,result,Path(tmp))
        ready,pending=Production.inventory_preview(run)
        self.assertEqual(ready,[])
        self.assertEqual({a["name"] for a in pending},{"戒指","印章"})
        ring=next(a for a in pending if a["name"]=="戒指")
        self.assertNotIn("sample",ring)
        self.assertNotIn("rect",ring)

    def test_director_retries_temporary_http_failure_with_individual_receipts(self):
        from video_studio.llm import LLMEdit
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATABASE_URL":""}):
            models=Production(ProjectStore(Path(tmp))).settings()
            models.save_llm(LLMEdit(expected_version=0,model="test",base_url="https://example.test",
                protocol="chat_completions",api_key="test-only"))
            config=models.current_llm()
            statuses=[500,503,200]
            def reply(_request):
                status=statuses.pop(0)
                if status!=200:
                    return httpx.Response(status,json=dict(error=dict(message="busy")))
                return httpx.Response(200,json=dict(id="test",object="chat.completion",created=1,model="test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content='{"colors":["red","blue","green"]}'))]))
            with patch("video_studio.llm_usage.sleep") as backoff,patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                    OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                director.ask(config,"read colors",{},[],director.ColorReading)
            self.assertEqual([c.args[0] for c in backoff.call_args_list],[1,2])
            rows=models.ledger.report(1,10,None)["rows"]
            self.assertEqual([r["status"] for r in rows],["success","failed","failed"])
            self.assertIn("500",rows[-1]["failure_detail"])
