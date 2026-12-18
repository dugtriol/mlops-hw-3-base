"""Run real HTTP handlers against byte streams where socket.bind is unavailable."""
from io import BytesIO
from types import SimpleNamespace
from http.client import HTTPResponse, RemoteDisconnected
from urllib.error import HTTPError
from urllib.parse import urlsplit
from store import dump


def transport(routes):
    def open_request(url, data, timeout, headers=None):
        target = urlsplit(url)
        body = dump(data).encode()
        raw = f'POST {target.path or "/"} HTTP/1.0\r\nContent-Length: {len(body)}\r\n'
        for k, v in (headers or {}).items():
            raw += f"{k}: {v}\r\n"
        output = BytesIO()
        sock = SimpleNamespace(
            makefile=lambda *a: BytesIO((raw + "\r\n").encode() + body),
            sendall=output.write,
        )
        handler, domain = routes[target.hostname]
        handler(sock, ("localhost", 1), SimpleNamespace(domain=domain))
        response = HTTPResponse(
            SimpleNamespace(makefile=lambda *a: BytesIO(output.getvalue()))
        )
        response.begin()
        if response.status >= 400:
            raise HTTPError(
                url, response.status, response.reason, response.headers, response
            )
        return response

    return open_request
