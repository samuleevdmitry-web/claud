-- Выгрузки лидов Битрикс24 как есть (сайт, звонки): из них дашборд сам строит воронку месяца — сводит лиды
-- с заказами 1С по почте, телефону, компании Б24 и ИНН, — если готовой сводки «лиды → заказы 1С» за месяц нет.
-- Контакты — только отпечатками.
CREATE TABLE IF NOT EXISTS b24_leads (
    lead_id      bigint      PRIMARY KEY,
    created_at   timestamp   NOT NULL,
    month        date        NOT NULL,
    channel      text        NOT NULL,  -- form | call | other
    source       text,
    stage        text        NOT NULL,
    call_type    text,                  -- Входящий | Пропущенный входящий
    responsible  text,
    line         text,
    fail_reason  text,
    email_hashes text[]      NOT NULL DEFAULT '{}',
    phone_hashes text[]      NOT NULL DEFAULT '{}',
    company_key  text,
    inn_hash     text,
    source_file  text,
    loaded_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS b24_leads_month ON b24_leads (month, channel);

-- Строки воронки, посчитанные дашбордом по выгрузкам лидов (raw), — отдельно от строк готовых сводок (summary):
-- сводка за месяц заменяет посчитанное.
ALTER TABLE crm_form_leads ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'summary';
ALTER TABLE crm_call_leads ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'summary';
ALTER TABLE crm_call_orders ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'summary';

-- Отгрузки 1С: «Сумма отгрузки» заказа за период выгрузки (месяц) — заказы этого месяца и прошлых.
CREATE TABLE IF NOT EXISTS order_shipments (
    order_no      text           NOT NULL,
    month         date           NOT NULL,
    amount        numeric(14, 2) NOT NULL,
    fully_shipped boolean,
    source        text,
    PRIMARY KEY (order_no, month)
);
