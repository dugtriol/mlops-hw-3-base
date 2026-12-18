"""Export deterministic contract examples using the offline HTTP adapter."""
import unittest
from test_api import Tests, Fake, a
from store import dump, Path


def export():
    Tests.setUpClass()
    try:
        test = Tests()
        examples = []
        for label, calls, answer in [
            (
                "ordinary",
                [dict(name="search_knowledge", query="размер файла Team")],
                "Team 1024 МиБ [upload_limits v2]",
            ),
            (
                "multi",
                [
                    dict(name="get_account"),
                    dict(name="get_service_status", service_id="upload"),
                ],
                "Team, degraded",
            ),
            ("recover", [dict(name="get_account")], "Team"),
            ("limit", [dict(name="get_account")] * 2, None),
        ]:
            Fake.replies = (
                ([429] if label == "recover" else [])
                + [[dump(dict(calls=calls))]]
                + ([[answer]] if answer else [])
            )
            x = test.call(
                "/chat",
                text="Размер файла Team"
                if label == "ordinary"
                else "Наш тариф и статус загрузки",
                session=label,
            )
            tr = test.call("/trace", id=x[0])
            assert tr["status"] == ("limit" if label == "limit" else "done")
            examples.append(dict(label=label, simulated=True, trace=tr))
        Path("results/mock-traces.jsonl").write_text(
            "".join(dump(x) + "\n" for x in examples)
        )
    finally:
        Tests.tearDownClass()


if __name__ == "__main__":
    export()
