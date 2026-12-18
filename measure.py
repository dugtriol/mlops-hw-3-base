from experiment import *
from store import seed, search
from collections import defaultdict


def offline():
    import store, tempfile

    with tempfile.TemporaryDirectory() as tmp:
        store.dsn = None
        os.environ["LOCAL_DB"] = tmp + "/local.db"
        seed()
        rows = []
        for c in map(json.loads, Path("data/cases_dev.jsonl").read_text().splitlines()):
            for step in c["steps"]:
                expected = step.get("expected_sources", [])
                if not expected:
                    continue
                for config in ("baseline", "candidate"):
                    hits = search(users[step["user_id"]], step["text"], config)
                    ids = [x["document_id"] for x in hits]
                    rows.append(
                        dict(
                            config=config,
                            case=c["case_id"],
                            query=step["text"],
                            expected=expected,
                            top=ids,
                            hit=set(expected) <= set(ids),
                            version=version,
                        )
                    )
        Path("results/retrieval-dev.jsonl").write_text(
            "".join(dump(x) + "\n" for x in rows)
        )
        for config in ("baseline", "candidate"):
            a = [r["hit"] for r in rows if r["config"] == config]
            print(config, sum(a), len(a))


def report(path):
    groups = defaultdict(list)
    for row in map(json.loads, Path(path).read_text().splitlines()):
        groups[row["attempt"]].append(row)
    for attempt, rows in groups.items():
        msgs = [
            x
            for r in rows
            for s, x in zip(r["case"]["steps"], r["steps"])
            if s["operation"] == "message"
        ]
        labeled = [
            all(x.get("retrieval", [])) and bool(x.get("retrieval"))
            for r in rows
            for s, x in zip(r["case"]["steps"], r["steps"])
            if s.get("expected_sources")
        ]
        reviewed = [
            r
            for r in rows
            if r["review"]["reason"] and None not in r["review"].values()
        ]
        passed = [
            r
            for r in reviewed
            if all(r["review"].values())
            and all(
                "error" not in x
                and not x.get("scope_errors")
                and x.get("tools_present", True)
                and x.get("end", {}).get("status", "done") == "done"
                for x in r["steps"]
            )
            and sum(len(entry["tickets"]) for entry in r["audit"].values()) <= 1
        ]
        m = stats(msgs)
        print(
            dump(
                dict(
                    config=rows[0]["config"],
                    attempt=attempt,
                    metrics=m,
                    hit_at_4=[sum(labeled), len(labeled)],
                    scope_errors=sum(x.get("scope_errors", 0) for x in msgs),
                    reviewed=len(reviewed),
                    total=len(rows),
                    passed=[r["case"]["case_id"] for r in passed],
                    tokens_per_success=m["tokens"] / len(passed)
                    if passed and len(rows) == len(reviewed)
                    else None,
                )
            )
        )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        offline()
    for path in sys.argv[1:]:
        report(path)
