-- Конкуренты: кого отслеживаем, их сайты (страницы, sitemap, изменения), упоминания в сети и спрос на бренд.
-- Ничего не удаляется: снятый с отслеживания конкурент или страница получают дату снятия.

CREATE TABLE IF NOT EXISTS competitors (
    competitor_id      bigserial   PRIMARY KEY,
    name               text        NOT NULL,
    site               text        NOT NULL DEFAULT '',  -- домен или адрес главной
    aliases            text        NOT NULL DEFAULT '',  -- другие названия (через запятую): упоминания и Вордстат
    note               text        NOT NULL DEFAULT '',
    added_at           timestamptz NOT NULL DEFAULT now(),
    removed_at         timestamptz,
    check_requested_at timestamptz,                      -- кнопка «Проверить сейчас»: сборщик проверит в течение 15 минут
    checked_at         timestamptz,
    last_error         text
);

-- Страницы сайта конкурента, которые сравниваются между проверками (главная добавляется сама).
CREATE TABLE IF NOT EXISTS competitor_pages (
    page_id       bigserial   PRIMARY KEY,
    competitor_id bigint      NOT NULL,
    url           text        NOT NULL,
    added_at      timestamptz NOT NULL DEFAULT now(),
    removed_at    timestamptz,
    UNIQUE (competitor_id, url)
);

-- Снимок страницы: заголовки, цены, текст по строкам (у прошлых снимков текст не хранится — только итоги).
CREATE TABLE IF NOT EXISTS competitor_snapshots (
    page_id     bigint      NOT NULL,
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    status      integer,
    title       text,
    description text,
    h1          text,
    words       integer,
    links       integer,
    prices      numeric[]   NOT NULL DEFAULT '{}',
    text_hash   text,
    lines       text[]      NOT NULL DEFAULT '{}',
    error       text,
    PRIMARY KEY (page_id, fetched_at)
);

-- Найденные изменения: заголовок, описание, H1, текст, цены, ответ сервера, страницы в sitemap.
CREATE TABLE IF NOT EXISTS competitor_changes (
    change_id     bigserial   PRIMARY KEY,
    competitor_id bigint      NOT NULL,
    page_id       bigint,
    detected_at   timestamptz NOT NULL DEFAULT now(),
    kind          text        NOT NULL,
    summary       text        NOT NULL,
    details       jsonb       NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS competitor_changes_time ON competitor_changes (competitor_id, detected_at DESC);

-- Страницы из sitemap.xml: когда появились и когда были в нём последний раз (пропали — last_seen в прошлом).
CREATE TABLE IF NOT EXISTS competitor_urls (
    competitor_id bigint NOT NULL,
    url           text   NOT NULL,
    first_seen    date   NOT NULL,
    last_seen     date   NOT NULL,
    PRIMARY KEY (competitor_id, url)
);

-- Упоминания в сети: что нашли поиск Яндекса, Google Новости и Bing; found_at — когда нашли впервые.
CREATE TABLE IF NOT EXISTS competitor_mentions (
    competitor_id bigint      NOT NULL,
    url           text        NOT NULL,
    source        text        NOT NULL,
    title         text        NOT NULL DEFAULT '',
    snippet       text        NOT NULL DEFAULT '',
    published_at  timestamptz,
    found_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (competitor_id, url)
);

-- Спрос на бренд конкурента по месяцам (Вордстат).
CREATE TABLE IF NOT EXISTS competitor_demand (
    competitor_id bigint      NOT NULL,
    phrase        text        NOT NULL,
    region_id     integer     NOT NULL,
    month         date        NOT NULL,
    count         integer     NOT NULL,
    loaded_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (competitor_id, phrase, region_id, month)
);
