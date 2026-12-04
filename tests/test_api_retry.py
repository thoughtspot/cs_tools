"""
Specification for the CS Tools HTTP retry policy.

cs_tools/api/_retry.py decides which failures are safe to retry. The rules:

- Errors raised before the request ever reaches ThoughtSpot (connect/pool
  timeouts) are always safe to retry.
- Transient errors raised after the request was sent (read timeouts, dropped
  connections) are ambiguous — the server may have already processed the
  request — so they are retried only for endpoints that are safe to re-send.
- Server-pressure statuses (429/502/503/504) follow the same idempotency rule:
  a gateway giving up does not mean the server stopped working on the request.
- Non-idempotent endpoints (TML import, Falcon data loads) are never re-sent;
  a duplicate send can create duplicate customer content.
- Waits between attempts are short, jittered, and capped. Each wait is slept
  while holding one of the transport's concurrency slots, so long waits would
  collapse throughput exactly when the server is struggling.
"""

from __future__ import annotations

from cs_tools.api import _retry
from cs_tools.api.client import RESTAPIClient
import httpx
import pytest
import tenacity

ANY_CLUSTER = "https://customer.thoughtspot.cloud"

# ENDPOINTS WHOSE REQUESTS ARE SAFE TO RE-SEND. MOST OF THE API SURFACE IS
# SEMANTICALLY READ-ONLY (POST-as-search), SO A RE-SENT REQUEST IS HARMLESS.
RETRY_SAFE_ENDPOINTS = [
    "api/rest/2.0/metadata/search",
    "api/rest/2.0/users/search",
    "api/rest/2.0/metadata/tml/export",
    "callosum/v1/tspublic/v1/security/metadata/permissions",
]

# NON-IDEMPOTENT ENDPOINTS. A TIMED-OUT REQUEST MAY STILL HAVE BEEN APPLIED
# SERVER-SIDE, SO RE-SENDING IT CAN DUPLICATE CUSTOMER CONTENT.
RETRY_UNSAFE_ENDPOINTS = [
    "api/rest/2.0/metadata/tml/import",
    "api/rest/2.0/metadata/tml/async/import",
    "ts_dataservice/v1/public/loads/fake-cycle-id",
]

# ERRORS WHERE THE SERVER MAY HAVE ALREADY PROCESSED THE REQUEST. RETRYING IS
# ONLY SAFE IF THE ENDPOINT IS IDEMPOTENT.
AMBIGUOUS_TRANSIENT_ERRORS = [
    httpx.ReadTimeout,
    httpx.ReadError,
    httpx.RemoteProtocolError,
]


def make_request(endpoint: str) -> httpx.Request:
    return httpx.Request("POST", f"{ANY_CLUSTER}/{endpoint}")


def make_error(error_type: type[httpx.TransportError], endpoint: str) -> httpx.TransportError:
    return error_type("transient network blip", request=make_request(endpoint))


def make_response(status_code: int, endpoint: str) -> httpx.Response:
    return httpx.Response(status_code=status_code, request=make_request(endpoint))


class TestTransientErrorPredicate:
    """Spec for _retry.request_errors_unless_importing_tml (retry on exception)."""

    @pytest.mark.parametrize("error_type", AMBIGUOUS_TRANSIENT_ERRORS)
    @pytest.mark.parametrize("endpoint", RETRY_SAFE_ENDPOINTS)
    def test_transient_errors_are_retried_on_retry_safe_endpoints(self, error_type, endpoint):
        error = make_error(error_type, endpoint)
        assert _retry.request_errors_unless_importing_tml(error) is True

    @pytest.mark.parametrize("error_type", AMBIGUOUS_TRANSIENT_ERRORS)
    @pytest.mark.parametrize("endpoint", RETRY_UNSAFE_ENDPOINTS)
    def test_ambiguous_errors_are_never_retried_on_retry_unsafe_endpoints(self, error_type, endpoint):
        error = make_error(error_type, endpoint)
        assert _retry.request_errors_unless_importing_tml(error) is False

    @pytest.mark.parametrize("endpoint", RETRY_SAFE_ENDPOINTS + RETRY_UNSAFE_ENDPOINTS)
    def test_connect_timeout_is_retried_everywhere(self, endpoint):
        # A ConnectTimeout MEANS THE REQUEST NEVER REACHED THE SERVER, SO THERE
        # IS NO IDEMPOTENCY CONCERN — SAFE TO RETRY EVEN FOR TML IMPORT.
        error = make_error(httpx.ConnectTimeout, endpoint)
        assert _retry.request_errors_unless_importing_tml(error) is True

    @pytest.mark.parametrize("endpoint", RETRY_SAFE_ENDPOINTS)
    def test_connect_errors_are_retried(self, endpoint):
        error = make_error(httpx.ConnectError, endpoint)
        assert _retry.request_errors_unless_importing_tml(error) is True

    @pytest.mark.parametrize(
        "error_type",
        [
            httpx.LocalProtocolError,  # WE BUILT A BAD REQUEST — RETRYING CANNOT HELP
            httpx.UnsupportedProtocol,  # CONFIGURATION ERROR — RETRYING CANNOT HELP
            httpx.TooManyRedirects,  # SERVER MISCONFIGURATION — RETRYING CANNOT HELP
        ],
    )
    def test_non_transient_errors_are_never_retried(self, error_type):
        error = make_error(error_type, "api/rest/2.0/metadata/search")
        assert _retry.request_errors_unless_importing_tml(error) is False


class TestServerPressurePredicate:
    """Spec for _retry.if_server_is_under_pressure (retry on response status)."""

    @pytest.mark.parametrize(
        "status_code",
        [
            httpx.codes.BAD_GATEWAY,  # 502
            httpx.codes.GATEWAY_TIMEOUT,  # 504
            httpx.codes.TOO_MANY_REQUESTS,  # 429
            httpx.codes.SERVICE_UNAVAILABLE,  # 503
        ],
    )
    @pytest.mark.parametrize("endpoint", RETRY_SAFE_ENDPOINTS)
    def test_pressure_statuses_are_retried_on_retry_safe_endpoints(self, status_code, endpoint):
        response = make_response(status_code, endpoint)
        assert _retry.if_server_is_under_pressure(response) is True

    @pytest.mark.parametrize(
        "status_code",
        [
            httpx.codes.BAD_GATEWAY,  # 502
            httpx.codes.GATEWAY_TIMEOUT,  # 504
        ],
    )
    @pytest.mark.parametrize("endpoint", RETRY_UNSAFE_ENDPOINTS)
    def test_ambiguous_pressure_statuses_are_never_retried_on_retry_unsafe_endpoints(self, status_code, endpoint):
        # A 502/504 MEANS A GATEWAY GAVE UP WAITING — THE SERVER MAY STILL
        # COMPLETE THE REQUEST. SAME DUPLICATION HAZARD AS A ReadTimeout.
        response = make_response(status_code, endpoint)
        assert _retry.if_server_is_under_pressure(response) is False

    @pytest.mark.parametrize("status_code", [200, 201, 204, 400, 401, 403, 404, 500])
    def test_ordinary_statuses_are_not_retried(self, status_code):
        # 4xx ARE CALLER ERRORS AND 500 IS TYPICALLY A REAL SERVER FAULT WITH A
        # DIAGNOSTIC BODY — BLINDLY RETRYING THEM HIDES THE ACTUAL PROBLEM.
        response = make_response(status_code, "api/rest/2.0/metadata/search")
        assert _retry.if_server_is_under_pressure(response) is False


GATEWAY_FAILURE_BODY = (
    b'{"error":{"message":{"debug":"request to https://localhost/callosum/v1/v2/metadata/search failed, reason: "}}}'
)


class TestGatewayFailurePredicate:
    """
    The REST API front end answers 400, not 502, when it cannot reach callosum. Such a 400 is retried like a 502.

    Every other 400 is a caller error and is not.
    """

    @staticmethod
    def make_400(body: bytes, endpoint: str = "api/rest/2.0/metadata/search") -> httpx.Response:
        return httpx.Response(status_code=400, content=body, request=make_request(endpoint))

    @pytest.mark.parametrize("endpoint", RETRY_SAFE_ENDPOINTS)
    def test_a_gateway_failure_is_retried_on_retry_safe_endpoints(self, endpoint):
        response = self.make_400(GATEWAY_FAILURE_BODY, endpoint)
        assert _retry.if_server_is_under_pressure(response) is True

    @pytest.mark.parametrize("endpoint", RETRY_UNSAFE_ENDPOINTS)
    def test_a_gateway_failure_is_never_retried_on_retry_unsafe_endpoints(self, endpoint):
        # LIKE A 502, THE SERVER MAY HAVE STARTED ON THE REQUEST.
        response = self.make_400(GATEWAY_FAILURE_BODY, endpoint)
        assert _retry.if_server_is_under_pressure(response) is False

    @pytest.mark.parametrize(
        "body",
        [
            b'{"error":{"message":"Invalid identifier: not-a-guid"}}',
            b"",
        ],
    )
    def test_an_ordinary_400_is_not_retried(self, body):
        assert _retry.if_server_is_under_pressure(self.make_400(body)) is False

    def test_an_unread_400_is_not_retried(self):
        stream = httpx.ByteStream(GATEWAY_FAILURE_BODY)
        response = httpx.Response(status_code=400, stream=stream, request=make_request("api/rest/2.0/metadata/search"))
        assert _retry.if_server_is_under_pressure(response) is False

    def test_the_client_retries_a_gateway_failure_until_it_succeeds(self):
        import asyncio

        answers = iter([400, 200])
        sent: list[httpx.Request] = []

        def server(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            status = next(answers)
            # STREAMED, AS THE REAL TRANSPORT ANSWERS: THE BODY IS NOT READ UNTIL SOMETHING READS IT.
            body = GATEWAY_FAILURE_BODY if status == 400 else b"[]"
            return httpx.Response(status, stream=httpx.ByteStream(body))

        client = RESTAPIClient(base_url=ANY_CLUSTER, wrapped_transport=httpx.MockTransport(server))

        async def do_not_sleep(seconds: float) -> None:  # noqa: ARG001
            return None

        client._transport.retrier.sleep = do_not_sleep  # type: ignore[union-attr]

        async def scenario() -> httpx.Response:
            return await client.metadata_search(guid="", metadata=[{"type": "LOGICAL_COLUMN", "identifier": "c"}])

        response = asyncio.run(scenario())

        assert response.status_code == 200
        assert len(sent) == 2


class TestBackoffPolicy:
    """Spec for the retry policy RESTAPIClient wires into its transport."""

    @pytest.fixture(scope="class")
    @staticmethod
    def retry_policy() -> tenacity.AsyncRetrying:
        client = RESTAPIClient(base_url=ANY_CLUSTER)
        return client._transport.retrier  # type: ignore[union-attr]

    @staticmethod
    def wait_before_attempt(policy: tenacity.AsyncRetrying, attempt_number: int) -> float:
        state = tenacity.RetryCallState(retry_object=policy, fn=None, args=(), kwargs={})
        state.attempt_number = attempt_number
        return policy.wait(state)

    def test_first_retry_is_prompt(self, retry_policy):
        # TRANSIENT BLIPS RESOLVE IN MILLISECONDS-TO-SECONDS.
        assert self.wait_before_attempt(retry_policy, attempt_number=1) <= 5.0

    @pytest.mark.parametrize("attempt_number", [1, 2, 3, 4, 5])
    def test_backoff_is_capped(self, retry_policy, attempt_number):
        assert self.wait_before_attempt(retry_policy, attempt_number) <= 30.0

    def test_gives_up_eventually(self, retry_policy):
        state = tenacity.RetryCallState(retry_object=retry_policy, fn=None, args=(), kwargs={})
        state.attempt_number = 10
        assert retry_policy.stop(state) is True

    @staticmethod
    def state_after_response(policy: tenacity.AsyncRetrying, attempt_number: int, response: httpx.Response):
        state = tenacity.RetryCallState(retry_object=policy, fn=None, args=(), kwargs={})
        state.attempt_number = attempt_number
        state.set_result(response)
        return state

    def test_retry_after_is_honoured_when_rate_limited(self, retry_policy):
        # A 429 MAY SAY HOW LONG TO BACK OFF. RETRYING SOONER THAN THAT ONLY BURNS AN ATTEMPT.
        response = make_response(429, "api/rest/2.0/security/metadata/fetch-permissions")
        response.headers["Retry-After"] = "7"
        state = self.state_after_response(retry_policy, attempt_number=1, response=response)
        assert retry_policy.wait(state) >= 7.0

    def test_retry_after_is_still_capped(self, retry_policy):
        # THE WAIT HOLDS A CONCURRENCY SLOT, SO EVEN A SERVER-SUPPLIED WAIT STAYS BOUNDED.
        response = make_response(429, "api/rest/2.0/security/metadata/fetch-permissions")
        response.headers["Retry-After"] = "600"
        state = self.state_after_response(retry_policy, attempt_number=1, response=response)
        assert retry_policy.wait(state) <= 30.0

    def test_unparseable_retry_after_falls_back_to_backoff(self, retry_policy):
        response = make_response(429, "api/rest/2.0/security/metadata/fetch-permissions")
        response.headers["Retry-After"] = "Wed, 21 Oct 2015 07:28:00 GMT"
        state = self.state_after_response(retry_policy, attempt_number=1, response=response)
        assert 0.0 <= retry_policy.wait(state) <= 30.0

    def test_rate_limited_requests_are_given_more_attempts(self, retry_policy):
        # A RATE LIMIT IS A BUDGET, NOT A FAULT: THE REQUEST WILL SUCCEED ONCE THE WINDOW
        # ROLLS OVER, SO IT EARNS MORE PATIENCE THAN A GATEWAY ERROR.
        rate_limited = make_response(429, "api/rest/2.0/security/metadata/fetch-permissions")
        state = self.state_after_response(retry_policy, attempt_number=3, response=rate_limited)
        assert retry_policy.stop(state) is False

        state = self.state_after_response(retry_policy, attempt_number=6, response=rate_limited)
        assert retry_policy.stop(state) is True

    def test_other_pressure_statuses_keep_the_short_attempt_cap(self, retry_policy):
        unavailable = make_response(503, "api/rest/2.0/metadata/search")
        state = self.state_after_response(retry_policy, attempt_number=3, response=unavailable)
        assert retry_policy.stop(state) is True
