"""Interactive client for the local educational deployment."""
import sys
from experiment import request, dump

user = "alice"
session = "demo"
proposal = None
print(
    "Команды: /user ID, /session ID, /remember KEY TEXT, /forget KEY, /confirm ID, /quit"
)
while True:
    try:
        text = input(f"{user}/{session}> ").strip()
        if not text or text == "/quit":
            break
        if text.startswith("/user "):
            user = text.split()[1]
            continue
        if text.startswith("/session "):
            session = text.split()[1]
            continue
        if text.startswith(("/remember ", "/forget ")):
            parts = text.split(" ", 2)
            print(
                request(
                    "/memory",
                    user,
                    dict(
                        k=parts[1], value=parts[2] if parts[0] == "/remember" else None
                    ),
                )
            )
            continue
        if text.startswith("/confirm "):
            pid = text.split()[1]
            print(
                dump(
                    request(
                        "/confirm", user, dict(proposal=pid, key=pid, session=session)
                    )
                )
            )
            continue
        x = request("/chat", user, dict(text=text, session=session))
        print(x["answer"], dump(x["end"]))
    except EOFError:
        break
    except Exception as e:
        print(type(e).__name__, str(e))
