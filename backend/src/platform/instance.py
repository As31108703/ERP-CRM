"""資料庫模式標記：一個資料庫只能屬於模擬或正式其中一種模式。

啟動時（lifespan）呼叫 `check_instance`：
- 沒有標記、也沒有任何工作區 → 寫入目前的 `APP__MODE`；
- 沒有標記、但已有工作區 → 這是加上標記前的模擬資料庫，寫入 `simulation`；
- 標記與 `APP__MODE` 不一致 → 拒絕啟動。

寫入使用 `INSERT … ON CONFLICT DO NOTHING` 再讀回比對，多個行程同時啟動時以先寫入者為準。
"""

from sqlalchemy import Engine, text

from src.config.settings import Settings

_READ = text("SELECT mode FROM app_instance WHERE id = 1")
_HAS_WORKSPACE = text("SELECT EXISTS (SELECT 1 FROM workspace)")
_WRITE = text("INSERT INTO app_instance (id, mode) VALUES (1, :mode) ON CONFLICT (id) DO NOTHING")


def check_instance(engine: Engine, settings: Settings) -> None:
    expected = settings.app.mode
    with engine.begin() as conn:
        marked = conn.execute(_READ).scalar()
        if marked is None:
            initial = "simulation" if conn.execute(_HAS_WORKSPACE).scalar() else expected
            conn.execute(_WRITE, {"mode": initial})
            marked = conn.execute(_READ).scalar_one()
    if marked != expected:
        raise RuntimeError(f"此資料庫屬於 {marked} 模式，與 APP__MODE={expected} 不符")
