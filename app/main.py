from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from secrets import compare_digest, token_urlsafe

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from app.auth import authenticate_admin
from app.config import Settings
from app.db import get_session, make_engine, make_session_factory
from app.models import Movie, User
from app.services.movies import (
    add_movie,
    delete_movie,
    get_movie,
    list_top_ten,
    update_rating_review,
)
from app.tmdb.client import TMDBClient
from app.tmdb.dependencies import get_tmdb_client
from app.tmdb.errors import TMDBNotFound

APP_DIR = Path(__file__).resolve().parent


def parse_movie_rating(value: str) -> Decimal:
    """Validate a movie rating without rounding its value."""
    try:
        rating = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Rating must be a valid number") from exc

    if not rating.is_finite() or not Decimal("1") <= rating <= Decimal("10"):
        raise ValueError("Rating must be between 1 and 10")

    exponent = rating.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -1:
        raise ValueError("Rating must have at most one decimal place")

    return rating


def is_duplicate_tmdb_id_error(exc: IntegrityError) -> bool:
    """Identify a PostgreSQL duplicate TMDB movie constraint violation."""
    original = exc.orig
    sqlstate = getattr(original, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(original, "pgcode", None)

    diagnostic = getattr(original, "diag", None)
    constraint_name = getattr(diagnostic, "constraint_name", None)

    return sqlstate == "23505" and constraint_name == "movies_tmdb_id_key"


def get_csrf_token(request: Request) -> str:
    """Return the existing CSRF token or create a new one."""
    token = request.session.get("csrf_token")

    if token is None:
        token = token_urlsafe(32)
        request.session["csrf_token"] = token

    return token


def validate_csrf_token(request: Request, submitted_token: str) -> bool:
    """Check whether a submitted CSRF token matches the session token."""
    expected_token = request.session.get("csrf_token")

    if not isinstance(expected_token, str):
        return False

    if not submitted_token:
        return False

    return compare_digest(expected_token, submitted_token)


def require_csrf(
    request: Request,
    csrf_token: str | None = Form(None),
) -> None:
    """Reject requests without a valid session-bound CSRF token."""
    if not isinstance(csrf_token, str) or not validate_csrf_token(request, csrf_token):
        raise HTTPException(
            status_code=403,
            detail="Invalid CSRF token",
        )


async def require_admin(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> User:
    """Require an administrator who still exists in the database."""
    user_id = request.session.get("user_id")

    if user_id is None:
        raise HTTPException(
            status_code=303,
            headers={"Location": "/login"},
        )

    user = await session.get(User, user_id)

    if user is None:
        request.session.clear()
        raise HTTPException(
            status_code=303,
            headers={"Location": "/login"},
        )

    return user


async def get_optional_admin(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> User | None:
    """Return the logged-in administrator, or None for visitors."""
    user_id = request.session.get("user_id")

    if user_id is None:
        return None

    user = await session.get(User, user_id)

    if user is None:
        request.session.clear()
        return None

    return user


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.engine = make_engine(app.state.settings.database_url)
        app.state.session_factory = make_session_factory(app.state.engine)

        app.state.tmdb_client = TMDBClient(
            token=app.state.settings.tmdb_read_token.get_secret_value()
        )

        try:
            yield
        finally:
            try:
                await app.state.tmdb_client.aclose()
            finally:
                await app.state.engine.dispose()

    app = FastAPI(
        title="Top Ten Movies",
        lifespan=lifespan,
    )

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key.get_secret_value(),
        session_cookie="top_ten_movies_session",
        max_age=3600,
        same_site="lax",
        https_only=settings.session_https_only,
    )

    app.mount(
        "/static",
        StaticFiles(directory=APP_DIR / "static"),
        name="static",
    )

    app.state.templates = Jinja2Templates(
        directory=APP_DIR / "templates",
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/")
    async def home(
        request: Request,
        session: AsyncSession = Depends(get_session),
        admin: User | None = Depends(get_optional_admin),
    ) -> HTMLResponse:
        movies = await list_top_ten(session)

        return request.app.state.templates.TemplateResponse(
            request,
            "movies.html",
            {
                "movies": movies,
                "csrf_token": get_csrf_token(request),
                "is_admin": admin is not None,
            },
        )

    @app.get("/movies/new")
    async def new_movie_page(
        request: Request,
        admin: User = Depends(require_admin),
    ) -> HTMLResponse:
        return request.app.state.templates.TemplateResponse(
            request,
            "movie_search.html",
        )

    @app.get("/movies/search")
    async def search_movies_page(
        request: Request,
        q: str,
        admin: User = Depends(require_admin),
        tmdb: TMDBClient = Depends(get_tmdb_client),
    ) -> HTMLResponse:
        results = await tmdb.search_movies(q)

        return request.app.state.templates.TemplateResponse(
            request,
            "movie_results.html",
            {
                "query": q,
                "results": results,
                "csrf_token": get_csrf_token(request),
            },
        )

    @app.post("/movies", dependencies=[Depends(require_csrf)])
    async def create_movie(
        tmdb_id: int = Form(...),
        admin: User = Depends(require_admin),
        session: AsyncSession = Depends(get_session),
        tmdb: TMDBClient = Depends(get_tmdb_client),
    ) -> RedirectResponse:
        try:
            details = await tmdb.get_movie(tmdb_id)
        except TMDBNotFound:
            raise HTTPException(
                status_code=404,
                detail="Movie not found on TMDB",
            ) from None
        existing_movie = await session.scalar(
            select(Movie).where(Movie.tmdb_id == details.id)
        )
        if existing_movie is not None:
            raise HTTPException(
                status_code=409,
                detail="Movie already exists",
            )

        try:
            movie = await add_movie(
                session,
                tmdb_id=details.id,
                title=details.title,
                original_title=details.original_title,
                year=details.release_date.year if details.release_date else None,
                overview=details.overview,
                poster_path=details.poster_path,
            )
            await session.commit()

        except IntegrityError as exc:
            await session.rollback()

            if is_duplicate_tmdb_id_error(exc):
                raise HTTPException(
                    status_code=409,
                    detail="Movie already exists",
                ) from exc

            raise

        return RedirectResponse(
            url=f"/movies/{movie.id}/edit",
            status_code=303,
        )

    @app.get("/movies/{movie_id}/edit")
    async def edit_movie_page(
        request: Request,
        movie_id: int,
        admin: User = Depends(require_admin),
        session: AsyncSession = Depends(get_session),
    ) -> HTMLResponse:
        movie = await get_movie(session, movie_id)

        if movie is None:
            raise HTTPException(
                status_code=404,
                detail="Movie not found",
            )

        return request.app.state.templates.TemplateResponse(
            request,
            "movie_edit.html",
            {
                "movie": movie,
                "csrf_token": get_csrf_token(request),
            },
        )

    @app.post(
        "/movies/{movie_id}/edit",
        dependencies=[Depends(require_csrf)],
        response_model=None,
    )
    async def edit_movie(
        request: Request,
        movie_id: int,
        rating: str = Form(""),
        review: str = Form(""),
        admin: User = Depends(require_admin),
        session: AsyncSession = Depends(get_session),
    ) -> HTMLResponse | RedirectResponse:
        movie = await get_movie(session, movie_id)

        if movie is None:
            raise HTTPException(
                status_code=404,
                detail="Movie not found",
            )

        try:
            validated_rating = parse_movie_rating(rating) if rating.strip() else None
        except ValueError as exc:
            return request.app.state.templates.TemplateResponse(
                request,
                "movie_edit.html",
                {
                    "movie": movie,
                    "csrf_token": get_csrf_token(request),
                    "error": str(exc),
                    "rating_input": rating,
                    "review_input": review,
                },
                status_code=422,
            )

        updated_movie = await update_rating_review(
            session,
            movie_id,
            rating=validated_rating,
            review=review,
        )

        if updated_movie is None:
            raise HTTPException(
                status_code=404,
                detail="Movie not found",
            )

        await session.commit()

        return RedirectResponse(
            url="/",
            status_code=303,
        )

    @app.post(
        "/movies/{movie_id}/delete",
        dependencies=[Depends(require_csrf)],
        response_model=None,
    )
    async def delete_movie_route(
        movie_id: int,
        admin: User = Depends(require_admin),
        session: AsyncSession = Depends(get_session),
    ) -> RedirectResponse:
        deleted = await delete_movie(session, movie_id)

        if not deleted:
            raise HTTPException(
                status_code=404,
                detail="Movie not found",
            )

        await session.commit()

        return RedirectResponse(
            url="/",
            status_code=303,
        )

    @app.get("/admin")
    async def admin_dashboard(
        admin: User = Depends(require_admin),
    ):
        return {"message": "Welcome to the admin dashboard"}

    @app.get("/login")
    async def admin_login_page(request: Request) -> HTMLResponse:
        csrf_token = get_csrf_token(request)

        return request.app.state.templates.TemplateResponse(
            request,
            "login.html",
            {"csrf_token": csrf_token},
        )

    @app.post("/login", dependencies=[Depends(require_csrf)])
    async def admin_login(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
    ):
        async with request.app.state.session_factory() as session:
            user = await authenticate_admin(
                session,
                username=username,
                password=password,
            )

        if user is None:
            request.session.clear()
            raise HTTPException(
                status_code=401,
                detail="Invalid username or password",
            )

        request.session.clear()
        request.session["user_id"] = user.id

        return RedirectResponse(
            url="/admin",
            status_code=303,
        )

    @app.post("/logout", dependencies=[Depends(require_csrf)])
    async def admin_logout(request: Request):
        request.session.clear()
        return RedirectResponse(
            url="/login",
            status_code=303,
        )

    return app


app = create_app()
