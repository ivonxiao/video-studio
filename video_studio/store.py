import os
from functools import cached_property
from pathlib import Path

import psycopg
from cryptography.fernet import Fernet
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .domain import Market, Proposal, RevisionRequest, Source
from .llm_usage import Ledger
from .model_profiles import ModelProfiles


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Store:
    def __init__(self, dsn: str | None = None, secret_key: str | None = None):
        self.ledger=Ledger(self,postgres=True)
        self.dsn = dsn or os.environ["STUDIO_DATABASE_URL"]
        self.secret_key = secret_key or os.environ.get("STUDIO_SECRET_KEY")

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def init(self):
        with self.connect() as conn:
            self.ledger.init(conn)
            conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))

    def import_market(self, market: Market):
        with self.connect() as conn:
            result = conn.execute(
                """INSERT INTO market_versions VALUES (%s, %s, 1, %s)
                   ON CONFLICT DO NOTHING RETURNING version""",
                (market.show_id, market.market_id, Jsonb(market.model_dump(mode="json"))),
            ).fetchone()
            if result is None:
                raise Conflict("This market is already imported")
            conn.execute(
                "INSERT INTO market_heads VALUES (%s, %s, 1)",
                (market.show_id, market.market_id),
            )

    def market(self, request: RevisionRequest) -> Market:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT manifest FROM market_versions
                   WHERE (show_id, market_id, version) = (%s, %s, %s)""",
                (request.show_id, request.market_id, request.base_version),
            ).fetchone()
        if row is None:
            raise NotFound("Market version does not exist")
        return Market.model_validate(row["manifest"])

    def revision(self, revision_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM revisions WHERE id = %s", (revision_id,)).fetchone()
            if row:
                row["id"] = str(row["id"])
        return row

    def save_proposal(
        self, revision_id: str, request: RevisionRequest, model: str, proposal: Proposal
    ):
        state = {
            "needs_review": "needs_review",
            "story_fact": "awaiting_review",
            "wording": "ready",
        }[proposal.decision.kind]
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO revisions (id, request, proposal, model_used, state)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (revision_id, Jsonb(request.model_dump(mode="json")),
                 Jsonb(proposal.model_dump(mode="json")), model, state),
            )

    def schedule(self, revision_id: str, review: dict | None) -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM revisions WHERE id = %s FOR UPDATE", (revision_id,)
            ).fetchone()
            if row is None:
                raise NotFound("Revision does not exist")
            state = row["state"]
            if state not in {"ready", "awaiting_review"}:
                return state
            if state == "awaiting_review" and review is None:
                raise Conflict("Story changes require an approval")
            if review is not None and not review["approved"]:
                conn.execute(
                    "UPDATE revisions SET state = 'rejected', review = %s WHERE id = %s",
                    (Jsonb(review), revision_id),
                )
                return "rejected"

            request = RevisionRequest.model_validate(row["request"])
            proposal = Proposal.model_validate(row["proposal"])
            market_key = (request.show_id, request.market_id)
            head = conn.execute(
                "SELECT version FROM market_heads WHERE (show_id, market_id) = (%s, %s) FOR UPDATE",
                market_key,
            ).fetchone()
            if head["version"] != request.base_version:
                conn.execute(
                    "UPDATE revisions SET state = 'stale', review = %s WHERE id = %s",
                    (Jsonb(review), revision_id),
                )
                return "stale"

            manifest_row = conn.execute(
                "SELECT manifest FROM market_versions WHERE (show_id, market_id, version) = (%s, %s, %s)",
                (*market_key, request.base_version),
            ).fetchone()
            market = Market.model_validate(manifest_row["manifest"])
            approved_lines = review["line_updates"] if review else {}
            if set(approved_lines) != set(proposal.unresolved_lines):
                raise ValueError("Approval must specify every affected dialogue line")
            text_updates = {**proposal.source_updates, **approved_lines}
            market.sources = [
                Source.model_validate({**source.model_dump(), "text": text_updates[source.id]})
                if source.id in text_updates else source
                for source in market.sources
            ]
            new_version = request.base_version + 1
            conn.execute(
                "INSERT INTO market_versions VALUES (%s, %s, %s, %s)",
                (*market_key, new_version, Jsonb(market.model_dump(mode="json"))),
            )
            conn.execute(
                "UPDATE market_heads SET version = %s WHERE (show_id, market_id) = (%s, %s)",
                (new_version, *market_key),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO production_jobs
                       (revision_id, artifact_id, episode_id, kind, waits_for)
                       VALUES (%s, %s, %s, %s, %s)""",
                    [(revision_id, job.artifact_id, job.episode_id, job.kind, job.waits_for)
                     for job in proposal.jobs],
                )
            conn.execute(
                """UPDATE revisions SET state = 'queued', review = %s, result_version = %s
                   WHERE id = %s""",
                (Jsonb(review), new_version, revision_id),
            )
            return "queued"

    def cipher(self) -> Fernet:
        if not self.secret_key:
            raise ValueError("STUDIO_SECRET_KEY is required for model configuration")
        return Fernet(self.secret_key.encode())

    @cached_property
    def models(self):
        profiles = ModelProfiles(self, self.cipher, self.ledger, postgres=True)
        with self.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(8765051)")
            legacy = conn.execute(
                "SELECT version,protocol,base_url,model,encrypted_key AS secret,options FROM llm_settings WHERE active"
            ).fetchone()
            profiles.initialize(conn, legacy)
        return profiles

    def public_llm(self):
        return self.models.public_llm()

    def current_llm(self, stage="default"):
        return self.models.current_llm(stage)

    def proposed_llm(self, edit):
        return self.models.proposed_llm(edit)

    def save_llm(self, edit):
        return self.models.save_llm(edit)

    def list_profiles(self):
        return self.models.list_profiles()

    def delete_profile(self, key):
        return self.models.delete_profile(key)

    def assign(self, edit):
        return self.models.assign(edit)
