-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 18：每日還原演練的紀錄（`python -m src.cli backup drill`、`ops daemon --only drill`）。
--
-- 每次演練一列，寫在主資料庫（不是演練用的資料庫）：
-- - backup_file：演練用的每日備份檔路徑（找不到備份時是 NULL）；
-- - backup_encrypted：那份每日備份有沒有加密（演練找到備份時寫入，找不到備份時是 NULL）；
-- - status：ok（還原成功、一致性檢查全部通過、每張表的列數都與備份當下相同）或 failed；
-- - checks：演練資料庫的一致性檢查結果（只有代碼、是否通過與計數）；
-- - count_diff：列數不符的表 {表名: [備份當下, 還原後]}（還原後沒有那張表時為 null），相符時 {}；
-- - message：給維運人員看的說明，不含密碼、連線字串或任何資料內容。
-- `/api/ready` 的 `restore_drill` 與平台健康讀這張表（48 小時內沒有成功的演練為 warn）。
CREATE TABLE ops_drill_log (
    id BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NULL,
    backup_file TEXT NULL,
    backup_encrypted BOOLEAN NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
    checks JSONB NOT NULL DEFAULT '[]'::jsonb,
    count_diff JSONB NOT NULL DEFAULT '{}'::jsonb,
    message TEXT NULL
);
CREATE INDEX ops_drill_log_ok_idx ON ops_drill_log (finished_at DESC) WHERE status = 'ok';
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS ops_drill_log;
-- +goose StatementEnd
