from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError


TASK_QUEUE = "studio-revisions"
RETRY = RetryPolicy(maximum_attempts=3)


@workflow.defn
class RevisionWorkflow:
    def __init__(self):
        self.waiting_for_review = False
        self.unresolved_lines: set[str] = set()
        self.review: dict | None = None

    @workflow.run
    async def run(self, request: dict) -> str:
        revision_id = workflow.info().workflow_id
        prepared = await workflow.execute_activity(
            "prepare_revision", args=[revision_id, request],
            start_to_close_timeout=timedelta(minutes=12), retry_policy=RETRY,
        )
        if prepared["state"] == "needs_review":
            return "needs_review"
        if prepared["state"] == "awaiting_review":
            self.unresolved_lines = set(prepared["unresolved_lines"])
            self.waiting_for_review = True
            await workflow.wait_condition(lambda: self.review is not None)
            self.waiting_for_review = False
        return await workflow.execute_activity(
            "schedule_revision", args=[revision_id, self.review],
            start_to_close_timeout=timedelta(seconds=30), retry_policy=RETRY,
        )

    @workflow.update
    def decide_review(self, review: dict) -> str:
        self.review = review
        return "accepted"

    @decide_review.validator
    def check_review(self, review: dict):
        if not self.waiting_for_review or self.review is not None:
            raise ApplicationError("This revision is not accepting a review", non_retryable=True)
        updates = review["line_updates"]
        if not review["reviewer"].strip() or any(not text.strip() for text in updates.values()):
            raise ApplicationError("Review requires a reviewer and valid dialogue", non_retryable=True)
        required = self.unresolved_lines if review["approved"] else set()
        if set(updates) != required:
            raise ApplicationError("Provide exactly the affected dialogue lines", non_retryable=True)
