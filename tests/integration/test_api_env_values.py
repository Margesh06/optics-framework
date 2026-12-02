"""An API file reads ${ENV:NAME}, so one suite runs against another backend by changing the environment."""
import json
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

TOKEN = "the-env-token-7"

_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
file_log: true
log_level: DEBUG
"""


class _Server(ThreadingHTTPServer):
    received: list[tuple[str, str | None]]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self):
        self.server.received.append((self.path, self.headers.get("Authorization")))
        payload = json.dumps({"status": "shipped"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = _Server(("127.0.0.1", 0), _Backend)
    server.received = []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _run(tmp_path) -> dict[str, ET.Element]:
    collection = {
        "name": "Shop",
        "base_url": "${ENV:SHOP_API_URL}",
        "global_headers": {"Authorization": "Bearer ${ENV:SHOP_API_TOKEN}"},
        "apis": {"order": {
            "name": "Read order",
            "endpoint": "${ENV:SHOP_ORDER_PATH:-/orders/1}",
            "request": {"method": "GET"},
            "expected_result": {"expected_status": 200, "extract": {"order_status": "$.status"}},
        }},
    }
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"shop": collection}}}))
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nCheck Order,Invoke API,shop.order\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nOrder ships,Check Order\n")
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {case.get("name"): case for case in suite.findall("testcase")}


@pytest.mark.parametrize(("order_path", "sent_path"), [(None, "/orders/1"), ("/orders/2", "/orders/2")], ids=["default", "set"])
def test_an_api_file_calls_the_backend_its_environment_names(tmp_path, backend, monkeypatch, order_path, sent_path):
    monkeypatch.setenv("SHOP_API_URL", f"http://127.0.0.1:{backend.server_port}")
    monkeypatch.setenv("SHOP_API_TOKEN", TOKEN)
    if order_path is None:
        monkeypatch.delenv("SHOP_ORDER_PATH", raising=False)
    else:
        monkeypatch.setenv("SHOP_ORDER_PATH", order_path)

    cases = _run(tmp_path)

    assert cases["Order ships"].find("failure") is None
    assert backend.received == [(sent_path, f"Bearer {TOKEN}")]
    written = [path.read_text(errors="replace") for path in (tmp_path / "execution_output").rglob("*")
               if path.is_file() and not path.name.startswith("api_details.")]
    assert [text for text in written if TOKEN in text] == []


def test_an_unset_environment_value_fails_the_step_and_names_it(tmp_path, backend, monkeypatch):
    monkeypatch.delenv("SHOP_API_URL", raising=False)
    monkeypatch.setenv("SHOP_API_TOKEN", TOKEN)

    failure = _run(tmp_path)["Order ships"].find("failure")

    assert failure is not None
    assert failure.get("code") == "E0501"
    assert "The API file uses ${SHOP_API_URL}, but the SHOP_API_URL environment variable is not set or is empty." in failure.get("message", "")
    assert backend.received == []
