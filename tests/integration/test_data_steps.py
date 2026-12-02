"""The #data scenario: create an order through the API, then wait until the backend says it shipped."""
import json
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common import polling
from optics_framework.helper.execute import run_project

TOKEN = "the-shop-api-token"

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
_API = """\
api:
  collections:
    shop:
      name: Shop
      base_url: ${ENV:SHOP_API_URL}
      global_headers:
        Authorization: Bearer ${ENV:SHOP_CREDS}
      apis:
        create_order:
          name: Create order
          endpoint: /orders
          request:
            method: POST
            body: {sku: tee, note: "$${not_a_variable}"}
          expected_result:
            expected_status: 201
            extract:
              order_id: $.id
        order:
          name: Read order
          endpoint: /orders/${order_id}
          request:
            method: GET
"""


class _Server(ThreadingHTTPServer):
    reads: int
    authorizations: list[str | None]
    bodies: list[dict]


class _Shop(BaseHTTPRequestHandler):
    """An order is pending for its first two reads, then shipped."""

    server: _Server

    def _reply(self, status: int, answer: dict) -> None:
        payload = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self.server.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.server.authorizations.append(self.headers.get("Authorization"))
        self._reply(201, {"id": "A-1"})

    def do_GET(self):
        self.server.reads += 1
        self.server.authorizations.append(self.headers.get("Authorization"))
        shipped = self.server.reads > 2
        self._reply(200, {"status": "shipped" if shipped else "pending", "count": 2 if shipped else None,
                          "active": shipped, "code": "123" if shipped else None})

    def log_message(self, *args):
        pass


@pytest.fixture
def shop(monkeypatch):
    monkeypatch.setattr(polling, "POLL_INTERVAL_S", 0.01)
    server = _Server(("127.0.0.1", 0), _Shop)
    server.reads, server.authorizations, server.bodies = 0, [], []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    monkeypatch.setenv("SHOP_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("SHOP_CREDS", TOKEN)
    yield server
    server.shutdown()


def _run(tmp_path, wait_step: str) -> tuple[bool, ET.Element]:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(_API)
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3,param_4\n"
        "Order Ships,Invoke API,shop.create_order,,,\n"
        f"Order Ships,{wait_step}\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nOrder ships,Order Ships\n")
    passed = run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return passed, suite.find("testcase")


def test_a_step_waits_until_the_backend_ships_the_order(tmp_path, shop):
    passed, _ = _run(tmp_path, "Assert API,shop.order,$.status,shipped,timeout=10")

    assert passed is True
    assert shop.reads == 3
    assert shop.authorizations == [f"Bearer {TOKEN}"] * 4
    assert shop.bodies == [{"sku": "tee", "note": "${not_a_variable}"}]
    written = {path.name: path.read_text(errors="replace") for path in (tmp_path / "execution_output").rglob("*") if path.is_file()}
    assert {"api_details.log", "api_details.har", "internal_logs.log"} <= written.keys()
    assert [name for name, text in written.items() if TOKEN in text] == []


@pytest.mark.parametrize("path, expected", [
    ("status", "shipped"),
    ("$.status", "$ == 'shipped'"),
    ("$.count", ">= 1"),
    ("$.count", "$ >= 1"),
    ("$.active", "true"),
    ("$.code", "123"),
], ids=["value", "condition", "comparison_waits_through_null", "condition_waits_through_null", "json_true", "number_as_text"])
def test_an_expectation_matches_once_the_backend_catches_up(tmp_path, shop, path, expected):
    passed, _ = _run(tmp_path, f"Assert API,shop.order,{path},{expected},timeout=10")

    assert passed is True
    assert shop.reads == 3


@pytest.mark.parametrize("step, code, message, reads", [
    ("Assert API,shop.order,status,delivered,timeout=0.2", "E0401", "did not match delivered in 0.2s", None),
    ("Assert API,shop.create_order,$.id,A-1,timeout=1", "E0403", "Assert API repeats 'shop.create_order', a POST call", 0),
    ("Assert API,shop.order,$.status,shipped,timeout=inf", "E0403", "timeout must be a number of seconds, 0 or more, got 'inf'", 0),
    ("Assert API,shop.order,$.status[,shipped,timeout=1", "E0403", "'$.status[' is not a valid JSONPath", 0),
    ("Assert API,shop.order,$.status,$5,timeout=1", "E0403", "'$5' is not a condition on $", 0),
], ids=["gives_up", "never_repeats_a_post", "infinite_timeout", "bad_jsonpath", "not_a_condition"])
def test_a_wait_that_cannot_succeed_fails_with_why(tmp_path, shop, step, code, message, reads):
    passed, case = _run(tmp_path, step)

    assert passed is False
    failure = case.find("failure")
    assert failure is not None
    assert failure.get("code") == code
    assert message in failure.get("message", "")
    assert reads is None or shop.reads == reads


def test_an_unset_environment_value_is_named(tmp_path, shop, monkeypatch):
    monkeypatch.delenv("SHOP_CREDS")
    passed, case = _run(tmp_path, "Assert API,shop.order,$.status,shipped,timeout=1")

    assert passed is False
    failure = case.find("failure")
    assert failure is not None
    assert failure.get("code") == "E0501"
    assert "The API file uses ${SHOP_CREDS}, but the SHOP_CREDS environment variable is not set or is empty." in failure.get("message", "")
