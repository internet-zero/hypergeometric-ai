.PHONY: test benchmark live-eval artifacts paper lint paper-clean

test:
	poetry run pytest -v

benchmark:
	poetry run python -m hypergeometric.eval.benchmark

live-eval:
	poetry run python -m hypergeometric.eval.live_ollama

artifacts: benchmark
	poetry run python -m hypergeometric.eval.charts

paper:
	cd paper && tectonic main.tex

lint:
	poetry run ruff check hypergeometric tests

paper-clean:
	rm -f paper/*.aux paper/*.bbl paper/*.blg paper/*.log paper/*.out
