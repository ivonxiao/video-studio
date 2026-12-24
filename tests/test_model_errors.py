import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from openai import OpenAI

from test_production import make_source
from video_studio.admin import create_app
from video_studio.director import ColorReading, ask
from video_studio.llm import LLMConfig
from video_studio.model_errors import ModelFailure


class ModelDiagnosticsTest(TestCase):
    config=dict(protocol='chat_completions',base_url='https://example.invalid/v1',model='model-test',api_key='test-secret')

    def sdk(self,reply):
        return patch('video_studio.director.OpenAI',side_effect=lambda **kw:
                     OpenAI(**kw,http_client=httpx.Client(transport=httpx.MockTransport(lambda _:reply))))

    def test_rejected_batch_and_test_tool_expose_safe_details(self):
        reply=httpx.Response(400,headers={'x-request-id':'request-123'},json={'error':{
            'code':'UnsupportedInput','message':'Image input unsupported. token=test-secret data:image/jpeg;base64,abc123'}})
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{'STUDIO_DATA_DIR':tmp,'STUDIO_DATABASE_URL':''}),self.sdk(reply):
            with TestClient(create_app(),base_url='http://localhost') as client:
                settings=dict(**self.config,expected_version=0,inventory_mode="frames")
                client.put('/api/llm',json=settings).raise_for_status()
                settings['expected_version']=1
                probe=client.post('/api/llm/test-vision',json=settings)
                self.assertEqual(probe.status_code,422)
                self.assertIn('request-123',probe.json()['detail'])
                self.assertNotIn(self.config['api_key'],probe.text)
                pid,eid=str(uuid4()),str(uuid4())
                project='/api/projects/'+pid
                client.post('/api/projects',json={'id':pid,'title':'诊断'}).raise_for_status()
                client.put(project+'/target',json={'country':'MX','locale':'es-MX'}).raise_for_status()
                src=Path(tmp)/'source.mp4'
                make_source(src,False)
                client.put(project+'/videos/'+eid,params={'filename':'test.mp4'},content=src.read_bytes()).raise_for_status()
                runs=project+'/productions'
                client.post(runs,json={'vision':True}).raise_for_status()
                for _ in range(200):
                    run=client.get(runs).json()[0]
                    if run['state']=='failed':break
                    time.sleep(.05)
                self.assertEqual(run['state'],'failed')
                d=client.get(runs).json()[0]['model_failure']
                self.assertEqual(d['http_status'],400)
                self.assertEqual(d['code'],'UnsupportedInput')
                self.assertEqual(d['request_id'],'request-123')
                self.assertIn('Image input unsupported',d['detail'])
                self.assertNotIn('test-secret',json.dumps(d))
                self.assertNotIn('abc123',json.dumps(d))
                self.assertIn('第 1 集',d['location'])
                self.assertEqual(d['stage'],'全剧资产解析')

    def test_output_and_transport_errors_are_distinct(self):
        config=LLMConfig(**self.config,version=1)
        def completion(finish, answer):
            return httpx.Response(200,json={'id':'chatcmpl-1','object':'chat.completion','created':1,'model':'model-test',
                'choices':[{'index':0,'finish_reason':finish,'message':{'role':'assistant','content':answer}}]})
        for reply,expected in [(completion('stop','colors: red | source-private | green'),'字段不符合'),
                               (completion('stop','Unrecognized answer.'),'文本缺少可用内容'),
                               (completion('length','colors:'),'未完成输出'),(httpx.Response(200,json={}),'空结果')]:
            with self.subTest(expected=expected),self.sdk(reply),self.assertRaises(ModelFailure) as caught:
                ask(config,'return colors',{},[],ColorReading)
            self.assertIn(expected,caught.exception.diagnostic['title'])
            self.assertNotIn('source-private',str(caught.exception))
        for error,title in [(httpx.ReadTimeout('test'),'超时'),(httpx.ConnectError('test'),'连接失败')]:
            def broken(_):
                raise error
            with patch('video_studio.director.OpenAI',side_effect=lambda **kw:OpenAI(**kw,
                       http_client=httpx.Client(transport=httpx.MockTransport(broken)))),self.assertRaises(ModelFailure) as caught:
                ask(config,'return colors',{},[],ColorReading)
            self.assertIn(title,caught.exception.diagnostic['title'])

    def test_model_tabs_update_only_changed_services(self):
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{'STUDIO_DATA_DIR':tmp,'STUDIO_DATABASE_URL':''}):
            with TestClient(create_app(),base_url='http://localhost') as client:
                path='/api/production/services'
                client.patch(path,json={'gpt_image_model':'img','openai_key':'one','image_provider':'gpt-image'}).raise_for_status()
                client.patch(path,json={'speech_model':'asr','speech_key':'two'}).raise_for_status()
                info=client.patch(path,json={'seedance_20_model':'movie','ark_key':'three'}).raise_for_status().json()
                self.assertEqual(info['configured'],{'ark':True,'openai':True,'speech':True,'video':False,'wan':False,'minimax':False,'storage':False})
                self.assertEqual(info['profile']['speech_model'],'asr')
                self.assertEqual(info['profile']['gpt_image_model'],'img')
                self.assertEqual(info['profile']['image_provider'],'gpt-image')
                info=client.patch(path,json={'openai_base':'https://other.invalid/v1'}).raise_for_status().json()
                self.assertEqual(info['configured'],{'ark':True,'openai':False,'speech':True,'video':False,'wan':False,'minimax':False,'storage':False})
                video_url="https://video-relay.example/v2"
                info=client.patch(path,json={"minimax_base":video_url,"minimax_key":"another-key",
                    "minimax_model":"private-h3","video_family":"minimax-h3"}).raise_for_status().json()
                self.assertTrue(info["configured"]["minimax"])
                self.assertTrue(info["configured"]["ark"])
                self.assertEqual(info["profile"]["minimax_base"],video_url)
                self.assertNotEqual(info["profile"]["ark_base"],video_url)
                self.assertNotIn("another-key",str(info))
                info=client.patch(path,json={"minimax_base":"https://second-relay.example/v2"}).raise_for_status().json()
                self.assertFalse(info["configured"]["minimax"])
                self.assertTrue(info["configured"]["ark"])
                info=client.patch(path,json={"cos_base":"https://assets-123.cos.ap-shanghai.myqcloud.com",
                    "cos_secret_id":"storage-id","cos_key":"cos-secret-value"}).raise_for_status().json()
                self.assertTrue(info["configured"]["storage"])
                self.assertNotIn("cos-secret-value",str(info))
                self.assertEqual(info["profile"]["storage_addressing_style"],"virtual")
                info=client.patch(path,json={"cos_secret_id":"other-storage-id"}).raise_for_status().json()
                self.assertFalse(info["configured"]["storage"])
                self.assertEqual(info["profile"]["storage_addressing_style"],"virtual")
                self.assertEqual(info["profile"]["storage_region"],"ap-shanghai")
                info=client.patch(path,json={"storage_base":"https://s3.example.com","storage_key":"new-storage-secret"}).raise_for_status().json()
                self.assertTrue(info["configured"]["storage"])
                self.assertEqual(info["profile"]["storage_addressing_style"],"auto")
                self.assertEqual(info["profile"]["storage_region"],"")

