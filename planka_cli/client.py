import os
import re
import shutil
import subprocess
import sys
from collections.abc import Generator
from typing import Any
from urllib.parse import urlsplit

import httpx


def service_token_headers() -> dict[str, str]:
    """Cloudflare Access service-token headers, for a server behind Access.

    Set CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET to send them with every
    request (for machines without a browser); leave both unset otherwise.
    """
    client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if bool(client_id) != bool(client_secret):
        raise SystemExit("Set both CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET, or neither.")
    if not client_id or not client_secret:
        return {}
    return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": client_secret}


def _is_access_login_redirect(response: httpx.Response) -> bool:
    if not response.is_redirect:
        return False
    location = response.headers.get("location", "")
    return "cloudflareaccess.com" in location or "/cdn-cgi/access/login" in location


# A line that is nothing but a JWT: the token `cloudflared access login` prints.
_JWT_LINE = re.compile(r"^\s*[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\s*$")


def _run_login(app_url: str) -> None:
    """Run `cloudflared access login`, passing its output on without the token.

    Its output goes to stderr, line by line as it comes, so the login URL shows
    up while it waits (for when no browser opens, e.g. over SSH) and nothing
    mixes with this CLI's own output. The token it prints when done is left
    out: it would end up in terminal scrollback and logs, and the CLI reads it
    from cloudflared itself afterwards.
    """
    with subprocess.Popen(["cloudflared", "access", "login", app_url], stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            if _JWT_LINE.match(line):
                line = "(token hidden)\n"
            print(line, end="", file=sys.stderr, flush=True)


class CloudflareAccessLogin(httpx.Auth):
    """Sign in to Cloudflare Access through cloudflared, when the server asks.

    A server behind Access answers a request without credentials with a
    redirect to its login page. Then this takes the user's Access token from
    cloudflared, running `cloudflared access login` (which opens the browser)
    when there is none yet or it has expired, and sends the request again with
    it. A server that is not behind Access never triggers any of this.
    """

    requires_request_body = True

    def __init__(self, base_url: str) -> None:
        parts = urlsplit(base_url)
        self.app_url = f"{parts.scheme}://{parts.netloc}"
        self.token: str | None = None

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if self.token:
            request.headers["cf-access-token"] = self.token
        response = yield request
        if not _is_access_login_redirect(response):
            return
        # First the token cloudflared already has; if the server turns that
        # down too, a fresh login.
        for fresh_login in (False, True):
            self.token = self._token(fresh_login)
            request.headers["cf-access-token"] = self.token
            response = yield request
            if not _is_access_login_redirect(response):
                return
        raise SystemExit(
            f"Cloudflare Access still refuses {self.app_url} after signing in. Is your account allowed in?"
        )

    def _token(self, fresh_login: bool) -> str:
        if not shutil.which("cloudflared"):
            raise SystemExit(
                " ".join(
                    [
                        f"{self.app_url} is behind Cloudflare Access.",
                        "Install cloudflared (e.g. `brew install cloudflared`) to sign in with your browser,",
                        "or set CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET.",
                    ]
                )
            )
        if not fresh_login and (token := self._stored_token()):
            return token
        print(f"Signing in to Cloudflare Access for {self.app_url} in your browser...", file=sys.stderr)
        _run_login(self.app_url)
        token = self._stored_token()
        if not token:
            raise SystemExit(f"Signing in to Cloudflare Access for {self.app_url} did not finish.")
        return token

    def _stored_token(self) -> str | None:
        result = subprocess.run(
            ["cloudflared", "access", "token", f"-app={self.app_url}"],
            capture_output=True,
            text=True,
            check=False,
        )
        token = result.stdout.strip()
        # A JWT; anything else is cloudflared saying there is no valid token.
        return token if result.returncode == 0 and token.count(".") == 2 else None


class PlankaClient:
    def __init__(self, base_url: str, token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        service_token = service_token_headers()
        self._client = httpx.Client(
            timeout=30.0,
            headers=service_token,
            # Without a service token, sign in through cloudflared if the server is behind Access.
            auth=None if service_token else CloudflareAccessLogin(self.base_url),
        )

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _get(self, path: str) -> dict[str, Any]:
        response = self._client.get(f"{self.base_url}{path}", headers=self._headers())
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _post(self, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._client.post(f"{self.base_url}{path}", json=data or {}, headers=self._headers())
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _patch(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        response = self._client.patch(f"{self.base_url}{path}", json=data, headers=self._headers())
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _delete(self, path: str) -> dict[str, Any]:
        response = self._client.delete(f"{self.base_url}{path}", headers=self._headers())
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _upload(self, path: str, file_path: str) -> dict[str, Any]:
        with open(file_path, "rb") as f:
            files = {"file": f}
            headers = {}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            response = self._client.post(f"{self.base_url}{path}", files=files, headers=headers)
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    # Authentication
    def login(self, email_or_username: str, password: str) -> str:
        response = self._client.post(
            f"{self.base_url}/api/access-tokens",
            json={"emailOrUsername": email_or_username, "password": password},
            headers={"Content-Type": "application/json"},
        )
        response.raise_for_status()
        self.token = response.json()["item"]
        return self.token  # type: ignore[return-value]

    def logout(self) -> dict[str, Any]:
        return self._delete("/api/access-tokens/me")

    # Projects
    def get_projects(self) -> list[dict[str, Any]]:
        return self._get("/api/projects")["items"]  # type: ignore[no-any-return]

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._get(f"/api/projects/{project_id}")

    def create_project(self, name: str) -> dict[str, Any]:
        return self._post("/api/projects", {"name": name})["item"]

    def update_project(self, project_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/projects/{project_id}", kwargs)["item"]

    def delete_project(self, project_id: str) -> dict[str, Any]:
        return self._delete(f"/api/projects/{project_id}")

    # Boards
    def create_board(self, project_id: str, name: str, position: float) -> dict[str, Any]:
        return self._post(f"/api/projects/{project_id}/boards", {"name": name, "position": position})["item"]

    def get_board(self, board_id: str) -> dict[str, Any]:
        return self._get(f"/api/boards/{board_id}")

    def update_board(self, board_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/boards/{board_id}", kwargs)["item"]

    def delete_board(self, board_id: str) -> dict[str, Any]:
        return self._delete(f"/api/boards/{board_id}")

    # Lists
    def create_list(self, board_id: str, name: str, position: float) -> dict[str, Any]:
        return self._post(f"/api/boards/{board_id}/lists", {"name": name, "position": position})["item"]

    def get_list(self, list_id: str) -> dict[str, Any]:
        return self._get(f"/api/lists/{list_id}")

    def update_list(self, list_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/lists/{list_id}", kwargs)["item"]

    def delete_list(self, list_id: str) -> dict[str, Any]:
        return self._delete(f"/api/lists/{list_id}")

    def sort_list(self, list_id: str) -> dict[str, Any]:
        return self._post(f"/api/lists/{list_id}/sort")

    # Cards
    def create_card(self, list_id: str, name: str, position: float, **kwargs: Any) -> dict[str, Any]:
        return self._post(f"/api/lists/{list_id}/cards", {"name": name, "position": position, **kwargs})["item"]

    def get_cards(self, list_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/lists/{list_id}/cards")["items"]  # type: ignore[no-any-return]

    def get_card(self, card_id: str) -> dict[str, Any]:
        return self._get(f"/api/cards/{card_id}")["item"]

    def update_card(self, card_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/cards/{card_id}", kwargs)["item"]

    def delete_card(self, card_id: str) -> dict[str, Any]:
        return self._delete(f"/api/cards/{card_id}")

    def duplicate_card(self, card_id: str, position: float) -> dict[str, Any]:
        return self._post(f"/api/cards/{card_id}/duplicate", {"position": position})["item"]

    def move_card(self, card_id: str, list_id: str, position: float, board_id: str | None = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"listId": list_id, "position": position}
        if board_id:
            kwargs["boardId"] = board_id
        return self.update_card(card_id, **kwargs)

    # Labels
    def create_label(self, board_id: str, name: str, color: str, position: float) -> dict[str, Any]:
        return self._post(f"/api/boards/{board_id}/labels", {"name": name, "color": color, "position": position})[
            "item"
        ]

    def update_label(self, label_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/labels/{label_id}", kwargs)["item"]

    def delete_label(self, label_id: str) -> dict[str, Any]:
        return self._delete(f"/api/labels/{label_id}")

    def add_label_to_card(self, card_id: str, label_id: str) -> dict[str, Any]:
        return self._post(f"/api/cards/{card_id}/card-labels", {"labelId": label_id})["item"]

    def remove_label_from_card(self, card_id: str, label_id: str) -> dict[str, Any]:
        return self._delete(f"/api/cards/{card_id}/card-labels/labelId:{label_id}")

    # Task Lists
    def create_task_list(self, card_id: str, name: str, position: float) -> dict[str, Any]:
        return self._post(f"/api/cards/{card_id}/task-lists", {"name": name, "position": position})["item"]

    def get_task_list(self, task_list_id: str) -> dict[str, Any]:
        return self._get(f"/api/task-lists/{task_list_id}")

    def update_task_list(self, task_list_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/task-lists/{task_list_id}", kwargs)["item"]

    def delete_task_list(self, task_list_id: str) -> dict[str, Any]:
        return self._delete(f"/api/task-lists/{task_list_id}")

    # Tasks
    def create_task(self, task_list_id: str, name: str, position: float) -> dict[str, Any]:
        return self._post(f"/api/task-lists/{task_list_id}/tasks", {"name": name, "position": position})["item"]

    def update_task(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/tasks/{task_id}", kwargs)["item"]

    def delete_task(self, task_id: str) -> dict[str, Any]:
        return self._delete(f"/api/tasks/{task_id}")

    # Comments
    def create_comment(self, card_id: str, text: str) -> dict[str, Any]:
        return self._post(f"/api/cards/{card_id}/comments", {"text": text})["item"]

    def get_comments(self, card_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/cards/{card_id}/comments")["items"]  # type: ignore[no-any-return]

    def update_comment(self, comment_id: str, text: str) -> dict[str, Any]:
        return self._patch(f"/api/comments/{comment_id}", {"text": text})["item"]

    def delete_comment(self, comment_id: str) -> dict[str, Any]:
        return self._delete(f"/api/comments/{comment_id}")

    # Attachments
    def create_attachment(self, card_id: str, file_path: str) -> dict[str, Any]:
        return self._upload(f"/api/cards/{card_id}/attachments", file_path)["item"]

    def update_attachment(self, attachment_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/attachments/{attachment_id}", kwargs)["item"]

    def delete_attachment(self, attachment_id: str) -> dict[str, Any]:
        return self._delete(f"/api/attachments/{attachment_id}")

    # Card Memberships
    def add_member_to_card(self, card_id: str, user_id: str) -> dict[str, Any]:
        return self._post(f"/api/cards/{card_id}/card-memberships", {"userId": user_id})["item"]

    def remove_member_from_card(self, card_id: str, user_id: str) -> dict[str, Any]:
        return self._delete(f"/api/cards/{card_id}/card-memberships/userId:{user_id}")

    # Board Memberships
    def add_member_to_board(self, board_id: str, user_id: str, role: str = "editor") -> dict[str, Any]:
        return self._post(f"/api/boards/{board_id}/board-memberships", {"userId": user_id, "role": role})["item"]

    def update_board_membership(self, membership_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/board-memberships/{membership_id}", kwargs)["item"]

    def remove_board_membership(self, membership_id: str) -> dict[str, Any]:
        return self._delete(f"/api/board-memberships/{membership_id}")

    # Users
    def get_users(self) -> list[dict[str, Any]]:
        return self._get("/api/users")["items"]  # type: ignore[no-any-return]

    def get_user(self, user_id: str) -> dict[str, Any]:
        return self._get(f"/api/users/{user_id}")["item"]

    def create_user(self, email: str, password: str, name: str, username: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {"email": email, "password": password, "name": name}
        if username:
            data["username"] = username
        return self._post("/api/users", data)["item"]

    def update_user(self, user_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/users/{user_id}", kwargs)["item"]

    def delete_user(self, user_id: str) -> dict[str, Any]:
        return self._delete(f"/api/users/{user_id}")

    # Notifications
    def get_notifications(self) -> list[dict[str, Any]]:
        return self._get("/api/notifications")["items"]  # type: ignore[no-any-return]

    def get_notification(self, notification_id: str) -> dict[str, Any]:
        return self._get(f"/api/notifications/{notification_id}")["item"]

    def update_notification(self, notification_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._patch(f"/api/notifications/{notification_id}", kwargs)["item"]

    def read_all_notifications(self) -> dict[str, Any]:
        return self._post("/api/notifications/read-all")

    # Actions/Activity
    def get_board_actions(self, board_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/boards/{board_id}/actions")["items"]  # type: ignore[no-any-return]

    def get_card_actions(self, card_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/cards/{card_id}/actions")["items"]  # type: ignore[no-any-return]

    # Config
    def get_config(self) -> dict[str, Any]:
        return self._get("/api/config")

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PlankaClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
