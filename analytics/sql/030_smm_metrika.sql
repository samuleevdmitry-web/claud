-- Дзен по счётчику Метрики, привязанному к каналу (Дзен Студия → Настройки → Веб-аналитика): визиты, посетители и
-- просмотры по месяцам и публикации месяца (адрес, заголовок, просмотры, посетители).
CREATE TABLE IF NOT EXISTS smm_monthly (
    network      text    NOT NULL,
    account_id   text    NOT NULL,
    month        date    NOT NULL,
    visits       integer,
    users        integer,
    pageviews    integer,
    avg_duration numeric(10, 1),  -- секунд на визит
    PRIMARY KEY (network, account_id, month)
);

CREATE TABLE IF NOT EXISTS smm_pages (
    network    text    NOT NULL,
    account_id text    NOT NULL,
    month      date    NOT NULL,
    url        text    NOT NULL,
    title      text    NOT NULL DEFAULT '',
    pageviews  integer NOT NULL DEFAULT 0,
    users      integer NOT NULL DEFAULT 0,
    PRIMARY KEY (network, account_id, month, url)
);
