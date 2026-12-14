CREATE TABLE IF NOT EXISTS estimations (
    id varchar(36) PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    project_name varchar(250) NOT NULL,
    result_json text NOT NULL
);
