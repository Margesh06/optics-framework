"""optics live on a project with an API file: Invoke API reaches the project's APIs, as a run does, with or without a driver."""
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common.error import OpticsError
from optics_framework.helper.live import ActionStatus, LiveController

pytestmark = pytest.mark.black_box

BROWSER = """driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
elements_sources:
  - playwright_find_element:
      enabled: true
"""
# Only driver_sources, all off: a project that only calls APIs.
API_ONLY = """driver_sources:
  - playwright:
      enabled: false
"""

TOKEN = "the-live-token-9"


class _Backend(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = json.dumps({"order": {"status": "shipped"}, "access_token": TOKEN}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def backend() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Backend)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _live(tmp_path, backend, config: str) -> Iterator[LiveController]:
    (tmp_path / "config.yaml").write_text(config)
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\nshop_user,asha\n")
    (tmp_path / "more").mkdir()
    (tmp_path / "more" / "elements.csv").write_text("Element_Name,Element_ID\nauth_button,//button[@id='auth']\n")
    (tmp_path / "api.yaml").write_text(
        "api:\n  collections:\n    shop:\n      name: Shop\n"
        f"      base_url: http://127.0.0.1:{backend.server_port}\n"
        "      apis:\n        order:\n          name: Read order\n          endpoint: /orders/1\n"
        "          request:\n            method: GET\n"
        "          expected_result:\n            extract:\n              order_status: $.order.status\n              access_token: $.access_token\n"
    )
    controller = LiveController(str(tmp_path))
    try:
        yield controller
    finally:
        controller.teardown()


def test_live_calls_a_project_api_and_keeps_its_extract(tmp_path, backend):
    pytest.importorskip("playwright", reason="the project uses headless playwright")
    with _live(tmp_path, backend, BROWSER) as controller:
        assert controller.run_keyword("invoke_api shop.order").status is ActionStatus.PASS
        assert controller.session.elements.get_first("order_status") == "shipped"
        controller.save("Order ships", "Check Order")

    saved = "".join(path.read_text() for path in tmp_path.rglob("*.csv"))
    elements = (tmp_path / "elements.csv").read_text()
    # /save keeps the recorded step and another file's element locator, but never writes a token the call returned.
    assert ("Check Order" in saved, "shipped" in elements, "auth_button,//button[@id='auth']" in elements, TOKEN in saved) == (True, True, True, False)


def test_live_runs_an_api_only_project_without_a_driver(tmp_path, backend):
    with _live(tmp_path, backend, API_ONLY) as controller:
        assert controller.run_keyword("invoke_api shop.order").status is ActionStatus.PASS
        assert controller.run_keyword("evaluate ${total} 2+3").status is ActionStatus.PASS
        assert (controller.session.elements.get_first("order_status"), controller.session.elements.get_first("total")) == ("shipped", "5")

        refused = controller.run_keyword("press_element Buy")
        assert refused.status is ActionStatus.FAIL
        assert "'press_element' needs a driver" in (refused.message or "")
        assert controller.natural_language_available() is False
        with pytest.raises(OpticsError, match="A screenshot needs a driver"):
            controller.capture_screenshot()
