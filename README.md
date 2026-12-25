# Top Ten Movies

A personal top-ten movie application built with FastAPI, PostgreSQL,
SQLAlchemy, and The Movie Database (TMDB) API.

## Application configuration

The application requires:

- `SECRET_KEY`: An application secret containing at least 32 characters.
- `TMDB_READ_TOKEN`: A nonempty TMDB v4 API Read Access Token.

Create a local `.env` file using `.env.example` as a starting point.
Keep actual credentials out of Git.

### Local PostgreSQL setup

The FastAPI application uses PostgreSQL 18 with asynchronous SQLAlchemy. Docker Compose provides a local database server.

**Requirements:** Docker Desktop (with Docker Compose), Python 3.13, and `uv`.

1. Copy `.env.example` to `.env` and configure `SECRET_KEY`, `TMDB_READ_TOKEN`, `POSTGRES_PASSWORD`, and `DATABASE_URL`.

   Use a PostgreSQL connection URL in this format:

   `postgresql+psycopg://movie_user:<your-password>@localhost:5432/movies`

   The password in `DATABASE_URL` must match `POSTGRES_PASSWORD`. Keep `.env` out of Git.

2. Start PostgreSQL from the repository root:

   ```powershell
   docker compose up -d db
   ```

   On a fresh PostgreSQL volume, `docker/postgres/init-test-db.sql` creates the separate `movies_test` database.

3. Apply the Alembic migrations to the development database:

   ```powershell
   uv run alembic upgrade head
   ```

4. To run database tests, change `DATABASE_URL` in your local `.env` to point to `movies_test` instead of `movies`, then run:

   ```powershell
   uv run alembic upgrade head
   uv run pytest -q
   ```

   Database integration tests require the database name to be exactly `movies_test`. The test guard rejects other database names to protect development data.

5. Optionally check that the SQLAlchemy models match the database schema:

   ```powershell
   uv run alembic check
   ```

**Existing Docker volume:** Initialization scripts only execute when PostgreSQL initializes a new, empty data directory. If you already have a PostgreSQL volume without `movies_test`, create that database manually using:

```powershell
docker compose exec -T db psql -U movie_user -d movies -c "CREATE DATABASE movies_test OWNER movie_user;"
```

Run this manual creation command only if `movies_test` does not already exist. Do not delete your Docker volume to rerun initialization.

Install the locked dependencies:

```powershell
uv sync --locked
```

Start FastAPI:

```powershell
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --loop asyncio:SelectorEventLoop
```

Check the health endpoint:

`http://127.0.0.1:8000/healthz`

Expected response:

```json
{"status": "ok"}
```

The application provides a public ranked movie list and administrator
routes to search TMDB, add movies, edit ratings and reviews, and delete
movies. It uses asynchronous SQLAlchemy and Alembic migrations.

Run the automated checks:

```powershell
uv run pytest
uv run ruff check app/ tests/
uv run ruff format --check app/ tests/
```

## Dependency audit

| Measure | Before legacy removal | After legacy removal |
| --- | --- | --- |
| Installed distributions | Not recorded | 46 |
| Known vulnerabilities | Not measured using this method | None found |

The after count includes development dependencies in the local project
environment. The audit checked the exported installed-package list with
`pip-audit --disable-pip --no-deps` on December 24, 2026.
