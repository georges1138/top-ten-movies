from datetime import date
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.config import Settings
from app.db import get_session
from app.main import create_app
from app.models import Movie, User
from app.tmdb.client import TMDBClient
from app.tmdb.dependencies import get_tmdb_client
from app.tmdb.models import MovieDetails, SearchResult
from tests.test_admin_login import (
    extract_csrf_token,
    make_admin_session_cookie,
)

pytest_plugins = ("tests.test_admin_login",)


@pytest.mark.asyncio
async def test_new_movie_page_redirects_anonymous_visitor():
    """Anonymous visitors must be redirected to the login page."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app = create_app(settings)

    async def override_get_session():
        yield None

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            response = await client.get("/movies/new")

        assert response.status_code == 303
        assert response.headers["location"] == "/login"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_new_movie_page_accepts_authenticated_admin(
    admin_test_app,
    db_session,
):
    """An authenticated administrator can view the movie search form."""
    user = User(
        username="movie_search_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)

    movies_before = await db_session.scalar(select(func.count()).select_from(Movie))

    transport = ASGITransport(app=admin_test_app)
    async with AsyncClient(
        transport=transport,
        base_url="https://testserver",
    ) as client:
        client.cookies.set("top_ten_movies_session", signed_cookie)
        response = await client.get(
            "/movies/new",
            follow_redirects=False,
        )

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "<h1>Search Movies</h1>" in response.text
    assert 'action="/movies/search"' in response.text

    movies_after = await db_session.scalar(select(func.count()).select_from(Movie))

    assert movies_after == movies_before


@pytest.mark.asyncio
async def test_movie_search_returns_tmdb_results(
    admin_test_app,
    db_session,
):
    """Authenticated administrators can search for movies."""
    user = User(
        username="tmdb_search_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

    fake_tmdb = AsyncMock()
    fake_tmdb.search_movies.return_value = [
        SearchResult(
            id=603,
            title="The Matrix",
            original_title="The Matrix",
        )
    ]

    admin_test_app.dependency_overrides[get_tmdb_client] = lambda: fake_tmdb

    try:
        transport = ASGITransport(app=admin_test_app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
        ) as client:
            client.cookies.set("top_ten_movies_session", signed_cookie)

            response = await client.get(
                "/movies/search",
                params={"q": "The Matrix"},
                follow_redirects=False,
            )

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "<h1>Movie Search Results</h1>" in response.text
        assert "Search query: The Matrix" in response.text
        assert "The Matrix" in response.text
        assert "TMDB ID: 603" in response.text
        assert 'action="/movies"' in response.text
        assert 'name="tmdb_id"' in response.text
        assert 'name="csrf_token"' in response.text

        fake_tmdb.search_movies.assert_awaited_once_with("The Matrix")

    finally:
        admin_test_app.dependency_overrides.pop(get_tmdb_client, None)


@pytest.mark.asyncio
async def test_create_movie_saves_selected_tmdb_movie(
    admin_test_app,
    db_session,
):
    """An authenticated administrator can save a selected TMDB movie."""
    user = User(
        username="movie_create_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)

    fake_tmdb = AsyncMock()
    fake_tmdb.get_movie.return_value = MovieDetails(
        id=603,
        title="The Matrix",
        original_title="Matrix (Original Language)",
        overview="A computer hacker discovers the truth about reality.",
        release_date=date(1999, 3, 31),
        poster_path="/matrix-poster.jpg",
    )
    admin_test_app.dependency_overrides[get_tmdb_client] = lambda: fake_tmdb
    try:
        transport = ASGITransport(app=admin_test_app)

        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            client.cookies.set(
                "top_ten_movies_session",
                signed_cookie,
            )
            csrf_response = await client.get("/login")
            assert csrf_response.status_code == 200

            csrf_token = extract_csrf_token(csrf_response.text)

            response = await client.post(
                "/movies",
                data={
                    "tmdb_id": "603",
                    "csrf_token": csrf_token,
                },
                follow_redirects=False,
            )
            assert response.status_code == 303
            saved_movie = await db_session.scalar(
                select(Movie).where(Movie.tmdb_id == 603)
            )

            assert saved_movie is not None
            assert response.headers["location"] == f"/movies/{saved_movie.id}/edit"
            assert saved_movie.title == "The Matrix"
            assert saved_movie.original_title == "Matrix (Original Language)"
            assert saved_movie.year == 1999
            assert (
                saved_movie.overview
                == "A computer hacker discovers the truth about reality."
            )
            assert saved_movie.poster_path == "/matrix-poster.jpg"
            assert saved_movie.rating is None
            fake_tmdb.get_movie.assert_awaited_once_with(603)
    finally:
        admin_test_app.dependency_overrides.pop(get_tmdb_client, None)


@pytest.mark.asyncio
async def test_create_movie_returns_404_for_unknown_tmdb_id(
    admin_test_app,
    db_session,
):
    """An unknown TMDB movie ID returns 404 without creating a movie."""

    user = User(
        username="movie_not_found_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)

    def fake_tmdb(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"status_message": "Not Found"},
        )

    fake_tmdb_client = TMDBClient(
        token="secret-test-token",
        transport=httpx.MockTransport(fake_tmdb),
    )

    admin_test_app.dependency_overrides[get_tmdb_client] = lambda: fake_tmdb_client

    try:
        transport = ASGITransport(app=admin_test_app)

        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            client.cookies.set(
                "top_ten_movies_session",
                signed_cookie,
            )

            csrf_response = await client.get("/login")
            assert csrf_response.status_code == 200

            csrf_token = extract_csrf_token(csrf_response.text)

            response = await client.post(
                "/movies",
                data={
                    "tmdb_id": "999999999",
                    "csrf_token": csrf_token,
                },
                follow_redirects=False,
            )

            assert response.status_code == 404
            assert response.json() == {"detail": "Movie not found on TMDB"}

            saved_movie = await db_session.scalar(
                select(Movie).where(Movie.tmdb_id == 999999999)
            )
            assert saved_movie is None

    finally:
        admin_test_app.dependency_overrides.pop(get_tmdb_client, None)
        await fake_tmdb_client.aclose()


@pytest.mark.asyncio
async def test_create_movie_rejects_duplicate_tmdb_id(
    admin_test_app,
    db_session,
):
    """Adding the same TMDB movie twice must return HTTP 409."""
    user = User(
        username="duplicate_movie_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)
    existing_movie = Movie(
        tmdb_id=603,
        title="The Matrix",
        original_title="The Matrix",
    )
    db_session.add(existing_movie)
    await db_session.flush()

    assert existing_movie.id is not None
    fake_tmdb = AsyncMock()
    fake_tmdb.get_movie.return_value = MovieDetails(
        id=603,
        title="The Matrix",
        original_title="The Matrix",
        overview="A computer hacker discovers the truth about reality.",
        release_date=date(1999, 3, 31),
        poster_path="/matrix-poster.jpg",
    )
    admin_test_app.dependency_overrides[get_tmdb_client] = lambda: fake_tmdb

    try:
        transport = ASGITransport(app=admin_test_app)

        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            client.cookies.set(
                "top_ten_movies_session",
                signed_cookie,
            )
            csrf_response = await client.get("/login")
            assert csrf_response.status_code == 200

            csrf_token = extract_csrf_token(csrf_response.text)
            response = await client.post(
                "/movies",
                data={
                    "tmdb_id": "603",
                    "csrf_token": csrf_token,
                },
                follow_redirects=False,
            )
            assert response.status_code == 409
            assert response.json() == {"detail": "Movie already exists"}
            movies = (
                await db_session.scalars(select(Movie).where(Movie.tmdb_id == 603))
            ).all()

            assert len(movies) == 1
            assert movies[0].id == existing_movie.id
            fake_tmdb.get_movie.assert_awaited_once_with(603)
    finally:
        admin_test_app.dependency_overrides.pop(get_tmdb_client, None)


@pytest.mark.asyncio
async def test_create_movie_rejects_anonymous_request_without_csrf():
    """Anonymous visitors cannot create movies."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        env_file=None,
    )
    app = create_app(settings)

    async def override_get_session():
        yield None

    app.dependency_overrides[get_session] = override_get_session
    try:
        transport = ASGITransport(app=app)

        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            response = await client.post(
                "/movies",
                data={
                    "tmdb_id": "603",
                },
                follow_redirects=False,
            )
            assert response.status_code == 403
            assert response.json() == {"detail": "Invalid CSRF token"}
            assert "location" not in response.headers
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_create_movie_redirects_anonymous_user_with_valid_csrf():
    """Anonymous users with valid CSRF must be redirected to login."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        env_file=None,
    )
    app = create_app(settings)

    async def override_get_session():
        yield None

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)

        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            csrf_response = await client.get("/login")
            assert csrf_response.status_code == 200

            csrf_token = extract_csrf_token(csrf_response.text)
            response = await client.post(
                "/movies",
                data={
                    "tmdb_id": "603",
                    "csrf_token": csrf_token,
                },
                follow_redirects=False,
            )
            assert response.status_code == 303
            assert response.headers["location"] == "/login"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_movie_search_uses_mocktransport(
    admin_test_app,
    db_session,
):
    """Movie search uses a fake TMDB HTTP transport without network calls."""

    def mock_tmdb_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/3/search/movie"
        assert request.url.params["query"] == "The Matrix"
        assert request.url.params["language"] == "en-US"

        return httpx.Response(
            status_code=200,
            json={
                "page": 1,
                "results": [
                    {
                        "id": 603,
                        "title": "The Matrix",
                        "original_title": "The Matrix",
                    }
                ],
                "total_pages": 1,
                "total_results": 1,
            },
        )

    tmdb_transport = httpx.MockTransport(mock_tmdb_handler)
    tmdb_client = TMDBClient(
        token="fake-test-token",
        transport=tmdb_transport,
    )
    admin_test_app.dependency_overrides[get_tmdb_client] = lambda: tmdb_client
    try:
        user = User(
            username="mocktransport_search_admin",
            password_hash="unused-test-hash",
        )
        db_session.add(user)
        await db_session.flush()

        assert user.id is not None
        signed_cookie = make_admin_session_cookie(user.id)

        movies_before = await db_session.scalar(select(func.count()).select_from(Movie))

        transport = ASGITransport(app=admin_test_app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            client.cookies.set(
                "top_ten_movies_session",
                signed_cookie,
            )
            response = await client.get(
                "/movies/search",
                params={"q": "The Matrix"},
                follow_redirects=False,
            )

            assert response.status_code == 200
            assert "The Matrix" in response.text
            assert "TMDB ID: 603" in response.text
            assert 'action="/movies"' in response.text
            assert 'name="tmdb_id"' in response.text
            assert 'name="csrf_token"' in response.text
            movies_after = await db_session.scalar(
                select(func.count()).select_from(Movie)
            )
            assert movies_after == movies_before
    finally:
        admin_test_app.dependency_overrides.pop(get_tmdb_client, None)
        await tmdb_client.aclose()
