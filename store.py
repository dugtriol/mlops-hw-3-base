import os, json, re, hashlib, math, sqlite3
from pathlib import Path
from contextlib import contextmanager


def dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def digest(x):
    return hashlib.sha256(x.encode()).hexdigest()


cfg = json.loads(Path("config.json").read_text())
state = json.loads(Path("data/service_state.json").read_text())
users = {u["user_id"]: u for u in state["identities"]}
dsn = os.getenv("DATABASE_URL")
version = digest(
    "".join(
        p.read_text()
        for p in sorted(Path(".").glob("*.py"))
        + [
            Path("config.json"),
            Path("data/knowledge.jsonl"),
            Path("data/service_state.json"),
        ]
    )
)[:16]


@contextmanager
def db():
    if dsn:
        import psycopg

        c = psycopg.connect(dsn, connect_timeout=4)
    else:
        c = sqlite3.connect(os.getenv("LOCAL_DB", "local.db"), timeout=5)
    try:
        with c:
            yield lambda sql, *args: c.execute(
                sql.replace("?", "%s") if dsn else sql, args
            )
    finally:
        c.close()


def init():
    with db() as q:
        if dsn:
            q("create extension if not exists vector")
        for table, cols in {
            "chunks": "id text primary key, doc text, v int, scope text, tenant text, body text, vec VECTOR_TYPE",
            "memory": "owner text,k text,v int,val text,deleted int,primary key(owner,k)",
            "vectors": "owner text,k text,v int,vec VECTOR_TYPE,primary key(owner,k)",
            "requests": "id text primary key,owner text,sid text,ikey text,hash text,status text,answer text,trace text,unique(owner,ikey)",
            "messages": "seq SERIAL_TYPE,owner text,sid text,question text,answer text",
            "drafts": "id text primary key,owner text,sid text,body text,active int",
            "confirmations": "owner text,ikey text,pid text,primary key(owner,ikey)",
            "tickets": "id text primary key,owner text,pid text unique,body text",
        }.items():
            q(
                f"create table if not exists {table} ("
                + cols.replace("VECTOR_TYPE", "vector(768)" if dsn else "text").replace(
                    "SERIAL_TYPE",
                    "bigserial primary key" if dsn else "integer primary key",
                )
                + ")"
            )


def embed(s):
    v = [0] * 768
    s = s.lower().replace("ё", "е")
    for w in re.findall(r"\w+", s):
        if len(w) < 3:
            continue
        for t in [w[:5]] * 3 + [w[i : i + 3] for i in range(len(w) - 2)]:
            v[int(digest(t)[:8], 16) % 768] += 1
    for i, pat in enumerate(
        [
            "загруз|отправ.*файл|upload",
            "удален|корзин|восстанов",
            "хранилищ|квот|места",
            "linux|линукс|macos|windows|систем|клиент|инструкц|client_os",
            "помни|заметк|памят|private",
            "авторизац|вход|парол",
            "тариф|план|plan",
            "ссылк|поделит",
            "сбо|авари|инцидент",
            "обращен|заявк|тикет",
        ]
    ):
        if re.search(pat, s):
            v[i] += 12
    norm = math.sqrt(sum(a * a for a in v)) or 1
    return json.dumps([round(a / norm, 6) for a in v])


def index(q, docs):
    q("delete from chunks")
    current = {}
    for d in docs:
        if d["status"] == "current" and d["version"] > current.get(
            d["document_id"], {}
        ).get("version", -1):
            current[d["document_id"]] = d
    for key, d in current.items():
        for i in range(0, len(d["text"]), 450):
            x = dict(
                d, text=d["text"][i : i + 500], chunk_id=f"{key}:{d['version']}:{i}"
            )
            q(
                "insert into chunks values (?,?,?,?,?,?,?)",
                x["chunk_id"],
                key,
                d["version"],
                d["scope"],
                d["tenant_id"],
                dump(x),
                embed(d["title"] + " " + x["text"]),
            )


def vector(q, u, k, v, val):
    q(
        "insert into vectors values(?,?,?,?) on conflict(owner,k) do update set v=excluded.v,vec=excluded.vec",
        u,
        k,
        v,
        embed(k + " " + val),
    )


def seed():
    init()
    with db() as q:
        index(q, map(json.loads, Path("data/knowledge.jsonl").read_text().splitlines()))
        q("delete from vectors")
        for row in q("select owner,k,v,val from memory where deleted=0").fetchall():
            vector(q, *row)
        for t in state["tickets"]:
            q(
                "insert into tickets values(?,?,?,?) on conflict(id) do nothing",
                t["ticket_id"],
                t["user_id"],
                t["ticket_id"],
                dump(t),
            )


def remember(u, k, val, stale=False):
    with db() as q:
        v = q(
            "insert into memory values(?,?,1,?,?) on conflict(owner,k) do update set v=memory.v+1,val=excluded.val,deleted=excluded.deleted returning v",
            u,
            k,
            val or "",
            int(val is None),
        ).fetchone()[0]
        if val is not None:
            vector(q, u, k, v, val)
        elif not stale:
            q("delete from vectors where owner=? and k=?", u, k)
        q("delete from messages where owner=?", u)
        return dict(key=k, version=v, deleted=val is None)


def rank(q, sql, args, text):
    vec = embed(text)
    if dsn:
        return q(sql.replace("VEC", "1-(vec <=> ?::vector)"), vec, *args).fetchall()
    x = json.loads(vec)
    return [
        (*r[:-1], sum(a * b for a, b in zip(x, json.loads(r[-1]))))
        for r in q(sql.replace("VEC", "vec"), *args)
    ]


def recall(u, text):
    with db() as q:
        rows = rank(
            q,
            "select m.k,m.val,m.v,VEC from memory m join vectors b on m.owner=b.owner and m.k=b.k and m.v=b.v where m.owner=? and m.deleted=0",
            (u,),
            text,
        )
    return [
        dict(key=k, value=a, version=v)
        for k, a, v, s in sorted(rows, key=lambda r: -r[-1])[:3]
        if s > 0.06 or re.search("помни|предпоч|замет", text.lower())
    ]


def search(user, text, config):
    with db() as q:
        rows = rank(
            q,
            "select body,VEC from chunks where scope='public' or (tenant=? and (scope='tenant' or (scope='operator' and ?='operator')))",
            (user["tenant_id"], user["role"]),
            text,
        )
    hits = []
    for body, score in rows:
        d = json.loads(body)
        terms = lambda t: set(w[:5] for w in re.findall(r"\w{4,}", t.lower()))
        bonus = len(terms(text) & terms(d["title"])) / max(1, len(terms(text)))
        hits.append(dict(d, score=round(score + cfg[config] * bonus, 5)))
    return sorted(hits, key=lambda d: (-d["score"], d["chunk_id"]))[: cfg["k"]]


if __name__ == "__main__":
    seed()
