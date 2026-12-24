import json
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from botocore.exceptions import ClientError
from openai import OpenAI
from fastapi.testclient import TestClient

from video_studio import director,episode_scan,source_shots,visual_inventory
from video_studio.admin import create_app
from video_studio.llm import LLMConfig
from video_studio.media_usage import MediaPrice, input_output_cost, provider_usage
from video_studio.projects import ProjectStore
from video_studio.productions import Production
from video_studio.render_services import MediaProfile, Rejected
from video_studio.llm_usage import Receipt, project_scope, run_scope
from video_studio.model_errors import ModelFailure


def plain_reply(data, path=""):
    fields=[]
    sections=[]
    for key,value in data.items():
        name=f"{path}.{key}" if path else key
        if isinstance(value,dict):
            sections.append(plain_reply(value,name))
        elif isinstance(value,list) and value and isinstance(value[0],dict):
            sections.extend(plain_reply(row,f"{name}.{index}") for index,row in enumerate(value,1))
        elif isinstance(value,list):
            fields.append(f"{key}: "+(" | ".join(map(str,value)) if value else "none"))
        else:
            fields.append(f"{key}: "+("unknown" if value is None else str(value)))
    return "\n".join(([f"[{path}]"] if path else [])+fields+sections)


class ModelUsageTest(TestCase):
    def test_storyboard_uses_plain_text_for_both_model_protocols(self):
        context=dict(description_language="English",
                     shot_list=[dict(shot=4,seconds=[0,.25],possible_assets=[dict(number=1)])])
        for protocol in ("chat_completions","responses"):
            with self.subTest(protocol=protocol):
                config=LLMConfig(protocol=protocol,base_url="https://example.test",model="test",api_key="test",version=1,
                                 chat_output_format="json_object")
                requests=[]

                def reply(req):
                    body=json.loads(req.content)
                    requests.append(body)
                    self.assertNotIn("response_format",body)
                    self.assertNotIn("text",body)
                    raw=("Shot 5\nOpening: The wrong shot." if len(requests)==1 else
                         "Shot 4\nOpening: <Asset 1> sits at the counter.\n"
                         "Asset 1: the customer shown in {reference}")
                    if protocol=="responses":
                        return httpx.Response(200,json=dict(id="test",object="response",status="completed",
                            output=[dict(type="message",role="assistant",status="completed",id="m",
                                         content=[dict(type="output_text",text=raw,annotations=[])])]))
                    return httpx.Response(200,json=dict(id="test",object="chat.completion",created=1,model="test",
                        choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=raw))]))

                with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                           OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                    result=director.ask(config,"Write plain text.",context,[],source_shots.SourceShots)
                self.assertEqual(len(requests),2)
                repaired=json.dumps(requests[1])
                self.assertIn("previous_text_issue",repaired)
                self.assertNotIn("previous_schema_validation",repaired)
                self.assertEqual(result.shots[0].visible_assets,[1])
                self.assertEqual(result.shots[0].subject_definitions[0].description,
                                 "the customer shown in {reference}")

    def test_video_http_failure_records_status_code_and_request_id(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            manager=Production(ProjectStore(Path(tmp)))
            profile=MediaProfile(video_family="seedance-2.0-mini",seedance_mini_model="video-model")
            service=manager.video_services(profile,{"ark":"hidden-test-key"})
            response=httpx.Response(504,headers={"x-request-id":"req-video"},json={"error":{
                "code":"upstream_timeout","message":"Gateway timed out. token=hidden-test-key"}})
            with patch("httpx.post",return_value=response):
                with self.assertRaisesRegex(Rejected,"HTTP 504.*upstream_timeout"):
                    service.submit_video("分镜",[],5,"9:16")
            costs=client.get("/api/costs").raise_for_status()
            row=costs.json()["rows"][0]
            self.assertEqual((row["status"],row["http_status"],row["error_code"],row["request_id"]),
                             ("failed",504,"upstream_timeout","req-video"))
            self.assertIn("Gateway timed out",row["failure_detail"])
            self.assertNotIn("hidden-test-key",costs.text)

    def test_new_video_connection_saves_price_before_activation(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            services="/api/production/services"
            presets="/api/production/media-presets"
            client.patch(services,json=dict(video_key="current-secret",video_base="https://current.example/v3",
                         seedance_20_model="current-alias",wan_model="without-key",wan_base="https://wan.example/api/v1")).raise_for_status()
            active=client.get(services).raise_for_status().json()["profile"]
            request=dict(kind="video",family="seedance-2.0-mini",name="备用视频渠道",
                         connection=dict(model="custom-video-alias",base_url="https://api.ofox.ai/v1/videos/",
                                         api_key="saved-channel-secret",video_protocol="openrouter"),
                         price=dict(mode="tokens",unit_rate=7))
            self.assertEqual(client.put(presets,json=dict(kind="video",family="seedance-2.0-mini",name="当前连接")).status_code,422)
            rejected=client.put(presets,json={**request,"price":dict(mode="image",unit_rate=7)})
            self.assertEqual(rejected.status_code,422)
            self.assertEqual(client.get(presets).raise_for_status().json(),[])
            response=client.put(presets,json=request).raise_for_status()
            self.assertNotIn(request["connection"]["api_key"],response.text)
            saved=response.json()["profiles"][0]
            self.assertEqual(client.get(services).json()["profile"],active)
            pricing=client.get("/api/costs/pricing").raise_for_status().json()
            self.assertNotIn("current-alias",[row["model"] for row in pricing])
            priced=next(row["price"] for row in pricing if row["key"]==saved["cost_model"]["key"])
            self.assertEqual(priced["unit_rate"],7)

            manager=Production(ProjectStore(Path(tmp)))
            project,run_id=(str(uuid4()) for _ in range(2))
            client.post("/api/projects",json=dict(id=project,title="分集交付")).raise_for_status()
            run=dict(id=run_id,project_id=project,state="design",pipeline="native_av",video_family="seedance-2.0",
                     episodes=[],agent=dict(phase="planning",assets=[]),board=dict(released=False,revision=1,images={}))
            with manager.store.connect() as conn:
                conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(run_id,project,"test",run["state"],json.dumps(run)))
            path=f"/api/projects/{project}/productions"
            public=client.get(path).raise_for_status().json()[0]
            self.assertEqual([option["label"] for option in public["video_models"]],["备用视频渠道 · custom-video-alias"])
            self.assertIsNone(public["video_model_selection"])
            self.assertFalse(public["video_model_label"])
            with manager.store.connect() as conn:
                profile=manager.video_profile_for(conn,run)
                self.assertFalse(profile.video_model())
                self.assertNotIn(profile.video_service(),manager.video_keys_for(conn,run,profile))
            first=client.put(presets,json=dict(kind="video",family="seedance-2.0",name="标准视频渠道",
                connection=dict(model="standard-model",base_url="https://standard.example/v3",api_key="standard-key"))
            ).raise_for_status().json()["id"]
            client.post(f"{presets}/{first}/activate").raise_for_status()
            self.assertEqual(client.get(services).raise_for_status().json()["applied_preset_ids"],[first])
            self.assertIsNone(client.get(path).raise_for_status().json()[0]["video_model_selection"])
            switched=client.post(f"{path}/{run_id}/video-model",json=dict(
                family="seedance-2.0-mini",preset_id=saved["id"],revision=1)).raise_for_status().json()
            self.assertEqual(switched["video_model_selection"],saved["id"])
            self.assertEqual(switched["video_model_label"],"备用视频渠道 · custom-video-alias")
            self.assertEqual(client.get(services).json()["profile"],active)
            with manager.store.connect() as conn:
                run=manager.read(conn,run_id,project)
                profile=manager.video_profile_for(conn,run)
                self.assertEqual(profile.video_model(),"custom-video-alias")
                self.assertEqual(profile.video_url(),"https://api.ofox.ai/v1/videos")
                self.assertEqual(profile.video_protocol(),"openrouter")
                self.assertEqual(manager.video_keys_for(conn,run,profile)["video"],"saved-channel-secret")

            in_use=client.delete(f"{presets}/{saved['id']}")
            self.assertEqual(in_use.status_code,409)
            self.assertIn("制作版本",in_use.json()["detail"])
            applied=client.post(f"{presets}/{saved['id']}/activate").raise_for_status().json()
            self.assertEqual(applied["profile"],active)
            self.assertEqual(applied["applied_preset_ids"],[saved["id"]])
            self.assertEqual(client.delete(f"{presets}/{saved['id']}").status_code,409)
            self.assertEqual(client.get(services).raise_for_status().json()["applied_preset_ids"],[saved["id"]])
            self.assertEqual(client.get(path).raise_for_status().json()[0]["video_model_selection"],saved["id"])

            legacy=client.post(f"{path}/{run_id}/video-model",json=dict(
                family="seedance-2.0-mini",revision=switched["board"]["revision"])).raise_for_status().json()
            self.assertIsNone(legacy["video_model_selection"])
            self.assertEqual([row["value"] for row in legacy["video_models"]],[saved["id"],first])
            with manager.store.connect() as conn:
                stalled=manager.read(conn,run_id,project)
                stalled.update(state="needs_services",missing=["video"],video_confirmed=True)
                stalled["board"]["released"]=True
                manager.write(conn,stalled)
            self.assertTrue(client.get(path).raise_for_status().json()[0]["can_recover_video_model"])
            blocked=client.post(f"{path}/{run_id}/video-model",json=dict(
                family="seedance-2.0",preset_id=first,revision=legacy["board"]["revision"]))
            self.assertEqual(blocked.status_code,409)
            restored=client.post(f"{path}/{run_id}/video-model",json=dict(
                family="seedance-2.0-mini",preset_id=saved["id"],revision=legacy["board"]["revision"])).raise_for_status().json()
            self.assertEqual(restored["video_model_selection"],saved["id"])
            client.patch(services,json=dict(video_key="other-account-secret",video_base="https://other.example/v3")).raise_for_status()
            with manager.store.connect() as conn:
                first_run=dict(video_family="seedance-2.0",video_configuration=dict(id=first))
                mini_run=dict(video_family="seedance-2.0-mini",video_configuration=dict(id=saved["id"]))
                for current, host, key in ((first_run,"https://standard.example/v3","standard-key"),
                                           (mini_run,"https://api.ofox.ai/v1/videos","saved-channel-secret")):
                    profile=manager.video_profile_for(conn,current)
                    self.assertEqual(profile.video_url(),host)
                    self.assertEqual(manager.video_keys_for(conn,current,profile)["video"],key)

            request.update(id=saved["id"],name="更新名称")
            request["connection"].pop("api_key")
            client.put(presets,json=request).raise_for_status()
            request["connection"]["base_url"]="https://other.example/v3"
            self.assertEqual(client.put(presets,json=request).status_code,409)
            request["connection"]["base_url"]="https://api.ofox.ai/v1/videos"
            request.pop("price")
            request.update(clear_price=True,expected_model_key=saved["cost_model"]["key"])
            client.put(presets,json=request).raise_for_status()
            prices=client.get("/api/costs/pricing").raise_for_status().json()
            self.assertIsNone(next(row["price"] for row in prices if row["key"]==saved["cost_model"]["key"]))

    def test_existing_video_defaults_are_migrated_and_new_versions_inherit_one_default(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}):
            store=ProjectStore(Path(tmp))
            old_id,old_project=(str(uuid4()) for _ in range(2))
            with TestClient(create_app(),base_url="http://localhost") as client:
                presets={family:client.put("/api/production/media-presets",json=dict(kind="video",name=family,family=family,
                    connection=dict(model=family,base_url="https://video.example/v3",api_key="test-key"))
                ).raise_for_status().json()["id"] for family in ("seedance-2.0","wan3")}
                with store.connect() as conn:
                    conn.executemany("INSERT INTO media_preset_activations VALUES (?,?)",presets.items())
                    conn.execute("INSERT INTO projects(id,title) VALUES (?,?)",(old_project,"已有版本"))
                    old=dict(id=old_id,project_id=old_project,state="design",pipeline="native_av",video_family="wan3",
                             board=dict(revision=1,released=False,images={}),agent=dict(phase="planning",assets=[]),episodes=[])
                    conn.execute("INSERT INTO productions VALUES (?,?,?,?,?)",(old_id,old_project,"test",old["state"],json.dumps(old)))
            manager=Production(store)
            self.assertEqual(manager.service_info()["applied_preset_ids"],[presets["seedance-2.0"]])

            def start_project():
                pid,eid=(str(uuid4()) for _ in range(2))
                with store.connect() as conn:
                    conn.execute("INSERT INTO projects(id,title,country,locale) VALUES (?,?,?,?)",(pid,"新版本","US","en-US"))
                    conn.execute("INSERT INTO videos VALUES (?,?,?,?,?,?,?)",(eid,pid,1,"part.mp4",".mp4",8,1))
                with patch.object(manager,"launch"):
                    return pid,manager.start(pid)

            initial_pid,initial=start_project()
            self.assertEqual(initial["video_model_selection"],presets["seedance-2.0"])
            manager.activate_media_preset(presets["wan3"])
            _,switched=start_project()
            self.assertEqual((switched["video_family"],switched["video_model_selection"]),("wan3",presets["wan3"]))
            with store.connect() as conn:
                self.assertEqual(manager.read(conn,old_id,old_project)["video_configuration"]["id"],presets["wan3"])
                self.assertEqual(manager.read(conn,initial["id"],initial_pid)["video_configuration"]["id"],
                                 presets["seedance-2.0"])

    def test_seedance_output_tokens_are_priced_without_input_tokens(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            profile=MediaProfile(video_family="seedance-2.0-mini",seedance_mini_model="seedance-test")
            client.put("/api/production/media-presets",json=dict(kind="video",family=profile.video_family,name="Seedance",
                connection=dict(model=profile.video_model(),base_url=profile.video_url(),api_key="test-key"))).raise_for_status()
            ledger=Production(ProjectStore(Path(tmp))).settings().ledger
            model=profile.cost_model("video")
            usage=dict(status="success",total_tokens=10_000,output_tokens=10_000,media_seconds=5)
            old=ledger.start_media(model,5,"720p")
            ledger.finish_media(old,usage.copy())
            price=dict(mode="io_tokens",input_rate=10,cached_input_rate=3,output_rate=6)
            client.put("/api/costs/pricing",json=dict(model_key=model["key"],price=price)).raise_for_status()
            new=ledger.start_media(model,5,"720p")
            ledger.finish_media(new,usage.copy())

            report=client.get("/api/costs",params=dict(kind="video")).raise_for_status().json()
            self.assertEqual(report["totals"]["priced"],2)
            rows={row["id"]:row for row in report["rows"]}
            self.assertEqual(rows[old]["price_source"],"backfill")
            self.assertIsNone(rows[new]["price_source"])
            for row in rows.values():
                self.assertAlmostEqual(row["cost"],.06)
                self.assertTrue(row["output_token_billing"])
                self.assertIsNone(row["input_tokens"])
            self.assertIsNone(MediaPrice(**price).cost(dict(rows[old],protocol="wan3")))
            self.assertIsNone(MediaPrice(**price).cost(dict(rows[old],total_tokens=11_000)))

    def test_media_presets_restore_and_delete_each_connection(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            services="/api/production/services"
            presets="/api/production/media-presets"
            pricing="/api/costs/pricing"
            routes=(
                ("image",None,"openai",dict(image_provider="gpt-image"),"gpt_image_model","image",.25),
                ("video","seedance-2.0","video",{},"seedance_20_model","tokens",7),
                ("speech",None,"speech",{},"speech_model","second",.0025),
            )
            manager=Production(ProjectStore(Path(tmp)))
            for kind,family,service,options,model_field,mode,rate in routes:
                with self.subTest(kind=kind):
                    snapshots=[]
                    for n in (1,2):
                        endpoint=f"https://{kind}-{n}.example/v1"
                        model=f"model-{kind}-{n}"
                        key=f"secret-{kind}-{n}"
                        stored=client.put(presets,json=dict(kind=kind,name=f"{kind} {n}",family=family,
                                                          connection=dict(model=model,base_url=endpoint,api_key=key,**options))).raise_for_status()
                        self.assertNotIn(key,stored.text)
                        preset=stored.json()["id"]
                        choice=next(row["cost_model"] for row in stored.json()["profiles"] if row["id"]==preset)
                        snapshots.append((preset,choice,endpoint,key))
                    first,second=snapshots
                    priced=client.put(pricing,json=dict(model_key=first[1]["key"],price=dict(mode=mode,unit_rate=rate)))
                    self.assertEqual(priced.raise_for_status().status_code,200)
                    for preset,quote,endpoint,key in (first,second,first):
                        result=client.post(f"{presets}/{preset}/activate",json={}).raise_for_status()
                        self.assertNotIn(key,result.text)
                        applied=client.get(services).raise_for_status().json()["applied_preset_ids"]
                        self.assertEqual(set(applied)&{first[0],second[0]},{preset})
                        with manager.store.connect() as conn:
                            if kind=="video":
                                run=dict(video_family=family,video_configuration=dict(id=preset))
                                profile=manager.video_profile_for(conn,run)
                                keys=manager.video_keys_for(conn,run,profile)
                            else:
                                profile=manager.profile(conn)
                                keys=manager.keys(conn)
                            self.assertEqual(getattr(profile,service+"_base"),endpoint)
                            self.assertEqual(getattr(profile,model_field),quote["model"])
                            self.assertEqual(keys[service],key)
                    by_key={row["key"]:row for row in client.get(pricing).raise_for_status().json()}
                    self.assertAlmostEqual(by_key[first[1]["key"]]["price"]["unit_rate"],rate)
                    self.assertIsNone(by_key[second[1]["key"]]["price"])
                    if kind=="video":
                        ledger=manager.settings().ledger
                        call=ledger.start_media(first[1],4,"480p")
                        ledger.finish_media(call,dict(status="success",task_id="video-task",total_tokens=10_000,media_seconds=4))
                        costs=client.get("/api/costs",params=dict(kind="video")).raise_for_status().json()
                        receipt=next(row for row in costs["rows"] if row["id"]==call)
                        self.assertAlmostEqual(receipt["cost"],.07)
                    else:
                        in_use=client.delete(f"{presets}/{first[0]}")
                        self.assertEqual(in_use.status_code,409)
                        self.assertIn("全局使用",in_use.json()["detail"])
                        client.post(f"{presets}/{second[0]}/activate").raise_for_status()
                    deleted=client.delete(f"{presets}/{first[0]}").raise_for_status().json()
                    self.assertNotIn(first[0],[row["id"] for row in deleted["profiles"]])
                    if kind=="video":
                        self.assertNotIn(first[0],deleted["applied_preset_ids"])
                        self.assertNotIn(second[0],deleted["applied_preset_ids"])
                        client.post(f"{presets}/{second[0]}/activate").raise_for_status()
                        remaining=client.delete(f"{presets}/{second[0]}").raise_for_status().json()
                        self.assertFalse(any(row["kind"]=="video" for row in remaining["profiles"]))
                        self.assertNotIn(second[0],remaining["applied_preset_ids"])
                        costs=client.get("/api/costs",params=dict(kind="video")).raise_for_status().json()
                        self.assertEqual(costs["rows"],[receipt])
                        self.assertEqual(ledger.pricing()[first[1]["key"]],receipt["pricing"])
                    else:
                        self.assertIn(second[0],deleted["applied_preset_ids"])
                    self.assertEqual(client.delete(f"{presets}/{first[0]}").status_code,404)
            self.assertEqual(len(client.get(presets).raise_for_status().json()),2)

    def test_applied_preset_identifies_the_selected_copy_and_excludes_unapplied_edits(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            services="/api/production/services"
            presets="/api/production/media-presets"
            connection=dict(model="speech-alias",base_url="https://speech.example/v1",api_key="first-key")
            request=dict(kind="speech",name="同一渠道",connection=connection)
            first=client.put(presets,json=request).raise_for_status().json()["id"]
            copy=client.put(presets,json={**request,"name":"同一渠道副本"}).raise_for_status().json()["id"]
            different=client.put(presets,json={**request,"name":"另一个账号",
                "connection":{**connection,"api_key":"second-key"}}).raise_for_status().json()["id"]

            client.patch(services,json=dict(speech_model=connection["model"],speech_base=connection["base_url"],
                                            speech_key="second-key")).raise_for_status()
            self.assertEqual(client.get(services).raise_for_status().json()["applied_preset_ids"],[different])
            client.post(f"{presets}/{copy}/activate").raise_for_status()
            self.assertEqual(client.get(services).raise_for_status().json()["applied_preset_ids"],[copy])

            changed=client.put(presets,json={**request,"id":copy,
                "connection":{**connection,"model":"edited-alias","api_key":None}}).raise_for_status().json()
            self.assertEqual(changed["applied_preset_ids"],[])
            self.assertEqual(client.get(services).raise_for_status().json()["profile"]["speech_model"],connection["model"])
            applied=client.post(f"{presets}/{first}/activate").raise_for_status().json()
            self.assertEqual(applied["applied_preset_ids"],[first])

    def test_cost_report_fills_missing_prices_with_matching_configuration_only(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            edit=dict(expected_version=0,model="shared-model",protocol="responses",base_url="https://first.example/v1",
                      api_key="test-key",currency="CNY")
            client.put("/api/llm",json=edit).raise_for_status()
            manager=Production(ProjectStore(Path(tmp)))
            ledger=manager.settings().ledger
            config=manager.model_config()
            usage=dict(status="success",input_tokens=1000,cached_tokens=200,output_tokens=50,total_tokens=1050)
            matched=ledger.start(config,"待补算")
            ledger.finish(matched,usage)
            priced=ledger.start(config,"已有估算")
            ledger.finish(priced,dict(usage,cost=.008))
            legacy=SimpleNamespace(model=config.model,protocol=config.protocol,max_output_tokens=8192,currency="CNY",
                                   input_rate=None,output_rate=None)
            ambiguous=ledger.start(legacy,"旧供应商不明")
            ledger.finish(ambiguous,usage)

            profile=MediaProfile(seedream_model="historical-image")
            model=profile.cost_model("image")
            media=ledger.start_media(model,None,"2K")
            ledger.finish_media(media,dict(status="success",quantity=1))
            self.assertEqual(client.get("/api/costs").json()["totals"]["priced"],1)

            edit.update(expected_version=1,api_key=None,input_rate=2,cached_input_rate=.5,output_rate=10)
            client.put("/api/llm",json=edit).raise_for_status()
            client.put("/api/llm/profiles",json=dict(edit,expected_version=0,base_url="https://other.example/v1",
                       api_key="other-key",input_rate=5)).raise_for_status()
            ledger.save_price(model["key"],MediaPrice(mode="image",unit_rate=.06))
            rows={row["id"]:row for row in client.get("/api/costs").raise_for_status().json()["rows"]}
            self.assertAlmostEqual(rows[matched]["cost"],.0022)
            self.assertEqual(rows[matched]["price_source"],"backfill")
            self.assertEqual(rows[matched]["cached_input_rate"],.5)
            self.assertEqual(rows[priced]["cost"],.008)
            self.assertIsNone(rows[priced]["price_source"])
            self.assertIsNone(rows[ambiguous]["cost"])
            self.assertAlmostEqual(rows[media]["cost"],.06)
            self.assertEqual(rows[media]["price_source"],"backfill")

            client.put("/api/llm",json=dict(edit,expected_version=2,input_rate=12)).raise_for_status()
            rows={row["id"]:row for row in client.get("/api/costs").raise_for_status().json()["rows"]}
            self.assertAlmostEqual(rows[matched]["cost"],.0022)
            self.assertEqual(rows[matched]["input_rate"],2)

    def test_costs_record_media_units_and_pin_video_prices_at_submission(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            root=Path(tmp)
            profile=MediaProfile(seedream_model="image-count",gpt_image_model="image-token",seedance_20_model="video-token",
                                 wan_model="video-time",wan_base="https://wan.example/api/v1",speech_model="speech-time")
            client.patch("/api/production/services",json=profile.model_dump(exclude_unset=True)).raise_for_status()
            for family in ("seedance-2.0","wan3"):
                video=profile.model_copy(update=dict(video_family=family))
                client.put("/api/production/media-presets",json=dict(kind="video",family=family,name=family,
                    connection=dict(model=video.video_model(),base_url=video.video_url(),api_key="test-key"))).raise_for_status()
            models={row["model"]:row for row in client.get("/api/costs/pricing").raise_for_status().json()}

            def price(model, mode, **rates):
                client.put("/api/costs/pricing",json=dict(model_key=models[model]["key"],
                    price=dict(mode=mode,currency="USD",**rates))).raise_for_status()

            price("image-count","image",unit_rate=.3)
            price("image-token","image_tokens",input_rate=5,image_input_rate=8,output_rate=30)
            price("video-token","tokens",unit_rate=4)
            price("video-time","second",unit_rate=.15,resolution_rates={"480p":.2})
            price("speech-time","second",unit_rate=.02)
            manager=Production(ProjectStore(root))
            ledger=manager.settings().ledger
            keys={name:"secret-test" for name in ("ark","openai","speech","wan")}
            ark=manager.media_services(profile,keys)
            gpt=manager.media_services(profile.model_copy(update=dict(image_provider="gpt-image")),keys)
            wan=manager.video_services(profile.model_copy(update=dict(video_family="wan3")),keys)
            finished="https://example.test/output.mp4"
            media_run=str(uuid4())
            scope=run_scope.set(media_run)
            try:
                audio=root/"speech.mp3"
                audio.write_bytes(b"input")
                submitted=[
                    httpx.Response(200,json=dict(data=[dict(b64_json="aW1hZ2U=")],usage=dict(generated_images=1,output_tokens=12))),
                    httpx.Response(200,json=dict(data=[dict(b64_json="aW1hZ2U=")],usage=dict(input_tokens=300,
                        output_tokens=700,total_tokens=1000,input_tokens_details=dict(text_tokens=100,image_tokens=200)))),
                    httpx.Response(200,json=dict(id="ark-task")),
                    httpx.Response(200,json=dict(output=dict(task_id="wan-task"))),
                    httpx.Response(200,json=dict(duration=7.25,segments=[])),
                ]
                with patch("video_studio.render_services.httpx.post",side_effect=submitted):
                    for i,svc in enumerate((ark,gpt)):
                        svc.image(None,None,"prompt",(1024,1024),root/f"image-{i}.bin")
                    self.assertEqual(ark.submit_video("prompt",[],8,"9:16"),"ark-task")
                    self.assertEqual(wan.submit_video("prompt",[],10,"9:16"),"wan-task")
                    self.assertEqual(ark.transcribe(audio),[])
                price("video-token","tokens",unit_rate=40)
                with patch("video_studio.render_services.httpx.Client") as polling:
                    get=polling.return_value.__enter__.return_value.get
                    get.side_effect=[
                        httpx.Response(200,json=dict(status="succeeded",content=dict(video_url=finished),
                                                    usage=dict(completion_tokens=4000),duration=7)),
                        httpx.Response(200,json=dict(status="succeeded",content=dict(video_url=finished))),
                        httpx.Response(200,json=dict(output=dict(task_status="SUCCEEDED",video_url=finished))),
                    ]
                    self.assertEqual(ark.await_video("ark-task"),finished)
                    self.assertEqual(ark.await_video("ark-task"),finished)
                    self.assertEqual(wan.await_video("wan-task"),finished)
                    wan.record_video_duration("wan-task",9.5)
                config=SimpleNamespace(model="translation-test",protocol="responses",max_output_tokens=1000,
                                       currency="USD",input_rate=1,output_rate=2)
                call=ledger.start(config,"目标语言台词翻译")
                ledger.finish(call,dict(status="success",input_tokens=100,output_tokens=50,total_tokens=150,cost=.0002))
            finally:
                run_scope.reset(scope)

            report=client.get("/api/costs",params=dict(run_id=media_run)).raise_for_status().json()
            self.assertEqual(report["totals"]["calls"],6)
            rows={row["model"]:row for row in report["rows"]}
            self.assertEqual(rows["image-count"]["quantity"],1)
            self.assertAlmostEqual(rows["image-count"]["cost"],.3)
            self.assertAlmostEqual(rows["image-token"]["cost"],.0231)
            self.assertAlmostEqual(rows["video-token"]["cost"],.016)
            self.assertEqual(rows["video-token"]["pricing"]["unit_rate"],4)
            self.assertEqual(rows["video-token"]["media_seconds"],7)
            self.assertEqual(rows["video-time"]["duration_source"],"output")
            self.assertEqual(rows["video-time"]["variant"],"480p")
            self.assertAlmostEqual(rows["video-time"]["cost"],1.9)
            self.assertAlmostEqual(rows["speech-time"]["cost"],.145)
            self.assertEqual(rows["translation-test"]["kind"],"text")
            self.assertEqual(rows["translation-test"]["stage"],"目标语言台词翻译")
            self.assertEqual(client.get("/api/costs?kind=video").json()["totals"]["calls"],2)
            self.assertEqual(client.get("/api/llm/usage").json()["totals"]["calls"],1)
            self.assertNotIn("secret-test",json.dumps(report))

    def test_video_second_prices_are_saved_and_calculated_by_resolution(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            presets="/api/production/media-presets"
            pricing="/api/costs/pricing"
            ledger=Production(ProjectStore(Path(tmp))).settings().ledger
            connection=dict(model="wan3.0-video",base_url="https://video.example/api/v1",api_key="test-secret")
            rates={"480p":.1,"720p":.2,"1080p":0}
            price=dict(mode="second",resolution_rates=rates)
            saved=client.put(presets,json=dict(kind="video",family="wan3",name="按分辨率计价",
                connection=connection,price=price)).raise_for_status().json()["profiles"][0]["cost_model"]
            catalog=client.get(pricing).raise_for_status().json()
            self.assertEqual(next(row for row in catalog if row["key"]==saved["key"])["price"]["resolution_rates"],rates)
            self.assertEqual(client.put(presets,json=dict(kind="speech",name="ASR",connection=connection,price=price)).status_code,422)

            calls={variant:ledger.start_media(saved,5,variant) for variant in ("480p","720P","1080p","4k",None)}
            for call in calls.values():
                ledger.finish_media(call,dict(status="success",media_seconds=5))

            def details():
                return {row["id"]:row for row in client.get("/api/costs?kind=video").raise_for_status().json()["rows"]}

            rows=details()
            self.assertEqual([rows[calls[variant]]["cost"] for variant in calls],[.5,1,0,None,None])
            updated={**price,"unit_rate":.4,"resolution_rates":{**rates,"720p":.3}}
            client.put(pricing,json=dict(model_key=saved["key"],price=updated)).raise_for_status()
            new=ledger.start_media(saved,5,"720p")
            ledger.finish_media(new,dict(status="success",media_seconds=5))
            rows=details()
            self.assertEqual(rows[calls["720P"]]["cost"],1)
            self.assertEqual(rows[new]["cost"],1.5)
            for variant in ("4k",None):
                self.assertEqual(rows[calls[variant]]["cost"],2)
                self.assertEqual(rows[calls[variant]]["price_source"],"backfill")

    def test_existing_video_second_price_moves_to_480p(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            manager=Production(ProjectStore(Path(tmp)))
            ledger=manager.settings().ledger
            models={}
            for name,kind in (("legacy-video","video"),("new-default","video"),("legacy-speech","speech")):
                saved=client.put("/api/production/media-presets",json=dict(kind=kind,name=name,
                    family="wan3" if kind=="video" else None,
                    connection=dict(model=name,base_url="https://api.example/v1",api_key="test-key")
                )).raise_for_status().json()
                models[name]=next(row["cost_model"] for row in saved["profiles"] if row["id"]==saved["id"])
            legacy=json.dumps(dict(mode="second",unit_rate=.25,currency="USD"))
            video=models["legacy-video"]
            with manager.store.connect() as conn:
                conn.executemany("INSERT INTO media_model_pricing VALUES (?,?)",
                                 [(models[name]["key"],legacy) for name in ("legacy-video","legacy-speech")])
            ledger.save_price(models["new-default"]["key"],MediaPrice(mode="second",unit_rate=.5))
            historical=ledger.start_media(video,4,"720p")
            ledger.finish_media(historical,dict(status="success",media_seconds=4,price_source="backfill"))

            prices={row["model"]:row["price"] for row in client.get("/api/costs/pricing").raise_for_status().json()}
            self.assertEqual(prices["legacy-video"]["resolution_rates"],{"480p":.25})
            self.assertIsNone(prices["legacy-video"]["unit_rate"])
            self.assertEqual(prices["legacy-video"]["currency"],"USD")
            self.assertEqual(prices["new-default"]["unit_rate"],.5)
            self.assertEqual(prices["legacy-speech"],json.loads(legacy))
            call=ledger.start_media(video,4,"720p")
            ledger.finish_media(call,dict(status="success",media_seconds=4))
            costs={row["id"]:row for row in client.get("/api/costs?kind=video").raise_for_status().json()["rows"]}
            self.assertIsNone(costs[call]["cost"])
            self.assertEqual(costs[historical]["cost"],1)
            self.assertEqual(costs[historical]["pricing"],json.loads(legacy))

    def test_costs_group_all_versions_of_one_project_and_keep_asr_separate(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            project,other,first,second,unrelated=(str(uuid4()) for _ in range(5))
            for key,title in ((project,"两版短剧"),(other,"另一部剧")):
                client.post("/api/projects",json=dict(id=key,title=title)).raise_for_status()
            store=ProjectStore(Path(tmp))
            manager=Production(store)
            ledger=manager.settings().ledger
            with store.connect() as conn:
                conn.executemany("INSERT INTO productions VALUES (?,?,?,?,?)",[
                    (first,project,"first","review","{}"),(second,project,"second","review","{}"),
                    (unrelated,other,"other","review","{}"),
                ])

            config=SimpleNamespace(model="text-test",protocol="responses",max_output_tokens=1000,
                                   currency="CNY",input_rate=1,output_rate=2)
            for run in (first,unrelated):
                scope=run_scope.set(run)
                try:
                    call=ledger.start(config,"目标语言台词翻译")
                    ledger.finish(call,dict(status="success",cost=1.5,input_tokens=100,cached_tokens=30,output_tokens=20,total_tokens=120))
                finally:
                    run_scope.reset(scope)
            with store.connect() as conn:
                conn.execute("UPDATE llm_calls SET kind='translation' WHERE run_id=?",(first,))

            scope=run_scope.set(second)
            title=project_scope.set((project,"两版短剧"))
            try:
                call=ledger.start_media(MediaProfile().cost_model("speech"),None,None)
                ledger.finish_media(call,dict(status="success",media_seconds=12,total_tokens=15))
            finally:
                project_scope.reset(title)
                run_scope.reset(scope)

            selected=client.get("/api/costs",params=dict(project_id=project)).raise_for_status().json()
            self.assertEqual(selected["totals"]["calls"],2)
            self.assertEqual({row["kind"] for row in selected["rows"]},{"speech","text"})
            self.assertEqual({row["run_id"] for row in selected["rows"]},{first,second})
            self.assertEqual((selected["totals"]["input_tokens"],selected["totals"]["output_tokens"],selected["totals"]["tokens"]),(100,20,135))
            asr=client.get("/api/costs",params=dict(project_id=project,kind="speech")).raise_for_status().json()
            self.assertEqual(asr["totals"]["seconds"],12)
            self.assertEqual(asr["totals"]["calls"],1)
            whole=client.get("/api/costs").raise_for_status().json()
            self.assertEqual({row["title"]:row["calls"] for row in whole["projects"]},{"两版短剧":2,"另一部剧":1})
            summary=next(row for row in whole["projects"] if row["id"]==project)
            self.assertEqual((summary["input_tokens"],summary["cached_tokens"],summary["output_tokens"],summary["tokens"]),(100,30,20,135))
            self.assertEqual({p["id"] for p in whole["project_options"]},{project,other})

            pricing_key=MediaProfile().cost_model("speech")["key"]
            ledger.save_price(pricing_key,MediaPrice(mode="second",unit_rate=.04))
            self.assertEqual(client.post("/api/costs/clear",json={"scope":"project"}).status_code,422)
            self.assertEqual(client.post("/api/costs/clear",json={"scope":"all","project_id":project}).status_code,422)
            self.assertEqual(client.post("/api/costs/clear",json={"scope":"project","project_id":project}).json(),{"deleted":2})
            self.assertEqual(client.get("/api/costs").json()["totals"]["calls"],1)
            self.assertEqual(client.get("/api/costs",params={"project_id":other}).json()["totals"]["calls"],1)
            self.assertEqual(client.post("/api/costs/clear",json={"scope":"all"}).json(),{"deleted":1})
            self.assertEqual(client.get("/api/costs").json()["totals"]["calls"],0)
            self.assertEqual(ledger.pricing()[pricing_key]["unit_rate"],.04)
            self.assertEqual(len(client.get("/api/projects").json()),2)

    def test_image_cost_backfills_missing_cache_breakdown_at_regular_input_rate(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            edit=dict(image_provider="gpt-image",gpt_image_model="image-without-cache-breakdown")
            client.patch("/api/production/services",json=edit).raise_for_status()
            model=MediaProfile(**edit).cost_model("image")
            ledger=Production(ProjectStore(Path(tmp))).settings().ledger
            usage=dict(status="success",quantity=1,input_tokens=1000,output_tokens=200,total_tokens=1200)
            old=ledger.start_media(model,None,"1024x1024")
            ledger.finish_media(old,usage.copy())

            price=dict(mode="io_tokens",input_rate=2,cached_input_rate=.5,output_rate=5)
            client.put("/api/costs/pricing",json=dict(model_key=model["key"],price=price)).raise_for_status()
            new=ledger.start_media(model,None,"1024x1024")
            ledger.finish_media(new,usage.copy())

            report=client.get("/api/costs",params=dict(kind="image")).raise_for_status().json()
            self.assertEqual(report["totals"]["priced"],2)
            rows={row["id"]:row for row in report["rows"]}
            self.assertEqual(rows[old]["price_source"],"backfill")
            self.assertIsNone(rows[new]["price_source"])
            for row in rows.values():
                self.assertAlmostEqual(row["cost"],.003)
                self.assertIsNone(row["cached_tokens"])

            price["output_rate"]=15
            client.put("/api/costs/pricing",json=dict(model_key=model["key"],price=price)).raise_for_status()
            report=client.get("/api/costs",params=dict(kind="image")).raise_for_status().json()
            rows={row["id"]:row for row in report["rows"]}
            self.assertAlmostEqual(report["costs"][0]["cost"],.008)
            self.assertAlmostEqual(rows[old]["cost"],.005)
            self.assertEqual(rows[old]["pricing"]["output_rate"],15)
            self.assertAlmostEqual(rows[new]["cost"],.003)
            self.assertEqual(rows[new]["pricing"]["output_rate"],5)

    def test_cached_input_is_a_subset_and_requires_a_separate_rate(self):
        price=MediaPrice(mode="io_tokens",input_rate=2,cached_input_rate=0,output_rate=5)
        usage=provider_usage({"usage":{"prompt_tokens":1000,"completion_tokens":200,"prompt_cache_hit_tokens":400}})
        self.assertEqual(usage["cached_tokens"],400)
        self.assertAlmostEqual(price.cost(usage),.0022)
        self.assertIsNone(input_output_cost(1000,400,200,2,None,5))
        self.assertIsNone(input_output_cost(1000,None,200,2,.5,5))
        self.assertIsNone(input_output_cost(1000,1001,200,2,.5,5))
        self.assertAlmostEqual(input_output_cost(1000,0,200,2,None,5),.003)
        self.assertEqual(MediaProfile(speech_model="gpt-4o-mini-transcribe").cost_model("speech")["default_mode"],"io_tokens")
        self.assertEqual(MediaProfile(speech_model="qwen-audio-3.1-asr-flash").cost_model("speech")["default_mode"],"second")

    def test_settings_limits_truncation_unknown_usage_and_historical_rates(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}),TestClient(create_app(),base_url="http://localhost") as client:
            edit=dict(expected_version=0,model="doubao-seed-test",base_url="https://example.test",protocol="chat_completions",
                      api_key="private-test",max_output_tokens=9123,input_rate=2,cached_input_rate=.5,output_rate=8,currency="CNY")
            client.put("/api/llm",json=edit).raise_for_status()
            config=Production(ProjectStore(Path(tmp))).model_config()
            clip=Path(tmp)/"episode.mp4"
            clip.write_bytes(b"video-payload")
            def reply(req):
                body=json.loads(req.content)
                self.assertEqual(body["max_tokens"],9123)
                self.assertTrue(body["messages"][1]["content"][-1]["video_url"]["url"].startswith("data:video/mp4;base64,"))
                self.assertEqual(body["messages"][1]["content"][-1]["video_url"]["fps"],2)
                return httpx.Response(200,json=dict(id="abc",created=1,object="chat.completion",model=config.model,
                    usage=dict(prompt_tokens=1000,completion_tokens=400,total_tokens=1400,input_tokens=0,output_tokens=0,
                               prompt_tokens_details=dict(cached_tokens=250,text_tokens=700,image_tokens=300),
                               input_tokens_details=dict(cached_tokens=0),
                               completion_tokens_details=dict(reasoning_tokens=125),
                               output_tokens_details=dict(reasoning_tokens=0)),
                    choices=[dict(index=0,finish_reason="length",message=dict(role="assistant",content="{"))]))
            token=run_scope.set("run-a")
            try:
                with patch("video_studio.director.OpenAI",side_effect=lambda **kw: OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))),self.assertRaises(ModelFailure):
                    director.ask(config,"episode",{},[("video",clip)],episode_scan.EpisodeScan)
            finally:
                run_scope.reset(token)
            edit.update(expected_version=1,cached_input_rate=1.5,output_rate=20,protocol="responses")
            client.put("/api/llm",json=edit).raise_for_status()
            config=Production(ProjectStore(Path(tmp))).model_config()
            def responses(req):
                body=json.loads(req.content)
                self.assertEqual(body["max_output_tokens"],9123)
                self.assertEqual(body["input"][1]["content"][-1]["type"],"input_video")
                self.assertEqual(body["input"][1]["content"][-1]["fps"],2)
                return httpx.Response(200,json=dict(id="b",object="response",status="completed",
                    output=[dict(type="message",role="assistant",status="completed",id="m",
                        content=[dict(type="output_text",text="assets: none\nbeats: none",annotations=[])])]))
            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(responses)))):
                director.ask(config,"",{},[("video",clip)],episode_scan.EpisodeScan)
            summary=client.get("/api/llm/usage").json()
            self.assertEqual(summary["totals"],dict(calls=2,failed=1,metered=1,priced=1,input_tokens=1000,output_tokens=400,tokens=1400))
            self.assertAlmostEqual(summary["costs"][0]["cost"],.004825)
            self.assertEqual(summary["rows"][0]["status"],"success")
            self.assertIsNone(summary["rows"][0]["cost"])
            scoped=client.get("/api/llm/usage?run_id=run-a").json()
            self.assertEqual(scoped["rows"][0]["finish_reason"],"length")
            self.assertEqual(scoped["rows"][0]["output_rate"],8)
            self.assertEqual(scoped["rows"][0]["cached_input_rate"],.5)
            self.assertEqual(scoped["rows"][0]["cached_tokens"],250)
            self.assertEqual(scoped["rows"][0]["reasoning_tokens"],125)
            self.assertEqual(scoped["rows"][0]["input_text_tokens"],700)
            self.assertEqual(scoped["rows"][0]["input_image_tokens"],300)
            self.assertNotIn("private-test",json.dumps(summary))
            self.assertNotIn("base64",json.dumps(summary))
            self.assertEqual(client.get("/api/llm/usage?page=2&size=1").json()["rows"][0]["status"],"failed")

    def test_text_usage_prefers_nonzero_values_and_breaks_ties_by_protocol(self):
        examples=[
            ("chat_completions",dict(prompt_tokens=0,input_tokens=818,completion_tokens=195,output_tokens=250)),
            ("responses",dict(input_tokens=818,prompt_tokens=900,output_tokens=0,completion_tokens=195)),
        ]
        for protocol,fields in examples:
            with self.subTest(protocol=protocol):
                config=LLMConfig(protocol=protocol,base_url="https://example.test",model="model",version=1,
                                 api_key="test",input_rate=10,output_rate=50)
                receipt=Receipt(config)
                receipt.capture(SimpleNamespace(usage=SimpleNamespace(**fields)))
                self.assertEqual(receipt.values["input_tokens"],818)
                self.assertEqual(receipt.values["output_tokens"],195)
                self.assertEqual(receipt.values["total_tokens"],1013)
                self.assertAlmostEqual(receipt.values["cost"],.01793)

    def test_total_only_text_usage_does_not_report_false_zero_cost(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            client.put("/api/llm",json=dict(expected_version=0,model="gemini-test",base_url="https://example.test",
                protocol="chat_completions",api_key="test",input_rate=10,cached_input_rate=5,output_rate=50)).raise_for_status()
            config=Production(ProjectStore(Path(tmp))).model_config()
            ledger=config._ledger
            legacy=ledger.start(config,"历史字段误读")
            ledger.finish(legacy,dict(status="success",input_tokens=0,output_tokens=0,total_tokens=1000,
                                      cached_tokens=200,reasoning_tokens=100,cost=0))
            free=ledger.start(config,"零用量")
            ledger.finish(free,dict(status="success",input_tokens=0,output_tokens=0,total_tokens=0,cost=0))
            with ledger.store.connect() as conn:
                ledger.init(conn)

            receipt=Receipt(config)
            receipt.capture(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=0,completion_tokens=0,total_tokens=1001,
                prompt_tokens_details=SimpleNamespace(cached_tokens=201),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=101))))
            latest=ledger.start(config,"仅返回总数")
            ledger.finish(latest,dict(receipt.values,status="success"))

            report=client.get("/api/costs",params=dict(kind="text")).raise_for_status().json()
            rows={row["id"]:row for row in report["rows"]}
            self.assertEqual(report["totals"]["priced"],1)
            self.assertEqual(report["totals"]["tokens"],2001)
            self.assertEqual(rows[free]["cost"],0)
            for key,total,cached,reasoning in [(legacy,1000,200,100),(latest,1001,201,101)]:
                row=rows[key]
                self.assertIsNone(row["input_tokens"])
                self.assertIsNone(row["output_tokens"])
                self.assertIsNone(row["cost"])
                self.assertEqual((row["total_tokens"],row["cached_tokens"],row["reasoning_tokens"]),
                                 (total,cached,reasoning))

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
                return schema(assets=[o],beats=[dict(seconds=.5,staging="戴上戒指",visible_character_count=0,
                    visible=[dict(key="new:ring",box=[0,0,1,1])],doubt="")])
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
                        model="doubao-seed",api_key="first-key",inventory_mode="video",h3_prompt_images=True)
            client.put("/api/llm",json=legacy).raise_for_status()
            registry=client.get("/api/llm/profiles").raise_for_status().json()
            first=registry["routing"]["default"]
            self.assertNotIn("h3_prompt_images",registry["profiles"][0])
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
            self.assertNotIn("h3_storyboard",routing)
            self.assertEqual(switch("h3_storyboard",first,routing).status_code,422)
            self.assertNotIn("h3_prompt",routing)
            self.assertEqual(switch("h3_prompt",first,routing).status_code,422)
            self.assertEqual(manager.model_config("storyboard").model,"story-model")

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

            with manager.store.connect() as conn:
                conn.execute("ALTER TABLE studio_llm_routing ADD COLUMN h3_prompt_id TEXT REFERENCES studio_llm_profiles(id)")
                conn.execute("UPDATE studio_llm_routing SET h3_prompt_id=? WHERE id=1",(first,))
            reopened=Production(manager.store).settings()
            with manager.store.connect() as conn:
                self.assertIsNone(reopened.routing(conn)["h3_prompt_id"])
            self.assertEqual(len(reopened.delete_profile(first)["profiles"]),1)

    def test_video_uses_timestamp_for_shot_and_keeps_whole_frame_without_crop(self):
        run=dict(id=str(uuid4()),agent=dict(assets=[]),episodes=[])
        ep=dict(id="ep",position=1,frames=90,clips=[dict(start=0,frames=45),dict(start=45,frames=45)])
        run["episodes"]=[ep]
        def prop(key):
            return dict(kind="props",identity=key,name=key,design="本地道具",evidence="可见",uncertain=False,box=[0,0,0,0])
        result=episode_scan.EpisodeScan.model_validate(dict(assets=[prop("new:letter"),
            prop("new:seal"),dict(prop("new:folder"),evidence_seconds=3.0),
            dict(prop("new:key"),evidence_seconds=3.25,uncertain=True)],beats=[
            dict(seconds=.5,staging="递信",visible_character_count=0,
                visible=[dict(key="new:letter",evidence_seconds=.5,box=[.2,.4,.2,.1])],doubt=""),
            dict(seconds=2.5,staging="看信",visible_character_count=0,visible=[dict(key="new:letter",box=[25,40,20,30]),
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

    def test_s3_signing_region_uses_override_endpoint_or_default(self):
        from video_studio.object_storage import connect_storage

        for host,override,expected in (
            ("s3.dualstack.eu-west-2.amazonaws.com","","eu-west-2"),
            ("cos.ap-shanghai.myqcloud.com","","ap-shanghai"),
            ("objects.example.test","","us-east-1"),
            ("s3.eu-west-2.amazonaws.com","eu-central-1","eu-central-1"),
        ):
            with self.subTest(host=host,override=override),patch("boto3.client") as client:
                profile=MediaProfile(storage_base="https://"+host,storage_region=override)
                connect_storage(profile,"synthetic-key")
                self.assertEqual(client.call_args.kwargs["region_name"],expected)

    def test_large_analysis_video_uses_legacy_storage_across_retries(self):
        signed="https://assets-123.cos.ap-shanghai.myqcloud.com/analysis.mp4?signature=temporary"
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            client.put("/api/llm",json=dict(expected_version=0,model="vision-test",base_url="https://example.test",
                                           protocol="chat_completions",api_key="test")).raise_for_status()
            client.patch("/api/production/services",json=dict(cos_base="https://assets-123.cos.ap-shanghai.myqcloud.com",
                cos_secret_id="storage-id",cos_key="storage-secret")).raise_for_status()
            config=Production(ProjectStore(Path(tmp))).model_config("assets")
            short=Path(tmp)/"short.mp4"
            short.write_bytes(b"short")
            long=Path(tmp)/"long.mp4"
            with long.open("wb") as file:
                file.truncate(7_500_000)
            requests=[]
            def reply(request):
                body=json.loads(request.content)
                requests.append([part["video_url"]["url"] for part in body["messages"][1]["content"]
                                 if part["type"]=="video_url"])
                output="assets: none" if len(requests)==1 else "assets: none\nbeats: none"
                return httpx.Response(200,json=dict(id="reply",created=1,object="chat.completion",model="vision-test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=output))]))
            with patch("boto3.client") as storage,patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                cos=storage.return_value
                cos.generate_presigned_url.return_value=signed
                result=director.ask(config,"analyse",{},[("short",short),("long",long)],episode_scan.EpisodeScan)
            self.assertEqual(result.assets,[])
            self.assertEqual(requests,[["data:video/mp4;base64,c2hvcnQ=",signed]]*2)
            self.assertEqual(storage.call_args.kwargs["endpoint_url"],"https://cos.ap-shanghai.myqcloud.com")
            self.assertEqual(storage.call_args.kwargs["config"].s3["addressing_style"],"virtual")
            cos.put_object.assert_called_once()
            uploaded=cos.put_object.call_args.kwargs
            self.assertEqual(uploaded["ContentType"],"video/mp4")
            params={key:uploaded[key] for key in ("Bucket","Key")}
            cos.generate_presigned_url.assert_called_once_with("get_object",Params=params,ExpiresIn=3600)
            cos.delete_object.assert_called_once_with(**params)

    def test_project_reuses_analysis_video_across_models_and_cleans_up_on_delete(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"STUDIO_DATA_DIR":tmp,"STUDIO_DATABASE_URL":""}), \
                TestClient(create_app(),base_url="http://localhost") as client:
            project=str(uuid4())
            endpoint=f"/api/projects/{project}"
            client.post("/api/projects",json=dict(id=project,title="短剧")).raise_for_status()
            host="objects.example.test"
            storage_settings=dict(storage_base=f"https://{host}",
                storage_bucket="analysis-media",storage_region="us-east-1",storage_addressing_style="path",
                storage_access_key_id="storage-id",storage_key="storage-secret")
            services="/api/production/services"
            client.patch(services,json=storage_settings).raise_for_status()
            fields=dict(base_url="https://example.test",protocol="chat_completions",api_key="test")
            root=Path(tmp)
            paths=[root/name for name in ("episode.mp4","same-video.mp4")]
            for path in paths:
                with path.open("wb") as file:
                    file.write(b"same video")
                    file.truncate(7_500_000)

            requests=[]
            def reply(request):
                body=json.loads(request.content)
                requests.append((body["model"], body["messages"][1]["content"][-1]["video_url"]["url"]))
                return httpx.Response(200,json=dict(id="reply",created=1,object="chat.completion",model=body["model"],
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",
                                 content="assets: none\nbeats: none"))]))

            with patch("boto3.client") as storage,patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                cos=storage.return_value
                cos.head_object.side_effect=[
                    ClientError(dict(Error=dict(Code="404"),ResponseMetadata=dict(HTTPStatusCode=404)),"HeadObject"),
                    {},
                    ClientError(dict(Error=dict(Code="403"),ResponseMetadata=dict(HTTPStatusCode=403)),"HeadObject"),
                ]
                urls=[f"https://{host}/analysis.mp4?signature={i}" for i in range(3)]
                cos.generate_presigned_url.side_effect=urls
                token=project_scope.set((project,"短剧"))
                try:
                    for version,model in enumerate(("first-model","second-model")):
                        client.put("/api/llm",json=dict(fields,expected_version=version,model=model)).raise_for_status()
                        config=Production(ProjectStore(root)).model_config("assets")
                        director.ask(config,"analyse",{},[("video",paths[version])],episode_scan.EpisodeScan)
                    director.ask(config,"analyse",{},[("video",paths[1])],episode_scan.EpisodeScan)
                finally:
                    project_scope.reset(token)
                self.assertEqual(requests,list(zip(("first-model","second-model","second-model"),urls)))
                cos.put_object.assert_called_once()
                uploaded=cos.put_object.call_args.kwargs
                params={key:uploaded[key] for key in ("Bucket","Key")}
                self.assertEqual(params["Bucket"],"analysis-media")
                self.assertEqual(storage.call_args.kwargs["endpoint_url"],f"https://{host}")
                self.assertEqual(storage.call_args.kwargs["config"].s3["addressing_style"],"path")
                self.assertIn(f"/analysis-videos/{project}/",params["Key"])
                self.assertEqual(cos.head_object.call_count,3)
                self.assertTrue(all(call.kwargs==params for call in cos.head_object.call_args_list))
                self.assertTrue(all(call.kwargs==dict(Params=params,ExpiresIn=3600)
                                    for call in cos.generate_presigned_url.call_args_list))
                cos.delete_object.assert_not_called()
                client.patch(services,json=dict(storage_base="https://other.example.test",storage_key="other-secret")).raise_for_status()
                self.assertEqual(client.delete(endpoint).status_code,204)
                cos.delete_object.assert_not_called()
                client.patch(services,json=storage_settings).raise_for_status()
                Production(ProjectStore(root)).recover()
                cos.delete_object.assert_called_once_with(**params)
                self.assertFalse((root/"analysis-uploads"/project).exists())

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
                raw=plain_reply(dict(assets=[reply_asset],beats=[]))
                return httpx.Response(200,json=dict(id="test",object="chat.completion",created=1,model="test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=raw))]))
            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                scan=director.ask(config,"analyse",{"duration_seconds":3},[("video",video)],episode_scan.EpisodeScan)
            self.assertEqual(scan.assets[0].evidence_seconds,2)
            self.assertEqual(len(sent),3)
            self.assertTrue(all([piece["type"] for piece in request]==["text","text","video_url"] for request in sent))
            self.assertTrue(all("出场秒数" in json.loads(parts[0]["text"])["previous_text_issue"] for parts in sent[1:]))

    def test_video_retries_when_a_counted_participant_has_no_asset(self):
        with TemporaryDirectory() as tmp:
            video=Path(tmp)/"source.mp4"
            video.write_bytes(b"fake-video")
            config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="test",api_key="test",version=1)
            actors=[dict(kind="characters",identity=f"new:{name}",look=f"new:{name}-look",look_name="便装",
                         name=name,design="休闲服",evidence="0.5 秒出现",evidence_seconds=.5,uncertain=False)
                    for name in ("顾客","店员")]
            requests=[]

            def reply(request):
                payload=json.loads(request.content)
                parts=payload["messages"][1]["content"]
                requests.append((json.loads(parts[0]["text"]),parts[-1]["video_url"]))
                assets=actors[:1] if len(requests)==1 else actors
                visible=[dict(key=actor["look"]) for actor in assets]
                result=dict(assets=assets,beats=[dict(seconds=.5,visible_character_count=2,visible=visible)])
                return httpx.Response(200,json=dict(id="reply",object="chat.completion",created=1,model="test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=plain_reply(result)))]))

            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                scan=director.ask(config,episode_scan.PROMPT,{"duration_seconds":3},[("video",video)],episode_scan.EpisodeScan)

            self.assertEqual(len(requests),2)
            self.assertEqual(requests[0][1],requests[1][1])
            self.assertEqual(requests[0][1]["fps"],2)
            feedback=requests[1][0]["previous_text_issue"]
            self.assertIn("0.5 秒画面记录了 2 位角色",feedback)
            self.assertEqual([asset.name for asset in scan.assets],["顾客","店员"])

    def test_video_read_timeout_retries_once_with_the_same_request_and_storage_url(self):
        for repeated_timeout in (False,True):
            with self.subTest(repeated_timeout=repeated_timeout),TemporaryDirectory() as tmp:
                video=Path(tmp)/"source.mp4"
                with video.open("wb") as file:
                    file.truncate(7_500_000)
                config=LLMConfig(protocol="chat_completions",base_url="https://example.test",model="test",api_key="test",version=1)
                config._video_urls=Mock(return_value=nullcontext({video:"https://storage.example/episode.mp4?signed=one"}))
                sent=[]

                def reply(request):
                    sent.append(json.loads(request.content))
                    if len(sent)==1 or repeated_timeout:
                        raise httpx.ReadTimeout("video response timed out",request=request)
                    return httpx.Response(200,json=dict(id="reply",created=1,object="chat.completion",model="test",
                        choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content="assets: none\nbeats: none"))]))

                with patch("video_studio.llm_usage.sleep"),patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                    OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                    if repeated_timeout:
                        with self.assertRaises(ModelFailure) as caught:
                            director.ask(config,"analyse",{},[("video",video)],episode_scan.EpisodeScan)
                        self.assertEqual(caught.exception.diagnostic["read_timeout_retries"],1)
                        self.assertEqual(caught.exception.diagnostic["category"],"read_timeout")
                    else:
                        self.assertEqual(director.ask(config,"analyse",{},[("video",video)],episode_scan.EpisodeScan).assets,[])
                config._video_urls.assert_called_once_with([video])
                self.assertEqual(len(sent),2)
                self.assertEqual(sent[0],sent[1])

    def test_video_timeline_interval_binds_locally_across_shots(self):
        run=dict(id=str(uuid4()),agent=dict(assets=[]),episodes=[])
        ep=dict(id="ep",frames=144,clips=[dict(start=0,frames=48),dict(start=48,frames=48),dict(start=96,frames=48)])
        run["episodes"]=[ep]
        asset=dict(kind="props",identity="new:letter",name="信封",design="红章",evidence="女主持有",uncertain=False)
        result=episode_scan.EpisodeScan(assets=[asset],beats=[
            dict(seconds=.5,end_seconds=3,visible_character_count=0,
                visible=[dict(key="new:letter",evidence_seconds=1,box=[.2,.2,.3,.3])])])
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
            raw=plain_reply(dict(assets=[asset],beats=[]))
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

    def test_plain_text_field_retries_are_bounded_and_record_each_request(self):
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
                answer="colors: red | blue | green" if succeed and len(requests)==3 else "colors: none"
                return httpx.Response(200,json=dict(id=f"request-{len(requests)}",object="chat.completion",created=1,model="test",
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=answer))]))

            with patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                       OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                director.ask(config,"read colors",{},[],director.ColorReading)
                self.assertNotIn("previous_text_issue",requests[0])
                self.assertTrue(all("colors" in request["previous_text_issue"] for request in requests[1:]))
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
            dict(seconds=4,staging="展示戒指",visible_character_count=0,visible=[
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
                    choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content="colors: red | blue | green"))]))
            with patch("video_studio.llm_usage.sleep") as backoff,patch("video_studio.director.OpenAI",side_effect=lambda **kw:
                    OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(reply)))):
                director.ask(config,"read colors",{},[],director.ColorReading)
            self.assertEqual([c.args[0] for c in backoff.call_args_list],[1,2])
            rows=models.ledger.report(1,10,None)["rows"]
            self.assertEqual([r["status"] for r in rows],["success","failed","failed"])
            self.assertIn("500",rows[-1]["failure_detail"])
