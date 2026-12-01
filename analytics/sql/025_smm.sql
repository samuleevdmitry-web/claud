-- SMM: аккаунты в соцсетях (Telegram, MAX, ВКонтакте, YouTube, Дзен), подписчики по дням, публикации.
-- Подписчики сети отдают только «сейчас» — история копится ежедневными снимками; ВКонтакте (stats.get) и выгрузки
-- Дзена дают дни задним числом.
CREATE TABLE IF NOT EXISTS smm_accounts (
    network    text        NOT NULL,  -- telegram | max | vk | youtube | dzen
    account_id text        NOT NULL,
    title      text        NOT NULL DEFAULT '',
    url        text        NOT NULL DEFAULT '',
    followers  integer,
    extra      jsonb       NOT NULL DEFAULT '{}',
    checked_at timestamptz,            -- последняя удачная проверка
    error      text,                   -- ошибка последней проверки; NULL — всё хорошо
    error_at   timestamptz,
    PRIMARY KEY (network, account_id)
);

CREATE TABLE IF NOT EXISTS smm_daily (
    network      text    NOT NULL,
    account_id   text    NOT NULL,
    day          date    NOT NULL,
    followers    integer,
    reach        integer,
    visitors     integer,
    views        integer,
    subscribed   integer,
    unsubscribed integer,
    PRIMARY KEY (network, account_id, day)
);

CREATE TABLE IF NOT EXISTS smm_posts (
    network      text        NOT NULL,
    account_id   text        NOT NULL,
    post_id      text        NOT NULL,
    published_at timestamptz NOT NULL,
    title        text        NOT NULL DEFAULT '',
    url          text        NOT NULL DEFAULT '',
    kind         text        NOT NULL DEFAULT 'post',
    views        integer,
    likes        integer,
    comments     integer,
    reposts      integer,
    extra        jsonb       NOT NULL DEFAULT '{}',
    first_seen   date        NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (network, account_id, post_id)
);
CREATE INDEX IF NOT EXISTS smm_posts_published ON smm_posts (published_at);

-- «Обновить сейчас» на странице SMM: сборщик выполняет в течение 15 минут.
CREATE TABLE IF NOT EXISTS smm_requests (
    request_id bigserial   PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    done_at    timestamptz,
    result     text,
    error      text
);
