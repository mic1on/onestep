"""Loopback-only paginated orders API used by the demo and its tests."""

from __future__ import annotations

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

PAGE_SIZE = 3

ORDERS: tuple[dict[str, Any], ...] = (
    {
        "order_id": "ORD-1001",
        "customer": {"name": "Lin Wei"},
        "amount": {"value": "129.90", "currency": "CNY"},
        "created_at": "2026-01-05T09:15:00+08:00",
        "updated_at": "2026-01-05T09:16:00+08:00",
        "status": " Paid ",
    },
    {
        "order_id": "ORD-1002",
        "customer": {"name": "Chen Yu"},
        "amount": {"value": "19.99", "currency": "cny"},
        "created_at": "2026-01-05T10:02:11+08:00",
        "updated_at": "2026-01-05T10:02:11+08:00",
        "status": "paid",
    },
    {
        "order_id": "ORD-1003",
        "customer": {"name": "Zhao Min"},
        "amount": {"value": "1000.00", "currency": "CNY"},
        "created_at": "2026-01-06T00:00:00+08:00",
        "updated_at": "2026-01-06T08:30:00+08:00",
        "status": "refunded",
    },
    {
        "order_id": "ORD-1004",
        "customer": {"name": "Sun  Li"},
        "amount": {"value": "0.05", "currency": "CNY"},
        "created_at": "2026-01-06T12:45:30+08:00",
        "updated_at": "2026-01-06T12:45:30+08:00",
        "status": "paid",
    },
    {
        "order_id": "ORD-1005",
        "customer": {"name": "Wu Fang"},
        "amount": {"value": "8.80", "currency": "CNY"},
        "created_at": "2026-01-07T08:00:00+08:00",
        "updated_at": "2026-01-07T08:00:00+08:00",
        "status": "pending",
    },
    {
        "order_id": "ORD-1006",
        "customer": {"name": "Qian Bo"},
        "amount": {"value": "42.42", "currency": "CNY"},
        "created_at": "2026-01-07T18:20:00+08:00",
        "updated_at": "2026-01-07T18:20:00+08:00",
        "status": "paid",
    },
    {
        "order_id": "ORD-1007",
        "customer": {"name": "Xu Jing"},
        "amount": {"value": "7.00", "currency": "CNY"},
        "created_at": "2026-01-08T11:11:11+08:00",
        "updated_at": "2026-01-08T11:11:11+08:00",
        "status": "cancelled",
    },
)


class MockOrdersAPI:
    def __init__(self, *, token: str, page_size: int = PAGE_SIZE) -> None:
        self.token = token
        self.page_size = page_size
        self.repeat_token_on_page: int | None = None
        self.omit_next_token_on_page: int | None = None
        self.end_early_on_page: int | None = None
        self._faults: dict[int, list[int]] = {}
        self._requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def orders(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(ORDERS))

    def fail_once(self, page: int, status: int) -> None:
        with self._lock:
            self._faults.setdefault(page, []).append(status)

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("mock API is not running")
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def requests_for(self, page: int) -> list[int]:
        with self._lock:
            return [entry["status"] for entry in self._requests if entry["page"] == page]

    def requested_pages(self) -> list[int]:
        with self._lock:
            return [entry["page"] for entry in self._requests]

    def start(self) -> "MockOrdersAPI":
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                api._handle(self)

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        parsed = urlsplit(handler.path)
        if parsed.path != "/v1/orders":
            self._respond(handler, 404, {"error": "not found"}, page=None, token=None)
            return
        if handler.headers.get("Authorization") != f"Bearer {self.token}":
            self._respond(handler, 401, {"error": "unauthorized"}, page=None, token=None)
            return
        query = parse_qs(parsed.query)
        token = query.get("page_token", [None])[0]
        try:
            page = self._page_for_token(token)
        except ValueError as exc:
            self._respond(handler, 400, {"error": str(exc)}, page=None, token=token)
            return
        fault = self._take_fault(page)
        if fault is not None:
            self._respond(handler, fault, {"error": f"injected {fault}"}, page=page, token=token)
            return
        self._respond(handler, 200, self._payload(page), page=page, token=token)

    def _page_for_token(self, token: str | None) -> int:
        if token is None:
            return 1
        if not token.startswith("p") or not token[1:].isdigit():
            raise ValueError(f"invalid page_token {token!r}")
        page = int(token[1:])
        if page < 2 or (page - 1) * self.page_size >= len(ORDERS):
            raise ValueError(f"unknown page_token {token!r}")
        return page

    def _take_fault(self, page: int) -> int | None:
        with self._lock:
            statuses = self._faults.get(page)
            if not statuses:
                return None
            return statuses.pop(0)

    def _payload(self, page: int) -> dict[str, Any]:
        start = (page - 1) * self.page_size
        items = ORDERS[start : start + self.page_size]
        next_page_token: str | None = (
            f"p{page + 1}" if start + self.page_size < len(ORDERS) else None
        )
        if self.end_early_on_page == page:
            next_page_token = None
        if self.repeat_token_on_page == page:
            next_page_token = f"p{page}"
        payload: dict[str, Any] = {
            "items": copy.deepcopy(list(items)),
            "total": len(ORDERS),
            "snapshot": "orders-2026-01-08",
        }
        if self.omit_next_token_on_page != page:
            payload["next_page_token"] = next_page_token
        return payload

    def _respond(
        self,
        handler: BaseHTTPRequestHandler,
        status: int,
        payload: dict[str, Any],
        *,
        page: int | None,
        token: str | None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        with self._lock:
            self._requests.append({"page": page, "token": token, "status": status})
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
