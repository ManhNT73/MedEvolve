class ExtractionError(Exception):
    """A machine-readable failure; details must never contain credentials."""

    def __init__(self, code: str, *, details: dict | None = None):
        self.code = code
        self.details = details or {}
        super().__init__(code)
