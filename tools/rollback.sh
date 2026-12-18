#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
export COMPOSE_FILE=compose.yaml:ollama.yaml
switch_app() {
    CONFIG="$1" docker compose up -d --no-deps --wait app
}
trap 'switch_app baseline' EXIT
fingerprint() {
    docker compose exec -T db psql -U postgres -Atc "SELECT count(*), md5(string_agg(md5(row_to_json(m)::text),',' ORDER BY seq)) FROM messages m"
}
before=$(fingerprint)
[[ "$before" != "0|" && -n "$before" ]]
for cfg in baseline candidate baseline; do
    switch_app "$cfg"
    after=$(fingerprint)
    test "$before" = "$after"
    python3 - "$cfg" "$after" <<'PY'
import sys,json,urllib.request
with urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=12) as r:
    h=json.load(r)
assert h['config']==sys.argv[1] and h['llm'] and h['tools'] and h['chunks']>0
print(json.dumps(dict(health=h,messages=sys.argv[2])))
PY
done
trap - EXIT
