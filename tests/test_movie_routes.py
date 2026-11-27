from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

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


@pytest.mark.asyncio
async def test_edit_movie_page_shows_existing_movie(
    admin_test_app,
    db_session,
):
    """An administrator can open the pre-filled movie edit form."""
    user = User(
        username="movie_edit_page_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=603,
        title="The Matrix",
        original_title="The Matrix",
        rating=Decimal("9.5"),
        review="A groundbreaking science fiction film.",
    )

    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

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

        response = await client.get(f"/movies/{movie.id}/edit")

    assert response.status_code == 200
    assert "Edit The Matrix" in response.text
    assert 'name="rating"' in response.text
    assert 'name="review"' in response.text
    assert 'name="csrf_token"' in response.text
    assert 'value="9.5"' in response.text
    assert "A groundbreaking science fiction film." in response.text


@pytest.mark.asyncio
async def test_edit_movie_saves_rating_and_review(
    admin_test_app,
    db_session,
):
    """An administrator can save a valid movie rating and review."""
    user = User(
        username="movie_update_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=604,
        title="The Matrix Reloaded",
        original_title="The Matrix Reloaded",
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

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

        csrf_response = await client.get(f"/movies/{movie.id}/edit")
        assert csrf_response.status_code == 200

        csrf_token = extract_csrf_token(csrf_response.text)

        response = await client.post(
            f"/movies/{movie.id}/edit",
            data={
                "rating": "8.7",
                "review": "An exciting science fiction sequel.",
                "csrf_token": csrf_token,
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/"
        connection = await db_session.connection()

        async with AsyncSession(
            bind=connection,
            expire_on_commit=False,
        ) as fresh_session:
            saved_movie = await fresh_session.get(Movie, movie.id)

            assert saved_movie is not None
            assert saved_movie.rating == Decimal("8.7")
            assert saved_movie.review == "An exciting science fiction sequel."


@pytest.mark.asyncio
async def test_edit_movie_rejects_rating_with_two_decimal_places(
    admin_test_app,
    db_session,
):
    """A rating with two decimal places must be rejected, not rounded."""
    user = User(
        username="movie_invalid_rating_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=605,
        title="The Matrix Revolutions",
        original_title="The Matrix Revolutions",
        rating=Decimal("7.5"),
        review="Original review.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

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

        csrf_response = await client.get(f"/movies/{movie.id}/edit")
        assert csrf_response.status_code == 200

        csrf_token = extract_csrf_token(csrf_response.text)

        response = await client.post(
            f"/movies/{movie.id}/edit",
            data={
                "rating": "9.25",
                "review": "This should not be saved.",
                "csrf_token": csrf_token,
            },
            follow_redirects=False,
        )

        assert response.status_code == 422
        assert "Rating must have at most one decimal place" in response.text

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie.id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("7.5")
        assert saved_movie.review == "Original review."


@pytest.mark.asyncio
async def test_edit_movie_rejects_missing_csrf(
    admin_test_app,
    db_session,
):
    """An authenticated administrator cannot edit without CSRF."""
    user = User(
        username="movie_edit_csrf_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=606,
        title="The Matrix Resurrections",
        original_title="The Matrix Resurrections",
        rating=Decimal("6.5"),
        review="Original review.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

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

        response = await client.post(
            f"/movies/{movie.id}/edit",
            data={
                "rating": "9.0",
                "review": "This must not be saved.",
            },
            follow_redirects=False,
        )

        assert response.status_code == 403
        assert response.json()["detail"] == "Invalid CSRF token"

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie.id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("6.5")
        assert saved_movie.review == "Original review."


@pytest.mark.asyncio
async def test_edit_movie_redirects_anonymous_user_with_valid_csrf(
    admin_test_app,
    db_session,
):
    """An anonymous visitor cannot edit a movie, even with valid CSRF."""
    movie = Movie(
        tmdb_id=607,
        title="Anonymous Edit Test",
        original_title="Anonymous Edit Test",
        rating=Decimal("7.0"),
        review="Original review.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert movie.id is not None

    transport = ASGITransport(app=admin_test_app)
    async with AsyncClient(
        transport=transport,
        base_url="https://testserver",
        follow_redirects=False,
    ) as client:
        csrf_response = await client.get("/login")
        assert csrf_response.status_code == 200

        csrf_token = extract_csrf_token(csrf_response.text)

        response = await client.post(
            f"/movies/{movie.id}/edit",
            data={
                "rating": "9.0",
                "review": "Unauthorized change.",
                "csrf_token": csrf_token,
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie.id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("7.0")
        assert saved_movie.review == "Original review."


@pytest.mark.asyncio
async def test_edit_movie_page_returns_404_for_unknown_id(
    admin_test_app,
    db_session,
):
    """An authenticated admin receives 404 for a nonexistent movie."""
    user = User(
        username="movie_missing_id_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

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

        response = await client.get("/movies/999999999/edit")

        assert response.status_code == 404
        assert response.json()["detail"] == "Movie not found"


@pytest.mark.asyncio
async def test_edit_movie_page_rejects_nonnumeric_id(
    admin_test_app,
    db_session,
):
    """An authenticated admin receives 422 for a nonnumeric movie ID."""
    user = User(
        username="movie_nonnumeric_id_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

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

        response = await client.get("/movies/not-a-number/edit")

        assert response.status_code == 422


@pytest.mark.asyncio
async def test_edit_movie_post_returns_404_for_unknown_id(
    admin_test_app,
    db_session,
):
    """An administrator cannot update a nonexistent movie."""
    user = User(
        username="movie_missing_post_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)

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
            "/movies/999999999/edit",
            data={
                "rating": "8.5",
                "review": "This movie does not exist.",
                "csrf_token": csrf_token,
            },
            follow_redirects=False,
        )

        assert response.status_code == 404
        assert response.json()["detail"] == "Movie not found"


@pytest.mark.asyncio
async def test_delete_movie_removes_movie_and_redirects(
    admin_test_app,
    db_session,
):
    """An authenticated administrator can delete an existing movie."""
    user = User(
        username="movie_delete_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=608,
        title="Movie To Delete",
        original_title="Movie To Delete",
        rating=Decimal("8.0"),
        review="This movie will be deleted.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    movie_id = movie.id
    signed_cookie = make_admin_session_cookie(user.id)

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
            f"/movies/{movie_id}/delete",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/"

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        deleted_movie = await fresh_session.get(Movie, movie_id)

        assert deleted_movie is None


@pytest.mark.asyncio
async def test_delete_movie_rejects_missing_csrf(
    admin_test_app,
    db_session,
):
    """An authenticated administrator cannot delete without CSRF."""
    user = User(
        username="movie_delete_csrf_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=609,
        title="Protected Movie",
        original_title="Protected Movie",
        rating=Decimal("8.0"),
        review="This movie must remain.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    movie_id = movie.id
    signed_cookie = make_admin_session_cookie(user.id)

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

        response = await client.post(
            f"/movies/{movie_id}/delete",
            follow_redirects=False,
        )

        assert response.status_code == 403
        assert response.json()["detail"] == "Invalid CSRF token"

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie_id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("8.0")
        assert saved_movie.review == "This movie must remain."


@pytest.mark.asyncio
async def test_delete_movie_redirects_anonymous_user_with_valid_csrf(
    admin_test_app,
    db_session,
):
    """An anonymous visitor cannot delete a movie with valid CSRF."""
    movie = Movie(
        tmdb_id=610,
        title="Anonymous Delete Test",
        original_title="Anonymous Delete Test",
        rating=Decimal("7.0"),
        review="This movie must remain.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert movie.id is not None
    movie_id = movie.id

    transport = ASGITransport(app=admin_test_app)
    async with AsyncClient(
        transport=transport,
        base_url="https://testserver",
        follow_redirects=False,
    ) as client:
        csrf_response = await client.get("/login")
        assert csrf_response.status_code == 200

        csrf_token = extract_csrf_token(csrf_response.text)

        response = await client.post(
            f"/movies/{movie_id}/delete",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie_id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("7.0")
        assert saved_movie.review == "This movie must remain."


@pytest.mark.asyncio
async def test_delete_movie_returns_404_for_unknown_id(
    admin_test_app,
    db_session,
):
    """Deleting a nonexistent movie returns HTTP 404."""
    user = User(
        username="movie_delete_missing_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)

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
            "/movies/999999999/delete",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )

        assert response.status_code == 404
        assert response.json()["detail"] == "Movie not found"


@pytest.mark.asyncio
async def test_delete_movie_rejects_get_request(
    admin_test_app,
    db_session,
):
    """A GET request must never delete a movie."""
    user = User(
        username="movie_delete_get_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=611,
        title="GET Delete Protection Test",
        original_title="GET Delete Protection Test",
        rating=Decimal("8.0"),
        review="This movie must remain.",
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    movie_id = movie.id
    signed_cookie = make_admin_session_cookie(user.id)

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
            f"/movies/{movie_id}/delete",
        )

        assert response.status_code == 405

    connection = await db_session.connection()

    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie_id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("8.0")
        assert saved_movie.review == "This movie must remain."


@pytest.mark.asyncio
async def test_delete_movie_rejects_nonnumeric_id(
    admin_test_app,
    db_session,
):
    """An administrator receives 422 for a nonnumeric delete ID."""
    user = User(
        username="movie_delete_nonnumeric_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)
    await db_session.flush()

    assert user.id is not None
    signed_cookie = make_admin_session_cookie(user.id)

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
            "/movies/not-a-number/delete",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )

        assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_movie_commit_is_visible_to_new_session(
    test_database_guard,
):
    """A created movie must be committed for a new session to see it."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url=Settings().database_url,
        _env_file=None,
    )
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        assert get_session not in app.dependency_overrides

        username = f"persist_admin_{uuid4().hex}"
        movie_title = f"Persistence test {uuid4().hex}"
        tmdb_id = 1_000_000_000 + uuid4().int % 1_000_000_000

        fake_tmdb = AsyncMock()
        fake_tmdb.get_movie.return_value = MovieDetails(
            id=tmdb_id,
            title=movie_title,
            original_title=movie_title,
        )
        app.dependency_overrides[get_tmdb_client] = lambda: fake_tmdb

        try:
            # Commit the admin so the request's session can find them.
            async with app.state.session_factory() as setup_session:
                user = User(
                    username=username,
                    password_hash="unused-test-hash",
                )
                setup_session.add(user)
                await setup_session.commit()

                assert user.id is not None
                user_id = user.id

            signed_cookie = make_admin_session_cookie(user_id)
            transport = ASGITransport(app=app)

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
                        "tmdb_id": str(tmdb_id),
                        "csrf_token": csrf_token,
                    },
                )

            assert response.status_code == 303

            # This session is separate from the request's session.
            async with app.state.session_factory() as verification_session:
                saved_movie = await verification_session.scalar(
                    select(Movie).where(Movie.tmdb_id == tmdb_id)
                )

                assert saved_movie is not None
                assert saved_movie.title == movie_title
                assert response.headers["location"] == (
                    f"/movies/{saved_movie.id}/edit"
                )

            fake_tmdb.get_movie.assert_awaited_once_with(tmdb_id)

        finally:
            async with app.state.session_factory() as cleanup_session:
                await cleanup_session.execute(
                    delete(Movie).where(
                        Movie.tmdb_id == tmdb_id,
                        Movie.title == movie_title,
                    )
                )
                await cleanup_session.execute(
                    delete(User).where(User.username == username)
                )
                await cleanup_session.commit()

            app.dependency_overrides.pop(get_tmdb_client, None)


@pytest.mark.asyncio
async def test_edit_movie_commit_is_visible_to_new_session(
    test_database_guard,
):
    """An edited movie must remain changed in a new session."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url=Settings().database_url,
        _env_file=None,
    )
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        assert get_session not in app.dependency_overrides

        username = f"persist_admin_{uuid4().hex}"
        movie_title = f"Edit persistence {uuid4().hex}"
        tmdb_id = 1_000_000_000 + uuid4().int % 1_000_000_000

        try:
            # Commit both records before the request.
            async with app.state.session_factory() as setup_session:
                user = User(
                    username=username,
                    password_hash="unused-test-hash",
                )
                movie = Movie(
                    tmdb_id=tmdb_id,
                    title=movie_title,
                    original_title=movie_title,
                    rating=Decimal("7.0"),
                    review="Original review",
                )
                setup_session.add_all([user, movie])
                await setup_session.commit()

                assert user.id is not None
                assert movie.id is not None
                user_id = user.id
                movie_id = movie.id

            signed_cookie = make_admin_session_cookie(user_id)
            transport = ASGITransport(app=app)

            async with AsyncClient(
                transport=transport,
                base_url="https://testserver",
                follow_redirects=False,
            ) as client:
                client.cookies.set(
                    "top_ten_movies_session",
                    signed_cookie,
                )

                csrf_response = await client.get(f"/movies/{movie_id}/edit")
                assert csrf_response.status_code == 200
                csrf_token = extract_csrf_token(csrf_response.text)

                response = await client.post(
                    f"/movies/{movie_id}/edit",
                    data={
                        "rating": "8.7",
                        "review": "Updated review",
                        "csrf_token": csrf_token,
                    },
                )

            assert response.status_code == 303
            assert response.headers["location"] == "/"

            # Read after the request using a separate session.
            async with app.state.session_factory() as verification_session:
                saved_movie = await verification_session.get(Movie, movie_id)

                assert saved_movie is not None
                assert saved_movie.rating == Decimal("8.7")
                assert saved_movie.review == "Updated review"

        finally:
            async with app.state.session_factory() as cleanup_session:
                await cleanup_session.execute(
                    delete(Movie).where(
                        Movie.tmdb_id == tmdb_id,
                        Movie.title == movie_title,
                    )
                )
                await cleanup_session.execute(
                    delete(User).where(User.username == username)
                )
                await cleanup_session.commit()


@pytest.mark.asyncio
async def test_delete_movie_commit_is_visible_to_new_session(
    test_database_guard,
):
    """A deleted movie must remain absent in a new session."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url=Settings().database_url,
        _env_file=None,
    )
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        assert get_session not in app.dependency_overrides

        username = f"persist_admin_{uuid4().hex}"
        movie_title = f"Delete persistence {uuid4().hex}"
        tmdb_id = 1_000_000_000 + uuid4().int % 1_000_000_000

        try:
            # Commit the admin and movie before the request.
            async with app.state.session_factory() as setup_session:
                user = User(
                    username=username,
                    password_hash="unused-test-hash",
                )
                movie = Movie(
                    tmdb_id=tmdb_id,
                    title=movie_title,
                    original_title=movie_title,
                )
                setup_session.add_all([user, movie])
                await setup_session.commit()

                assert user.id is not None
                assert movie.id is not None
                user_id = user.id
                movie_id = movie.id

            signed_cookie = make_admin_session_cookie(user_id)
            transport = ASGITransport(app=app)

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
                    f"/movies/{movie_id}/delete",
                    data={"csrf_token": csrf_token},
                )

            assert response.status_code == 303
            assert response.headers["location"] == "/"

            # Check the deletion through a separate session.
            async with app.state.session_factory() as verification_session:
                deleted_movie = await verification_session.get(Movie, movie_id)
                assert deleted_movie is None

        finally:
            async with app.state.session_factory() as cleanup_session:
                await cleanup_session.execute(
                    delete(Movie).where(
                        Movie.tmdb_id == tmdb_id,
                        Movie.title == movie_title,
                    )
                )
                await cleanup_session.execute(
                    delete(User).where(User.username == username)
                )
                await cleanup_session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_rating",
    ["0", "0.9", "10.1", "11", "-1", "abc", "nan", "inf"],
)
async def test_edit_movie_rejects_invalid_ratings(
    admin_test_app,
    db_session,
    invalid_rating,
):
    """Invalid ratings show an error and do not change the movie."""
    user = User(
        username="invalid_rating_admin",
        password_hash="unused-test-hash",
    )
    movie = Movie(
        tmdb_id=612,
        title="Rating Validation Test",
        original_title="Rating Validation Test",
        rating=Decimal("7.5"),
        review="Original review.",
    )
    db_session.add_all([user, movie])
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    signed_cookie = make_admin_session_cookie(user.id)
    transport = ASGITransport(app=admin_test_app)

    async with AsyncClient(
        transport=transport,
        base_url="https://testserver",
        follow_redirects=False,
    ) as client:
        client.cookies.set("top_ten_movies_session", signed_cookie)

        csrf_response = await client.get(f"/movies/{movie.id}/edit")
        assert csrf_response.status_code == 200
        csrf_token = extract_csrf_token(csrf_response.text)

        response = await client.post(
            f"/movies/{movie.id}/edit",
            data={
                "rating": invalid_rating,
                "review": "This must not be saved.",
                "csrf_token": csrf_token,
            },
        )

    assert response.status_code == 422
    assert "Rating must" in response.text

    connection = await db_session.connection()
    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
    ) as fresh_session:
        saved_movie = await fresh_session.get(Movie, movie.id)

        assert saved_movie is not None
        assert saved_movie.rating == Decimal("7.5")
        assert saved_movie.review == "Original review."
