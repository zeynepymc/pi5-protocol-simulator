.PHONY: help setup setup-gemini test test-slow tkn tkn-target tkn-multi tkn-offline tkn-real sim sim-target sim-offline

help:
	@echo "Kullanilabilir komutlar (simulasyonlar Ctrl+C ile durdurulana kadar kesintisiz akar):"
	@echo "  make setup        - Bagimliliklari kur (dev)"
	@echo "  make setup-gemini - Bagimliliklari kur (dev + gercek Gemini)"
	@echo "  make test         - Hizli testleri calistir"
	@echo "  make test-slow    - Yavas fuzz testlerini calistir"
	@echo "  make tkn          - TKN-Link normal simulasyon (kesintisiz)"
	@echo "  make tkn-target   - TKN-Link hedef tespiti simulasyonu (kesintisiz)"
	@echo "  make tkn-multi    - TKN-Link coklu hedef simulasyonu (kesintisiz)"
	@echo "  make tkn-offline  - TKN-Link cevrimdisi / yedek veri testi (kesintisiz)"
	@echo "  make tkn-real     - TKN-Link gercek Gemini (GEMINI_API_KEY + GEMINI_MODEL gerekli, kesintisiz)"
	@echo "  make sim          - gemsim normal simulasyon (kesintisiz)"
	@echo "  make sim-target   - gemsim hedef tespiti simulasyonu (kesintisiz)"
	@echo "  make sim-offline  - gemsim cevrimdisi / yedek veri testi (kesintisiz)"

setup:
	uv sync --extra dev

setup-gemini:
	uv sync --extra dev --extra gemini

test:
	uv run pytest -m "not slow" -q

test-slow:
	uv run pytest -m slow -q

tkn:
	uv run tkn --scenario normal --forever

tkn-target:
	uv run tkn --scenario target --forever

tkn-multi:
	uv run tkn --scenario multi_target --forever

tkn-offline:
	uv run tkn --fail offline --forever

tkn-real:
	uv run tkn --real --scenario target --forever --speed 20

sim:
	uv run pisim --scenario normal --forever

sim-target:
	uv run pisim --scenario target --forever

sim-offline:
	uv run pisim --fail offline --forever
