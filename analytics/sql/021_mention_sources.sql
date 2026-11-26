-- Источники упоминаний (поиск Яндекса, Bing, Google Новости): работают ли и сколько нашли за последнюю проверку.
-- Ошибка источника — не ошибка проверки конкурента: сайт конкурента при этом проверен.
CREATE TABLE IF NOT EXISTS mention_sources (
    source     text        PRIMARY KEY,
    checked_at timestamptz NOT NULL DEFAULT now(),
    ok_at      timestamptz,             -- последний раз ответил
    found      integer     NOT NULL DEFAULT 0,  -- результатов за последнюю проверку (всего, не только новых)
    error      text                     -- последняя ошибка; NULL — ответил
);
