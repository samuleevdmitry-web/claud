-- Позиция из колонки «Возможная рассылка (проверить цвет)»: товар был в рассылке, цвет не сверен. Входит в расчёт
-- эффективности e-mail вместе с остальными; на странице E-mail видно, сколько пришлось на такие позиции.
ALTER TABLE mailing_items ADD COLUMN IF NOT EXISTS possible boolean NOT NULL DEFAULT false;
