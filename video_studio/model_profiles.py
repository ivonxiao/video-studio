"""Saved model connections and stage assignments for the workbench."""
import json
from typing import get_args
from uuid import uuid4

from pydantic import SecretStr

from .llm import LLMConfig, LLMProfileEdit, LLMPublic, ModelStage


FIELDS = ("version", "protocol", "base_url", "model")
STAGES = get_args(ModelStage)
LEGACY_PROFILE = "00000000-0000-4000-8000-000000000001"


class ModelProfiles:
    def __init__(self, store, cipher, ledger, *, postgres=False):
        self.store = store
        self.cipher = cipher
        self.ledger = ledger
        self.postgres = postgres

    def sql(self, conn, statement, values=()):
        return conn.execute(statement.replace("?", "%s") if self.postgres else statement, values)

    def initialize(self, conn, legacy):
        conn.execute("""CREATE TABLE IF NOT EXISTS studio_llm_profiles (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL, protocol TEXT NOT NULL,
            base_url TEXT NOT NULL, model TEXT NOT NULL, secret BYTEA NOT NULL, options TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS studio_llm_routing (
            id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
            default_id TEXT REFERENCES studio_llm_profiles(id), assets_id TEXT REFERENCES studio_llm_profiles(id),
            storyboard_id TEXT REFERENCES studio_llm_profiles(id))""")
        conn.execute("INSERT INTO studio_llm_routing(id,version) VALUES(1,0) ON CONFLICT DO NOTHING")
        routing = self.routing(conn)
        # Release obsolete assignments so the retained legacy foreign key cannot block profile deletion.
        for column in ("h3_storyboard_id", "h3_prompt_id"):
            if column in routing.keys() and routing[column]:
                conn.execute(f"""UPDATE studio_llm_routing SET {column}=NULL, version=version+1
                    WHERE id=1 AND {column} IS NOT NULL""")
        if legacy and routing["version"] == 0:
            options = legacy.get("options", {})
            self.insert(conn, LEGACY_PROFILE, legacy["model"],
                        (*(legacy[key] for key in FIELDS), legacy["secret"],
                         options if isinstance(options, str) else json.dumps(options)))
            self.sql(conn, "UPDATE studio_llm_routing SET default_id=?,version=1 WHERE id=1", (LEGACY_PROFILE,))

    def insert(self, conn, key, name, values):
        self.sql(conn, """INSERT INTO studio_llm_profiles(id,name,version,protocol,base_url,model,secret,options)
            VALUES(?,?,?,?,?,?,?,?)""", (key, name, *values))

    def routing(self, conn, *, lock=False):
        if lock and not self.postgres:
            conn.execute("BEGIN IMMEDIATE")
        suffix = " FOR UPDATE" if lock and self.postgres else ""
        return conn.execute("SELECT * FROM studio_llm_routing WHERE id=1" + suffix).fetchone()

    def row(self, conn, key):
        return self.sql(conn, "SELECT * FROM studio_llm_profiles WHERE id=?", (key,)).fetchone() if key else None

    @staticmethod
    def profile_options(row):
        options=json.loads(row["options"])
        options.pop("storyboard_sample_fps",None)
        return options

    @staticmethod
    def public(row):
        return LLMPublic(**{k: row[k] for k in FIELDS}, **ModelProfiles.profile_options(row), has_api_key=True)

    def public_llm(self):
        with self.store.connect() as conn:
            row = self.row(conn, self.routing(conn)["default_id"])
            return self.public(row) if row else None

    def current_llm(self, stage:ModelStage="default"):
        from .store import NotFound

        with self.store.connect() as conn:
            routing = self.routing(conn)
            selected = routing[stage + "_id"]
            row = self.row(conn, selected or routing["default_id"])
        if row is None:
            raise NotFound("还没有保存模型配置")
        config = LLMConfig(**{k: row[k] for k in FIELDS}, **ModelProfiles.profile_options(row),
                           api_key=self.cipher().decrypt(bytes(row["secret"])).decode())
        config._ledger = self.ledger
        config._profile_id = row["id"]
        return config

    def catalogue(self, conn):
        routing = self.routing(conn)
        rows = conn.execute("SELECT * FROM studio_llm_profiles ORDER BY name, id").fetchall()
        return dict(profiles=[dict(id=row["id"], name=row["name"], **self.public(row).model_dump()) for row in rows],
                    routing=dict(version=routing["version"], **{stage: routing[stage + "_id"] for stage in STAGES}))

    def list_profiles(self):
        with self.store.connect() as conn:
            return self.catalogue(conn)

    def proposal(self, edit, row):
        from .store import Conflict

        if (row["version"] if row else 0) != edit.expected_version:
            raise Conflict("配置已变更")
        key = edit.api_key.get_secret_value().strip() if edit.api_key else ""
        if not key:
            if not row or (row["protocol"], row["base_url"]) != (edit.protocol, edit.base_url):
                raise ValueError("请输入此接口的 API 密钥")
            key = self.cipher().decrypt(bytes(row["secret"])).decode()
        config = LLMConfig(version=edit.expected_version + 1, protocol=edit.protocol,
                           base_url=edit.base_url, model=edit.model, **edit.options(), api_key=SecretStr(key))
        config._ledger = self.ledger
        if row and (row["protocol"],row["base_url"],row["model"])==(config.protocol,config.base_url,config.model):
            config._profile_id = row["id"]
        return config

    def selected_row(self, conn, edit, routing):
        from .store import NotFound

        if not isinstance(edit, LLMProfileEdit):
            return self.row(conn, routing["default_id"])
        if edit.profile_id:
            row = self.row(conn, str(edit.profile_id))
            if row is None:
                raise NotFound("找不到该模型配置")
            return row
        return None

    def proposed_llm(self, edit):
        with self.store.connect() as conn:
            return self.proposal(edit, self.selected_row(conn, edit, self.routing(conn)))

    def save_llm(self, edit):
        with self.store.connect() as conn:
            routing = self.routing(conn, lock=True)
            row = self.selected_row(conn, edit, routing)
            config = self.proposal(edit, row)
            key = row["id"] if row else str(uuid4())
            is_profile = isinstance(edit, LLMProfileEdit)
            name = config.model
            if is_profile:
                name = edit.name.strip() or name
            elif row and row["name"] != row["model"]:
                name = row["name"]
            values = (*(getattr(config, k) for k in FIELDS),
                      self.cipher().encrypt(config.api_key.get_secret_value().encode()), json.dumps(config.options()))
            if row:
                self.sql(conn, """UPDATE studio_llm_profiles SET name=?,version=?,protocol=?,base_url=?,model=?,secret=?,options=?
                    WHERE id=?""", (name, *values, key))
            else:
                self.insert(conn, key, name, values)
            if not routing["default_id"]:
                self.sql(conn, "UPDATE studio_llm_routing SET default_id=?,version=version+1 WHERE id=1", (key,))
            if is_profile:
                return dict(id=key, **self.catalogue(conn))
            return self.public(self.row(conn, key))

    def delete_profile(self, key):
        from .store import Conflict, NotFound

        with self.store.connect() as conn:
            routing = self.routing(conn, lock=True)
            if not self.row(conn, key):
                raise NotFound("找不到该模型配置")
            if routing["default_id"] == key:
                other = self.sql(conn, "SELECT 1 FROM studio_llm_profiles WHERE id<>? LIMIT 1", (key,)).fetchone()
                if other:
                    raise Conflict("这是默认模型，请先切换默认模型再删除")
            columns = [stage + "_id" for stage in STAGES]
            cleared = ", ".join(f"{column}=CASE WHEN {column}=? THEN NULL ELSE {column} END" for column in columns)
            used = " OR ".join(f"{column}=?" for column in columns)
            self.sql(conn, f"UPDATE studio_llm_routing SET {cleared}, version=version+1 WHERE id=1 AND ({used})",
                     (key,) * (2 * len(columns)))
            self.sql(conn, "DELETE FROM studio_llm_profiles WHERE id=?", (key,))
            return self.catalogue(conn)

    def assign(self, edit):
        from .store import Conflict, NotFound

        if edit.stage == "default" and edit.profile_id is None:
            raise ValueError("请选择默认模型")
        key = str(edit.profile_id) if edit.profile_id else None
        column = {stage: stage + "_id" for stage in STAGES}[edit.stage]
        with self.store.connect() as conn:
            routing = self.routing(conn, lock=True)
            if routing["version"] != edit.expected_version:
                raise Conflict("模型分配已变更")
            if key and not self.row(conn, key):
                raise NotFound("找不到该模型配置")
            if key != routing[column]:
                self.sql(conn, f"UPDATE studio_llm_routing SET {column}=?,version=version+1 WHERE id=1", (key,))
            return self.catalogue(conn)
