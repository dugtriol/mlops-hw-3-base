from store import *
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Viewer(BaseHTTPRequestHandler):
    def do_GET(self):
        with db() as q:
            rows = q("select id,status,trace from requests order by id").fetchall()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            "<style>body{font:16px system-ui;margin:4%}pre{white-space:pre-wrap;background:#eef5fa;padding:1em}summary{cursor:pointer;padding:6px}</style><h2>NimbusDesk · локальные трассы</h2>".encode()
        )
        for i, s, t in rows:
            x = json.loads(t)
            body = html.escape(json.dumps(x, ensure_ascii=False, indent=2))
            self.wfile.write(
                f"<details><summary>{i} · {s} · {x.get('config')} · {x.get('seconds',0):.2f}s</summary><pre>{body}</pre></details>".encode()
            )


ThreadingHTTPServer(("0.0.0.0", 8085), Viewer).serve_forever()
