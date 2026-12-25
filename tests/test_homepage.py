from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.db import get_session
from app.main import create_app
from app.models import Movie, User
from tests.test_admin_login import (
    extract_csrf_token,
    make_admin_session_cookie,
)


@pytest.mark.asyncio
async def test_homepage_empty_list(
    db_session,
):
    """The public homepage reports zero movies when the list is empty."""
    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app: FastAPI = create_app(settings)

    async def override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
        ) as client:
            response = await client.get("/")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "<h1>Top Ten Movies</h1>" in response.text
        assert "No movies have been added yet." in response.text
        assert 'href="/login"' in response.text
        assert "Log in" in response.text
        assert 'href="/movies/new"' not in response.text
        assert 'action="/logout"' not in response.text

    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_homepage_displays_movie_details(db_session):
    """A saved movie displays its title, year, rating, and poster."""
    movie = Movie(
        tmdb_id=603,
        title="The Matrix",
        original_title="The Matrix",
        year=1999,
        poster_path="/matrix-poster.jpg",
        overview="A hacker discovers the truth about reality.",
        review="An excellent science fiction movie.",
        rating=9.5,
    )

    db_session.add(movie)
    await db_session.flush()

    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app: FastAPI = create_app(settings)

    async def override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
        ) as client:
            response = await client.get("/")

        assert response.status_code == 200
        assert "The Matrix" in response.text
        assert "Year: 1999" in response.text
        assert "Rating: 9.5" in response.text
        assert "Overview: A hacker discovers the truth about reality." in response.text
        assert "Review: An excellent science fiction movie." in response.text
        assert "https://image.tmdb.org/t/p/w500/matrix-poster.jpg" in response.text
        assert "No poster available" not in response.text
        assert f"/movies/{movie.id}/edit" not in response.text
        assert f"/movies/{movie.id}/delete" not in response.text
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_homepage_displays_missing_movie_details(db_session):
    """A movie with missing details shows readable placeholders."""
    movie = Movie(
        tmdb_id=999001,
        title="Mystery Movie",
        original_title="Mystery Movie",
        year=None,
        poster_path=None,
        rating=None,
    )

    db_session.add(movie)
    await db_session.flush()

    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app: FastAPI = create_app(settings)

    async def override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
        ) as client:
            response = await client.get("/")

        assert response.status_code == 200
        assert "Mystery Movie" in response.text
        assert "Year: —" in response.text
        assert "Rating: —" in response.text
        assert "No poster available" in response.text
        assert "/None" not in response.text
        assert "image.tmdb.org" not in response.text
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_homepage_displays_movies_in_rating_order(db_session):
    """Movies appear highest-rated first, with unrated movies last."""
    movies = [
        Movie(
            tmdb_id=900001,
            title="Low Rated Movie",
            original_title="Low Rated Movie",
            rating=Decimal("6.0"),
        ),
        Movie(
            tmdb_id=900002,
            title="Unrated Movie",
            original_title="Unrated Movie",
            rating=None,
        ),
        Movie(
            tmdb_id=900003,
            title="High Rated Movie",
            original_title="High Rated Movie",
            rating=Decimal("9.5"),
        ),
    ]

    db_session.add_all(movies)
    await db_session.flush()

    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app: FastAPI = create_app(settings)

    async def override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
        ) as client:
            response = await client.get("/")

        assert response.status_code == 200

        high_position = response.text.index("High Rated Movie")
        low_position = response.text.index("Low Rated Movie")
        unrated_position = response.text.index("Unrated Movie")

        assert high_position < low_position < unrated_position
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_homepage_displays_at_most_ten_movies(db_session):
    """Only the ten highest-ranked movies appear on the homepage."""
    movies = [
        Movie(
            tmdb_id=910000 + number,
            title=f"Ranked Movie {number:02d}",
            original_title=f"Ranked Movie {number:02d}",
            rating=Decimal(str(number - 1)) if number > 1 else None,
        )
        for number in range(1, 12)
    ]

    db_session.add_all(movies)
    await db_session.flush()

    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app: FastAPI = create_app(settings)

    async def override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
        ) as client:
            response = await client.get("/")

        assert response.status_code == 200

        for number in range(2, 12):
            assert f"Ranked Movie {number:02d}" in response.text

        assert "Ranked Movie 01" not in response.text
        assert response.text.count("<li>") == 10

        first_position = response.text.index("Ranked Movie 11")
        last_position = response.text.index("Ranked Movie 02")
        assert first_position < last_position
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_homepage_shows_edit_delete_to_admin(db_session):
    """An authenticated administrator can see movie management controls."""
    user = User(
        username="homepage_admin",
        password_hash="unused-test-hash",
    )
    db_session.add(user)

    movie = Movie(
        tmdb_id=999100,
        title="Admin Homepage Test Movie",
        original_title="Admin Homepage Test Movie",
        rating=Decimal("8.5"),
    )
    db_session.add(movie)
    await db_session.flush()

    assert user.id is not None
    assert movie.id is not None

    signed_cookie = make_admin_session_cookie(user.id)

    settings = Settings(
        secret_key="a" * 32,
        tmdb_read_token="fake-test-token",
        database_url="postgresql+psycopg://test:test@localhost:5432/movies_test",
        _env_file=None,
    )
    app: FastAPI = create_app(settings)

    async def override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="https://testserver",
            follow_redirects=False,
        ) as client:
            client.cookies.set(
                "top_ten_movies_session",
                signed_cookie,
                domain="testserver.local",
            )

            response = await client.get("/")

            assert response.status_code == 200
            assert "Admin Homepage Test Movie" in response.text
            assert f"/movies/{movie.id}/edit" in response.text
            assert f"/movies/{movie.id}/delete" in response.text
            assert 'method="post"' in response.text
            assert 'name="csrf_token"' in response.text
            csrf_token = extract_csrf_token(response.text)
            assert csrf_token
            assert 'href="/movies/new"' in response.text
            assert "Add movie" in response.text
            assert 'action="/logout"' in response.text
            assert "Log out" in response.text
            assert 'href="/login"' not in response.text

            delete_response = await client.post(
                "/movies/999999999/delete",
                data={"csrf_token": csrf_token},
                follow_redirects=False,
            )
            logout_response = await client.post(
                "/logout",
                data={"csrf_token": csrf_token},
                follow_redirects=False,
            )

            assert logout_response.status_code == 303
            assert logout_response.headers["location"] == "/login"
            after_logout = await client.get("/")
            assert 'href="/login"' in after_logout.text
            assert 'href="/movies/new"' not in after_logout.text

            assert delete_response.status_code == 404
            assert delete_response.json()["detail"] == "Movie not found"

    finally:
        app.dependency_overrides.clear()
