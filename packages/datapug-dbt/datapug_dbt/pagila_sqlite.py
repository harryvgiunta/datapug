"""Isolated dbt-sqlite runtime and expected public input snapshot identity."""

PAGILA_SQLITE_SIZE = 5_771_264
PAGILA_SQLITE_SHA256 = "aa1d16617a4313b50d28ee0eaa1b00e94b3dd8181195ace6d86da2e101d13e60"
SQLITE_UV_RUNTIME = "uv:dbt-sqlite"
SQLITE_UV_ARGS = ("--no-config", "tool", "run", "--python", "3.12", "--from", "dbt-core==1.10.15",
                  "--with", "dbt-sqlite==1.10.0", "dbt")
