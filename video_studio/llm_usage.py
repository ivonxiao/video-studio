"""One durable receipt per outbound model call."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
import json
from time import monotonic, sleep
from uuid import uuid4

from openai import APIStatusError
from pydantic import ValidationError

from .model_errors import ModelFailure, schema_details
from .media_usage import MediaPrice, cached_input_tokens, input_output_cost, number, seedance_output_token_usage

run_scope = ContextVar("model_run", default=None)
project_scope = ContextVar("model_project", default=(None, None))
run_guard = ContextVar("model_run_guard", default=None)
request_guard = ContextVar("model_request_guard", default=None)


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

MEDIA_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'text'", "endpoint": "TEXT", "model_key": "TEXT", "task_id": "TEXT",
    "quantity": "BIGINT", "requested_seconds": "DOUBLE PRECISION", "media_seconds": "DOUBLE PRECISION",
    "duration_source": "TEXT", "variant": "TEXT", "input_text_tokens": "BIGINT", "input_image_tokens": "BIGINT",
    "price_snapshot": "TEXT", "served_model": "TEXT", "project_id": "TEXT", "project_title": "TEXT",
    "cached_input_rate": "DOUBLE PRECISION", "profile_id": "TEXT", "price_source": "TEXT",
    "http_status": "INTEGER", "error_code": "TEXT",
}
TOKEN_RATES = ("input_rate","cached_input_rate","output_rate")


def preferred_token_count(*values):
    positive=number(*(value for value in values if value!=0),integer=True)
    return positive if positive is not None else number(*values,integer=True)


def missing_token_split(inputs, outputs, total):
    return bool(total and total>0 and not (inputs or outputs))


def text_token_cost(inputs, cached, outputs, input_rate, cached_rate, output_rate, *, total=None):
    if missing_token_split(inputs,outputs,total):
        return None
    if inputs is None and cached is None and outputs is None:
        return None
    # Prompt tokens include cache hits. If only cache hits are reported, count those inputs.
    return input_output_cost(inputs if inputs is not None else cached or 0,
                             cached or 0, outputs or 0, input_rate, cached_rate, output_rate)
TOKEN_METRICS = """sum(input_tokens) AS input_tokens, sum(cached_tokens) AS cached_tokens,
    sum(output_tokens) AS output_tokens, sum(total_tokens) AS tokens"""
METRICS = f"""count(*) AS calls, count(cost) AS priced,
    count(CASE WHEN input_tokens IS NOT NULL OR output_tokens IS NOT NULL OR total_tokens IS NOT NULL
                 OR quantity IS NOT NULL OR media_seconds IS NOT NULL THEN 1 END) AS metered,
    count(CASE WHEN status='failed' THEN 1 END) AS failed,
    {TOKEN_METRICS},
    sum(quantity) AS quantity, sum(media_seconds) AS seconds"""


class Ledger:
    def __init__(self, store, postgres=False):
        self.store=store
        self.postgres=postgres

    def execute(self,conn,sql,args=()):
        return conn.execute(sql.replace("?","%s") if self.postgres else sql,args)

    def init(self,conn):
        conn.execute(DDL)
        columns={"failure_detail":"TEXT", **MEDIA_COLUMNS}
        if self.postgres:
            for name, definition in columns.items():
                conn.execute(f"ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS {name} {definition}")
        else:
            existing={row["name"] for row in conn.execute("PRAGMA table_info(llm_calls)")}
            for name, definition in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE llm_calls ADD COLUMN {name} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS llm_calls_run_time ON llm_calls(run_id,started)")
        conn.execute("CREATE INDEX IF NOT EXISTS llm_calls_project_time ON llm_calls(project_id,started)")
        conn.execute("CREATE INDEX IF NOT EXISTS llm_calls_video_task ON llm_calls(run_id,model_key,task_id)")
        conn.execute("CREATE TABLE IF NOT EXISTS media_model_pricing(model_key TEXT PRIMARY KEY, document TEXT NOT NULL)")
        conn.execute("UPDATE llm_calls SET kind='text' WHERE kind='translation'")
        # Earlier receipts could record placeholder zero counts alongside a valid total.
        conn.execute("""UPDATE llm_calls SET input_tokens=NULL,output_tokens=NULL,
            cost=CASE WHEN cost=0 THEN NULL ELSE cost END,
            price_source=CASE WHEN cost=0 THEN NULL ELSE price_source END
            WHERE kind='text' AND total_tokens>0 AND input_tokens=0 AND output_tokens=0""")

    def backfill_projects(self, runs):
        if runs:
            with self.store.connect() as conn:
                for run in runs:
                    self.execute(conn,"UPDATE llm_calls SET project_id=?,project_title=? WHERE run_id=? AND project_id IS NULL",
                                 (run["project_id"],run["title"],run["id"]))

    def start(self,config,stage):
        key=str(uuid4())
        with self.store.connect() as conn:
            self.execute(conn,"""INSERT INTO llm_calls(id,started,run_id,stage,model,protocol,token_limit,
                currency,input_rate,cached_input_rate,output_rate,status,endpoint,profile_id,project_id,project_title)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (key,datetime.now(timezone.utc).isoformat(),run_scope.get(),stage,config.model,
                 config.protocol,config.max_output_tokens,config.currency,config.input_rate,getattr(config,"cached_input_rate",None),
                 config.output_rate,"pending",getattr(config,"base_url",None),getattr(config,"_profile_id",None),
                 *project_scope.get()))
        return key

    def finish(self,key,values):
        with self.store.connect() as conn:
            self.execute(conn,"UPDATE llm_calls SET "+",".join(k+"=?" for k in values)+" WHERE id=?",
                         (*values.values(),key))

    def count_stage_requests(self,run_id,stage):
        with self.store.connect() as conn:
            row=self.execute(conn,"SELECT count(*) AS requests FROM llm_calls WHERE run_id=? AND stage=?",
                             (run_id,stage)).fetchone()
            return row["requests"]

    def report(self,page,size,run_id):
        where=" WHERE kind='text'" + (" AND run_id=?" if run_id else "")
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

    def pricing(self):
        with self.store.connect() as conn:
            return {row["model_key"]:json.loads(row["document"]) for row in conn.execute("SELECT * FROM media_model_pricing")}

    @staticmethod
    def legacy_video_price(document):
        price=json.loads(document)
        if price.get("mode")=="second" and "resolution_rates" not in price and (rate:=price.get("unit_rate")) is not None:
            return MediaPrice.model_validate({**price,"unit_rate":None,"resolution_rates":{"480p":rate}}).model_dump_json()

    def migrate_video_second_prices(self, model_keys):
        if not model_keys:
            return
        with self.store.connect() as conn:
            rows=conn.execute("SELECT model_key,document FROM media_model_pricing").fetchall()
            for row in rows:
                key,document=row["model_key"],row["document"]
                if key in model_keys and (migrated:=self.legacy_video_price(document)):
                    self.execute(conn,"UPDATE media_model_pricing SET document=? WHERE model_key=? AND document=?",
                                 (migrated,key,document))

    def clear_calls(self, project_id):
        with self.store.connect() as conn:
            if project_id is not None:
                return self.execute(conn,"DELETE FROM llm_calls WHERE project_id=?",(project_id,)).rowcount
            return conn.execute("DELETE FROM llm_calls").rowcount

    def save_price(self, model_key, price, *, connection=None):
        with (nullcontext(connection) if connection is not None else self.store.connect()) as conn:
            if price is None:
                self.execute(conn,"DELETE FROM media_model_pricing WHERE model_key=?",(model_key,))
            else:
                self.execute(conn,"""INSERT INTO media_model_pricing(model_key,document) VALUES(?,?)
                    ON CONFLICT(model_key) DO UPDATE SET document=excluded.document""",(model_key,price.model_dump_json()))

    def start_media(self, model, seconds, variant):
        key=str(uuid4())
        with self.store.connect() as conn:
            row=self.execute(conn,"SELECT document FROM media_model_pricing WHERE model_key=?",(model["key"],)).fetchone()
            snapshot=row["document"] if row else None
            price=MediaPrice.model_validate_json(snapshot) if snapshot else None
            if price and price.mode=="second" and price.second_rate(variant) is None:
                snapshot=price=None
            self.execute(conn,"""INSERT INTO llm_calls(id,started,run_id,stage,model,protocol,kind,endpoint,model_key,
                token_limit,currency,status,price_snapshot,requested_seconds,variant,project_id,project_title)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (key,datetime.now(timezone.utc).isoformat(),run_scope.get(),model["stage"],model["model"],model["provider"],
                 model["kind"],model["endpoint"],model["key"],0,price.currency if price else "CNY","pending",snapshot,seconds,variant,
                 *project_scope.get()))
        return key

    def finish_media(self, call_id, values):
        with self.store.connect() as conn:
            row=self.execute(conn,"SELECT * FROM llm_calls WHERE id=?",(call_id,)).fetchone()
            price=MediaPrice.model_validate_json(row["price_snapshot"]) if row and row["price_snapshot"] else None
            if price and values.get("status")=="success":
                values["cost"]=price.cost({**dict(row),**values})
            self.execute(conn,"UPDATE llm_calls SET "+",".join(name+"=?" for name in values)+" WHERE id=?",
                         (*values.values(),call_id))

    def video_call(self, model_key, task_id):
        with self.store.connect() as conn:
            run=run_scope.get()
            clause="run_id=?" if run is not None else "run_id IS NULL"
            args=(model_key,str(task_id),run) if run is not None else (model_key,str(task_id))
            row=self.execute(conn,"""SELECT id,requested_seconds,status,duration_source FROM llm_calls
                WHERE model_key=? AND task_id=? AND """+clause+" ORDER BY started DESC LIMIT 1",args).fetchone()
            return dict(row) if row else None

    def project_options(self):
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT project_id AS id,max(project_title) AS title
                FROM llm_calls WHERE project_id IS NOT NULL GROUP BY project_id ORDER BY title""")]

    def refresh_cost_estimates(self, conn, where, args, text_profiles):
        condition=where+(" AND " if where else " WHERE ")+"""status IN ('success','failed') AND (
            cost IS NULL OR (kind<>'text' AND price_source='backfill' AND p.document IS NOT NULL
                            AND coalesce(price_snapshot,'')<>p.document))"""
        records=self.execute(conn,"""SELECT llm_calls.*,p.document AS current_price FROM llm_calls
            LEFT JOIN media_model_pricing p ON p.model_key=llm_calls.model_key"""+condition,args).fetchall()
        for row in records:
            guard=" AND cost IS NULL"
            guard_args=()
            if row["kind"]=="text":
                values=self.text_cost_estimate(row,text_profiles)
                source="backfill"
            elif row["status"]=="success":
                backfilled=row["price_source"]=="backfill" or row["price_snapshot"] is None
                snapshot=row["current_price"] if backfilled else row["price_snapshot"]
                if not snapshot:
                    continue
                if (backfilled and row["kind"]=="video" and row["price_snapshot"] and row["cost"] is not None
                        and snapshot==self.legacy_video_price(row["price_snapshot"])):
                    continue
                price=MediaPrice.model_validate_json(snapshot)
                values=dict(cost=price.cost(dict(row)),currency=price.currency,price_snapshot=snapshot)
                source="backfill" if backfilled else None
                if backfilled:
                    guard=""" AND (price_source='backfill' OR (cost IS NULL AND price_snapshot IS NULL))
                        AND EXISTS (SELECT 1 FROM media_model_pricing p
                            WHERE p.model_key=llm_calls.model_key AND p.document=?)"""
                    guard_args=(snapshot,)
            else:
                continue
            if values["cost"] is not None or row["cost"] is not None:
                values["price_source"]=source
                self.execute(conn,"UPDATE llm_calls SET "+",".join(name+"=?" for name in values)+" WHERE id=?"+guard,
                             (*values.values(),row["id"],*guard_args))

    @staticmethod
    def text_cost_estimate(row, profiles):
        candidates=[profile for profile in profiles if profile["model"]==row["model"] and profile["protocol"]==row["protocol"]
                    and (not row["endpoint"] or profile["base_url"]==row["endpoint"])
                    and (not row["profile_id"] or profile["id"]==row["profile_id"])]
        values={name:row[name] for name in TOKEN_RATES}
        currency=row["currency"]
        if len(candidates)==1:
            profile=candidates[0]
            has_rate=any(rate is not None for rate in values.values())
            if not has_rate or currency==profile["currency"]:
                values={name:rate if rate is not None else profile[name] for name,rate in values.items()}
                currency=profile["currency"]
        cost=text_token_cost(row["input_tokens"],row["cached_tokens"],row["output_tokens"],
                               *(values[name] for name in TOKEN_RATES),total=row["total_tokens"])
        return dict(values,currency=currency,cost=cost)

    def report_costs(self, page, size, kind=None, run_id=None, project_id=None, *, text_profiles=()):
        conditions=[(name,value) for name,value in (("kind",kind),("run_id",run_id),("project_id",project_id)) if value]
        where=" WHERE "+" AND ".join(name+"=?" for name,_ in conditions) if conditions else ""
        args=tuple(value for _,value in conditions)
        with self.store.connect() as conn:
            self.refresh_cost_estimates(conn,where,args,text_profiles)
            totals=dict(self.execute(conn,"SELECT "+METRICS+" FROM llm_calls"+where,args).fetchone())
            costs=[dict(row) for row in self.execute(conn,"SELECT currency,sum(cost) AS cost FROM llm_calls"+where+
                    " GROUP BY currency HAVING count(cost)>0 ORDER BY currency",args).fetchall()]
            groups=[dict(row) for row in self.execute(conn,"""SELECT kind,model,protocol,model_key,currency,"""+METRICS+
                    ",sum(cost) AS cost FROM llm_calls"+where+
                    " GROUP BY kind,model,protocol,model_key,currency ORDER BY kind,calls DESC,model,currency",args).fetchall()]
            project_groups=self.execute(conn,"""SELECT project_id,max(project_title) AS title,currency,count(*) AS calls,
                        count(cost) AS priced,sum(cost) AS cost,"""+TOKEN_METRICS+" FROM llm_calls"+where+
                        " GROUP BY project_id,currency ORDER BY currency",args).fetchall()
            rows=[dict(row) for row in self.execute(conn,"SELECT * FROM llm_calls"+where+
                  " ORDER BY started DESC,id DESC LIMIT ? OFFSET ?",(*args,size,(page-1)*size)).fetchall()]
        for row in rows:
            row["pricing"]=json.loads(row.pop("price_snapshot") or "null")
            row["output_token_billing"]=bool(row["cost"] is not None and row["pricing"]
                and row["pricing"]["mode"]=="io_tokens" and seedance_output_token_usage(row))
        shows={}
        for row in project_groups:
            show=shows.setdefault(row["project_id"],dict(id=row["project_id"],title=row["title"],calls=0,priced=0,costs=[]))
            show["calls"]+=row["calls"]
            show["priced"]+=row["priced"]
            for field in ("input_tokens","cached_tokens","output_tokens","tokens"):
                if row[field] is not None:
                    show[field]=(show.get(field) or 0)+row[field]
            if row["cost"] is not None:
                show["costs"].append(dict(currency=row["currency"],cost=row["cost"]))
        return dict(totals=totals,costs=costs,models=groups,rows=rows,
                    projects=sorted(shows.values(),key=lambda show:(show["id"] is None,-show["calls"],show["title"] or "")))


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
            chat=self.config.protocol=="chat_completions"
            inputs_fields=("prompt_tokens","input_tokens") if chat else ("input_tokens","prompt_tokens")
            outputs_fields=("completion_tokens","output_tokens") if chat else ("output_tokens","completion_tokens")
            inputs=preferred_token_count(*(getattr(u,key,None) for key in inputs_fields))
            outputs=preferred_token_count(*(getattr(u,key,None) for key in outputs_fields))
            detail_inputs=[getattr(u,key+"_details",None) for key in inputs_fields]
            detail_outputs=[getattr(u,key+"_details",None) for key in outputs_fields]
            total=number(getattr(u,"total_tokens",None),integer=True)
            cached=cached_input_tokens(u,prefer_prompt=chat)
            if missing_token_split(inputs,outputs,total):
                inputs=outputs=None
            if total is None and inputs is not None and outputs is not None:
                total=inputs+outputs
            self.values["cost"]=text_token_cost(inputs,cached,outputs,self.config.input_rate,
                                                self.config.cached_input_rate,self.config.output_rate,total=total)
            self.values.update(input_tokens=inputs,output_tokens=outputs,total_tokens=total,
                cached_tokens=cached,
                input_text_tokens=number(*(getattr(details,"text_tokens",None) for details in detail_inputs),integer=True),
                input_image_tokens=number(*(getattr(details,"image_tokens",None) for details in detail_inputs),integer=True),
                reasoning_tokens=number(*(getattr(details,"reasoning_tokens",None) for details in detail_outputs),integer=True))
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



TEXT_REPAIR_INSTRUCTION = (
    "\nIf previous_text_issue is supplied, correct the indicated fields using the provided evidence "
    "and return the complete result in the requested plain-text format."
)


def request_with_retries(config,stage,invoke,max_retries=2,*,retry_server=False,retry_read_timeout=False):
    guidance=""
    validation_failures=0
    server_failures=0
    read_timeout_retried=False
    empty_output_retried=False
    for attempt in range(max_retries+1):
        check_run_active()
        if guard:=request_guard.get():
            guard()
        try:
            with tracked(config,stage) as receipt:
                receipt.final_attempt=attempt==max_retries
                return invoke(receipt,guidance)
        except (ModelFailure,ValidationError,APIStatusError) as exc:
            diagnostic=exc.diagnostic if isinstance(exc,ModelFailure) else {}
            status=exc.status_code if isinstance(exc,APIStatusError) else diagnostic.get("http_status")
            if diagnostic.get("category")=="empty_output":
                if empty_output_retried or attempt==max_retries:
                    if empty_output_retried:
                        diagnostic["empty_output_retries"]=1
                    raise
                empty_output_retried=True
                guidance=diagnostic["detail"]
                continue
            if retry_read_timeout and diagnostic.get("category")=="read_timeout":
                if read_timeout_retried or attempt==max_retries:
                    if read_timeout_retried:
                        diagnostic["read_timeout_retries"]=1
                        diagnostic["hint"]="已按原请求自动重试 1 次。请检查服务响应速度，然后从断点继续。"
                    raise
                read_timeout_retried=True
                sleep(1)
                continue
            if retry_server and status in {500,502,503,504}:
                server_failures+=1
                if attempt==max_retries:
                    diagnostic["server_retries"]=server_failures-1
                    raise
                sleep(1 if server_failures==1 else 2)
                continue
            if isinstance(exc,ValidationError):
                guidance=schema_details(exc,config.api_key.get_secret_value(),limit=12)
            elif diagnostic.get("category")=="schema_validation":
                guidance=getattr(exc,"schema_feedback",diagnostic["detail"])
            else:
                raise
            validation_failures+=1
            if attempt==max_retries:
                diagnostic["validation_retries"]=validation_failures-1
                raise
