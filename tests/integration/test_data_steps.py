"""The #data scenario: create an order through the API, wait until the backend says it shipped, and check the shipment it stored."""
import json
import sqlite3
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
_DATABASE = """\
databases:
  - sqlalchemy:
      enabled: true
      url: ${SHOP_DB_URL}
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
    database: str
    stores_shipment: bool
    authorizations: list[str | None]
    bodies: list[dict]


class _Shop(BaseHTTPRequestHandler):
    """An order is pending for its first two reads, then shipped, with one shipment row stored as it ships."""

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
        if self.server.reads == 3 and self.server.stores_shipment:
            with sqlite3.connect(self.server.database) as connection:
                connection.execute("INSERT INTO shipments (order_id) VALUES ('A-1')")
        self._reply(200, {"status": "shipped" if shipped else "pending", "count": 2 if shipped else None,
                          "active": shipped, "code": "123" if shipped else None})

    def log_message(self, *args):
        pass


@pytest.fixture
def shop(monkeypatch, tmp_path_factory):
    monkeypatch.setattr(polling, "POLL_INTERVAL_S", 0.01)
    server = _Server(("127.0.0.1", 0), _Shop)
    server.reads, server.authorizations, server.bodies = 0, [], []
    server.database, server.stores_shipment = str(tmp_path_factory.mktemp("shop") / "shop.db"), True
    with sqlite3.connect(server.database) as connection:
        connection.execute("CREATE TABLE shipments (id INTEGER PRIMARY KEY, order_id TEXT)")
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    monkeypatch.setenv("SHOP_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("SHOP_CREDS", TOKEN)
    monkeypatch.setenv("SHOP_DB_URL", f"sqlite:///{server.database}")
    yield server
    server.shutdown()


def _run(tmp_path, *steps: str, config: str = _CONFIG) -> tuple[bool, ET.Element]:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(config)
    (tmp_path / "api.yaml").write_text(_API)
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3,param_4\n"
        "Order Ships,Invoke API,shop.create_order,,,\n" + "".join(f"Order Ships,{step}\n" for step in steps)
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


_SHIPMENTS = "Assert Query,SELECT count(*) FROM shipments WHERE order_id = '${order_id}',1,timeout=0.3"


@pytest.mark.parametrize("stores_shipment, passed, failure", [
    (True, True, None),
    (False, False, ("E1003", "The query returned 0, expected 1")),
], ids=["shipment_stored", "api_says_shipped_but_no_shipment_row"])
def test_the_order_ships_and_its_shipment_is_stored_once(tmp_path, shop, stores_shipment, passed, failure):
    shop.stores_shipment = stores_shipment

    result, case = _run(tmp_path, "Assert API,shop.order,$.status,shipped,timeout=10", _SHIPMENTS, config=_CONFIG + _DATABASE)

    assert result is passed
    assert shop.reads == 3
    steps = {kw.get("name"): kw.get("status") for kw in case.iter("kw")}
    assert steps["Assert API"] == "PASS"
    assert steps["Assert Query"] == ("PASS" if passed else "FAIL")
    found = case.find("failure")
    assert (found is None) if failure is None else (found.get("code"), failure[1] in found.get("message", "")) == (failure[0], True)
    [query] = json.loads((tmp_path / "execution_output" / "db_queries.json").read_text())["queries"]
    assert (query["query"], query["status"]) == ("SELECT count(*) FROM shipments WHERE order_id = 'A-1'", "pass" if passed else "fail")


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
