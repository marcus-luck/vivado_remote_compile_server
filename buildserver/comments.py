"""Users' comments on builds.

Whoever may see a build (its creator and administrators, see
buildserver.api) may comment on it. Only the author edits a comment. The
author or an administrator deletes it. Comments stay as long as the build
row does, whatever happens to the build's files or the author's account, and
are deleted with the build.

The rules are plain functions that raise NotFoundError, NotAllowedError or
ValueError. The routes translate those into HTTP responses.

Routes:

    /api/builds/{build_id}/comments...   JSON API
    /ui/builds/{build_id}/comments...    the comments row of the build table
"""

from collections.abc import Callable
from collections.abc import Iterator
import contextlib
from typing import Any

import fastapi
from fastapi import responses
from fastapi import templating
import pydantic

from buildserver import auth
from buildserver import db

MAX_BODY_CHARS = 2000


class NotFoundError(Exception):
    """Raised when a comment or its build does not exist."""


class NotAllowedError(Exception):
    """Raised when a user may not change a comment."""


class CommentBody(pydantic.BaseModel):
    """Body of a request that adds or edits a comment.

    Attributes:
        body: Text of the comment.
    """

    body: str


def clean_body(body: str) -> str:
    """Normalizes the text of a comment and checks it.

    Args:
        body: The text as the client sent it.

    Returns:
        The text with surrounding whitespace removed and line breaks as LF.

    Raises:
        ValueError: If the text is empty or longer than MAX_BODY_CHARS.
    """
    body = body.replace("\r\n", "\n").strip()
    if not body:
        raise ValueError("comment is empty")
    if len(body) > MAX_BODY_CHARS:
        raise ValueError(f"comment exceeds {MAX_BODY_CHARS} characters")
    return body


def can_edit(comment: db.Comment, user: db.User) -> bool:
    """Tells whether a user may edit a comment: only its author."""
    return comment["author"] == user["email"]


def can_delete(comment: db.Comment, user: db.User) -> bool:
    """Tells whether a user may delete a comment: its author or an admin."""
    return can_edit(comment, user) or auth.is_admin(user)


def add_comment(
    database: db.Database, build: db.Build, user: db.User, body: str
) -> db.Comment:
    """Adds a comment to a build.

    Args:
        database: The records.
        build: The build, one the user may see.
        user: The user commenting.
        body: Text of the comment.

    Returns:
        The new comment.

    Raises:
        ValueError: If the text is empty or too long.
        NotFoundError: If the build was deleted meanwhile.
    """
    comment = database.add_comment(build["id"], user["email"], clean_body(body))
    if comment is None:
        raise NotFoundError("build not found")
    return comment


def find_comment(
    database: db.Database, build: db.Build, comment_id: int
) -> db.Comment:
    """Looks up a comment on a build.

    Args:
        database: The records.
        build: The build, one the user may see.
        comment_id: Id of the comment.

    Returns:
        The comment.

    Raises:
        NotFoundError: If there is no such comment on the build.
    """
    comment = database.get_comment(comment_id)
    if comment is None or comment["build_id"] != build["id"]:
        raise NotFoundError("comment not found")
    return comment


def edit_comment(
    database: db.Database,
    build: db.Build,
    comment_id: int,
    user: db.User,
    body: str,
) -> db.Comment:
    """Replaces the text of a comment.

    Args:
        database: The records.
        build: The build, one the user may see.
        comment_id: Id of the comment.
        user: The user editing the comment.
        body: New text of the comment.

    Returns:
        The updated comment.

    Raises:
        NotFoundError: If there is no such comment on the build.
        NotAllowedError: If the user is not the author.
        ValueError: If the text is empty or too long.
    """
    comment = find_comment(database, build, comment_id)
    if not can_edit(comment, user):
        raise NotAllowedError("only the author may edit a comment")
    updated = database.update_comment(comment["id"], clean_body(body))
    if updated is None:
        raise NotFoundError("comment not found")
    return updated


def delete_comment(
    database: db.Database, build: db.Build, comment_id: int, user: db.User
) -> None:
    """Deletes a comment.

    Args:
        database: The records.
        build: The build, one the user may see.
        comment_id: Id of the comment.
        user: The user deleting the comment.

    Raises:
        NotFoundError: If there is no such comment on the build.
        NotAllowedError: If the user is neither the author nor an admin.
    """
    comment = find_comment(database, build, comment_id)
    if not can_delete(comment, user):
        raise NotAllowedError(
            "only the author or an admin may delete a comment"
        )
    if not database.delete_comment(comment["id"]):
        raise NotFoundError("comment not found")


@contextlib.contextmanager
def _http_errors() -> Iterator[None]:
    """Turns the errors the rules raise into HTTP exceptions.

    Raises:
        fastapi.HTTPException: For NotFoundError (404), NotAllowedError (403)
            and ValueError (422).
    """
    try:
        yield
    except NotFoundError as e:
        raise fastapi.HTTPException(404, str(e)) from e
    except NotAllowedError as e:
        raise fastapi.HTTPException(403, str(e)) from e
    except ValueError as e:
        raise fastapi.HTTPException(422, str(e)) from e


def create_router(
    database: db.Database,
    templates: templating.Jinja2Templates,
    get_build: Callable[[str, db.User], db.Build],
) -> fastapi.APIRouter:
    """Creates the comment routes.

    Args:
        database: The records.
        templates: The front end templates.
        get_build: Returns a build the user may see, or raises a 404.

    Returns:
        The router, to be included in the application.
    """
    router = fastapi.APIRouter(
        dependencies=[fastapi.Depends(auth.current_user)]
    )

    # JSON API ################################################################

    @router.get("/api/builds/{build_id}/comments")
    def list_comments(
        build_id: str, user: db.User = fastapi.Depends(auth.current_user)
    ) -> list[db.Comment]:
        """Lists the comments on a build, oldest first."""
        return database.list_comments(get_build(build_id, user)["id"])

    @router.post("/api/builds/{build_id}/comments", status_code=201)
    def create_comment(
        build_id: str,
        body: CommentBody,
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> db.Comment:
        """Adds a comment to a build."""
        build = get_build(build_id, user)
        with _http_errors():
            return add_comment(database, build, user, body.body)

    @router.patch("/api/builds/{build_id}/comments/{comment_id}")
    def patch_comment(
        build_id: str,
        comment_id: int,
        body: CommentBody,
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> db.Comment:
        """Edits one of your comments."""
        build = get_build(build_id, user)
        with _http_errors():
            return edit_comment(database, build, comment_id, user, body.body)

    @router.delete(
        "/api/builds/{build_id}/comments/{comment_id}", status_code=204
    )
    def remove_comment(
        build_id: str,
        comment_id: int,
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> None:
        """Deletes one of your comments (any comment, for an admin)."""
        build = get_build(build_id, user)
        with _http_errors():
            delete_comment(database, build, comment_id, user)

    # Front end ###############################################################

    def fragment(
        request: fastapi.Request,
        build: db.Build,
        user: db.User,
        headers: dict[str, str] | None = None,
        **context: object,
    ) -> responses.Response:
        """Serves the comments row of a build.

        Args:
            request: The request.
            build: The build.
            user: The signed-in user.
            headers: Extra response headers.
            **context: Further template variables: editing (id of the
                comment shown as a form), draft, edit_draft, error.

        Returns:
            The rendered fragment.
        """
        shown: list[dict[str, Any]] = [
            {
                **comment,
                "can_edit": can_edit(comment, user),
                "can_delete": can_delete(comment, user),
            }
            for comment in database.list_comments(build["id"])
        ]
        return templates.TemplateResponse(
            request,
            "_comments.html",
            {
                "build": build,
                "comments": shown,
                "max_chars": MAX_BODY_CHARS,
                **context,
            },
            headers=headers,
        )

    def ui_action(
        request: fastapi.Request,
        build_id: str,
        user: db.User,
        action: Callable[[db.Build], object],
        **context: object,
    ) -> responses.Response:
        """Runs an action and serves the comments row, reporting errors in it.

        Errors are reported with status 200, because htmx does not swap in
        4xx responses. A build the user may not see is still a 404.

        Args:
            request: The request.
            build_id: Id of the build.
            user: The signed-in user.
            action: Does the work on the build.
            **context: Template variables kept when the action fails.

        Returns:
            The rendered fragment. After a success it makes the build table
            reload, to update its comment counts.
        """
        build = get_build(build_id, user)
        try:
            with _http_errors():
                action(build)
        except fastapi.HTTPException as e:
            return fragment(request, build, user, error=e.detail, **context)
        return fragment(request, build, user, {"HX-Trigger": "refresh"})

    @router.get(
        "/ui/builds/{build_id}/comments", response_class=responses.HTMLResponse
    )
    def ui_comments(
        request: fastapi.Request,
        build_id: str,
        edit: int | None = None,
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> responses.Response:
        """Serves the comments row, with one comment as a form if `edit`."""
        return fragment(request, get_build(build_id, user), user, editing=edit)

    @router.post(
        "/ui/builds/{build_id}/comments", response_class=responses.HTMLResponse
    )
    def ui_create_comment(
        request: fastapi.Request,
        build_id: str,
        body: str = fastapi.Form(""),
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> responses.Response:
        """Adds a comment from the form and serves the comments row."""
        return ui_action(
            request,
            build_id,
            user,
            lambda build: add_comment(database, build, user, body),
            draft=body,
        )

    @router.post(
        "/ui/builds/{build_id}/comments/{comment_id}/edit",
        response_class=responses.HTMLResponse,
    )
    def ui_edit_comment(
        request: fastapi.Request,
        build_id: str,
        comment_id: int,
        body: str = fastapi.Form(""),
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> responses.Response:
        """Edits a comment from its form and serves the comments row."""
        return ui_action(
            request,
            build_id,
            user,
            lambda build: edit_comment(database, build, comment_id, user, body),
            editing=comment_id,
            edit_draft=body,
        )

    @router.post(
        "/ui/builds/{build_id}/comments/{comment_id}/delete",
        response_class=responses.HTMLResponse,
    )
    def ui_delete_comment(
        request: fastapi.Request,
        build_id: str,
        comment_id: int,
        user: db.User = fastapi.Depends(auth.current_user),
    ) -> responses.Response:
        """Deletes a comment and serves the comments row."""
        return ui_action(
            request,
            build_id,
            user,
            lambda build: delete_comment(database, build, comment_id, user),
        )

    return router
