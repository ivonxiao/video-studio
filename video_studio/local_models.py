from .llm_usage import Ledger
from .model_profiles import ModelProfiles


class LocalModels(ModelProfiles):
    """Model settings for the standalone workbench, sharing its local encryption key."""
    def __init__(self, store, cipher):
        super().__init__(store, cipher, Ledger(store))
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.ledger.init(conn)
            legacy = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_model'").fetchone():
                row = conn.execute("SELECT * FROM studio_model WHERE id=1").fetchone()
                legacy = dict(row) if row else None
            self.initialize(conn, legacy)
