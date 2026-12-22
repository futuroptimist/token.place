"""Focused route wiring coverage for the in-memory API-v1 relay state store."""

import json
import os
import subprocess
import sys
import textwrap
import threading
from unittest.mock import Mock

import pytest

import relay
from relay_state_store import EligibilitySnapshot, RelayStateStoreError
from valkey_relay_state import (
    ValkeyRegistrationStore,
    ValkeySchemaIncompatibleError,
    ValkeyUnavailableError,
)


@pytest.mark.parametrize("handler_path", ["installed", "serve"])
@pytest.mark.parametrize("pthread_sigmask", [True, False])
def test_real_shutdown_signals_do_not_deadlock_admission(
    handler_path, pthread_sigmask
):
    """Exercise both production handlers in a bounded child process."""

    program = textwrap.dedent(
        f"""
        import os
        import signal
        import threading
        import time

        # A signal's registered Python-level handler only actually runs when
        # the interpreter returns to bytecode dispatch on the main thread.
        # If the OS delivers the underlying signal to a different thread
        # than the one blocked in threading.Event.wait(), that blocking
        # C-level wait is not interrupted and can consume its entire
        # timeout before the handler ever runs. A bounded poll that
        # repeatedly yields back to Python bytecode does not have this
        # blind spot, so every checkpoint below observes progress this way
        # instead of via a single blocking wait().
        def _wait_bounded(predicate, timeout=2.0, interval=0.005):
            deadline = time.monotonic() + timeout
            while True:
                if predicate():
                    return True
                if time.monotonic() >= deadline:
                    return predicate()
                time.sleep(interval)

        chained = []
        chained_seen = set()
        chained_event = threading.Event()
        def _record_chain(signum, frame):
            chained.append(signum)
            chained_seen.add(signum)
            if {{signal.SIGTERM, signal.SIGINT}} <= chained_seen:
                chained_event.set()
        signal.signal(signal.SIGTERM, _record_chain)
        signal.signal(signal.SIGINT, _record_chain)
        import relay

        if not {pthread_sigmask!r}:
            relay.signal.pthread_sigmask = None

        drain_complete = threading.Event()
        _original_begin_draining = relay._begin_draining
        def _begin_draining_traced():
            result = _original_begin_draining()
            drain_complete.set()
            return result
        relay._begin_draining = _begin_draining_traced

        client = relay.app.test_client()
        registration = client.post('/api/v1/relay/servers/register', json={{
            'server_public_key': 'signal-node',
            'capabilities': {{'supported_model_ids': ['qwen3-8b-instruct'],
                'active_context_tier': '8k-fast',
                'maximum_total_context_tokens': 8192,
                'default_output_token_reservation': 1024,
                'maximum_output_tokens': 1024, 'max_concurrency': 1}},
        }}).get_json()
        selection = client.get('/api/v1/relay/servers/next', query_string={{
            'client_public_key': 'signal-client', 'request_id': 'accepted',
            'cancel_token': 'signal-cancel',
        }}).get_json()
        response = client.post('/api/v1/relay/requests', json={{
            'server_public_key': 'signal-node',
            'client_public_key': 'signal-client', 'request_id': 'accepted',
            'cancel_token': 'signal-cancel',
            'reservation_token': selection['reservation_token'],
            'request_deadline_epoch': selection['request_deadline_epoch'],
            'protocol': 'tokenplace_api_v1_relay_e2ee', 'version': 1,
            'ciphertext': 'sealed', 'cipherkey': 'key', 'iv': 'iv',
        }})
        assert response.status_code == 200

        sent = threading.Event()
        def send_signals():
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGINT)
            sent.set()

        class Server:
            def serve_forever(self):
                with relay._admission_gate():
                    sender = threading.Thread(target=send_signals)
                    sender.start()
                    assert sent.wait(2)
                    sender.join()
            def shutdown(self):
                self.stopped.set()
            stopped = threading.Event()

        server = Server()
        if {handler_path!r} == 'serve':
            relay.make_server = lambda *args, **kwargs: server
            relay.serve('127.0.0.1', 0)
            # The fake server can return before Python dispatches the signal.
            # Keep yielding bytecode until its asynchronous shutdown is observed.
            assert _wait_bounded(server.stopped.is_set)
        else:
            with relay._admission_gate():
                sender = threading.Thread(target=send_signals)
                sender.start()
                assert sent.wait(2)
                sender.join()

        if {handler_path!r} == 'installed':
            assert _wait_bounded(chained_event.is_set)
        assert _wait_bounded(drain_complete.is_set)
        assert relay.DRAINING.wait(2)
        denied = client.get('/api/v1/relay/servers/next', query_string={{
            'client_public_key': 'late-client', 'request_id': 'late',
        }})
        assert denied.status_code == 503
        poll = client.post('/api/v1/relay/servers/poll', json={{
            'server_public_key': 'signal-node',
            'control_credential': registration['control_credential'],
        }})
        assert poll.status_code == 200
        assert poll.get_json()['message'] == 'No requests available'
        assert len(relay._api_v1_store().queued_requests('signal-node')) == 1
        if {handler_path!r} == 'installed':
            assert sorted(chained) == sorted([signal.SIGTERM, signal.SIGINT])
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", program],
        cwd=os.fspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_signal_checkpoint_bounded_poll_observes_cross_thread_delivery():
    """Bounded polling reliably observes a signal handled on another thread.

    Python only runs a registered signal handler on the real main thread's
    own bytecode-dispatch loop -- no other thread's activity can trigger it.
    A single blocking threading.Event.wait() call is not guaranteed to
    observe delivery promptly: if the OS delivers the underlying signal to a
    *different* thread than the one blocked in wait(), whether the handler
    manages to run before that wait's timeout elapses depends on exactly
    what the main thread happens to be doing in between -- which cannot be
    controlled or forced one way or the other from outside (an earlier
    version of this test tried to force the old pattern to fail on every
    run; the reviewer proved that assumption wrong with a scheduling
    variation where delivery legitimately raced ahead and the old pattern
    succeeded instead -- a real, valid outcome, not a bug to paper over).
    So this test does not attempt to characterize the old pattern's
    behavior at all; it verifies the bounded-poll replacement directly,
    under conditions whose *ordering* is deterministic by construction
    (not by timing), plus the genuinely-missing-progress case.
    """

    program = textwrap.dedent(
        """
        import signal
        import threading
        import time

        SIG = signal.SIGUSR1
        progress = threading.Event()

        def _on_signal(signum, frame):
            progress.set()

        signal.signal(SIG, _on_signal)

        def _wait_bounded(predicate, timeout, interval=0.005):
            deadline = time.monotonic() + timeout
            while True:
                if predicate():
                    return True
                if time.monotonic() >= deadline:
                    return predicate()
                time.sleep(interval)

        def _prepare_delivery():
            # Block SIG on a worker thread and queue it there via
            # pthread_kill: POSIX semantics mean a signal sent to a thread
            # that has it blocked is queued pending-for-that-thread only,
            # not delivered anywhere, until that thread itself unblocks it.
            # This lets the caller control exactly when delivery becomes
            # *possible*, independent of when it's actually observed.
            worker_ready = threading.Event()
            release = threading.Event()
            state = {}

            def worker():
                signal.pthread_sigmask(signal.SIG_BLOCK, {SIG})
                state['tid'] = threading.get_ident()
                worker_ready.set()
                release.wait()
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {SIG})

            thread = threading.Thread(target=worker, daemon=False)
            thread.start()
            worker_ready.wait()
            signal.pthread_kill(state['tid'], SIG)
            return thread, release

        # Case 1: progress already observed before entry -- the trivial
        # but necessary baseline.
        progress.set()
        assert _wait_bounded(progress.is_set, timeout=0.2) is True
        progress.clear()

        # Case 2: cross-thread delivery released *during* observation. The
        # worker is only released from inside the predicate itself, on its
        # first invocation -- i.e. only once _wait_bounded's polling loop
        # has actually begun calling it. This establishes "delivery happens
        # while polling is already underway" through real code ordering
        # (the release call cannot execute before the predicate is called,
        # and the predicate is only called from inside the loop), not
        # through a sleep or any assumption about scheduling speed.
        worker_thread, release = _prepare_delivery()
        released = {"done": False}

        def _predicate():
            if not released["done"]:
                released["done"] = True
                release.set()
            return progress.is_set()

        result = _wait_bounded(_predicate, timeout=2.0)
        worker_thread.join(timeout=2)
        assert result is True, (
            "bounded polling should observe cross-thread signal delivery "
            "released during observation, within its bound"
        )
        assert progress.is_set()

        # Missing progress must still correctly fail within its bound -- the
        # checkpoint must not become a trivial always-True check.
        miss_start = time.monotonic()
        miss_result = _wait_bounded(lambda: False, timeout=0.2)
        miss_elapsed = time.monotonic() - miss_start
        assert miss_result is False
        assert miss_elapsed >= 0.19
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _queue_for_owner(client, *, request_id="control-request"):
    node = "control-node"
    client_key = "control-client"
    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": node,
        "capabilities": {"supported_model_ids": ["qwen3-8b-instruct"], "active_context_tier": "8k-fast",
                         "maximum_total_context_tokens": 8192, "default_output_token_reservation": 1024,
                         "maximum_output_tokens": 1024, "max_concurrency": 1},
    }).get_json()
    selection = client.get("/api/v1/relay/servers/next", query_string={
        "client_public_key": client_key, "request_id": request_id, "cancel_token": "control-cancel",
    }).get_json()
    assert client.post("/api/v1/relay/requests", json={
        "server_public_key": node, "client_public_key": client_key, "request_id": request_id,
        "cancel_token": "control-cancel", "reservation_token": selection["reservation_token"],
        "request_deadline_epoch": selection["request_deadline_epoch"],
        "protocol": "tokenplace_api_v1_relay_e2ee", "version": 1,
        "ciphertext": "sealed-request", "cipherkey": "sealed-key", "iv": "sealed-iv",
    }).status_code == 200
    queued = relay._api_v1_store().queued_requests(node)[0]
    return node, registration["control_credential"], queued, selection["reservation_token"]


def _claim_for_control(client, *, request_id="control-request"):
    node, credential, queued, reservation_token = _queue_for_owner(
        client, request_id=request_id
    )
    poll = client.post("/api/v1/relay/servers/poll", json={
        "server_public_key": node, "control_credential": credential,
    }).get_json()
    claim = relay._api_v1_store().active_claims(node)[0]
    return node, credential, poll, (queued, claim, reservation_token)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ValkeyUnavailableError("secret backend address"), "state_backend_unavailable"),
        (ValkeySchemaIncompatibleError("secret schema key"), "state_schema_incompatible"),
    ],
)
def test_healthz_valkey_readiness_fails_closed_before_protocol_reads(
    monkeypatch, failure, code
):
    store = object.__new__(ValkeyRegistrationStore)
    readiness = Mock(side_effect=failure)
    store.readiness = readiness
    protocol_read = Mock(side_effect=AssertionError("protocol state must not be read"))
    store.list = protocol_read
    monkeypatch.setattr(relay, "_api_v1_store", lambda: store)
    client = relay.app.test_client()

    response = client.get("/healthz")

    assert response.status_code == 503
    assert response.get_json()["error"]["code"] == code
    assert b"secret" not in response.data
    readiness.assert_called_once_with()
    protocol_read.assert_not_called()


def test_healthz_memory_snapshot_filters_without_reaping():
    relay._reset_api_v1_relay_state_store()
    store = relay._api_v1_store()
    client = relay.app.test_client()
    response = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": "expired-health-node",
        "capabilities": {"supported_model_ids": ["qwen3-8b-instruct"],
                         "active_context_tier": "8k-fast",
                         "maximum_total_context_tokens": 8192,
                         "default_output_token_reservation": 1024,
                         "maximum_output_tokens": 1024, "max_concurrency": 1},
    })
    assert response.status_code == 200
    record = store._records["expired-health-node"]
    store._epoch_time = lambda: record.lease_expires_at_epoch + 1

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.get_json()["registeredServers"] == []
    assert "expired-health-node" in store._records
    assert store._node_tombstones == {}


def test_healthz_memory_snapshot_reports_live_claim_counts():
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, _, _, _ = _claim_for_control(client, request_id="health-claimed")

    response = client.get("/healthz")

    assert response.status_code == 200
    diagnostics = {
        record["server_public_key"]: record
        for record in response.get_json()["registeredServers"]
    }
    assert diagnostics[node]["queue_depth"] == 0
    assert diagnostics[node]["in_flight_count"] == 1


def test_livez_never_touches_state_store_while_draining(monkeypatch):
    monkeypatch.setattr(
        relay, "_api_v1_store", Mock(side_effect=AssertionError("store touched"))
    )
    relay.DRAINING.set()
    try:
        response = relay.app.test_client().get("/livez")
    finally:
        relay.DRAINING.clear()

    assert response.status_code == 200
    assert response.get_json() == {"status": "alive"}


def test_draining_suppresses_new_reservations_and_claims(monkeypatch):
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, _, _ = _queue_for_owner(client, request_id="drain-queued")
    store = relay._api_v1_store()
    reserve = Mock(wraps=store.select_and_reserve)
    claim = Mock(wraps=store.claim_queued_request)
    monkeypatch.setattr(store, "select_and_reserve", reserve)
    monkeypatch.setattr(store, "claim_queued_request", claim)

    relay.DRAINING.set()
    try:
        selection = client.get(
            "/api/v1/relay/servers/next",
            query_string={"client_public_key": "new", "request_id": "new"},
        )
        poll = client.post(
            "/api/v1/relay/servers/poll",
            json={"server_public_key": node, "control_credential": credential},
        )
    finally:
        relay.DRAINING.clear()

    assert selection.status_code == 503
    assert selection.get_json() == {
        "status": "draining",
        "details": {"shutdown": True},
    }
    assert poll.status_code == 200
    assert poll.get_json()["message"] == "No requests available"
    reserve.assert_not_called()
    claim.assert_not_called()
    assert len(store.queued_requests(node)) == 1


def test_drain_transition_cannot_race_server_reservation(monkeypatch):
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, _, _, _ = _queue_for_owner(client, request_id="existing-work")
    store = relay._api_v1_store()
    store.cancel_or_expire_request("control-client", "existing-work", "control-cancel")
    original = store.select_and_reserve
    drain_started = threading.Event()
    drain_finished = threading.Event()
    drain_thread = None

    def reserve_while_shutdown_starts(*args, **kwargs):
        nonlocal drain_thread
        def begin_draining():
            drain_started.set()
            relay._begin_draining()
            drain_finished.set()

        drain_thread = threading.Thread(target=begin_draining)
        drain_thread.start()
        assert drain_started.wait(1)
        assert not relay.DRAINING.is_set()
        assert not drain_finished.is_set()
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "select_and_reserve", reserve_while_shutdown_starts)
    try:
        response = client.get(
            "/api/v1/relay/servers/next",
            query_string={
                "client_public_key": "racing-client",
                "request_id": "racing-request",
            },
        )
        assert response.status_code == 200
        assert response.get_json()["server_public_key"] == node
        assert drain_finished.wait(1)
    finally:
        if drain_thread is not None:
            drain_thread.join(timeout=1)
        relay.DRAINING.clear()


def test_drain_transition_cannot_race_server_claim(monkeypatch):
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, _, _ = _queue_for_owner(client, request_id="claim-race")
    store = relay._api_v1_store()
    original = store.claim_queued_request
    drain_started = threading.Event()
    drain_finished = threading.Event()
    drain_thread = None

    def claim_while_shutdown_starts(*args, **kwargs):
        nonlocal drain_thread
        def begin_draining():
            drain_started.set()
            relay._begin_draining()
            drain_finished.set()

        drain_thread = threading.Thread(target=begin_draining)
        drain_thread.start()
        assert drain_started.wait(1)
        assert not relay.DRAINING.is_set()
        assert not drain_finished.is_set()
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "claim_queued_request", claim_while_shutdown_starts)
    try:
        response = client.post(
            "/api/v1/relay/servers/poll",
            json={"server_public_key": node, "control_credential": credential},
        )
        assert response.status_code == 200
        assert response.get_json()["request_id"] == "claim-race"
        assert drain_finished.wait(1)
    finally:
        if drain_thread is not None:
            drain_thread.join(timeout=1)
        relay.DRAINING.clear()


def test_drain_during_waiting_poll_skips_another_claim(monkeypatch):
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": "waiting-node",
        "capabilities": {"supported_model_ids": ["qwen3-8b-instruct"],
                         "active_context_tier": "8k-fast",
                         "maximum_total_context_tokens": 8192,
                         "default_output_token_reservation": 1024,
                         "maximum_output_tokens": 1024, "max_concurrency": 1},
    }).get_json()
    store = relay._api_v1_store()
    claim = Mock(wraps=store.claim_queued_request)
    monkeypatch.setattr(store, "claim_queued_request", claim)
    waiting = threading.Event()
    resume = threading.Event()

    def controlled_wait(_seconds):
        waiting.set()
        assert resume.wait(1)

    monkeypatch.setattr(relay.time, "sleep", controlled_wait)
    result = {}

    def poll():
        with relay.app.test_client() as thread_client:
            result["response"] = thread_client.post(
                "/api/v1/relay/servers/poll",
                json={"server_public_key": "waiting-node",
                      "control_credential": registration["control_credential"]},
            )

    worker = threading.Thread(target=poll)
    worker.start()
    try:
        assert waiting.wait(1)
        assert relay._begin_draining()
        resume.set()
        worker.join(timeout=1)
        assert not worker.is_alive()
        assert result["response"].status_code == 200
        assert result["response"].get_json()["message"] == "No requests available"
        assert claim.call_count == 1
    finally:
        resume.set()
        worker.join(timeout=1)
        relay.DRAINING.clear()


def test_request_queued_event_is_once_only_and_privacy_safe(monkeypatch):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    log_info = Mock(wraps=relay.LOGGER.info)
    monkeypatch.setattr(relay.LOGGER, "info", log_info)
    node = "request-queued-node-public-key"
    client_key = "request-queued-client-identity"
    request_id = "request-queued-identity"
    cancel_token = "request-queued-cancellation-proof"
    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": node,
        "capabilities": {"supported_model_ids": ["qwen3-8b-instruct"], "active_context_tier": "8k-fast",
                         "maximum_total_context_tokens": 8192, "default_output_token_reservation": 1024,
                         "maximum_output_tokens": 1024, "max_concurrency": 1},
    })
    assert registration.status_code == 200
    selection = client.get("/api/v1/relay/servers/next", query_string={
        "client_public_key": client_key, "request_id": request_id,
        "cancel_token": cancel_token,
    }).get_json()
    payload = {
        "server_public_key": node, "client_public_key": client_key,
        "request_id": request_id, "cancel_token": cancel_token,
        "reservation_token": selection["reservation_token"],
        "request_deadline_epoch": selection["request_deadline_epoch"],
        "protocol": "tokenplace_api_v1_relay_e2ee", "version": 1,
        "ciphertext": "request-queued-ciphertext", "cipherkey": "request-queued-key",
        "iv": "request-queued-iv",
    }

    assert client.post("/api/v1/relay/requests", json=payload).status_code == 200
    assert client.post("/api/v1/relay/requests", json=payload).status_code == 200

    queued_calls = [call for call in log_info.call_args_list
                    if call.args == ("relay.api_v1.request_queued",)]
    assert len(queued_calls) == 1
    metadata = queued_calls[0].kwargs["extra"]
    assert metadata == {
        "server_fingerprint": relay._safe_key_fingerprint(node),
        "queue_depth": 1,
    }
    log_body = "relay.api_v1.request_queued" + json.dumps(metadata)
    for secret in (
        node, client_key, request_id, cancel_token, selection["reservation_token"],
        registration.get_json()["control_credential"], "request-queued-ciphertext",
        "request-queued-key", "request-queued-iv",
    ):
        assert secret not in log_body


def test_api_v1_encrypted_journey_uses_authoritative_store():
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, client_key, request_id, cancellation = "route-node", "route-client", "route-request", "route-cancel"
    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": node,
        "capabilities": {"supported_model_ids": ["qwen3-8b-instruct"], "active_context_tier": "8k-fast",
                         "maximum_total_context_tokens": 8192, "default_output_token_reservation": 1024,
                         "maximum_output_tokens": 1024, "max_concurrency": 1},
    })
    assert registration.status_code == 200
    selection = client.get("/api/v1/relay/servers/next", query_string={
        "client_public_key": client_key, "request_id": request_id, "cancel_token": cancellation,
    }).get_json()
    request_payload = {
        "server_public_key": node, "client_public_key": client_key, "request_id": request_id,
        "cancel_token": cancellation, "reservation_token": selection["reservation_token"],
        "request_deadline_epoch": selection["request_deadline_epoch"], "protocol": "tokenplace_api_v1_relay_e2ee",
        "version": 1, "ciphertext": "sealed-request", "cipherkey": "sealed-key", "iv": "sealed-iv",
    }
    assert client.post("/api/v1/relay/requests", json=request_payload).status_code == 200
    poll = client.post("/api/v1/relay/servers/poll", json={
        "server_public_key": node, "control_credential": registration.get_json()["control_credential"],
    })
    assert poll.status_code == 200
    assert poll.get_json()["ciphertext"] == "sealed-request"
    assert client.post("/api/v1/relay/responses", json={
        "server_public_key": node,
        "control_credential": registration.get_json()["control_credential"],
        "claim_generation": poll.get_json()["claim_generation"],
        "client_public_key": client_key, "request_id": request_id, "protocol": "tokenplace_api_v1_relay_e2ee",
        "version": 1, "ciphertext": "sealed-response", "cipherkey": "sealed-key", "iv": "sealed-iv",
    }).status_code == 200
    retrieved = client.post("/api/v1/relay/responses/retrieve", json={
        "client_public_key": client_key, "request_id": request_id,
        "retrieval_credential": selection["reservation_token"],
    })
    assert retrieved.status_code == 200
    assert retrieved.get_json()["ciphertext"] == "sealed-response"
    assert relay.known_servers == {}
    assert relay.client_inference_requests == {}
    assert relay.client_responses == {}


def test_response_success_events_are_once_only_bounded_and_privacy_safe(monkeypatch):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    log_info = Mock(wraps=relay.LOGGER.info)
    monkeypatch.setattr(relay.LOGGER, "info", log_info)
    node, credential, poll, (_, _, retrieval_credential) = _claim_for_control(
        client, request_id="response-event-request"
    )
    response_payload = {
        "server_public_key": node,
        "control_credential": credential,
        "claim_generation": poll["claim_generation"],
        "client_public_key": poll["client_public_key"],
        "request_id": poll["request_id"],
        "protocol": "tokenplace_api_v1_relay_e2ee",
        "version": 1,
        "ciphertext": "response-event-ciphertext",
        "cipherkey": "response-event-cipherkey",
        "iv": "response-event-iv",
    }

    pending = client.post("/api/v1/relay/responses/retrieve", json={
        "client_public_key": poll["client_public_key"],
        "request_id": poll["request_id"],
        "retrieval_credential": retrieval_credential,
    })
    rejected = client.post(
        "/api/v1/relay/responses", json={**response_payload, "control_credential": "wrong"}
    )
    accepted = client.post("/api/v1/relay/responses", json=response_payload)
    replay = client.post("/api/v1/relay/responses", json=response_payload)
    retrieved = client.post("/api/v1/relay/responses/retrieve", json={
        "client_public_key": poll["client_public_key"],
        "request_id": poll["request_id"],
        "retrieval_credential": retrieval_credential,
    })

    assert pending.status_code == 202
    assert rejected.status_code == 403
    assert accepted.status_code == 200
    assert replay.status_code == 410
    assert retrieved.status_code == 200
    success_calls = [
        call for call in log_info.call_args_list
        if call.args and call.args[0] in {
            "relay.api_v1.response_received",
            "relay.api_v1.response_retrieved",
        }
    ]
    assert [call.args[0] for call in success_calls] == [
        "relay.api_v1.response_received",
        "relay.api_v1.response_retrieved",
    ]
    expected_metadata = {
        "client_fingerprint": relay._safe_key_fingerprint(poll["client_public_key"])
    }
    assert all(call.kwargs == {"extra": expected_metadata} for call in success_calls)
    serialized_events = json.dumps([
        {"event": call.args[0], **call.kwargs["extra"]} for call in success_calls
    ])
    for secret in (
        node,
        poll["client_public_key"],
        poll["request_id"],
        "control-cancel",
        retrieval_credential,
        credential,
        retrieved.get_json()["acknowledgement_token"],
        "response-event-ciphertext",
        "response-event-cipherkey",
        "response-event-iv",
    ):
        assert secret not in serialized_events


@pytest.mark.parametrize("credential", [None, "", 7, "incorrect-proof"])
def test_existing_registration_requires_caller_control_credential(credential):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node = "renew-owner-node"
    original_capabilities = {
        "supported_model_ids": ["qwen3-8b-instruct"], "active_context_tier": "8k-fast",
        "maximum_total_context_tokens": 8192, "default_output_token_reservation": 1024,
        "maximum_output_tokens": 1024, "max_concurrency": 1,
    }
    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": node, "capabilities": original_capabilities,
    }).get_json()
    changed_capabilities = {**original_capabilities, "supported_model_ids": ["different-model"]}
    payload = {"server_public_key": node, "capabilities": changed_capabilities}
    if credential is not None:
        payload["control_credential"] = credential

    rejected = client.post("/api/v1/relay/servers/register", json=payload)

    assert rejected.status_code == 403
    assert relay._api_v1_store().get(node).capabilities.supported_model_ids == ("qwen3-8b-instruct",)
    payload["control_credential"] = registration["control_credential"]
    assert client.post("/api/v1/relay/servers/register", json=payload).status_code == 200
    assert relay._api_v1_store().get(node).capabilities.supported_model_ids == ("different-model",)


@pytest.mark.parametrize("credential", [None, "", 7, "incorrect-proof"])
def test_poll_requires_caller_control_credential_without_claiming(credential):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, correct_credential, _, _ = _queue_for_owner(
        client, request_id="poll-owner-proof"
    )
    store = relay._api_v1_store()
    payload = {"server_public_key": node}
    if credential is not None:
        payload["control_credential"] = credential

    rejected = client.post("/api/v1/relay/servers/poll", json=payload)

    assert rejected.status_code == 403
    assert store.active_claims(node) == ()
    assert len(store.queued_requests(node)) == 1
    payload["control_credential"] = correct_credential
    accepted = client.post("/api/v1/relay/servers/poll", json=payload)
    assert accepted.status_code == 200
    assert accepted.get_json()["request_id"] == "poll-owner-proof"


@pytest.mark.parametrize("credential", [None, "", 7, "incorrect-proof"])
def test_response_requires_caller_control_credential_without_completion(credential):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, correct_credential, poll, _ = _claim_for_control(client, request_id="response-owner-proof")
    payload = {
        "server_public_key": node, "claim_generation": poll["claim_generation"],
        "client_public_key": poll["client_public_key"], "request_id": poll["request_id"],
        "protocol": "tokenplace_api_v1_relay_e2ee", "version": 1,
        "ciphertext": "sealed-response", "cipherkey": "sealed-key", "iv": "sealed-iv",
    }
    if credential is not None:
        payload["control_credential"] = credential

    rejected = client.post("/api/v1/relay/responses", json=payload)

    assert rejected.status_code == 403
    assert len(relay._api_v1_store().active_claims(node)) == 1
    payload["control_credential"] = correct_credential
    assert client.post("/api/v1/relay/responses", json=payload).status_code == 200
    assert relay._api_v1_store().active_claims(node) == ()


@pytest.mark.parametrize("retrieval_credential", [None, "invalid-proof"])
def test_response_retrieve_rejects_missing_or_invalid_proof(retrieval_credential):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    _, _, poll, _ = _claim_for_control(client, request_id="retrieve-proof")
    payload = {"client_public_key": poll["client_public_key"], "request_id": poll["request_id"]}
    if retrieval_credential is not None:
        payload["retrieval_credential"] = retrieval_credential

    response = client.post("/api/v1/relay/responses/retrieve", json=payload)

    assert response.status_code == 403
    assert response.get_json() == {
        "error": {"message": "Missing or invalid retrieval proof", "code": 403}
    }
    assert b"invalid-proof" not in response.data
    assert b"sealed-request" not in response.data


@pytest.mark.parametrize("protocol", ["tokenplace_api_v1_relay_e2ee", "e2ee_v1"])
def test_progress_protocol_is_stored_canonically_and_retrieved_once(protocol):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, poll, (_, _, retrieval_credential) = _claim_for_control(
        client, request_id=f"progress-{protocol}"
    )
    progress = {
        "server_public_key": node, "client_public_key": poll["client_public_key"],
        "request_id": poll["request_id"], "control_credential": credential,
        "protocol": protocol, "version": 1, "ciphertext": "progress-secret",
        "cipherkey": "progress-key", "iv": "progress-iv",
    }

    accepted = client.post("/api/v1/relay/progress", json=progress)
    first = client.post("/api/v1/relay/responses/retrieve", json={
        "client_public_key": poll["client_public_key"], "request_id": poll["request_id"],
        "retrieval_credential": retrieval_credential,
    })
    second = client.post("/api/v1/relay/responses/retrieve", json={
        "client_public_key": poll["client_public_key"], "request_id": poll["request_id"],
        "retrieval_credential": retrieval_credential,
    })

    assert accepted.status_code == 202
    assert accepted.get_json() == {"message": "Encrypted progress accepted"}
    assert first.status_code == 202
    assert first.get_json()["encrypted_progress"]["protocol"] == "tokenplace_api_v1_relay_e2ee"
    assert "encrypted_progress" not in second.get_json()
    assert credential not in str(first.get_json())


@pytest.mark.parametrize("updates", [
    {"protocol": "plaintext_v1"},
    {"version": 2},
    {"ciphertext": ""},
    {"cipherkey": None},
    {"iv": 7},
])
def test_invalid_progress_is_rejected_without_store_mutation(updates):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, poll, (_, _, retrieval_credential) = _claim_for_control(
        client, request_id="invalid-progress"
    )
    progress = {
        "server_public_key": node, "client_public_key": poll["client_public_key"],
        "request_id": poll["request_id"], "control_credential": credential,
        "protocol": "tokenplace_api_v1_relay_e2ee", "version": 1,
        "ciphertext": "progress-secret", "cipherkey": "progress-key", "iv": "progress-iv",
    }
    progress.update(updates)

    rejected = client.post("/api/v1/relay/progress", json=progress)
    retrieved = client.post("/api/v1/relay/responses/retrieve", json={
        "client_public_key": poll["client_public_key"], "request_id": poll["request_id"],
        "retrieval_credential": retrieval_credential,
    })

    assert rejected.status_code == 400
    assert rejected.get_json() == {
        "error": {"message": "Invalid encrypted progress schema", "code": 400}
    }
    assert "encrypted_progress" not in retrieved.get_json()
    for secret in (credential, "progress-secret", "progress-key", "progress-iv"):
        assert secret not in rejected.get_data(as_text=True)


def test_compat_control_resolves_and_renews_authoritative_claim(monkeypatch):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, poll, _ = _claim_for_control(client)
    store = relay._api_v1_store()
    renew = Mock(wraps=store.renew_claim_or_read_control)
    monkeypatch.setattr(store, "renew_claim_or_read_control", renew)

    response = client.post("/api/v1/relay/servers/control", json={
        "server_public_key": node, "request_id": poll["request_id"],
        "control_credential": credential,
    })

    assert response.status_code == 200
    assert response.get_json()["status"] == "active"
    renew.assert_called_once()
    assert renew.call_args.args[3:6] == (poll["client_public_key"], poll["request_id"], poll["claim_generation"])


def test_compat_control_forwards_acknowledgement_to_store(monkeypatch):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, poll, _ = _claim_for_control(client, request_id="control-ack")
    store = relay._api_v1_store()
    renew = Mock(wraps=store.renew_claim_or_read_control)
    monkeypatch.setattr(store, "renew_claim_or_read_control", renew)

    response = client.post("/api/v1/relay/servers/control", json={
        "server_public_key": node, "request_id": poll["request_id"],
        "control_credential": credential, "ack": True,
    })

    assert response.status_code == 200
    assert response.get_json()["status"] == "active"
    assert renew.call_args.kwargs == {"acknowledge": True}


def test_compat_control_reports_unavailable_without_legacy_state(monkeypatch):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, _, _ = _claim_for_control(client, request_id="control-missing")

    class ForbiddenLegacyState(dict):
        def __getattribute__(self, name):
            if name not in {"__class__", "__getattribute__"}:
                raise AssertionError("control route accessed legacy correctness state")
            return super().__getattribute__(name)

    for name in ("known_servers", "client_inference_requests", "client_responses",
                 "api_v1_control_tombstones"):
        monkeypatch.setattr(relay, name, ForbiddenLegacyState())
    with relay.app.test_request_context("/api/v1/relay/servers/control", method="POST", json={
            "server_public_key": node, "request_id": "missing-request",
            "control_credential": credential, "acknowledge": True,
    }):
        response, status_code = relay.api_v1_relay_servers_control()

    assert status_code == 200
    assert response.get_json()["status"] == "completed/unavailable"


def test_compat_control_bounds_claim_resolution_failure(monkeypatch):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node, credential, poll, _ = _claim_for_control(client, request_id="control-failure")
    monkeypatch.setattr(relay._api_v1_store(), "claimed_request",
                        Mock(side_effect=RelayStateStoreError("sensitive backend detail")))

    response = client.post("/api/v1/relay/servers/control", json={
        "server_public_key": node, "request_id": poll["request_id"],
        "control_credential": credential,
    })

    assert response.status_code == 503
    assert response.get_json() == {
        "error": {"message": "Relay state is temporarily unavailable", "code": "state_backend_unavailable"}
    }
    assert b"sensitive backend detail" not in response.data


def test_diagnostics_deduplicates_store_identity_over_legacy_state():
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    relay.known_servers.clear()
    relay.client_inference_requests.clear()
    client = relay.app.test_client()
    node, _, _, _ = _queue_for_owner(client, request_id="diagnostic-overlap")
    relay.known_servers[node] = {
        "last_ping": None,
        "last_ping_duration": 99,
        "capabilities": {"source": "legacy"},
    }
    relay.client_inference_requests[node] = [{"legacy": "queue"}] * 4

    response = client.get("/relay/diagnostics")

    assert response.status_code == 200
    payload = response.get_json()
    matching = [
        item for item in payload["registered_compute_nodes"]
        if item["server_public_key"] == node
    ]
    assert len(matching) == 1
    assert matching[0]["queue_depth"] == 1
    assert matching[0]["in_flight_count"] == 0
    assert matching[0]["capabilities"]["backend_class"] == "unknown"


def test_api_v1_only_diagnostics_never_use_legacy_state():
    relay._reset_api_v1_relay_state_store()
    relay.known_servers.clear()
    relay.known_servers["legacy-api-v1-ghost"] = {
        relay.API_V1_SERVER_MARKER: True,
        "last_ping": None,
    }

    assert relay._live_server_diagnostics(api_v1_only=True) == []


@pytest.mark.parametrize("method_name", ["list", "queued_requests", "active_claims"])
@pytest.mark.parametrize("endpoint", ["/healthz", "/relay/diagnostics"])
def test_operational_endpoints_bound_store_snapshot_failures(
    monkeypatch, method_name, endpoint
):
    relay.app.config["TESTING"] = True
    relay._reset_api_v1_relay_state_store()
    relay.known_servers.clear()
    client = relay.app.test_client()
    if method_name != "list":
        _queue_for_owner(client, request_id=f"failure-{method_name}")
    secret = "sensitive-store-failure"
    target_method = "health_snapshot" if endpoint == "/healthz" else method_name
    monkeypatch.setattr(
        relay._api_v1_store(),
        target_method,
        Mock(side_effect=RelayStateStoreError(secret)),
    )

    response = client.get(endpoint)

    assert response.status_code == 503
    assert response.get_json() == {
        "error": {
            "message": "Relay state is temporarily unavailable",
            "code": "state_backend_unavailable",
        }
    }
    assert secret.encode() not in response.data


def test_availability_route_reports_canonical_capacity_without_reservation():
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    empty = client.get("/api/v1/relay/availability")
    assert empty.status_code == 503
    assert empty.get_json()["reason"] == "no_registered_compute_nodes"
    assert empty.headers["Cache-Control"] == "no-store"

    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": "availability-node",
        "capabilities": {"supported_model_ids": ["qwen3-8b-instruct"],
                         "active_context_tier": "8k-fast",
                         "maximum_total_context_tokens": 8192,
                         "default_output_token_reservation": 1024,
                         "maximum_output_tokens": 1024, "max_concurrency": 1},
    })
    assert registration.status_code == 200
    store = relay._api_v1_store()
    before = (store.list_reservations(), dict(store._fairness_cursors))
    response = client.get("/api/v1/relay/availability")
    assert response.status_code == 200
    assert response.get_json() == {
        "available": True,
        "reason": "available",
        "registered_compute_nodes": 1,
        "healthy_compute_nodes": 1,
        "matching_compute_nodes": 1,
        "schedulable_compute_nodes": 1,
    }
    assert before == (store.list_reservations(), store._fairness_cursors)
    assert relay.RELAY_STATE_STORE_UP._value.get() == 1


@pytest.mark.parametrize(
    "failure",
    [RelayStateStoreError("secret backend URL"), ValkeySchemaIncompatibleError("secret schema")],
)
def test_availability_route_bounds_backend_failures(monkeypatch, failure):
    store = Mock()
    store.inspect_eligibility.side_effect = failure
    monkeypatch.setattr(relay, "_api_v1_health_store", lambda: (store, False))
    response = relay.app.test_client().get("/api/v1/relay/availability")
    assert response.status_code == 503
    assert response.get_json() == {
        "available": False, "reason": "state_backend_unavailable",
        "registered_compute_nodes": 0, "healthy_compute_nodes": 0,
        "matching_compute_nodes": 0, "schedulable_compute_nodes": 0,
    }
    assert b"secret" not in response.data
    assert relay.RELAY_STATE_STORE_UP._value.get() == 0


@pytest.mark.parametrize("initial_store_up", [0, 1])
def test_availability_route_drain_short_circuits_state_backend(
    monkeypatch, initial_store_up
):
    backend = Mock(side_effect=AssertionError("draining probe touched backend"))
    monkeypatch.setattr(relay, "_api_v1_health_store", backend)
    relay.RELAY_STATE_STORE_UP.set(initial_store_up)
    relay.DRAINING.set()
    try:
        responses = [
            relay.app.test_client().get("/api/v1/relay/availability")
            for _ in range(2)
        ]
    finally:
        relay.DRAINING.clear()

    for response in responses:
        assert response.status_code == 503
        assert response.get_json() == {
            "available": False, "reason": "no_available_capacity",
            "registered_compute_nodes": 0, "healthy_compute_nodes": 0,
            "matching_compute_nodes": 0, "schedulable_compute_nodes": 0,
        }
        assert response.headers["Cache-Control"] == "no-store"
    assert relay.RELAY_STATE_STORE_UP._value.get() == initial_store_up
    backend.assert_not_called()


def test_availability_metrics_are_fixed_bounded_and_probe_is_quota_safe(monkeypatch):
    """Availability owns fixed metric labels and bypasses public API quotas."""

    store = Mock()
    store.inspect_eligibility.return_value = EligibilitySnapshot(
        "no_registered_compute_nodes", 0, 0, 0, 0
    )
    monkeypatch.setattr(relay, "_api_v1_health_store", lambda: (store, False))
    client = relay.app.test_client()
    for _ in range(65):
        response = client.get("/api/v1/relay/availability")
        assert response.status_code == 503
        assert response.get_json()["reason"] == "no_registered_compute_nodes"

    from prometheus_client import generate_latest

    body = generate_latest(relay.RELAY_METRICS_REGISTRY).decode()
    for name in (
        "tokenplace_relay_chat_available",
        "tokenplace_relay_schedulable_compute_nodes",
        "tokenplace_relay_chat_availability_state",
        "tokenplace_relay_state_store_up",
        "tokenplace_relay_state_store_operation_duration_seconds",
        "tokenplace_relay_state_store_errors_total",
    ):
        assert name in body
    observed = {
        line.split('state="', 1)[1].split('"', 1)[0]
        for line in body.splitlines()
        if line.startswith("tokenplace_relay_chat_availability_state{")
    }
    assert observed == set(relay.AVAILABILITY_STATE_ENUM)


def test_post_selection_binds_encrypted_submission():
    relay._reset_api_v1_relay_state_store()
    client = relay.app.test_client()
    node = "fixture-post-selection-node"
    identity = {
        "client_public_key": "fixture-post-selection-client",
        "request_id": "fixture-post-selection-id",
        "cancel_token": "fixture-post-selection-proof",
    }
    registration = client.post("/api/v1/relay/servers/register", json={
        "server_public_key": node,
        "capabilities": {
            "supported_model_ids": ["qwen3-8b-instruct"],
            "active_context_tier": "8k-fast",
            "maximum_total_context_tokens": 8192,
            "default_output_token_reservation": 1024,
            "maximum_output_tokens": 1024,
            "max_concurrency": 1,
        },
    })
    assert registration.status_code == 200
    selected = client.post("/api/v1/relay/servers/next", json={
        **identity, "model": "qwen3-8b-instruct", "context_tier": "8k-fast",
    })
    assert selected.status_code == 200
    assert selected.headers["Cache-Control"] == "no-store"
    assert identity["cancel_token"] not in selected.get_data(as_text=True)
    reservation = selected.get_json()
    accepted = client.post("/api/v1/relay/requests", json={
        **identity,
        "server_public_key": reservation["server_public_key"],
        "reservation_token": reservation["reservation_token"],
        "request_deadline_epoch": reservation["request_deadline_epoch"],
        "requested_model": reservation["resolved_model"],
        "requested_context_tier": reservation["requested_context_tier"],
        "protocol": "tokenplace_api_v1_relay_e2ee",
        "version": 1,
        "ciphertext": "fixture-ciphertext",
        "cipherkey": "fixture-cipherkey",
        "iv": "fixture-iv",
    })
    assert accepted.status_code == 200
    assert reservation["server_public_key"] == node
    assert accepted.get_json()["retrieval_credential"] == reservation["reservation_token"]


@pytest.mark.parametrize(("suffix", "patch"), [
    ("", {"cancel_token": ""}),
    ("", {"context_tier": []}),
    ("", {"model": "m" * (relay.RelayStateStoreConfig("fixture").max_model_id_bytes + 1)}),
    ("", {"messages": []}),
    ("?model=qwen3-8b-instruct", {}),
])
def test_post_selection_rejects_invalid_input(suffix, patch):
    client = relay.app.test_client()
    response = client.post("/api/v1/relay/servers/next" + suffix, json={
        "client_public_key": "fixture-client",
        "request_id": "fixture-request",
        "cancel_token": "fixture-proof",
        **patch,
    })
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_reservation_input"

@pytest.mark.parametrize("stream_without_length", [False, True])
def test_post_selection_bounds_json_body_before_admission(monkeypatch, stream_without_length):
    store = Mock()
    monkeypatch.setattr(relay, "_api_v1_store", lambda: store)
    data = json.dumps({
        "client_public_key": "fixture-client",
        "request_id": "fixture-request",
        "cancel_token": "fixture-proof",
        "model": "qwen3-8b-instruct",
    }).encode() + b" " * (16 * 1024)
    overrides = (
        {"wsgi.input_terminated": True, "CONTENT_LENGTH": ""}
        if stream_without_length else {}
    )
    response = relay.app.test_client().post(
        "/api/v1/relay/servers/next",
        data=data,
        content_type="application/json",
        environ_overrides=overrides,
    )
    assert response.status_code == 413
    store.select_and_reserve.assert_not_called()
