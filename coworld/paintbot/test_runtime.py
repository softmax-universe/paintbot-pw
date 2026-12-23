"""Host-boundary checks independent of the engine executable: seat staging, the bridge, the oracle."""

import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "runtime"))
from seats import verified_policy


class RuntimeTests(unittest.TestCase):
    def test_hash_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "policy"
            p.write_text("idle = 1")
            with self.assertRaises(ValueError):
                verified_policy(
                    dict(
                        file_uri=p.as_uri(),
                        size_bytes=p.stat().st_size,
                        content_hash="sha256:wrong",
                        slot=0,
                    )
                )

ORACLE_REQUEST = b'{"state":"ping","questions":{"q":{"type":"noul","instructions":"Is this a ping?"}}}'
class OracleTests(unittest.TestCase):
    """The advisor oracle: sandboxed seats ask, the host calls out, answers land on a later tick."""

    def _server(self, delay=0.0, body=b'{"answers":{"q":{"type":"noul","noul":0.9}}}', status=200):
        import http.server
        import threading
        import time

        seen = []
        requests = self.requests = []  # (path, headers) per POST, for the tests that care

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                time.sleep(delay)
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/", seen

    def _settle(self, oracle, seconds=3.0):
        import time

        deadline = time.time() + seconds
        while time.time() < deadline and any(s.inflight is not None for s in oracle._seats.values()):
            time.sleep(0.02)

    def test_answer_arrives_on_a_later_tick_and_asks_are_rate_limited(self):
        from oracle import Oracle

        url, seen = self._server()
        oracle = Oracle(url, "secret", "test-model", min_interval=24, deadline=2.0)
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.ask(3, 0, ORACLE_REQUEST), 1)  # asked
        self.assertEqual(oracle.poll(3, 1, 4096)[0], 0)  # nothing yet on the asking tick
        self._settle(oracle)
        status, answer = oracle.poll(3, 1, 4096)  # answered on a later tick
        self.assertEqual(status, len(answer))
        self.assertTrue(answer.startswith(b'{"q":{"type":"noul","noul":0.9}}'))
        self.assertEqual(seen[0]["model"], "test-model")
        self.assertEqual(seen[0]["questions"]["q"]["type"], "noul")
        self.assertEqual(seen[0]["state"], "ping")
        # Too soon: the ask is refused, the answer already collected is gone, and nothing was sent.
        self.assertEqual(oracle.ask(3, 2, ORACLE_REQUEST), 0)
        self.assertEqual(oracle.poll(3, 1, 4096)[0], -1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(oracle.ask(3, 24, ORACLE_REQUEST), 2)
        self._settle(oracle)
        self.assertEqual(len(seen), 2)

    def test_slow_endpoint_is_reported_as_failure_without_blocking(self):
        import time

        from oracle import Oracle

        url, _ = self._server(delay=1.5)
        oracle = Oracle(url, deadline=0.3)
        self.addCleanup(oracle.close)
        started = time.time()
        self.assertEqual(oracle.ask(3, 0, ORACLE_REQUEST), 1)
        self.assertEqual(oracle.poll(3, 1, 4096)[0], 0)
        self.assertLess(time.time() - started, 0.2, "an ask or poll must never wait on the network")
        self._settle(oracle)
        self.assertEqual(oracle.poll(3, 1, 4096)[0], -1)  # failed, and the seat is free to ask again
        self.assertEqual(oracle.ask(3, 24, ORACLE_REQUEST), 2)

    def test_hosted_pods_reach_the_oracle_through_the_llm_sidecar(self):
        from oracle import Oracle

        # Hosted game pods hold no provider key: the platform's sidecar does, at this reserved variable.
        oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": "http://127.0.0.1:9100/"})
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.url, "http://127.0.0.1:9100/v1/systemone")
        self.assertIsNone(oracle.key)
        self.assertEqual(oracle.model, "typesafe/jev-1.13")
        # The sidecar's System One bucket is 120 a minute per player slot; one ask a second is half of it.
        self.assertEqual(oracle.min_interval, 24)
        self.assertTrue(oracle.sidecar)

        explicit = Oracle.from_env(
            {"COWORLD_LLM_ENDPOINT": "http://127.0.0.1:9100", "COGAME_ORACLE_URL": "https://example.test/o"}
        )
        self.addCleanup(explicit.close)
        self.assertEqual((explicit.url, explicit.model, explicit.min_interval), ("https://example.test/o", "jev-latest", 24))
        self.assertFalse(explicit.sidecar)

        tuned = Oracle.from_env(
            {
                "COWORLD_LLM_ENDPOINT": "http://127.0.0.1:9100",
                "COGAME_ORACLE_MODEL": "typesafe/jev-2",
                "COGAME_ORACLE_INTERVAL": "96",
            }
        )
        self.addCleanup(tuned.close)
        self.assertEqual((tuned.model, tuned.min_interval), ("typesafe/jev-2", 96))

        self.assertIsNone(Oracle.from_env({"COWORLD_LLM_ENDPOINT": "http://127.0.0.1:9100", "COGAME_ORACLE": "off"}))
        self.assertIsNone(Oracle.from_env({"COWORLD_LLM_ENDPOINT": "ftp://127.0.0.1"}))
        self.assertIsNone(Oracle.from_env({"COGAME_ORACLE_URL": "http://plain.test/o"}))
        self.assertIsNone(Oracle.from_env({}))

    def test_sidecar_asks_name_the_seat_and_carry_no_credential(self):
        from oracle import Oracle

        url, seen = self._server()
        oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": url})
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.ask(5, 0, ORACLE_REQUEST), 1)
        self._settle(oracle)
        path, headers = self.requests[0]
        self.assertEqual(path, "/v1/systemone")
        # The platform charges spend and the request-rate bucket to the seat the game names.
        self.assertEqual(headers["x-coworld-player-slot"], "5")
        self.assertNotIn("authorization", headers)
        self.assertEqual(seen[0]["model"], "typesafe/jev-1.13")
        self.assertEqual(oracle.poll(5, 1, 4096)[1], b'{"q":{"type":"noul","noul":0.9}}')

        direct_url, _ = self._server()
        direct = Oracle(direct_url, "secret")
        self.addCleanup(direct.close)
        direct.ask(5, 0, ORACLE_REQUEST)
        self._settle(direct)
        _, headers = self.requests[0]
        self.assertEqual(headers["authorization"], "Bearer secret")
        self.assertNotIn("x-coworld-player-slot", headers)  # seat numbers stay inside the platform

    def test_sidecar_without_the_route_is_asked_once(self):
        from oracle import Oracle

        # A sidecar that predates /v1/systemone answers 404. Asks already in flight finish; every later ask is refused.
        url, seen = self._server(status=404, body=b'{"message":"not found"}')
        oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": url})
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.ask(2, 0, ORACLE_REQUEST), 1)
        self._settle(oracle)
        self.assertEqual(oracle.poll(2, 1, 4096)[0], -1)
        self.assertEqual(oracle.ask(2, 100, ORACLE_REQUEST), 0)
        self.assertEqual(oracle.ask(9, 100, ORACLE_REQUEST), 0)
        self.assertEqual(len(seen), 1)

    def test_sidecar_rate_or_spend_limit_fails_the_ask_and_nothing_else(self):
        from oracle import Oracle

        url, seen = self._server(status=429, body=b'{"error":{"message":"spend limit","code":429}}')
        oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": url})
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.ask(2, 0, ORACLE_REQUEST), 1)
        self._settle(oracle)
        self.assertEqual(oracle.poll(2, 1, 4096)[0], -1)
        self.assertEqual(oracle.ask(2, 100, ORACLE_REQUEST), 2)  # limits clear; the seat may try again
        self._settle(oracle)
        self.assertEqual(len(seen), 2)

    def test_no_reply_however_broken_leaves_a_seat_pending(self):
        import http.server
        import threading

        from oracle import Oracle

        replies = {
            "/cut/v1/systemone": (404, b'{"message":"not', 4096),  # error body shorter than it claims
            "/list/v1/systemone": (200, b"[1]", 3),  # valid JSON, not an object
            "/text/v1/systemone": (200, b'{"answers":"no"}', 16),  # answers is not an object
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                status, body, claimed = replies[self.path]
                self.send_response(status)
                self.send_header("Content-Length", str(claimed))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                self.connection.close()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for prefix in ("cut", "list", "text"):
            with self.subTest(prefix):
                base = f"http://127.0.0.1:{server.server_address[1]}/{prefix}"
                oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": base, "COGAME_ORACLE_DEADLINE": "1"})
                self.addCleanup(oracle.close)
                self.assertEqual(oracle.ask(4, 0, ORACLE_REQUEST), 1)
                self._settle(oracle)
                # Whatever went wrong, the seat is told it failed and may ask again; it is never left waiting.
                self.assertEqual(oracle.poll(4, 1, 4096)[0], -1)
                self.assertEqual(oracle.failures, 1)
                self.assertEqual(oracle._reported, 1)

    def test_a_malformed_deadline_only_matters_when_there_is_an_oracle(self):
        from oracle import Oracle

        self.assertIsNone(Oracle.from_env({"COGAME_ORACLE_DEADLINE": "soon"}))

    _NOUL_ASK = {"state": {"t": 0}, "questions": {"g": {"type": "noul", "instructions": "?"}}}

    def _basic_round_trip(self, reply_body):
        """One BASIC ask through the bridge against an endpoint that answers `reply_body`."""
        import host
        from oracle import Oracle

        url, _ = self._server(body=reply_body)
        oracle = Oracle(url, min_interval=24, deadline=2.0)
        self.addCleanup(oracle.close)
        pending = {}
        host.basic_oracle_round(oracle, {"tick": 0, "oracle": [{"slot": 2, "id": 1, "body": self._NOUL_ASK}]}, pending)
        self._settle(oracle)
        return oracle, pending, host.basic_oracle_round(oracle, {"tick": 1, "oracle": []}, pending)

    def test_flatten_drops_what_it_cannot_scale_and_never_raises(self):
        from oracle import flatten

        questions = {
            "g": {"type": "noul"},
            "s": {"type": "score"},
            "c": {"type": "choice", "criteria": {"a": "", "b": ""}},
            "ok": {"type": "noul"},
        }
        answers = {
            "g": {"noul": float("inf")},  # json.loads("1e999")
            "s": {"score": float("-inf")},
            "c": {"choice": "a", "probabilities": [0.5, 0.5], "confidence": float("inf")},
            "ok": {"noul": 0.25, "confidence": float("nan")},
        }
        self.assertEqual(
            flatten(answers, questions),
            {
                "c": {"value": 0, "confidence": -1, "probabilities": {}},
                "ok": {"value": 250, "confidence": -1, "probabilities": {}},
            },
        )
        for junk in ({"g": {"noul": [1]}}, {"g": {"noul": {"x": 1}}}, {"c": {"choice": ["a"], "probabilities": "no"}}):
            self.assertEqual(flatten(junk, questions), {})

    def test_an_unscalable_answer_fails_the_ask_instead_of_ending_the_episode(self):
        # 1e999 parses as infinity. This once raised out of the host loop and took all sixteen seats with it.
        oracle, pending, replies = self._basic_round_trip(b'{"answers":{"g":{"type":"noul","noul":1e999}}}')
        self.assertEqual(replies, [{"slot": 2, "id": 1, "status": -1, "answers": {}}])
        self.assertEqual(pending, {})
        self.assertEqual(oracle.failures, 1)

    def test_a_reply_with_no_usable_answer_is_failed_not_pending(self):
        # Status 0 means "still pending" to the engine: a seat that waits on it never asks again.
        for body in (b'{"answers":{}}', b'{"answers":{"g":{"type":"noul","noul":null}}}', b'{"answers":{"other":{"noul":0.5}}}'):
            with self.subTest(body):
                oracle, pending, replies = self._basic_round_trip(body)
                self.assertEqual(replies, [{"slot": 2, "id": 1, "status": -1, "answers": {}}])
                self.assertEqual(pending, {})
                self.assertEqual(oracle.failures, 1)

    def test_a_bug_while_flattening_fails_that_ask_only(self):
        import host

        with patch.object(host, "flatten", side_effect=RuntimeError("boom")):
            oracle, pending, replies = self._basic_round_trip(b'{"answers":{"g":{"type":"noul","noul":0.5}}}')
        self.assertEqual(replies, [{"slot": 2, "id": 1, "status": -1, "answers": {}}])
        self.assertEqual(pending, {})
        self.assertEqual(oracle.failures, 1)

    def test_only_a_missing_route_stops_the_asking(self):
        from oracle import Oracle

        # A refusal, a provider fault or a legacy-lane pod may be this seat's or this moment's
        # problem. None of them may turn the advisor off for every seat for the rest of the episode.
        for status in (400, 403, 500, 502, 503):
            with self.subTest(status):
                url, seen = self._server(status=status, body=b'{"error":{"message":"no","code":0}}')
                oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": url})
                self.addCleanup(oracle.close)
                self.assertEqual(oracle.ask(2, 0, ORACLE_REQUEST), 1)
                self._settle(oracle)
                self.assertEqual(oracle.poll(2, 1, 4096)[0], -1)
                self.assertEqual(oracle.ask(9, 100, ORACLE_REQUEST), 1)
                self._settle(oracle)
                self.assertEqual(len(seen), 2)
        for status in (404, 405, 501):
            with self.subTest(status):
                url, seen = self._server(status=status, body=b"{}")
                oracle = Oracle.from_env({"COWORLD_LLM_ENDPOINT": url})
                self.addCleanup(oracle.close)
                oracle.ask(2, 0, ORACLE_REQUEST)
                self._settle(oracle)
                self.assertEqual(oracle.ask(9, 100, ORACLE_REQUEST), 0)
        # A direct endpoint has no route to go missing: its 404 is one failed ask.
        url, seen = self._server(status=404, body=b"{}")
        direct = Oracle(url)
        self.addCleanup(direct.close)
        direct.ask(2, 0, ORACLE_REQUEST)
        self._settle(direct)
        self.assertEqual(direct.ask(9, 100, ORACLE_REQUEST), 1)

    def test_failure_log_is_bounded_and_says_when_it_stops(self):
        import contextlib
        import io

        from oracle import Oracle

        url, _ = self._server(status=500, body=b"down")
        oracle = Oracle(url, min_interval=0)
        self.addCleanup(oracle.close)
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            for i in range(12):
                self.assertEqual(oracle.ask(i, 0, ORACLE_REQUEST), 1)
            self._settle(oracle)
        lines = [line for line in captured.getvalue().splitlines() if line.startswith("oracle:")]
        self.assertEqual(sum("failed: HTTP 500 down" in line for line in lines), 8)
        self.assertEqual(sum("not logged" in line for line in lines), 1)
        self.assertEqual(len(lines), 9)
        self.assertEqual(oracle.failures, 12)

    def test_a_sidecar_never_sees_a_credential(self):
        from oracle import Oracle

        url, _ = self._server()
        oracle = Oracle(url + "v1/systemone", "secret", sidecar=True)
        self.addCleanup(oracle.close)
        oracle.ask(1, 0, ORACLE_REQUEST)
        self._settle(oracle)
        self.assertNotIn("authorization", self.requests[0][1])  # the sidecar is reached over plain http

    def test_a_refused_endpoint_says_why_there_is_no_oracle(self):
        import contextlib
        import io

        from oracle import Oracle

        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            self.assertIsNone(
                Oracle.from_env({"COGAME_ORACLE_URL": "http://plain.test/o", "COWORLD_LLM_ENDPOINT": "http://127.0.0.1:1"})
            )
        self.assertIn("COGAME_ORACLE_URL must be https", captured.getvalue())

    def test_a_dripping_reply_is_failed_at_the_deadline_and_dropped_when_it_lands(self):
        import http.server
        import threading
        import time

        from oracle import Oracle

        body = b'{"answers":{"q":{"type":"noul","noul":0.9}}}'

        class Drip(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                for i in range(len(body)):  # a byte every 50 ms: no single socket read ever times out
                    self.wfile.write(body[i : i + 1])
                    self.wfile.flush()
                    time.sleep(0.05)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        oracle = Oracle(f"http://127.0.0.1:{server.server_address[1]}/", deadline=0.3, min_interval=0)
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.ask(3, 0, ORACLE_REQUEST), 1)
        self.assertEqual(oracle.poll(3, 1, 4096)[0], 0)
        time.sleep(0.8)  # past deadline x grace (0.6 s); the reply needs ~2.2 s
        self.assertEqual(oracle.poll(3, 1, 4096)[0], -1)
        self.assertEqual(oracle.failures, 1)
        self.assertEqual(oracle.ask(3, 1, ORACLE_REQUEST), 2)  # the seat is free to ask again
        time.sleep(2.0)  # the first reply lands now, complete and well-formed
        self.assertEqual(oracle.poll(3, 1, 4096)[0], -1)  # and is not resurrected
        self.assertEqual(oracle.failures, 1)

    def test_without_an_oracle_every_ask_is_refused(self):
        """No oracle configured: the engine is not told to ask (no PW_ORACLE), and every bridge
        reply is the empty {"oracle": []} object, never the legacy bare list."""
        import host

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = _stand_in_engine(root, ticks=3, ask_on_tick=(0, 1, 2))
            with patch.dict(
                os.environ,
                COGAME_PLAYER_SEATS_URI=_seat_document(root, {}).as_uri(),
                COGAME_PLAYER_FAILURE_URI=(root / "failure.json").as_uri(),
                COGAME_ORACLE="off",
            ):
                self.assertEqual(host.run(str(engine)), 0)
            out = json.loads((root / "out.json").read_text())
            self.assertEqual(out["env"], [None, None])
            self.assertEqual(out["replies"], [{"oracle": []}] * 3)
            self.assertFalse((root / "failure.json").exists())

    def test_flatten_gives_basic_seats_thousandths_and_choice_indices(self):
        from oracle import flatten

        questions = {
            "press": {"type": "noul", "criteria": {"true": "yes", "false": "no"}},
            "caution": {"type": "score", "criteria": ["bold", "careful"]},
            "formation": {"type": "choice", "criteria": {"spread": "alone", "pairs": "in twos"}},
            "junk": {"type": "score"},
        }
        answers = {
            "press": {"noul": 0.9, "confidence": 0.4},
            "caution": {"score": 1.5},
            "formation": {"choice": "pairs", "probabilities": {"spread": 0.25, "pairs": 0.75, "x": 1}},
            "junk": {"score": "not a number"},
            "unknown": {"noul": 1},
        }
        self.assertEqual(
            flatten(answers, questions),
            {
                "press": {"value": 900, "confidence": 400, "probabilities": {}},
                "caution": {"value": 1500, "confidence": -1, "probabilities": {}},
                "formation": {
                    "value": 1,
                    "confidence": -1,
                    "probabilities": {"spread": 250, "pairs": 750},
                },
            },
        )

    def test_basic_asks_cross_the_bridge_and_answers_return_flattened(self):
        """The engine ships a BASIC seat's ask in its world line; the host answers on a later tick."""
        import host
        from oracle import Oracle

        url, seen = self._server(
            body=b'{"answers":{"guard":{"noul":0.8},"caution":{"score":2,"confidence":0.5}}}'
        )
        oracle = Oracle(url, min_interval=24, deadline=2.0)
        self.addCleanup(oracle.close)
        body = {
            "state": {"tick": 0, "hp": 3},
            "questions": {
                "guard": {"type": "noul", "instructions": "?", "criteria": {"true": "t", "false": "f"}},
                "caution": {"type": "score", "instructions": "?", "criteria": ["a", "b", "c"]},
            },
        }
        pending = {}
        replies = host.basic_oracle_round(oracle, {"tick": 0, "oracle": [{"slot": 2, "id": 1, "body": body}]}, pending)
        self.assertEqual(replies, [])
        self.assertEqual(set(pending), {2})
        self._settle(oracle)
        self.assertEqual(seen[0]["state"], body["state"])
        self.assertEqual(seen[0]["questions"], body["questions"])
        replies = host.basic_oracle_round(oracle, {"tick": 1, "oracle": []}, pending)
        self.assertEqual(
            replies,
            [
                {
                    "slot": 2,
                    "id": 1,
                    "status": 2,
                    "answers": {
                        "guard": {"value": 800, "confidence": -1, "probabilities": {}},
                        "caution": {"value": 2000, "confidence": 500, "probabilities": {}},
                    },
                }
            ],
        )
        self.assertEqual(pending, {})
        # A second ask inside the interval is refused at once (the engine gates this too; the
        # host's refusal is a backstop); after the interval it goes through.
        replies = host.basic_oracle_round(
            oracle, {"tick": 2, "oracle": [{"slot": 2, "id": 2, "body": body}]}, pending
        )
        self.assertEqual(replies, [{"slot": 2, "id": 2, "status": -1, "answers": {}}])
        replies = host.basic_oracle_round(
            oracle, {"tick": 30, "oracle": [{"slot": 2, "id": 3, "body": body}]}, pending
        )
        self.assertEqual(replies, [])
        self._settle(oracle)
        self.assertEqual(len(seen), 2)
        replies = host.basic_oracle_round(oracle, {"tick": 31, "oracle": []}, pending)
        self.assertEqual([(r["id"], r["status"]) for r in replies], [(3, 2)])
        self.assertEqual(pending, {})

    def test_basic_bridge_reply_carries_oracle_replies_and_the_engine_env(self):
        """With an oracle configured the host replies {commands, oracle} and enables BASIC asks."""
        import host
        from oracle import Oracle

        url, _ = self._server(body=b'{"answers":{"q":{"noul":0.25}}}')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good"
            good_data = b"idle = 1\n"
            good.write_bytes(good_data)
            seats = [
                dict(
                    slot=i,
                    file_uri=good.as_uri(),
                    size_bytes=len(good_data),
                    content_hash="sha256:" + hashlib.sha256(good_data).hexdigest(),
                    log_uri=(root / f"{i}.log").as_uri(),
                )
                for i in range(16)
            ]
            doc = root / "seats.json"
            doc.write_text(
                json.dumps(
                    dict(schema="coworld-player-seats/1", seats=seats, player_status_uri=(root / "status").as_uri())
                )
            )
            # A stand-in engine: asks once on tick 0, then reads replies until the answer lands.
            engine = root / "engine"
            engine.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, socket, sys, time\n"
                "s = socket.socket(fileno=int(os.environ['PW_POLICY_FD']))\n"
                "f = s.makefile('rw')\n"
                "out = {'env': [os.environ.get('PW_ORACLE'), os.environ.get('PW_ORACLE_INTERVAL')], 'replies': []}\n"
                "body = {'state': 's', 'questions': {'q': {'type': 'noul', 'instructions': '?', 'criteria': {'true': 't', 'false': 'f'}}}}\n"
                "for tick in range(200):\n"
                "    asks = [{'slot': 5, 'id': 1, 'body': body}] if tick == 0 else []\n"
                "    f.write(json.dumps({'rulesVersion': 36, 'tick': tick, 'oracle': asks}) + '\\n'); f.flush()\n"
                "    r = json.loads(f.readline())\n"
                "    assert isinstance(r, dict) and set(r) == {'oracle'}, r\n"
                "    if r['oracle']: out['replies'] = r['oracle']; break\n"
                "    time.sleep(0.02)\n"
                f"open({str(root / 'out.json')!r}, 'w').write(json.dumps(out))\n"
            )
            engine.chmod(0o755)
            with patch.dict(
                os.environ,
                COGAME_PLAYER_SEATS_URI=doc.as_uri(),
                COGAME_PLAYER_FAILURE_URI=(root / "failure.json").as_uri(),
            ), patch.object(Oracle, "from_env", classmethod(lambda cls, env=None: Oracle(url, min_interval=7))):
                self.assertEqual(host.run(str(engine)), 0)
            out = json.loads((root / "out.json").read_text())
            self.assertEqual(out["env"], ["1", "7"])
            self.assertEqual(
                out["replies"],
                [{"slot": 5, "id": 1, "status": 1, "answers": {"q": {"value": 250, "confidence": -1, "probabilities": {}}}}],
            )

    def test_tick_pacing_holds_the_bridge_to_real_time(self):
        """COGAME_TICK_SECONDS makes each bridge tick take at least that long (local evaluation aid)."""
        import time

        import host

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good"
            good_data = b"idle = 1\n"
            good.write_bytes(good_data)
            seats = [
                dict(
                    slot=i,
                    file_uri=good.as_uri(),
                    size_bytes=len(good_data),
                    content_hash="sha256:" + hashlib.sha256(good_data).hexdigest(),
                    log_uri=(root / f"{i}.log").as_uri(),
                )
                for i in range(16)
            ]
            doc = root / "seats.json"
            doc.write_text(
                json.dumps(
                    dict(schema="coworld-player-seats/1", seats=seats, player_status_uri=(root / "status").as_uri())
                )
            )
            engine = root / "engine"
            engine.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, socket\n"
                "s = socket.socket(fileno=int(os.environ['PW_POLICY_FD']))\n"
                "f = s.makefile('rw')\n"
                "for tick in range(8):\n"
                "    f.write(json.dumps({'rulesVersion': 36, 'tick': tick, 'oracle': []}) + '\\n'); f.flush()\n"
                "    assert isinstance(json.loads(f.readline()), dict)\n"
            )
            engine.chmod(0o755)
            with patch.dict(
                os.environ,
                COGAME_PLAYER_SEATS_URI=doc.as_uri(),
                COGAME_PLAYER_FAILURE_URI=(root / "failure.json").as_uri(),
                COGAME_TICK_SECONDS="0.05",
            ):
                started = time.monotonic()
                self.assertEqual(host.run(str(engine)), 0)
                self.assertGreaterEqual(time.monotonic() - started, 0.35)

    def test_oracle_log_journals_requests_and_answers(self):
        from oracle import Oracle

        url, _ = self._server()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oracle.jsonl"
            oracle = Oracle(url, log_path=str(path))
            self.addCleanup(oracle.close)
            body = json.dumps({"state": "ping", "questions": {"q": {"type": "noul", "instructions": "?"}}}).encode()
            self.assertEqual(oracle.ask(4, 7, body), 1)
            self._settle(oracle)
            row = json.loads(path.read_text().splitlines()[0])
            self.assertEqual((row["slot"], row["id"], row["tick"]), (4, 1, 7))
            self.assertEqual(row["model"], "jev-latest")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(row["request"]["state"], "ping")
            self.assertEqual(row["answers"], {"q": {"type": "noul", "noul": 0.9}})
            self.assertGreaterEqual(row["latency_ms"], 0)

    def test_oracle_log_repairs_existing_permissions(self):
        from oracle import Oracle

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oracle.jsonl"
            path.write_text("")
            path.chmod(0o644)
            oracle = Oracle("https://example.invalid/", log_path=str(path))
            oracle.close()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_guest_cannot_pick_the_endpoint_or_send_junk(self):
        from oracle import Oracle

        oracle = Oracle("https://example.invalid/")
        self.addCleanup(oracle.close)
        self.assertEqual(oracle.ask(0, 0, b"not json"), 0)
        self.assertEqual(oracle.ask(0, 0, b'{"url":"https://evil","questions":{}}'), 0)
        self.assertEqual(oracle.ask(0, 0, b'{"state":1,"questions":[]}'), 0)
        self.assertEqual(oracle.ask(0, 0, b"x" * (40 * 1024)), 0)
        self.assertIsNone(Oracle.from_env({}))
        self.assertIsNone(Oracle.from_env({"COGAME_ORACLE_URL": "http://plain"}))
        configured = Oracle.from_env({"COGAME_ORACLE_URL": "https://api.example/", "COGAME_ORACLE_INTERVAL": "48"})
        self.assertEqual(configured.min_interval, 48)
        configured.close()


GOOD_SOURCE = b"idle = 1\n"
IDLE_STUB = b"idle = 1\n"  # what the host stages for a forfeited seat


def _seat_document(root, files):
    """A sixteen-seat document; `files` maps a slot to the bytes it submits (others submit GOOD_SOURCE)."""
    seats = []
    for slot in range(16):
        data = files.get(slot, GOOD_SOURCE)
        path = root / f"seat-{slot}"
        path.write_bytes(data)
        seats.append(
            dict(
                slot=slot,
                file_uri=path.as_uri(),
                size_bytes=len(data),
                content_hash="sha256:" + hashlib.sha256(data).hexdigest(),
                log_uri=(root / f"{slot}.log").as_uri(),
            )
        )
    doc = root / "seats.json"
    doc.write_text(
        json.dumps(dict(schema="coworld-player-seats/1", seats=seats, player_status_uri=(root / "status").as_uri()))
    )
    return doc


def _zip(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def _stand_in_engine(root, ticks=1, ask_on_tick=()):
    """An engine that records what the host staged for it and every bridge reply, then exits 0.

    It writes {staged, contents (slot -> sha256 of the staged file), siblings, replies, env} to root/out.json.
    """
    engine = root / "engine"
    engine.write_text(
        "#!/usr/bin/env python3\n"
        "import hashlib, json, os, socket, sys\n"
        "if len(sys.argv) > 1:  # --check-coglet:<source>\n"
        "    code = open(sys.argv[1].partition(':')[2] + '.step.wasm', 'rb').read()\n"
        "    while b'spin' in code: pass\n"
        "    if b'hoard' in code: bytearray(1 << 31)\n"
        "    if b'refused' in code: print('step.wasm: no')\n"
        "    sys.exit(b'refused' in code)\n"
        "from urllib.parse import unquote, urlsplit\n"
        "path = lambda uri: unquote(urlsplit(uri).path)\n"
        "doc = json.load(open(path(os.environ['COGAME_PLAYER_SEATS_URI'])))\n"
        "contents = {str(s['slot']): hashlib.sha256(open(path(s['file_uri']), 'rb').read()).hexdigest() for s in doc['seats']}\n"
        "staging = os.path.dirname(path(doc['seats'][0]['file_uri']))\n"
        "siblings = {n: hashlib.sha256(open(os.path.join(staging, n), 'rb').read()).hexdigest()\n"
        "            for n in os.listdir(staging) if n.startswith('player-') and not n.endswith('.bas')}\n"
        "s = socket.socket(fileno=int(os.environ['PW_POLICY_FD']))\n"
        "f = s.makefile('rw')\n"
        "body = {'state': 's', 'questions': {'q': {'type': 'noul', 'instructions': '?'}}}\n"
        "replies = []\n"
        f"for tick in range({ticks}):\n"
        f"    asks = [{{'slot': 1, 'id': tick + 1, 'body': body}}] if tick in {tuple(ask_on_tick)!r} else []\n"
        "    f.write(json.dumps({'rulesVersion': 36, 'tick': tick, 'oracle': asks}) + '\\n'); f.flush()\n"
        "    replies.append(json.loads(f.readline()))\n"
        "out = {'staged': doc, 'contents': contents, 'replies': replies, 'siblings': siblings,\n"
        "       'env': [os.environ.get('PW_ORACLE'), os.environ.get('PW_ORACLE_INTERVAL')]}\n"
        f"open({str(root / 'out.json')!r}, 'w').write(json.dumps(out))\n"
    )
    engine.chmod(0o755)
    return engine


class SeatStagingTests(unittest.TestCase):
    """Every seat is a BASIC source file or a package; anything else forfeits that seat alone and the episode still runs."""

    def _run(self, files):
        import host

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = _stand_in_engine(root)
            failure = root / "failure.json"
            with patch.dict(
                os.environ,
                COGAME_PLAYER_SEATS_URI=_seat_document(root, files).as_uri(),
                COGAME_PLAYER_FAILURE_URI=failure.as_uri(),
                COGAME_ORACLE="off",
            ):
                rc = host.run(str(engine))
            out = json.loads((root / "out.json").read_text())
            out["rc"] = rc
            out["failure"] = json.loads(failure.read_text()) if failure.exists() else None
            return out

    def _assert_forfeited(self, out, slot, message):
        self.assertEqual(out["rc"], 0)
        self.assertEqual(out["failure"], {"message": message, "failed_policy_index": slot})
        staged = {seat["slot"]: seat for seat in out["staged"]["seats"]}
        self.assertEqual(len(staged), 16)
        idle = staged[slot]
        self.assertTrue(idle["file_uri"].endswith("/idle.bas"), idle["file_uri"])
        self.assertEqual(idle["size_bytes"], len(IDLE_STUB))
        self.assertEqual(idle["content_hash"], "sha256:" + hashlib.sha256(IDLE_STUB).hexdigest())
        self.assertEqual(out["contents"][str(slot)], hashlib.sha256(IDLE_STUB).hexdigest())
        for other in range(16):
            if other == slot:
                continue
            seat = staged[other]
            self.assertTrue(seat["file_uri"].endswith(f"/player-{other}.bas"), seat["file_uri"])
            self.assertEqual(seat["size_bytes"], len(GOOD_SOURCE))
            self.assertEqual(seat["content_hash"], "sha256:" + hashlib.sha256(GOOD_SOURCE).hexdigest())
            self.assertEqual(out["contents"][str(other)], hashlib.sha256(GOOD_SOURCE).hexdigest())
        # No oracle configured: the reply is the empty object, never a bare list.
        self.assertEqual(out["replies"], [{"oracle": []}])
        self.assertIsInstance(out["replies"][0], dict)

    def test_a_wasm_module_is_forfeited_and_the_other_seats_keep_their_source(self):
        out = self._run({7: b"\x00asm\x01\x00\x00\x00" + b"\x00" * 40})
        self._assert_forfeited(
            out,
            7,
            "Policy initialization failed: A bare WASM module is not a policy; "
            "submit BASIC source or a ZIP of a Coglet package",
        )

    def test_a_coglet_package_is_staged_beside_an_idle_source(self):
        code, manifest = b"\0asm code", b'{"id": 1}'
        out = self._run({4: _zip({"step.wasm": code, "manifest.json": manifest, "provenance.cbor": b"x"})})
        self.assertEqual((out["rc"], out["failure"]), (0, None))
        seat = out["staged"]["seats"][4]
        self.assertTrue(seat["file_uri"].endswith("/player-4.bas"))
        self.assertEqual(out["contents"]["4"], hashlib.sha256(IDLE_STUB).hexdigest())
        self.assertEqual(seat["content_hash"], "sha256:" + out["contents"]["4"])
        self.assertEqual(
            out["siblings"],
            {
                "player-4.bas.step.wasm": hashlib.sha256(code).hexdigest(),
                "player-4.bas.coglet.json": hashlib.sha256(manifest).hexdigest(),
            },
        )

    def test_a_bad_coglet_package_is_forfeited(self):
        import coglet_package

        layout = "a Coglet package holds step.wasm and manifest.json at its top level"
        good = {"step.wasm": b"\0asm", "manifest.json": b"{}"}
        for files, why in (
            ({"step.wasm": b"\0asm"}, layout),
            (good | {"../x": b""}, layout),
            (good | {"step.wasm": b"text"}, "step.wasm is not a WebAssembly module"),
            (good | {"manifest.json": b"{"}, "manifest.json is not JSON"),
            (good | {"step.wasm": b"\0asm" + bytes(4 * 1024 * 1024)}, "step.wasm exceeds 4096 KiB"),
        ):
            with self.subTest(why), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(coglet_package.CogletRejected) as raised:
                    coglet_package.stage_coglet(_zip(files), Path(tmp) / "player-2.bas")
                self.assertEqual((str(raised.exception), os.listdir(tmp)), (why, []))
        out = self._run({2: _zip({"step.wasm": b"\0asm"})})
        self._assert_forfeited(out, 2, "Policy initialization failed: " + layout)

    def test_a_coglet_the_engine_cannot_load_is_forfeited(self):
        import coglet_package

        slow = "step.wasm takes too much time or memory to compile"
        with patch.object(coglet_package, "CHECK_CPU_SECONDS", 1):
            for code, why in (
                (b"\0asm refused", "step.wasm: no"),
                (b"\0asm spin", slow),
                (b"\0asm hoard", "the Coglet cannot be loaded"),
            ):
                if b"hoard" in code and sys.platform != "linux":
                    continue  # the memory limit is set on Linux only
                with self.subTest(why):
                    out = self._run({2: _zip({"step.wasm": code, "manifest.json": b"{}"})})
                    self._assert_forfeited(out, 2, "Policy initialization failed: " + why)

    def test_seats_with_the_same_coglet_are_checked_once(self):
        import host

        for problem in (None, "no"):
            package = _zip({"step.wasm": b"\0asm", "manifest.json": b"{}"})
            with self.subTest(problem), patch.object(host, "coglet_problem", return_value=problem) as check:
                out = self._run({slot: package for slot in range(4)})
                self.assertEqual((check.call_count, out["failure"] is None), (1, problem is None))

    def test_a_zip_too_large_for_a_coglet_is_not_opened(self):
        import coglet_package

        package = _zip({"step.wasm": b"\0asm", "manifest.json": b"{}"})
        self.assertTrue(coglet_package.is_coglet_package(package))
        with patch.object(coglet_package, "MAX_PACKAGE", len(package) - 1):
            self.assertFalse(coglet_package.is_coglet_package(package))

    def test_a_non_utf8_or_oversize_source_is_forfeited(self):
        with self.subTest("not UTF-8"):
            out = self._run({3: b"\xff\xfe idle = 1\n"})
            self._assert_forfeited(out, 3, "Policy initialization failed: BASIC source is not UTF-8")
        # The limit is 128 KiB, matching maxSourceBytes in bots.nim; the boundary is exact.
        with self.subTest("over 128 KiB"):
            out = self._run({12: b"x" * (128 * 1024 + 1)})
            self._assert_forfeited(out, 12, "Policy initialization failed: BASIC source exceeds 128 KiB")
        with self.subTest("exactly 128 KiB is accepted"):
            out = self._run({12: b"x" * (128 * 1024)})
            self.assertEqual((out["rc"], out["failure"]), (0, None))
            self.assertEqual(out["contents"]["12"], hashlib.sha256(b"x" * (128 * 1024)).hexdigest())

    def test_a_hash_mismatch_still_forfeits_by_exception_name(self):
        import host

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = _seat_document(root, {})
            seats = json.loads(doc.read_text())
            seats["seats"][2]["content_hash"] = "sha256:wrong"
            doc.write_text(json.dumps(seats))
            failure = root / "failure.json"
            with patch.dict(
                os.environ,
                COGAME_PLAYER_SEATS_URI=doc.as_uri(),
                COGAME_PLAYER_FAILURE_URI=failure.as_uri(),
                COGAME_ORACLE="off",
            ):
                self.assertEqual(host.run(str(_stand_in_engine(root))), 0)
            self.assertEqual(
                json.loads(failure.read_text()), {"message": "Policy initialization failed: ValueError", "failed_policy_index": 2}
            )


def _schema_errors(schema, value, path="$"):
    """The subset of JSON Schema the manifest's config_schema uses; returns the violations."""
    kinds = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}
    kind = schema.get("type")
    if kind and (not isinstance(value, kinds[kind]) or (kind in ("integer", "number") and isinstance(value, bool))):
        return [f"{path}: expected {kind}"]
    errors = []
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")
    if "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: below {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        errors.append(f"{path}: above {schema['maximum']}")
    if "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(f"{path}: shorter than {schema['minLength']}")
    if kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            errors.append(f"{path}: {len(value)} items")
        for i, item in enumerate(value):
            errors += _schema_errors(schema.get("items", {}), item, f"{path}[{i}]")
    if kind == "object":
        properties = schema.get("properties", {})
        errors += [f"{path}: missing {key}" for key in schema.get("required", []) if key not in value]
        for key, item in value.items():
            if key in properties:
                errors += _schema_errors(properties[key], item, f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected {key}")
    return errors


class ManifestTests(unittest.TestCase):
    """The manifest template's inline player guide and variants."""

    manifest = json.loads((Path(__file__).parent / "coworld_manifest_template.json").read_text())

    def test_the_inline_readme_is_the_player_guide(self):
        sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
        from sync_readme import player_readme

        guide = (Path(__file__).parent / "guide.md").read_text()
        readme = self.manifest["game"]["docs"]["readme"]
        self.assertEqual(readme, {"type": "text", "value": player_readme(guide)}, "run python3 coworld/tools/sync_readme.py")
        # Operator sections stay out of the game page; player rules stay in.
        for internal in ("Private Jev decision export", "Comparing two builds on hosted episodes",
                         "What the advisor switches are worth", "Against the league leader", "readme:skip"):
            self.assertNotIn(internal, readme["value"])
        for rules in ("# Paintbot PW\n\nSixteen wheeled cogs", "## Combat and equipment", "## Heartwick arena",
                      "### FFA-kin mode (Heartland)", "## Advisor oracle"):
            self.assertIn(rules, readme["value"])

    def test_readme_markers_must_balance(self):
        sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
        from sync_readme import player_readme

        self.assertEqual(player_readme("a\n<!-- readme:skip-start -->\nx\n<!-- readme:skip-end -->\n\nb\n"), "a\nb\n")
        for bad in ("<!-- readme:skip-start -->\n", "<!-- readme:skip-end -->\n",
                    "<!-- readme:skip-start -->\n<!-- readme:skip-start -->\n"):
            with self.assertRaises(ValueError):
                player_readme(bad)

    def _config(self, variant_id):
        """A variant's game_config as the platform hands it to the engine (tokens added)."""
        variant = next(v for v in self.manifest["variants"] if v["id"] == variant_id)
        return dict(variant["game_config"], tokens=[f"t{i}" for i in range(16)])

    def test_every_variant_and_the_certification_config_validate(self):
        schema = self.manifest["game"]["config_schema"]
        for variant in self.manifest["variants"]:
            with self.subTest(variant["id"]):
                self.assertEqual(_schema_errors(schema, self._config(variant["id"])), [])
        certification = dict(self.manifest["certification"]["game_config"], tokens=[f"t{i}" for i in range(16)])
        self.assertEqual(_schema_errors(schema, certification), [])
        self.assertNotIn("mode", self.manifest["certification"]["game_config"])

    def test_teams_variants_pay_five_glory_per_life_and_cog_behind(self):
        schema = self.manifest["game"]["config_schema"]
        for variant in self.manifest["variants"]:
            with self.subTest(variant["id"]):
                config = self._config(variant["id"])
                if config.get("mode") == "ffa_kin":
                    self.assertNotIn("glory", config)
                else:
                    self.assertEqual(config["glory"], {"behind_lives": 5, "behind_cogs": 10})
        competition = self._config("competition")
        self.assertEqual(_schema_errors(schema, dict(competition, glory={
            "quiet_supplies": 0, "quiet_supplies_seconds": 600, "behind_lives": 1000,
            "behind_lives_seconds": 1, "heart": 20, "behind_cogs": 1000, "behind_cogs_seconds": 600})), [])
        for bad in ({"behind": 5}, {"behind_lives": -1}, {"behind_lives": 1001},
                    {"behind_lives_seconds": 0}, {"behind_lives": 1.5}, {"behind_cogs": 1001},
                    {"behind_cogs_seconds": 0}, {"behind_cogs": -1}, []):
            self.assertTrue(_schema_errors(schema, dict(competition, glory=bad)), bad)

    def test_vision_range_is_an_optional_whole_number_of_metres(self):
        schema = self.manifest["game"]["config_schema"]
        competition = self._config("competition")
        for variant in self.manifest["variants"]:
            self.assertNotIn("vision_range", variant["game_config"])
        for good in (1, 20, 200):
            self.assertEqual(_schema_errors(schema, dict(competition, vision_range=good)), [])
        for bad in (0, 201, -20, "20", 20.5, True):
            self.assertTrue(_schema_errors(schema, dict(competition, vision_range=bad)), bad)

    def test_heartland_is_competition_in_ffa_kin_mode(self):
        # Heartland is its own Coworld now (coworld/heartland), on this same engine: its config is
        # the competition config in FFA-kin mode, and this manifest's schema still accepts it.
        heartland_manifest = json.loads((Path(__file__).parents[1] / "heartland/coworld_manifest_template.json").read_text())
        variant = next(v for v in heartland_manifest["variants"] if v["id"] == "heartland")
        heartland = dict(variant["game_config"], tokens=[f"t{i}" for i in range(16)])
        competition = self._config("competition")
        self.assertFalse({"heartland", "heartland-big"} & {v["id"] for v in self.manifest["variants"]})
        self.assertEqual(heartland["mode"], "ffa_kin")
        self.assertEqual(heartland["max_ticks"], 8640)
        self.assertEqual(heartland["kin_layout"], "cousins")
        self.assertNotIn("slots", heartland)
        self.assertEqual(
            {k: v for k, v in heartland.items() if k not in ("mode", "max_ticks", "kin_layout")},
            {k: v for k, v in competition.items() if k not in ("slots", "max_ticks", "glory")},
        )
        # The validator refuses what the schema refuses.
        schema = self.manifest["game"]["config_schema"]
        self.assertTrue(_schema_errors(schema, dict(heartland, mode="ffa")))
        self.assertTrue(_schema_errors(schema, dict(heartland, max_ticks=28801)))
        self.assertTrue(_schema_errors(schema, dict(heartland, extra=1)))
        self.assertTrue(_schema_errors(schema, dict(heartland, kin_layout="triples")))
        for layout in ("sampled", "fours", "pairs", "trios_loner", "cousins", "strangers", "clones"):
            self.assertEqual(_schema_errors(schema, dict(heartland, kin_layout=layout)), [])
        # No paintbot-pw variant is FFA-kin or pins a layout.
        for variant in self.manifest["variants"]:
            self.assertNotIn("kin_layout", variant["game_config"])
            self.assertNotEqual(variant["game_config"].get("mode"), "ffa_kin")
        # The certifier seats every declared player in its (teams) fixture and fails one that has
        # no slot. players/ffa.bas calls FFA-only host functions, so it cannot run there and is
        # not a declared player; it is a declared player of the heartland Coworld instead.
        seated = {p["player_id"] for p in self.manifest["certification"]["players"]}
        for player in self.manifest["player"]:
            self.assertIn(player["id"], seated)
            self.assertTrue((Path(__file__).parent / player["file"]).is_file(), player["file"])
        self.assertNotIn("players/ffa.bas", {p["file"] for p in self.manifest["player"]})
        self.assertTrue((Path(__file__).parent / "players/ffa.bas").is_file())


class HostSeatCountTests(unittest.TestCase):
    def test_the_roster_sets_the_seat_count(self):
        import host

        self.assertEqual(host.MAX_SEATS, 256)
        for seats in (1, 257):
            doc = {"schema": "coworld-player-seats/1", "seats": [{"slot": i} for i in range(seats)]}
            with patch.object(host, "load_seats", return_value=doc), patch.dict(os.environ, {"COGAME_PLAYER_SEATS_URI": "x"}):
                with self.assertRaisesRegex(ValueError, "seats must be 2 .. 256"):
                    host.run("/nonexistent/paintbot")

    def test_the_seat_file_loader_takes_every_roster_size(self):
        # Heartland Big's 50-seat rounds died in the host on a stale 32-seat cap in load_seats
        # that the mocked test above never reached.
        from seats import MAX_SEATS, load_seats

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def roster(n):
                doc = {"schema": "coworld-player-seats/1", "player_status_uri": (tmp / "status.json").as_uri(),
                       "seats": [{"slot": i, "log_uri": (tmp / f"p{i}.log").as_uri(), "size_bytes": 0} for i in range(n)]}
                path = tmp / f"seats-{n}.json"
                path.write_text(json.dumps(doc))
                return path.as_uri()

            for n in (16, 50, 100, MAX_SEATS):
                self.assertEqual(len(load_seats(roster(n))["seats"]), n)
            with self.assertRaisesRegex(ValueError, "N <= 256"):
                load_seats(roster(MAX_SEATS + 1))


class HeartlandManifestTests(unittest.TestCase):
    """coworld/heartland: the same engine in FFA-kin mode, published as its own Coworld."""

    root = Path(__file__).parents[1] / "heartland"
    manifest = json.loads((root / "coworld_manifest_template.json").read_text())
    paintbot = json.loads((Path(__file__).parent / "coworld_manifest_template.json").read_text())

    def test_every_config_is_ffa_kin_and_validates(self):
        schema = self.manifest["game"]["config_schema"]
        self.assertEqual(self.manifest["game"]["name"], "heartland")
        self.assertEqual(schema["properties"]["mode"]["enum"], ["ffa_kin"])
        self.assertIn("mode", schema["required"])
        configs = {v["id"]: v["game_config"] for v in self.manifest["variants"]}
        configs["certification"] = self.manifest["certification"]["game_config"]
        self.assertEqual(sorted(configs), ["certification", "heartland", "heartland-big"])
        for name, config in configs.items():
            with self.subTest(name):
                self.assertEqual(config["mode"], "ffa_kin")
                tokens = [f"t{i}" for i in range(len(config["players"]))]
                self.assertEqual(_schema_errors(schema, dict(config, tokens=tokens)), [])
        # The seat count is the roster: Heartland 16, Heartland Big 50 in 10 tribes of 5.
        self.assertEqual(len(configs["heartland"]["players"]), 16)
        self.assertEqual(len(configs["heartland-big"]["players"]), 50)
        self.assertEqual(configs["heartland-big"]["kin_layout"], "tribes")
        tokens = [f"t{i}" for i in range(16)]
        # A teams config is not a Heartland config.
        self.assertTrue(_schema_errors(schema, dict(configs["heartland"], tokens=tokens, mode="teams")))
        self.assertTrue(_schema_errors(schema, {k: v for k, v in dict(configs["heartland"], tokens=tokens).items() if k != "mode"}))

    def test_players_readme_and_engine_contract_track_paintbot(self):
        sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
        from sync_readme import synced_files

        stale = [str(path) for path, text in synced_files().items() if not path.is_file() or path.read_text() != text]
        self.assertEqual(stale, [], "run python3 coworld/tools/sync_readme.py")
        seated = {p["player_id"] for p in self.manifest["certification"]["players"]}
        self.assertEqual(len(self.manifest["certification"]["players"]), 16)
        for player in self.manifest["player"]:
            self.assertIn(player["id"], seated)
            self.assertTrue((self.root / player["file"]).is_file(), player["file"])
        self.assertTrue(self.manifest["game"]["docs"]["readme"]["value"].startswith("# Heartland\n"))
        # Same image, protocols, results and replay viewer as paintbot-pw: only the mode differs.
        for key in ("runnable", "replay_viewer", "protocols", "player_runtime"):
            self.assertEqual(self.manifest["game"][key], self.paintbot["game"][key], key)
        # Seat-sized arrays take 2 .. 256 entries here (paintbot-pw's teams game: 16).
        for key in ("tokens", "players"):
            ours = dict(self.manifest["game"]["config_schema"]["properties"][key])
            self.assertEqual((ours.pop("minItems"), ours.pop("maxItems")), (2, 256))
            ours.pop("description", None)
            theirs = {k: v for k, v in self.paintbot["game"]["config_schema"]["properties"][key].items()
                      if k not in ("minItems", "maxItems", "description")}
            self.assertEqual(ours, theirs, key)
        for key in ("seed", "max_ticks", "kin_layout", "map", "vision_range"):
            self.assertEqual(self.manifest["game"]["config_schema"]["properties"][key],
                             self.paintbot["game"]["config_schema"]["properties"][key], key)


if __name__ == "__main__":
    unittest.main()
