-- +goose Up
-- +goose StatementBegin
-- 子專案 6 使用者決定（a）：平台賣場編號改成「每家公司各自唯一」，不再全系統唯一。
--
-- 原本 `(kind, external_shop_id)` 全域唯一：雲端版可以被人搶先登記，賣家換了法人後新公司也登記
-- 不了。改成只保留 `(company_id, kind, external_shop_id)`（000004 已建立，含已封存的帳號：同一家
-- 公司封存後仍不能用同一個編號再建一個帳號，這個語意不變）。
--
-- 所有以賣場編號找通路帳號的地方都已先限定公司（報表匯入的 detect.resolve_account、推播以路由碼
-- 驗出的公司加上 channel_account_id），沒有任何程式以賣場編號反查公司。
DROP INDEX IF EXISTS sal_channel_account_shop_key;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 注意：Up 之後如果已有兩家公司登記同一個平台賣場編號，重建全域唯一索引會失敗
-- （unique violation），Down 會整個中止、不改任何東西。要退回時請先處理重複的帳號
-- （例如封存並改掉其中一家的編號），再執行 Down。
CREATE UNIQUE INDEX sal_channel_account_shop_key
    ON sal_channel_account (kind, external_shop_id) WHERE external_shop_id IS NOT NULL;
-- +goose StatementEnd
