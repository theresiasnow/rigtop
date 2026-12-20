"""The fake aprsd must be as strict as the real contract (aprsd docs/api.md, own-position
section, api.py and position/manager.py), or the client tests would prove nothing."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import timedelta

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


def post(srv, body, content_type="application/json", raw: bytes | None = None):
    data = raw if raw is not None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(
        f"{srv.url}/v1/position", data=data, method="POST", headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def fix(srv, **over) -> dict:
    body = {
        "lat": 59.1,
        "lon": 18.6,
        "time": srv.wall().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "ic705",
        "kind": "local",
    }
    return {**body, **over}


def code(result) -> str:
    return result[1]["error"]["code"]


class TestPostPosition:
    """POST /v1/position as aprsd's PositionManager.accept_local answers it."""

    def test_a_valid_fix_is_accepted_and_held(self, aprsd):
        status, body = post(aprsd, fix(aprsd, alt=12.5))
        assert status == 200 and body["accepted"] is True and body["source"] == "ic705"
        assert aprsd.held["ic705"]["alt"] == 12.5

    def test_the_token_and_content_type_are_required(self, aprsd):
        assert post(aprsd, fix(aprsd), content_type="")[0] == 415
        req = urllib.request.Request(
            f"{aprsd.url}/v1/position", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"},
        )  # fmt: skip
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=5)
        assert caught.value.code == 401

    @pytest.mark.parametrize("raw", [b"[1]", b"nope", b'{"lat": NaN}', b'{"lat": Infinity}'])
    def test_a_body_that_is_not_a_json_object_is_400(self, aprsd, raw):
        result = post(aprsd, None, raw=raw)
        assert result[0] == 400 and code(result) == "invalid_json"

    def test_unknown_and_missing_fields_are_422_invalid_request(self, aprsd):
        assert code(post(aprsd, fix(aprsd, extra=1))) == "invalid_request"
        body = fix(aprsd)
        del body["kind"]
        assert code(post(aprsd, body)) == "invalid_request"
        assert code(post(aprsd, fix(aprsd, kind="remote"))) == "invalid_request"

    @pytest.mark.parametrize(
        "over",
        [
            {"lat": "59"},
            {"lon": True},
            {"lat": None},
            {"alt": "1"},
            {"lat": 10**400},
        ],
    )
    def test_numbers_must_be_finite_json_numbers(self, aprsd, over):
        result = post(aprsd, None, raw=json.dumps(fix(aprsd, **over)).encode())
        assert (result[0], code(result)) == (422, "invalid_request")

    def test_a_number_too_big_for_a_float_reads_as_infinity_not_as_bad_json(self, aprsd):
        raw = json.dumps(fix(aprsd)).replace('"lat": 59.1', '"lat": 1e999').encode()
        result = post(aprsd, None, raw=raw)
        assert (result[0], code(result)) == (422, "invalid_request")

    @pytest.mark.parametrize(
        "t", ["", "yesterday", "2026-12-20T12:00:00", "2026-12-20T12:00:00+01:00"]
    )
    def test_time_must_be_utc_iso(self, aprsd, t):
        assert code(post(aprsd, fix(aprsd, time=t))) == "invalid_request"

    @pytest.mark.parametrize("source", ["phone", "static", "rigctld", "IC705"])
    def test_a_source_that_is_not_an_enabled_api_source_is_409(self, aprsd, source):
        result = post(aprsd, fix(aprsd, source=source))
        assert (result[0], code(result)) == (409, "source_not_accepting")

    def test_a_source_that_is_not_a_string_is_422(self, aprsd):
        assert post(aprsd, fix(aprsd, source=5))[0] == 422

    @pytest.mark.parametrize(
        "over",
        [
            {"lat": 91.0},
            {"lon": -181.0},
            {"lat": 0.0, "lon": 0.0},
            {"alt": -1000.5},
            {"alt": 1e5 + 1},
        ],
    )
    def test_an_implausible_position_is_422_invalid_fix(self, aprsd, over):
        result = post(aprsd, fix(aprsd, **over))
        assert (result[0], code(result)) == (422, "invalid_fix")

    def test_the_altitude_limits_are_inclusive_and_alt_may_be_omitted_or_null(self, aprsd):
        assert post(aprsd, fix(aprsd, alt=-1000.0))[0] == 200
        assert post(aprsd, fix(aprsd, alt=100000.0))[0] == 200
        assert post(aprsd, fix(aprsd, alt=None))[0] == 200

    def test_a_future_or_stale_fix_is_422(self, aprsd):
        now = aprsd.wall()
        for delta in (30, -31):
            t = (now + timedelta(seconds=delta)).strftime("%Y-%m-%dT%H:%M:%SZ")
            assert post(aprsd, fix(aprsd, time=t))[0] == 422
        t = (now + timedelta(seconds=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert post(aprsd, fix(aprsd, time=t))[0] == 200  # inside clock_skew

    def test_a_fix_older_than_the_held_one_is_refused_but_keeps_it(self, aprsd):
        now = aprsd.wall()
        newer = (now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        older = (now - timedelta(seconds=9)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert post(aprsd, fix(aprsd, time=newer, lat=10.0))[0] == 200
        assert post(aprsd, fix(aprsd, time=older, lat=20.0))[0] == 422
        assert aprsd.held["ic705"]["lat"] == 10.0
        assert post(aprsd, fix(aprsd, time=newer, lat=30.0))[0] == 200  # equal time is fine

    def test_a_post_rejected_for_its_content_drops_the_earlier_fix(self, aprsd):
        assert post(aprsd, fix(aprsd))[0] == 200
        assert post(aprsd, fix(aprsd, lat=0.0, lon=0.0))[0] == 422
        assert "ic705" not in aprsd.held

    def test_no_api_source_at_all_is_409(self, aprsd):
        aprsd.api_sources = set()
        assert code(post(aprsd, fix(aprsd))) == "source_not_accepting"

    def test_posts_are_recorded_for_the_tests(self, aprsd):
        post(aprsd, fix(aprsd))
        assert [b["source"] for b in aprsd.posts()] == ["ic705"]
