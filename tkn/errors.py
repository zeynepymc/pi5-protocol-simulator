class GeminiUnavailable(Exception):
    """API'ye ulasilamadi: zaman asimi, 429, internet yok vb."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind
