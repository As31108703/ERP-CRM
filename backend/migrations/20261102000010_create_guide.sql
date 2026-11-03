-- +goose Up
-- +goose StatementBegin
-- 新手引導：每個工作區至多一列。沒有這一列的工作區（功能上線前就存在）一律視為完整模式。
-- mode 為 guided（引導中）或 full（完整模式）；flow 是第二段選定的流程，未選時為 NULL。
-- started_version 是引導開始（或重新開啟）時的工作區版本，判定只看版本大於它的 history。
-- 寫入走偏好端點，不增加工作區版本；不進備份，隨工作區串聯刪除
CREATE TABLE guide_state (
    workspace_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('guided', 'full')),
    flow TEXT,
    started_version INT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS guide_state;
-- +goose StatementEnd
