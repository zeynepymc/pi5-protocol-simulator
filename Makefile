.PHONY: help setup setup-gemini test test-slow tkn tkn-target tkn-multi tkn-offline tkn-real sim sim-target sim-offline

help:
	@echo "Kullanilabilir komutlar:"
	@echo "  make setup        - Bagimliliklari kur (dev)"
	@echo "  make setup-gemini - Bagimliliklari kur (dev + gercek Gemini)"
	@echo "  make test         - Hizli testleri calistir"
	@echo "  make test-slow    - Yavas fuzz testlerini calistir"
	@echo "  make tkn          - TKN-Link normal simulasyon (sahte Gemini)"
	@echo "  make tkn-target   - TKN-Link hedef tespiti simulasyonu"
	@echo "  make tkn-multi    - TKN-Link coklu hedef simulasyonu"
	@echo "  make tkn-offline  - TKN-Link cevrimdisi / yedek veri testi"
	@echo "  make tkn-real     - TKN-Link gercek Gemini (GEMINI_API_KEY + GEMINI_MODEL gerekli)"
	@echo "  make sim          - gemsim normal simulasyon (sahte Gemini)"
	@echo "  make sim-target   - gemsim hedef tespiti simulasyonu"
	@echo "  make sim-offline  - gemsim cevrimdisi / yedek veri testi"

setup:
	uv sync --extra dev

setup-gemini:
	uv sync --extra dev --extra gemini

test:
	uv run pytest -m "not slow" -q

test-slow:
	uv run pytest -m slow -q

tkn:
	uv run tkn --scenario normal --count 4

tkn-target:
	uv run tkn --scenario target --count 4

tkn-multi:
	uv run tkn --scenario multi_target --count 7

tkn-offline:
	uv run tkn --fail offline --count 4

tkn-real:
	uv run tkn --real --scenario target --count 4 --speed 20

sim:
	uv run pisim --scenario normal --count 12

sim-target:
	uv run pisim --scenario target --count 12

sim-offline:
	uv run pisim --fail offline --count 12
