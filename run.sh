#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export COMPOSE_FILE=compose.yaml:ollama.yaml
mkdir -p results
exec > >(tee -a results/run.log) 2>&1
docker info >/dev/null
make test
make env
docker compose up -d ollama
for i in {1..45}; do docker compose exec -T ollama ollama list >/dev/null 2>&1 && break; sleep 2; done
make model
make up
make seed
make seed
make health
make check
docker compose exec -T ollama ollama list > results/models.txt
docker info --format '{{.Architecture}} {{.NCPU}} CPUs {{.MemTotal}} bytes' > results/resources.txt
python3 -c 'from experiment import request; x=request("/chat","alice",dict(text="Какой у нас тариф?",session="smoke")); print(x["answer"],x["end"]); assert x["end"]["status"]=="done", x["trace"]'
for config in baseline candidate; do
    make eval CONFIG="$config"
done
python3 measure.py results/eval-*.jsonl | tee results/comparison.txt
for n in 1 4 8; do make load CONFIG=baseline CONCURRENCY="$n"; done
for config in candidate baseline; do
    make up CONFIG="$config"
    sleep 3
    make health
    python3 -c 'from experiment import request; x=request("/chat","alice",dict(text="О чём я спрашивала ранее?",session="smoke")); print(x["trace"]["config"],x["trace"]["llm"][0]["context"]["history"])'
done
echo 'Готово. Результаты записаны в results/'
