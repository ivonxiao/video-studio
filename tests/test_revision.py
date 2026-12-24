import json
import os
import unittest
from asyncio import gather, sleep
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import httpx
from openai import OpenAI
from pydantic import SecretStr
from temporalio.client import WorkflowUpdateFailedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from video_studio.domain import Decision, Market, RevisionRequest, build_proposal
from video_studio.llm import LLMAdapter, LLMConfig, fixture_classifier
from video_studio.store import Store
from video_studio.worker import Activities
from video_studio.workflow import TASK_QUEUE, RevisionWorkflow


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def example(name):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.market = Market.model_validate(example("us_market.json"))
        self.request = RevisionRequest.model_validate(example("change_amount.json"))
        self.classifier = fixture_classifier(EXAMPLES / "decisions.json")

    def test_wording_reaches_only_its_episode(self):
        request = self.request.model_copy(update={"new_text": "You still owe me forty grand."})
        decision, _ = self.classifier(self.market, request)
        proposal = build_proposal(self.market, request, decision)
        self.assertEqual({job.episode_id for job in proposal.jobs}, {"e01"})
        self.assertEqual(proposal.unresolved_lines, [])

    def test_cross_episode_impacts_are_complete(self):
        decision, _ = self.classifier(self.market, self.request)
        proposal = build_proposal(self.market, self.request, decision)
        self.assertEqual(proposal.unresolved_lines, ["e02-line-a"])
        jobs = {job.artifact_id: job for job in proposal.jobs}
        self.assertIn("e02-note", jobs)
        self.assertNotIn("e02-dub-b", jobs)
        self.assertEqual(jobs["e02-lips-a"].waits_for, ["e02-dub-a"])

    def test_unknown_fact_rejected(self):
        decision = Decision.model_validate({
            "kind": "story_fact", "explanation": "Change requested.",
            "fact_changes": [{"fact_id": "not-an-approved-fact", "new_text": "Updated."}],
        })
        with self.assertRaisesRegex(ValueError, "Invalid story fact"):
            build_proposal(self.market, self.request, decision)

    def test_chat_adapter_uses_plain_text_and_actual_configuration(self):
        attempts=[]

        def reply(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-only")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "studio-local")
            self.assertNotIn("response_format",payload)
            self.assertIn("[fact_changes.1]",payload["messages"][0]["content"])
            attempts.append(payload)
            answer="Unrecognizable response." if len(attempts)==1 else "kind: wording\nexplanation: Same meaning.\nfact_changes: none"
            return httpx.Response(200, json={
                "id": "test", "created": 0, "model": "studio-local", "object": "chat.completion",
                "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": answer},
                }],
            })

        config = LLMConfig(
            protocol="chat_completions", base_url="https://example.test/v1",
            model="studio-local", version=3, api_key=SecretStr("test-only"),
        )
        with OpenAI(
            base_url=config.base_url, api_key="test-only",
            http_client=httpx.Client(transport=httpx.MockTransport(reply)),
        ) as client:
            LLMAdapter(config, client).probe()
        self.assertEqual(len(attempts),2)
        self.assertIn("previous_text_issue",attempts[1]["messages"][1]["content"])

    def test_responses_adapter_uses_plain_text_and_keyframe(self):
        def reply(request):
            self.assertEqual(request.url.path, "/v1/responses")
            payload = json.loads(request.content)
            self.assertNotIn("text",payload)
            self.assertFalse(payload["store"])
            self.assertEqual(payload["input"][1]["content"][1]["type"], "input_image")
            return httpx.Response(200, json={
                "id": "resp_test", "status": "completed", "object": "response",
                "output": [{
                    "type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
                    "content": [{
                        "type": "output_text", "annotations": [],
                        "text": "kind: wording\nexplanation: Same meaning.\nfact_changes: none",
                    }],
                }],
            })

        config = LLMConfig(
            protocol="responses", base_url="https://example.test/v1",
            model="studio-image-model", version=1, api_key=SecretStr("test-only"),
        )
        with OpenAI(
            base_url=config.base_url, api_key="test-only",
            http_client=httpx.Client(transport=httpx.MockTransport(reply)),
        ) as client:
            result = LLMAdapter(config, client).decide(
                {"original_text": "I am here.", "requested_text": "I'm here."},
                ["https://example.test/reference.png"],
            )
            self.assertEqual(result.kind, "wording")


@unittest.skipUnless(os.getenv("STUDIO_TEST_DATABASE_URL"), "Requires integration PostgreSQL")
class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_resume_and_atomic_jobs(self):
        store = Store(os.environ["STUDIO_TEST_DATABASE_URL"])
        store.init()
        show_id = f"test-{uuid4().hex}"
        manifest = example("us_market.json")
        manifest["show_id"] = show_id
        store.import_market(Market.model_validate(manifest))
        request = example("change_amount.json")
        request["show_id"] = show_id
        word_request = {
            **request, "base_version": 2, "new_text": "You still owe me sixty grand.",
        }
        activities = Activities(store, fixture_classifier(EXAMPLES / "decisions.json"))
        env = await WorkflowEnvironment.start_local(
            dev_server_existing_path=os.getenv("STUDIO_TEST_TEMPORAL_CLI"),
            download_dest_dir=os.getenv("STUDIO_TEST_DOWNLOAD_DIR"),
        )
        with ThreadPoolExecutor() as executor:
            def worker():
                return Worker(
                    env.client, task_queue=TASK_QUEUE, workflows=[RevisionWorkflow],
                    activities=[activities.prepare_revision, activities.schedule_revision],
                    activity_executor=executor,
                )

            async with env:
                async with worker():
                    handle = await env.client.start_workflow(
                        RevisionWorkflow.run, request, id=str(uuid4()), task_queue=TASK_QUEUE,
                    )
                    for _ in range(100):
                        row = store.revision(handle.id)
                        if row and row["state"] == "awaiting_review":
                            break
                        await sleep(0.05)
                    else:
                        self.fail("Revision did not reach review")

                async with worker():
                    with self.assertRaises(WorkflowUpdateFailedError):
                        await handle.execute_update(RevisionWorkflow.decide_review, {
                            "approved": True, "reviewer": "local-editor", "line_updates": {},
                        })
                    await handle.execute_update(RevisionWorkflow.decide_review, {
                        "approved": True, "reviewer": "local-editor",
                        "line_updates": example("approved_lines.json"),
                    })
                    self.assertEqual(await handle.result(), "queued")
                    self.assertEqual(store.revision(handle.id)["result_version"], 2)
                    self.assertEqual(store.schedule(handle.id, None), "queued")
                    with store.connect() as conn:
                        jobs = conn.execute(
                            "SELECT artifact_id FROM production_jobs WHERE revision_id = %s",
                            (handle.id,),
                        ).fetchall()
                    self.assertEqual(len(jobs), 9)
                    self.assertNotIn("e02-dub-b", {row["artifact_id"] for row in jobs})

                    results = await gather(*[
                        env.client.execute_workflow(
                            RevisionWorkflow.run, word_request, id=str(uuid4()), task_queue=TASK_QUEUE,
                        )
                        for _ in range(2)
                    ])
                    self.assertCountEqual(results, ["queued", "stale"])
