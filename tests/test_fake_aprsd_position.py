"""The fake aprsd must be as strict as the real contract (aprsd docs/api.md, own-position
section, api.py and position/manager.py), or the client tests would prove nothing."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from tests.fake_aprsd_position import TOKEN, FakePositionAprsd


@pytest.fixture
def aprsd():
    with FakePositionAprsd() as srv:
        yield srv


def put(srv, body, content_type="application/json", raw: bytes | None = None):
    data = raw if raw is not None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(
        f"{srv.url}/v1/position/selection", data=data, method="PUT", headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def get(srv):
    req = urllib.request.Request(
        f"{srv.url}/v1/position", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


class TestRefusals:
    def test_a_missing_or_wrong_content_type_is_415(self, aprsd):
        assert put(aprsd, {"mode": "auto"}, content_type="")[0] == 415
        assert put(aprsd, {"mode": "auto"}, content_type="text/plain")[0] == 415
        assert (
            put(aprsd, {"mode": "auto"}, content_type="application/json; charset=utf-8")[0] == 200
        )
        assert aprsd.mode == "auto"

    def test_a_body_that_is_not_an_object_is_400(self, aprsd):
        assert put(aprsd, None, raw=b"[1]")[0] == 400
        assert put(aprsd, None, raw=b"not json")[0] == 400

    @pytest.mark.parametrize(
        "body",
        [
            {"mode": "auto", "source": "tbeam"},
            {"mode": "pinned", "source": "tbeam", "preference": ["tbeam"]},
            {"mode": "pinned"},
            {"mode": "pinned", "source": 5},
            {"mode": "auto", "extra": 1},
            {"mode": "teleport"},
            {},
            {"mode": "auto", "preference": ["tbeam", "tbeam"]},
            {"mode": "auto", "preference": ["nope"]},
            {"mode": "auto", "preference": "tbeam"},
            {"mode": "auto", "preference": [["tbeam"]]},
        ],
    )
    def test_every_malformed_selection_is_422_and_changes_nothing(self, aprsd, body):
        before = (aprsd.mode, aprsd.pinned, list(aprsd.preference))
        status, payload = put(aprsd, body)
        assert status == 422 and payload["error"]["code"] == "invalid_request"
        assert (aprsd.mode, aprsd.pinned, aprsd.preference) == before

    def test_no_sources_is_409(self, aprsd):
        aprsd.providers.clear()
        assert put(aprsd, {"mode": "auto"})[0] == 409

    def test_an_aprsd_without_the_route_answers_404_with_an_empty_object(self, aprsd):
        aprsd.selection_route = False
        assert put(aprsd, {"mode": "auto"}) == (404, {})


class TestAccepted:
    def test_names_left_out_follow_in_the_configured_order(self, aprsd):
        assert put(aprsd, {"mode": "auto", "preference": ["fixed"]})[0] == 200
        assert aprsd.preference == ["fixed", "tbeam", "lilygo"]

    def test_an_empty_preference_restores_the_configured_order(self, aprsd):
        put(aprsd, {"mode": "auto", "preference": ["fixed", "lilygo"]})
        assert aprsd.preference == ["fixed", "lilygo", "tbeam"]
        put(aprsd, {"mode": "auto", "preference": []})
        assert aprsd.preference == ["tbeam", "lilygo", "fixed"]

    def test_auto_without_a_preference_keeps_the_current_order(self, aprsd):
        put(aprsd, {"mode": "auto", "preference": ["fixed"]})
        put(aprsd, {"mode": "auto"})
        assert aprsd.preference == ["fixed", "tbeam", "lilygo"]

    def test_pinning_leaves_the_preference_alone_and_the_answer_is_the_new_state(self, aprsd):
        status, body = put(aprsd, {"mode": "pinned", "source": "lilygo"})
        assert status == 200 and body["selection"]["mode"] == "pinned"
        assert body["selection"]["pinned"] == "lilygo"
        assert body["selection"]["preference"] == ["tbeam", "lilygo", "fixed"]

    def test_a_successful_selection_clears_the_note(self, aprsd):
        aprsd.note = "pinned source 'x' no longer configured; reverted to auto"
        assert get(aprsd)["selection"]["note"]
        put(aprsd, {"mode": "auto"})
        assert get(aprsd)["selection"]["note"] is None


class TestShapes:
    def test_providers_follow_the_preference_order_and_mode_equals_type(self, aprsd):
        put(aprsd, {"mode": "auto", "preference": ["fixed", "lilygo", "tbeam"]})
        providers = get(aprsd)["providers"]
        assert [p["name"] for p in providers] == ["fixed", "lilygo", "tbeam"]
        assert all(p["mode"] == p["type"] for p in providers)
