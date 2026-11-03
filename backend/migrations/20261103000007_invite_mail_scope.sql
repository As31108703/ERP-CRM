-- +goose Up
-- +goose StatementBegin
-- 邀請信的收件人額度改以（發起的公司或事務所, 收件 email）計算：
-- - invite_mail：每個（發起方, 收件 email）每小時的邀請信（鍵含發起方 id，舊的只以 email 為鍵
--   的計數列不再使用，清掉）；
-- - invite_mail_email：每個收件 email 全域每小時的邀請信
DELETE FROM login_attempt WHERE scope = 'invite_mail';
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail', 'invite_mail_email'
    )
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DELETE FROM login_attempt WHERE scope IN ('invite_mail', 'invite_mail_email');
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail'
    )
);
-- +goose StatementEnd
