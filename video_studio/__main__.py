import argparse
import asyncio
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import uvicorn
from temporalio.client import Client

from .domain import Market, RevisionRequest
from .store import Conflict, Store
from .worker import run_worker
from .workflow import TASK_QUEUE, RevisionWorkflow


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def report(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


async def run_temporal(args, store: Store):
    client = await Client.connect(
        os.getenv("STUDIO_TEMPORAL_ADDRESS", "127.0.0.1:7233"),
        namespace=os.getenv("STUDIO_TEMPORAL_NAMESPACE", "default"),
    )
    if args.command == "worker":
        await run_worker(client, store)
        return
    if args.command == "revise":
        request = RevisionRequest.model_validate(read_json(args.request))
        revision_id = str(uuid4())
        await client.start_workflow(
            RevisionWorkflow.run, request.model_dump(mode="json"),
            id=revision_id, task_queue=TASK_QUEUE,
        )
        report({"id": revision_id})
        return
    handle = client.get_workflow_handle(str(args.id))
    if args.command == "wait":
        report({"state": await handle.result()})
        return
    updates = read_json(args.lines) if args.lines else {}
    report(await handle.execute_update(RevisionWorkflow.decide_review, {
        "approved": args.decision == "approve",
        "reviewer": args.by,
        "line_updates": updates,
    }))


def main():
    parser = argparse.ArgumentParser(prog="video_studio")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    importer = commands.add_parser("import-market")
    importer.add_argument("manifest", type=Path)
    commands.add_parser("worker")
    revise = commands.add_parser("revise")
    revise.add_argument("request", type=Path)
    show = commands.add_parser("show")
    show.add_argument("id", type=UUID)
    wait = commands.add_parser("wait")
    wait.add_argument("id", type=UUID)
    review = commands.add_parser("review")
    review.add_argument("id", type=UUID)
    review.add_argument("decision", choices=["approve", "reject"])
    review.add_argument("--by", required=True)
    review.add_argument("--lines", type=Path)
    admin = commands.add_parser("admin")
    admin.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.command == "admin":
        uvicorn.run("video_studio.admin:create_app", factory=True, host="127.0.0.1", port=args.port)
        return

    store = Store()
    try:
        if args.command == "init":
            store.init()
        elif args.command == "import-market":
            store.import_market(Market.model_validate(read_json(args.manifest)))
        elif args.command == "show":
            row = store.revision(str(args.id))
            report(row or {"state": "not_prepared"})
        else:
            asyncio.run(run_temporal(args, store))
    except (Conflict, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
