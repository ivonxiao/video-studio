import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from openai import APIStatusError
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from .domain import RevisionRequest, build_proposal, decision_context
from .llm import Classifier, LLMAdapter, fixture_classifier
from .store import NotFound, Store
from .workflow import TASK_QUEUE, RevisionWorkflow


class Activities:
    def __init__(self, store: Store, classifier: Classifier | None = None):
        self.store = store
        self.classifier = classifier

    @activity.defn
    def prepare_revision(self, revision_id: str, payload: dict) -> dict:
        try:
            row = self.store.revision(revision_id)
            if row is None:
                request = RevisionRequest.model_validate(payload)
                market = self.store.market(request)
                decision_context(market, request)
                if self.classifier:
                    decision, model = self.classifier(market, request)
                else:
                    adapter = LLMAdapter(self.store.current_llm())
                    try:
                        decision, model = adapter.classify(market, request)
                    finally:
                        adapter.client.close()
                proposal = build_proposal(market, request, decision)
                self.store.save_proposal(revision_id, request, model, proposal)
                row = self.store.revision(revision_id)
            return {"state": row["state"], "unresolved_lines": row["proposal"]["unresolved_lines"]}
        except (NotFound, ValueError) as exc:
            message = exc.args[0] if type(exc) in {ValueError, NotFound} else "Invalid model response or input"
            raise ApplicationError(message, non_retryable=True) from None
        except APIStatusError as exc:
            retryable = exc.status_code == 429 or exc.status_code >= 500
            raise ApplicationError(f"Model API returned HTTP {exc.status_code}",
                                   non_retryable=not retryable) from None

    @activity.defn
    def schedule_revision(self, revision_id: str, review: dict | None) -> str:
        return self.store.schedule(revision_id, review)


async def run_worker(client, store: Store):
    fixture = os.getenv("STUDIO_LLM_FIXTURE")
    activities = Activities(store, fixture_classifier(Path(fixture)) if fixture else None)
    with ThreadPoolExecutor(max_workers=8) as executor:
        await Worker(
            client, task_queue=TASK_QUEUE,
            workflows=[RevisionWorkflow],
            activities=[activities.prepare_revision, activities.schedule_revision],
            activity_executor=executor,
            max_concurrent_activities=8,
        ).run()
