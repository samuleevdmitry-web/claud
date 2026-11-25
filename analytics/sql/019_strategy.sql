-- Стратегия на год: цели года, каналы (цель, что делаем, как, свои поля), числовые цели по кварталам и KPI-блоки
-- на квартал и год (пункты с долей, результатом, сроком и отметкой о выполнении). Всё редактируется на странице
-- «Стратегия»; удалённое не стирается (deleted_at) — его можно вернуть.
CREATE TABLE IF NOT EXISTS strategy_items (
    item_id    bigserial   PRIMARY KEY,
    year       smallint    NOT NULL,
    kind       text        NOT NULL,  -- goal | channel | field | metric | kpi_block | kpi_item
    parent_id  bigint,                -- поле и цель канала → канал; пункт KPI → блок
    position   integer     NOT NULL DEFAULT 0,
    title      text        NOT NULL DEFAULT '',
    body       jsonb       NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz
);
CREATE INDEX IF NOT EXISTS strategy_items_year ON strategy_items (year, kind, position);

-- Год, для которого уже создана стартовая стратегия: если всё удалить, она не появится снова сама.
CREATE TABLE IF NOT EXISTS strategy_seeded (
    year      smallint    PRIMARY KEY,
    seeded_at timestamptz NOT NULL DEFAULT now()
);
