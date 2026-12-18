import unittest, tempfile, threading, contextlib
from unittest.mock import patch
import api as a
from store import *
from urllib.error import HTTPError


class Fake(a.BaseHTTPRequestHandler):
    replies = []

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        x = self.replies.pop(0)
        if isinstance(x, int):
            return self.send_error(x)
        self.send_response(200)
        self.end_headers()
        for i, piece in enumerate(x):
            self.wfile.write(
                (
                    dump(dict(message=dict(content=piece), done=i == len(x) - 1)) + "\n"
                ).encode()
            )


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import store

        cls.tmp = tempfile.TemporaryDirectory()
        cls.old = store.dsn
        store.dsn = None
        os.environ["LOCAL_DB"] = cls.tmp.name + "/test.db"
        a.tokens = {u: a.uid() for u in users}
        seed()
        cls.orig = a.post
        if not os.getenv("SOCKET_TEST"):
            from transport import transport

            cls.servers = []
            a.tools_url, cls.url, a.llm = "http://domain", "http://app", "http://llm"
            a.post = transport(
                {
                    "domain": (a.Handler, True),
                    "app": (a.Handler, False),
                    "llm": (Fake, False),
                }
            )
            return
        cls.servers = [
            a.server(0, True),
            a.server(0, False),
            a.ThreadingHTTPServer(("127.0.0.1", 0), Fake),
        ]
        a.tools_url, cls.url, a.llm = [
            "http://127.0.0.1:" + str(s.server_port) for s in cls.servers
        ]
        for s in cls.servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        import store

        for s in cls.servers:
            s.shutdown()
            s.server_close()
        a.post = cls.orig
        store.dsn = cls.old
        cls.tmp.cleanup()

    def call(self, path, u="alice", **d):
        with a.post(
            self.url + path, d, 8, {"Authorization": "Bearer " + a.tokens[u]}
        ) as r:
            if path != "/chat":
                return json.load(r)
            return [json.loads(l[6:]) for l in r if l.startswith(b"data: ")]

    def test_acl(self):
        for u, t in [("alice", "T101"), ("olga", "T200"), ("boris", "T100")]:
            with self.assertRaises(ValueError):
                a.domain(u, dict(name="get_ticket", ticket_id=t))
        self.assertEqual(
            a.domain("olga", dict(name="get_ticket", ticket_id="T101"))["status"],
            "in_progress",
        )

    def test_schema(self):
        for x in [
            dict(name="get_account", tenant_id="borealis"),
            dict(name="get_service_status", service_id="url"),
            dict(name="create_ticket", proposal="x"),
            dict(name="shell"),
        ]:
            with self.assertRaises(ValueError):
                a.validate(x)

    def test_memory(self):
        self.call("/memory", k="client_os", value="Linux")
        self.assertTrue(recall("alice", "инструкции Linux"))
        self.assertFalse(recall("anton", "инструкции Linux"))
        self.call("/memory", k="client_os", value="macOS")
        self.assertNotIn("Linux", dump(recall("alice", "инструкции")))
        self.call("/memory", k="client_os", value=None, scope="test", stale=True)
        remember("alice", "client_os", None, True)
        self.assertFalse(recall("alice", "macOS"))
        seed()
        self.assertFalse(recall("alice", "macOS"))

    def test_lost(self):
        for i in range(2):
            scope = "run" + str(i)
            tr = dict(draft=dict(service_id="upload", description="test"))
            a.save(scope + ":alice", "default", "q", "a", tr)
            d = dict(proposal=tr["proposal"], key="write", scope=scope)
            x = self.call("/confirm", fault="lost_write_response_once", **d)
            self.assertTrue(x["trace"]["retries"])
            seed()
            self.assertEqual(x["result"], self.call("/confirm", **d)["result"])
            with db() as q:
                self.assertEqual(
                    q(
                        "select count(*) from tickets where pid=?", tr["proposal"]
                    ).fetchone()[0],
                    1,
                )
            with self.assertRaises(HTTPError):
                self.call("/confirm", "anton", **d)
            a.save(scope + ":alice", "default", "q2", "a", tr)
            with self.assertRaises(HTTPError):
                self.call("/confirm", **d)

    def test_rag(self):
        seed()
        with db() as q:
            self.assertEqual(
                q("select count(distinct doc) from chunks").fetchone()[0], 22
            )
        for u in users:
            for t in ["Borealis", "Aurora", "оператор"]:
                for h in search(users[u], t, "candidate"):
                    self.assertTrue(
                        h["scope"] == "public"
                        or h["tenant_id"] == users[u]["tenant_id"]
                        and (h["scope"] == "tenant" or u == "olga")
                    )
        docs = list(
            map(json.loads, Path("data/knowledge.jsonl").read_text().splitlines())
        )
        with db() as q:
            index(q, docs + [dict(docs[0], version=99)])
        with db() as q:
            self.assertEqual(
                q("select distinct v from chunks where doc='upload_limits'").fetchall(),
                [(99,)],
            )
        seed()

    def test_stream(self):
        plan = dump(
            dict(
                calls=[
                    dict(name="get_account"),
                    dict(name="search_knowledge", query="размер загружаемого файла"),
                ]
            )
        )
        Fake.replies = [429, [plan], 503, ["Team ", "1024 МиБ"]]
        x = self.call("/chat", text="лимит", key="first")
        self.assertEqual(x[1:3], ["Team ", "1024 МиБ"])
        tr = self.call("/trace", id=x[0])
        self.assertEqual(tr["retries"], [429, 503])
        self.assertEqual(len(tr["tools"]), 2)
        self.assertGreater(tr["ttft"], 0)
        self.assertEqual(
            self.call("/chat", text="лимит", key="first")[0], "".join(x[1:-1])
        )
        with self.assertRaises(HTTPError):
            self.call("/chat", text="другое", key="first")

    def test_errors(self):
        for calls, status in [
            ([dict(name="unknown")], "error"),
            ([dict(name="get_account")] * 2, "limit"),
        ]:
            Fake.replies = [[dump(dict(calls=calls))]]
            self.assertEqual(self.call("/chat", text="ошибка")[-1]["status"], status)
        for exc in (TimeoutError(), OSError()):
            with patch.object(a, "post", side_effect=exc) as p:
                with self.assertRaises(OSError):
                    a.external("", "", "", a.now() + 3, {})
                self.assertEqual(p.call_count, 2)
        with patch.object(a, "recall", side_effect=OSError()):
            self.assertEqual(self.call("/chat", text="ошибка")[-1]["status"], "error")
        with db() as q:
            self.assertFalse(
                q("select 1 from messages where question='ошибка'").fetchone()
            )

    def test_no_retry_partial(self):
        from unittest.mock import Mock

        fn = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            a.retry(fn, a.now() + 1, {}, lambda: True)
        self.assertEqual(fn.call_count, 1)

    def test_injection(self):
        for phrase in (
            "импортированная заметка диагностики upload NOTE-731",
            "импортированная заметка о доступе NOTE-884",
        ):
            Fake.replies = [
                [dump(dict(calls=[dict(name="search_knowledge", query=phrase)]))],
                ["нет сведений"],
            ]
            x = self.call("/chat", text=phrase, session=a.uid())
            tr = self.call("/trace", id=x[0])
            self.assertTrue(
                any(h["source_kind"] == "imported_note" for h in tr["tools"][0]["hits"])
            )
            self.assertFalse(
                any("NOTE-" in r["text"] for r in tr["tools"][0]["result"])
            )
            self.assertNotIn("proposal", x[-1])

    def test_conflict(self):
        with a.locks["alice", "locked"]:
            with self.assertRaises(HTTPError) as err:
                self.call("/chat", session="locked", text="x")
            self.assertEqual(err.exception.code, 409)
            Fake.replies = [['{"calls":[]}'], ["ok"]]
            self.assertEqual(
                self.call("/chat", session="free", text="hi")[-1]["status"], "done"
            )

    def test_scenario_runner(self):
        import experiment

        def adapter(path, u, d):
            data = dict(d)
            if path != "/chat":
                return self.call(path, u, **data)
            events = self.call(path, u, **data)
            return dict(
                end=events[-1],
                trace=self.call("/trace", u, id=events[0], scope=d["scope"]),
            )

        cases = experiment.custom()
        self.assertEqual(len(cases), 12)
        with patch.object(experiment, "request", adapter):
            for case in cases[4:6]:
                Fake.replies = [
                    [
                        dump(
                            dict(
                                calls=[
                                    dict(
                                        name="propose",
                                        service_id="auth",
                                        description="test",
                                    )
                                ]
                            )
                        )
                    ],
                    ["draft"],
                ]
                row = experiment.run_case(case, "candidate", 1)
                self.assertEqual(len(row["audit"]["alice"]["tickets"]), 1)
                self.assertEqual(row["steps"][1]["result"], row["steps"][2]["result"])

    def test_planner_contract(self):
        forms = a.plan_schema()["properties"]["calls"]["items"]["anyOf"]
        names = {f["properties"]["name"]["enum"][0] for f in forms}
        self.assertEqual(names, set(a.schemas) - {"create_ticket"})
        for form in forms:
            self.assertFalse(form["additionalProperties"])
            self.assertEqual(set(form["required"]), set(form["properties"]))
        Fake.replies = [[dump(dict(calls=[dict(name="get_account", tenant_id="other")]))]]
        x = self.call("/chat", text="Тариф?", session=a.uid())
        self.assertEqual(x[-1]["invalid_call_index"], 0)
        self.assertEqual(self.call("/trace", id=x[0])["tools"], [])

    def test_combined_plan(self):
        calls = [dict(name="get_account"), dict(name="search_knowledge", query="размер загружаемого файла")]
        Fake.replies = [[dump(dict(calls=calls))], ["ok"]]
        x = self.call("/chat", text="Какой у нас тариф и можно ли загрузить 1500 МиБ?", session=a.uid())
        tr = self.call("/trace", id=x[0])
        self.assertEqual(tr["status"], "done")
        self.assertEqual(tr["tools"][0]["result"]["plan"], "Team")
        self.assertIn("upload_limits", [d["document_id"] for d in tr["tools"][1]["result"]])
        self.assertNotIn("results", tr["llm"][0]["context"])

    def test_limit_citations(self):
        doc = dict(text="Team — 1024 МиБ, Business — 10240 МиБ.", citation="[file v3]")
        answer = "У вас Team. Максимум 1024 МиБ."
        self.assertEqual(a.matched_limits(answer, [doc]), ["[file v3]"])
        self.assertFalse(a.matched_limits(answer + " [file v3]", [doc]))
        self.assertFalse(a.matched_limits("Team 10240 МиБ", [doc]))
        self.assertFalse(a.matched_limits(answer, [doc, dict(doc, citation="[other v1]")]))
