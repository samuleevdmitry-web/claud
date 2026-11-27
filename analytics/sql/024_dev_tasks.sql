-- Разработка: задачи доски WEEEK (проект «Разработка», доска «Олдос»), колонки по дням и запросы «Обновить сейчас».
-- Даты закрытия в API WEEEK нет — она и время на этапах считаются по ежедневным снимкам (dev_moves).
CREATE TABLE IF NOT EXISTS dev_tasks (
    task_id      bigint      PRIMARY KEY,
    title        text        NOT NULL,
    column_id    bigint,
    column_name  text,
    stage        text        NOT NULL,  -- backlog | bugs | in_progress | testing | done | other
    is_bug       boolean     NOT NULL DEFAULT false,  -- был в колонке «Баги»
    is_completed boolean     NOT NULL DEFAULT false,
    is_deleted   boolean     NOT NULL DEFAULT false,
    created_at   timestamptz,
    updated_at   timestamptz,
    due_date     date,
    priority     smallint,
    done_on      date,                  -- когда задача стала «Сделано» (до начала сбора — по дате изменения)
    done_exact   boolean     NOT NULL DEFAULT true,  -- false — дата закрытия примерная
    first_seen   date        NOT NULL,
    last_seen    date        NOT NULL   -- пропала с доски (перенесли) — last_seen в прошлом
);

-- В какой колонке задача была и с какого по какой день (по ежедневным снимкам).
CREATE TABLE IF NOT EXISTS dev_moves (
    task_id     bigint  NOT NULL,
    column_id   bigint,
    column_name text,
    stage       text    NOT NULL,
    entered_on  date    NOT NULL,
    left_on     date,
    exact       boolean NOT NULL DEFAULT true,  -- false — вход в колонку до начала сбора, дата примерная
    PRIMARY KEY (task_id, entered_on, stage)
);

CREATE TABLE IF NOT EXISTS dev_requests (
    request_id bigserial   PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    done_at    timestamptz,
    result     text,
    error      text
);

-- Дополнения к уже созданной стратегии (например, цели по задачам WEEEK в канал «Сайт и B2B-портал»): каждое
-- добавляется один раз — если владелец его удалит, оно не появится снова.
CREATE TABLE IF NOT EXISTS strategy_addons (
    year     smallint    NOT NULL,
    addon    text        NOT NULL,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (year, addon)
);
