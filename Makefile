CONFIG ?= baseline
CONCURRENCY ?= 4
export CONFIG
.PHONY: env up health seed test eval dev load down clean chat check
env:
	@test -f .env || (umask 077; python3 -c "import secrets,json;print('DB_PASS='+secrets.token_hex(20));print('TOKENS='+json.dumps({u:secrets.token_hex(24) for u in ['alice','anton','boris','olga']}))" > .env)
up: env
	docker compose up --build -d --wait
health:
	curl -fsS http://localhost:8000/health
	curl -fsS http://localhost:8085/ -o /dev/null
seed:
	docker compose exec -T app python store.py
test:
	python3 tools/validate_data.py
	python3 -m unittest -v
check: test
	docker compose exec -T -e SOCKET_TEST=1 app python -m unittest -v
eval dev:
	python3 experiment.py $@ $(CONFIG)
load:
	python3 experiment.py load $(CONFIG) $(CONCURRENCY)
chat:
	python3 demo.py
down:
	docker compose down
clean:
	docker compose down -v
model: env
	docker compose -f compose.yaml -f ollama.yaml up -d ollama
	docker compose -f compose.yaml -f ollama.yaml exec -T ollama ollama pull qwen2.5:3b

.PHONY: verify-results rollback
verify-results:
	python3 tools/verify_results.py
	python3 measure.py results/review/baseline.jsonl results/review/candidate.jsonl
rollback:
	bash tools/rollback.sh > results/rollback.txt && cat results/rollback.txt
