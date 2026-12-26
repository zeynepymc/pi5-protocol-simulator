.PHONY: help setup setup-gemini test test-slow tkn tkn-target tkn-multi tkn-offline tkn-real sim sim-target sim-offline sim-real lora-tx lora-tx-real lora-rx

UART_DEV ?= /dev/ttyAMA0
RX_DEV   ?= /dev/ttyUSB0
BAUD     ?= 9600

help:
	@echo "Kullanilabilir komutlar (simulasyonlar Ctrl+C ile durdurulana kadar kesintisiz akar):"
	@echo "  make setup        - Bagimliliklari kur (dev)"
	@echo "  make setup-gemini - Bagimliliklari kur (dev + gercek Gemini)"
	@echo "  make test         - Hizli testleri calistir"
	@echo "  make test-slow    - Yavas fuzz testlerini calistir"
	@echo "  make tkn          - TKN-Link normal simulasyon (socat, kesintisiz)"
	@echo "  make tkn-target   - TKN-Link hedef tespiti simulasyonu (socat, kesintisiz)"
	@echo "  make tkn-multi    - TKN-Link coklu hedef simulasyonu (socat, kesintisiz)"
	@echo "  make tkn-offline  - TKN-Link cevrimdisi / yedek veri testi (socat)"
	@echo "  make tkn-real     - TKN-Link gercek Gemini (.env ile, socat)"
	@echo "  make lora-tx      - Gercek LoRa verici (UART_DEV=$(UART_DEV) BAUD=$(BAUD), sahte Gemini)"
	@echo "  make lora-tx-real - Gercek LoRa verici (UART_DEV=$(UART_DEV) BAUD=$(BAUD), gercek Gemini .env)"
	@echo "  make lora-rx      - Gercek LoRa YKI alici (RX_DEV=$(RX_DEV) BAUD=$(BAUD))"
	@echo "  make sim          - gemsim normal simulasyon (socat, kesintisiz)"
	@echo "  make sim-target   - gemsim hedef tespiti simulasyonu (socat)"
	@echo "  make sim-offline  - gemsim cevrimdisi / yedek veri testi (socat)"
	@echo "  make sim-real     - gemsim gercek Gemini (.env ile, socat)"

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
	@bash -c 'set -a; [ -f .env ] && source .env; set +a; exec uv run tkn --real --scenario target --forever --speed 20'

lora-tx:
	uv run tkn --role tx --uart-dev $(UART_DEV) --baud $(BAUD) --scenario target --forever --speed 1

lora-tx-real:
	@bash -c 'set -a; [ -f .env ] && source .env; set +a; exec uv run tkn --role tx --real --uart-dev $(UART_DEV) --baud $(BAUD) --scenario target --forever --speed 1'

lora-rx:
	uv run tkn --role rx --rx-dev $(RX_DEV) --baud $(BAUD) --forever

sim:
	uv run pisim --scenario normal --forever

sim-target:
	uv run pisim --scenario target --forever

sim-offline:
	uv run pisim --fail offline --forever

sim-real:
	@bash -c 'set -a; [ -f .env ] && source .env; set +a; exec uv run pisim --real --scenario target --forever --speed 1'
