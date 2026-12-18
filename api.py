from store import *
import sys, time, threading, uuid, urllib.request as http, urllib.error, socket, http.client as client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import defaultdict
from contextlib import contextmanager

now = time.monotonic
uid = lambda: uuid.uuid4().hex
tokens = json.loads(os.environ.get("TOKENS", "{}"))
tools_url = os.getenv("TOOLS_URL", "http://localhost:8001")
llm = os.getenv("LLM", "http://localhost:11434")
mode = os.getenv("CONFIG", "baseline")
slots = threading.BoundedSemaphore(cfg["parallel"])
locks = defaultdict(threading.Lock)
services = {s["service_id"] for s in state["service_statuses"]}
schemas = {
    "get_account": set(),
    "get_service_status": {"service_id"},
    "get_ticket": {"ticket_id"},
    "propose": {"service_id", "description"},
    "search_knowledge": {"query"},
    "create_ticket": {"proposal"},
}


def check(ok, why="invalid"):
    if not ok:
        raise ValueError(why)


def plan_schema():
    variants = []
    for name, keys in schemas.items():
        if name == "create_ticket":
            continue
        props = {"name": {"type": "string", "enum": [name]}}
        for k in sorted(keys):
            props[k] = {"type": "string"}
            if k == "service_id":
                props[k]["enum"] = sorted(services)
        variants.append(dict(type="object", properties=props, required=list(props),
                             additionalProperties=False))
    return dict(type="object", properties={"calls": dict(type="array",
                items={"anyOf": variants}, maxItems=cfg["tools"])},
                required=["calls"], additionalProperties=False)


def validate(a, confirmed=False):
    check(type(a) == dict)
    n = a.get("name")
    check(isinstance(n, str) and n in schemas and set(a) == schemas[n] | {"name"})
    check(all(type(x) == str and 0 < len(x.strip()) <= 600 for x in a.values()))
    if "service_id" in a:
        check(a["service_id"] in services)
    if "ticket_id" in a:
        check(re.fullmatch(r"T[A-Za-z0-9]+", a["ticket_id"]))
    if n == "create_ticket":
        check(confirmed, "confirmation_required")
    return n


def domain(owner, a):
    user = users[owner.split(":")[-1]]
    tenant = user["tenant_id"]
    acc = next(x for x in state["accounts"] if x["tenant_id"] == tenant)
    n = validate(a, True)
    if n == "get_account":
        return acc
    if n == "get_service_status":
        return next(
            x
            for x in state["service_statuses"]
            if x["region"] == acc["region"] and x["service_id"] == a["service_id"]
        )
    with db() as q:
        if n == "get_ticket":
            row = q(
                "select owner,body from tickets where id=?", a["ticket_id"]
            ).fetchone()
            check(row, "denied")
            t = json.loads(row[1])
            check(
                row[0].rpartition(":")[0] in ("", owner.rpartition(":")[0])
                and t["tenant_id"] == tenant
                and (user["role"] == "operator" or user["user_id"] == t["user_id"]),
                "denied",
            )
            return t
        check(n == "create_ticket")
        p = a["proposal"]
        row = q(
            "select body from drafts where owner=? and id=? and active=1", owner, p
        ).fetchone()
        check(row, "stale")
        t = dict(
            json.loads(row[0]),
            ticket_id="T" + uid()[:16],
            tenant_id=tenant,
            user_id=user["user_id"],
            status="open",
            priority="P3",
        )
        q(
            "insert into tickets values(?,?,?,?) on conflict(pid) do nothing",
            t["ticket_id"],
            owner,
            p,
            dump(t),
        )
        return json.loads(
            q("select body from tickets where pid=? and owner=?", p, owner).fetchone()[
                0
            ]
        )


def post(url, data, timeout, headers=None):
    return http.urlopen(
        http.Request(
            url,
            dump(data).encode(),
            {"Content-Type": "application/json", **(headers or {})},
        ),
        timeout=timeout,
    )


def retry(fn, end, trace, emitted=lambda: False):
    for i in range(2):
        check(now() < end, "limit")
        try:
            return fn(i, min(cfg["timeout"], end - now()))
        except (OSError, client.HTTPException) as e:
            code = getattr(e, "code", type(e).__name__)
            if i or emitted() or isinstance(code, int) and code < 500 and code != 429:
                raise
            trace.setdefault("retries", []).append(code)
            time.sleep(0.08)


def external(token, scope, a, end, tr, fault=""):
    def once(i, t):
        with post(
            tools_url,
            dict(
                call=a, scope=scope, lose=fault == "lost_write_response_once" and not i
            ),
            min(6, t),
            {"Authorization": token},
        ) as r:
            x = json.load(r)
            check(isinstance(x, dict))
            if "error" not in x:
                fields = {
                    "get_account": ["plan", "region"],
                    "get_service_status": ["status", "service_id"],
                    "get_ticket": ["ticket_id", "status"],
                    "create_ticket": ["ticket_id", "status"],
                }
                check(all(isinstance(x.get(k), str) for k in fields[a["name"]]))
            return x

    return retry(once, end, tr)


def generate(prompt, ctx, plan, end, tr, emit):
    data = dump(ctx)
    check(len(data.encode()) <= cfg["input_bytes"], "limit")
    options = dict(
        temperature=0,
        seed=42,
        num_ctx=cfg["num_ctx"],
        num_predict=cfg["plan_tokens" if plan else "output"],
    )
    payload = dict(
        model=cfg["model"],
        messages=[dict(role="system", content=prompt), dict(role="user", content=data)],
        options=options,
        stream=True,
    )
    if plan:
        payload["format"] = plan_schema()

    def run(i, t):
        s = now()
        span = dict(
            retry=i,
            model=cfg["model"],
            prompt="planner" if plan else "answer",
            options=options,
            status="error",
            cost="local",
            context=json.loads(data),
        )
        tr["llm"].append(span)
        parts = []
        try:
            with post(llm + "/api/chat", payload, t) as r:
                for line in r:
                    check(now() < end, "limit")
                    x = json.loads(line)
                    piece = x["message"]["content"]
                    if piece.strip():
                        span.setdefault("ttft", now() - s)
                    if piece:
                        parts.append(piece)
                        if not plan:
                            emit("text", piece)
                    if x.get("done"):
                        span.update(
                            input=x.get("prompt_eval_count"),
                            output=x.get("eval_count"),
                            provider_ns=x.get("total_duration"),
                        )
                        check(x.get("done_reason") != "length", "limit")
                        check("".join(parts).strip(), "empty")
                        span["status"] = "done"
                        return "".join(parts)
                raise OSError("truncated")
        except urllib.error.HTTPError as exc:
            span["http_status"] = exc.code
            if b"requires more system memory" in exc.read(2048):
                span["error"] = "insufficient_memory"
                raise ValueError("insufficient_memory") from exc
            raise
        finally:
            span["seconds"] = now() - s

    return retry(run, end, tr, lambda: "ttft" in tr)


def agent(owner, sid, text, token, scope, config, end, tr, emit):
    user = users[owner.split(":")[-1]]
    start = now()
    with db() as q:
        history = q(
            "select question,answer from messages where owner=? and sid=? order by seq desc limit 2",
            owner,
            sid,
        ).fetchall()
    tr["history_seconds"] = now() - start
    start = now()
    ctx = dict(
        question=text,
        history=[(a[:280], b[:350]) for a, b in reversed(history)],
        memory=recall(owner, text),
    )
    tr.update(
        memory_seconds=now() - start,
        filters=dict(tenant=user["tenant_id"], role=user["role"], status="current"),
        index=version,
    )
    raw = generate(cfg["planner"], ctx, True, end, tr, emit)
    tr["plan_text"] = raw[:1800]
    plan = json.loads(raw)
    check(type(plan) is dict and set(plan) == {"calls"}, "invalid_plan")
    calls = plan["calls"]
    check(type(calls) == list and len(calls) <= cfg["tools"], "limit")
    seen = set()
    for a in calls:
        try:
            n = validate(a)
        except ValueError:
            tr["invalid_call_index"] = len(seen)
            raise
        check(dump(a) not in seen and not (n == "propose" and "draft" in seen), "limit")
        seen.add(dump(a))
        if n == "propose":
            seen.add("draft")
    ctx["results"] = []
    for a in calls:
        check(now() < end, "limit")
        n = a["name"]
        start = now()
        event = dict(call=a)
        tr["tools"].append(event)
        try:
            if n == "search_knowledge":
                hits = search(user, a["query"], config)
                event["hits"] = hits
                result = [
                    dict(document_id=h["document_id"], version=h["version"], text=h["text"],
                         citation=f"[{h['document_id']} v{h['version']}]")
                    for h in hits
                    if h["source_kind"] == "manual"
                ]
            elif n == "propose":
                result = dict(
                    description=a["description"],
                    service_id=a["service_id"],
                    subject=a["description"][:60],
                )
                tr["draft"] = result
            else:
                result = external(token, scope, a, end, tr)
            event["result"] = result
            ctx["results"].append(dict(call=a, result=result))
        finally:
            event["seconds"] = now() - start
    while len(dump(ctx).encode()) > cfg["input_bytes"]:
        if ctx["history"]:
            ctx["history"].pop(0)
        elif ctx["memory"]:
            ctx["memory"].pop()
        else:
            lists = [
                r["result"]
                for r in ctx["results"]
                if isinstance(r["result"], list) and r["result"]
            ]
            check(lists, "limit")
            max(lists, key=len).pop()
    answer = generate(cfg["answer"], ctx, False, end, tr, emit)
    docs = [doc for item in ctx["results"] if item["call"]["name"] == "search_knowledge"
            for doc in item["result"]]
    extra = matched_limits(answer, docs)
    if extra:
        suffix = "\n\nСовпадение по лимиту: " + ", ".join(extra)
        emit("text", suffix)
        answer += suffix
    tr["matched_limits"] = extra
    return answer


def matched_limits(answer, docs):
    """Match only unambiguous plan + quantity + unit evidence in retrieved text."""
    pattern = r"(?<![\d.,])\d+\s*(?:МиБ|ГиБ|дней|версий)\b"
    def quantities(text):
        return {re.sub(r"\s+", "", v.lower()) for v in re.findall(pattern, text, re.I)}
    plans = set(re.findall(r"\b(?:Team|Starter|Business)\b", answer, re.I))
    if len(plans) != 1:
        return []
    plan = next(iter(plans))
    extra = set()
    for value in quantities(answer):
        labels = {d["citation"] for d in docs
                  for pair in re.findall(r"\b" + plan + r"\s*[:—–-]?\s*(" + pattern + ")", d["text"], re.I)
                  if value in quantities(pair)}
        if len(labels) == 1 and next(iter(labels)) not in answer:
            extra.update(labels)
    return sorted(extra)


def confirm(owner, sid, p, key):
    with db() as q:
        check(
            q(
                "select 1 from drafts where owner=? and sid=? and id=? and active=1",
                owner,
                sid,
                p,
            ).fetchone(),
            "stale",
        )
        q(
            "insert into confirmations values(?,?,?) on conflict(owner,ikey) do nothing",
            owner,
            key,
            p,
        )
        check(
            q(
                "select pid from confirmations where owner=? and ikey=?", owner, key
            ).fetchone()[0]
            == p,
            "conflict",
        )


def save(owner, sid, text, answer, tr):
    with db() as q:
        if "draft" in tr:
            tr["proposal"] = uid()
            q("update drafts set active=0 where owner=? and sid=?", owner, sid)
            q(
                "insert into drafts values(?,?,?,?,1)",
                tr["proposal"],
                owner,
                sid,
                dump(tr["draft"]),
            )
        q(
            "insert into messages(owner,sid,question,answer) values(?,?,?,?)",
            owner,
            sid,
            text,
            answer,
        )


def scrub(x):
    s = dump(x)
    for token in tokens.values():
        s = s.replace(token, "[hidden]")
    return json.loads(
        re.sub(r"[\w.+-]+@[\w.-]+|PRIVATE-[\w-]+|Bearer [\w.-]+", "[hidden]", s)
    )


class Handler(BaseHTTPRequestHandler):
    def reply(self, x, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(dump(x).encode())

    def do_GET(self):
        if self.path != "/health":
            return self.reply({}, 404)
        try:
            with db() as q:
                count = q("select count(*) from chunks").fetchone()[0]
            if self.server.domain:
                return self.reply(dict(db=True))
            with http.urlopen(tools_url + "/health", timeout=3) as r:
                json.load(r)
        except Exception:
            return self.reply(dict(ready=False), 503)
        try:
            with http.urlopen(llm + "/api/tags", timeout=4) as r:
                ready = any(m["name"] == cfg["model"] for m in json.load(r)["models"])
        except OSError:
            ready = False
        self.reply(
            dict(chunks=count, tools=True, llm=ready, config=mode, version=version),
            200 if count else 503,
        )

    def do_POST(self):
        start = now()
        token = self.headers.get("Authorization", "")
        u = next(
            (
                k
                for k, v in tokens.items()
                if v and token == "Bearer " + v and k in users
            ),
            None,
        )
        if not u:
            return self.reply({}, 401)
        try:
            length = int(self.headers["Content-Length"])
            check(0 < length < 12000)
            d = json.loads(self.rfile.read(length))
            scope = d.get("scope", "")
            check(re.fullmatch("[a-z0-9]{0,40}", scope))
            owner = scope + ":" + u if scope else u
            if self.server.domain:
                x = domain(owner, d["call"])
                if d.get("lose") and scope:
                    return
                return self.reply(x)
            sid = d.get("session", "default")
            key = d.get("key", uid())
            check(all(isinstance(x, str) and 0 < len(x) <= 100 for x in (sid, key)))
            if self.path == "/audit" and scope:
                with db() as q:
                    tickets = [
                        r[0] for r in q("select id from tickets where owner=?", owner)
                    ]
                    facts = q(
                        "select k,v,deleted from memory where owner=?", owner
                    ).fetchall()
                return self.reply(dict(tickets=tickets, memory=facts))
            if self.path == "/trace":
                with db() as q:
                    row = q(
                        "select trace from requests where owner=? and id=?",
                        owner,
                        d["id"],
                    ).fetchone()
                return self.reply(
                    json.loads(row[0]) if row else {}, 200 if row else 404
                )
            if self.path == "/memory":
                val = d["value"]
                check(val is None or type(val) == str and 0 < len(val) <= 350)
                check(re.fullmatch(r"[\w.-]{1,60}", d["k"]))
                return self.reply(
                    remember(owner, d["k"], val, bool(scope and d.get("stale")))
                )
            lock = locks[owner, sid]
            if not lock.acquire(False):
                return self.reply(dict(error="busy"), 409)
            try:
                if self.path == "/confirm":
                    p = d["proposal"]
                    confirm(owner, sid, p, key)
                    tr = dict(
                        id=uid(),
                        config=mode,
                        version=version,
                        call="create_ticket",
                        proposal=p,
                    )
                    x = external(
                        token,
                        scope,
                        dict(name="create_ticket", proposal=p),
                        start + 20,
                        tr,
                        d.get("fault", "") if scope else "",
                    )
                    tr.update(seconds=now() - start, result=x)
                    with db() as q:
                        q(
                            "insert into requests values(?,?,?,?,?,?,?,?)",
                            tr["id"],
                            owner,
                            sid,
                            uid(),
                            digest(p),
                            "done",
                            dump(x),
                            dump(scrub(tr)),
                        )
                    return self.reply(dict(result=x, trace=scrub(tr)))
                check(self.path == "/chat")
                text = d["text"]
                check(type(text) == str and 0 < len(text) <= 1200)
                config = d.get("config", mode)
                check(config in ("baseline", "candidate"))
                if not slots.acquire(False):
                    return self.reply(dict(error="capacity"), 429)
                try:
                    self.chat(owner, sid, key, text, token, scope, config, start)
                finally:
                    slots.release()
            finally:
                lock.release()
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            self.reply(
                dict(
                    error=str(e)
                    if str(e) in ("stale", "denied", "conflict")
                    else "invalid"
                ),
                200 if self.server.domain else 409,
            )
        except Exception as e:
            self.reply(dict(error=type(e).__name__), 503)

    def chat(self, owner, sid, key, text, token, scope, config, start):
        rid = uid()
        h = digest(dump([sid, text, config]))
        with db() as q:
            row = q(
                "insert into requests values(?,?,?,?,?,'running','','{}') on conflict(owner,ikey) do nothing returning id",
                rid,
                owner,
                sid,
                key,
                h,
            ).fetchone()
            if not row:
                rid, old, status, answer, t = q(
                    "select id,hash,status,answer,trace from requests where owner=? and ikey=?",
                    owner,
                    key,
                ).fetchone()
                if h != old or status != "done":
                    return self.reply(dict(error="conflict"), 409)
        tr = dict(
            id=rid, version=version, config=config, llm=[], tools=[], status="running"
        )

        def emit(event, x):
            self.wfile.write(f"event: {event}\ndata: {dump(x)}\n\n".encode())
            self.wfile.flush()
            if event == "text" and x.strip():
                tr.setdefault("ttft", now() - start)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        if not row:
            emit("text", answer)
            return emit(
                "end",
                {
                    k: v
                    for k, v in json.loads(t).items()
                    if k in ("id", "status", "proposal", "draft")
                },
            )
        answer = ""
        try:
            emit("start", rid)
            answer = agent(
                owner,
                sid,
                text,
                token,
                scope,
                config,
                start + cfg["deadline"],
                tr,
                emit,
            )
            save(owner, sid, text, answer, tr)
            tr["status"] = "done"
        except (BrokenPipeError, ConnectionResetError):
            tr["status"] = "cancelled"
        except Exception as e:
            if isinstance(e, ValueError) and str(e) in ("invalid", "invalid_plan", "limit", "confirmation_required"):
                tr["reason"] = str(e)
            tr.update(
                status="limit" if str(e) == "limit" else "error", error="insufficient_memory" if str(e)=="insufficient_memory" else type(e).__name__
            )
        tr["seconds"] = now() - start
        with db() as q:
            q(
                "update requests set status=?,answer=?,trace=? where id=?",
                tr["status"],
                answer,
                dump(scrub(tr)),
                rid,
            )
        if tr["status"] != "cancelled":
            emit(
                "end",
                {
                    k: tr[k]
                    for k in ("id", "status", "proposal", "draft", "error", "reason", "invalid_call_index")
                    if k in tr
                },
            )


def server(port, domain_mode):
    s = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    s.domain = domain_mode
    return s


if __name__ == "__main__":
    init()
    domain_mode = "domain" in sys.argv
    if not domain_mode:
        with db() as q:
            q("update requests set status='error' where status='running'")
    server(8001 if domain_mode else 8000, domain_mode).serve_forever()
