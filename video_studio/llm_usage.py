"""One durable receipt per outbound text-producing model call."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic, sleep
from uuid import uuid4

from openai import APIStatusError
from pydantic import ValidationError

from .model_errors import ModelFailure, schema_details

run_scope = ContextVar("model_run", default=None)
run_guard = ContextVar("model_run_guard", default=None)


def check_run_active():
    guard=run_guard.get()
    if guard is not None:
        guard()

DDL = """CREATE TABLE IF NOT EXISTS llm_calls (
 id TEXT PRIMARY KEY, started TEXT NOT NULL, run_id TEXT, stage TEXT NOT NULL,
 model TEXT NOT NULL, protocol TEXT NOT NULL, token_limit INTEGER NOT NULL,
 currency TEXT NOT NULL, input_rate DOUBLE PRECISION, output_rate DOUBLE PRECISION,
 status TEXT NOT NULL, duration_ms INTEGER, input_tokens BIGINT, output_tokens BIGINT,
 total_tokens BIGINT, cached_tokens BIGINT, reasoning_tokens BIGINT, cost DOUBLE PRECISION,
 finish_reason TEXT, request_id TEXT, failure_detail TEXT)"""


class Ledger:
    def __init__(self, store, postgres=False):
        self.store=store
        self.postgres=postgres

    def execute(self,conn,sql,args=()):
        return conn.execute(sql.replace("?","%s") if self.postgres else sql,args)

    def init(self,conn):
        conn.execute(DDL)
        if self.postgres:
            conn.execute("ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS failure_detail TEXT")
        elif not any(row["name"]=="failure_detail" for row in conn.execute("PRAGMA table_info(llm_calls)")):
            conn.execute("ALTER TABLE llm_calls ADD COLUMN failure_detail TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS llm_calls_run_time ON llm_calls(run_id,started)")

    def start(self,config,stage):
        key=str(uuid4())
        with self.store.connect() as conn:
            self.execute(conn,"""INSERT INTO llm_calls(id,started,run_id,stage,model,protocol,token_limit,
                currency,input_rate,output_rate,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (key,datetime.now(timezone.utc).isoformat(),run_scope.get(),stage,config.model,
                 config.protocol,config.max_output_tokens,config.currency,config.input_rate,config.output_rate,"pending"))
        return key

    def finish(self,key,values):
        with self.store.connect() as conn:
            self.execute(conn,"UPDATE llm_calls SET "+",".join(k+"=?" for k in values)+" WHERE id=?",
                         (*values.values(),key))

    def report(self,page,size,run_id):
        where=" WHERE run_id=?" if run_id else ""
        args=(run_id,) if run_id else ()
        with self.store.connect() as conn:
            totals=dict(self.execute(conn,"""SELECT count(*) AS calls, count(total_tokens) AS metered,
                count(cost) AS priced, coalesce(sum(input_tokens),0) AS input_tokens,
                coalesce(sum(output_tokens),0) AS output_tokens,coalesce(sum(total_tokens),0) AS tokens,
                count(CASE WHEN status='failed' THEN 1 END) AS failed FROM llm_calls"""+where,args).fetchone())
            costs=self.execute(conn,"SELECT currency,sum(cost) AS cost FROM llm_calls"+where+
                               " GROUP BY currency HAVING count(cost)>0",args).fetchall()
            rows=self.execute(conn,"SELECT * FROM llm_calls"+where+" ORDER BY started DESC,id DESC LIMIT ? OFFSET ?",
                              (*args,size,(page-1)*size)).fetchall()
        return dict(totals=totals,costs=[dict(r) for r in costs],rows=[dict(r) for r in rows])


class Receipt:
    def __init__(self,config):
        self.config=config
        self.values={}
        self.final_attempt=False

    def capture(self,response):
        u=getattr(response,"usage",None)
        choice=next(iter(getattr(response,"choices",[]) or []),None)
        self.values.update(request_id=getattr(response,"_request_id",None) or getattr(response,"id",None),
            finish_reason=getattr(choice,"finish_reason",None) or getattr(getattr(response,"incomplete_details",None),"reason",None)
                          or getattr(response,"status",None))
        if u:
            inputs=getattr(u,"input_tokens",getattr(u,"prompt_tokens",None))
            outputs=getattr(u,"output_tokens",getattr(u,"completion_tokens",None))
            total=getattr(u,"total_tokens",None)
            if inputs is not None and outputs is not None:
                if total is None:total=inputs+outputs
                if self.config.input_rate is not None and self.config.output_rate is not None:
                    self.values["cost"]=(inputs*self.config.input_rate+outputs*self.config.output_rate)/1_000_000
            self.values.update(input_tokens=inputs,output_tokens=outputs,total_tokens=total,
                cached_tokens=getattr(getattr(u,"input_tokens_details",getattr(u,"prompt_tokens_details",None)),"cached_tokens",None),
                reasoning_tokens=getattr(getattr(u,"output_tokens_details",getattr(u,"completion_tokens_details",None)),"reasoning_tokens",None))
        return response


@contextmanager
def tracked(config,stage):
    receipt=Receipt(config)
    ledger=config._ledger
    key=ledger.start(config,stage) if ledger else None
    started=monotonic()
    status="failed"
    try:
        yield receipt
        status="success"
    except Exception as exc:
        diagnostic=getattr(exc,"diagnostic",{})
        detail=" · ".join(filter(None,(diagnostic.get("title"),diagnostic.get("detail"))))
        if isinstance(exc,ValidationError):
            detail=schema_details(exc,config.api_key.get_secret_value())
        receipt.values["failure_detail"]=detail or type(exc).__name__
        receipt.values["finish_reason"]=receipt.values.get("finish_reason") or diagnostic.get("title") or type(exc).__name__
        if not receipt.values.get("request_id"):
            receipt.values["request_id"]=diagnostic.get("request_id") or getattr(exc,"request_id",None)
        raise
    finally:
        if ledger:
            ledger.finish(key,dict(receipt.values,status=status,duration_ms=int((monotonic()-started)*1000)))



SCHEMA_REPAIR_INSTRUCTION = (
    "\nIf previous_schema_validation is supplied, treat it as field diagnostics. "
    "Correct the indicated fields and return a complete object matching the schema using the provided evidence."
)


def request_with_retries(config,stage,invoke,max_retries=2,*,retry_server=False):
    guidance=""
    validation_failures=0
    server_failures=0
    for attempt in range(max_retries+1):
        check_run_active()
        try:
            with tracked(config,stage) as receipt:
                receipt.final_attempt=attempt==max_retries
                return invoke(receipt,guidance)
        except (ModelFailure,ValidationError,APIStatusError) as exc:
            diagnostic=exc.diagnostic if isinstance(exc,ModelFailure) else {}
            status=exc.status_code if isinstance(exc,APIStatusError) else diagnostic.get("http_status")
            if retry_server and status in {500,502,503,504}:
                server_failures+=1
                if attempt==max_retries:
                    diagnostic["server_retries"]=server_failures-1
                    raise
                sleep(1 if server_failures==1 else 2)
                continue
            if isinstance(exc,ValidationError):
                guidance=schema_details(exc,config.api_key.get_secret_value())
            elif diagnostic.get("category")=="schema_validation":
                guidance=diagnostic["detail"]
            else:
                raise
            validation_failures+=1
            if attempt==max_retries:
                diagnostic["validation_retries"]=validation_failures-1
                raise
