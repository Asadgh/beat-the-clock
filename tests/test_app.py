import time
import unittest

from app import (
    DEFAULT_TIME,
    MAX_ROUND_TIME,
    MIN_ROUND_TIME,
    PLAYER_IDS,
    app,
    connection_counts,
    state,
    state_lock,
    update_player_connection,
)


def reset_state_for_test():
    with state_lock:
        state["round_time"] = DEFAULT_TIME
        state["game_over"] = False
        state["winner"] = None
        for pid in PLAYER_IDS:
            state["players"][pid]["time"] = DEFAULT_TIME
            state["players"][pid]["running"] = False
            state["players"][pid]["name"] = f"Player {pid}"
            state["players"][pid]["connected"] = False
            connection_counts[pid] = 0


class BeatTheClockTests(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()
        reset_state_for_test()

    def test_rejects_invalid_json(self):
        response = self.client.post(
            "/action",
            data="not-json",
            content_type="text/plain",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["ok"])

    def test_rejects_unknown_action_and_invalid_player(self):
        unknown = self.client.post("/action", json={"type": "dance"})
        bad_pid = self.client.post("/action", json={"type": "toggle", "pid": "3"})

        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(bad_pid.status_code, 400)

    def test_reset_clamps_round_time(self):
        too_short = self.client.post(
            "/action",
            json={"type": "reset", "round_time": -5},
        )
        self.assertEqual(too_short.status_code, 200)
        with state_lock:
            self.assertEqual(state["round_time"], MIN_ROUND_TIME)
            self.assertEqual(state["players"]["1"]["time"], MIN_ROUND_TIME)

        too_long = self.client.post(
            "/action",
            json={"type": "reset", "round_time": 9999},
        )
        self.assertEqual(too_long.status_code, 200)
        with state_lock:
            self.assertEqual(state["round_time"], MAX_ROUND_TIME)
            self.assertEqual(state["players"]["2"]["time"], MAX_ROUND_TIME)

    def test_set_name_trims_and_defaults_empty_names(self):
        response = self.client.post(
            "/action",
            json={"type": "set_name", "pid": "1", "name": "  abcdefghijklmnopqrstu  "},
        )
        self.assertEqual(response.status_code, 200)
        with state_lock:
            self.assertEqual(state["players"]["1"]["name"], "abcdefghijklmnopqrst")

        response = self.client.post(
            "/action",
            json={"type": "set_name", "pid": "1", "name": "   "},
        )
        self.assertEqual(response.status_code, 200)
        with state_lock:
            self.assertEqual(state["players"]["1"]["name"], "Player 1")

    def test_toggle_starts_player_then_hands_off_to_opponent(self):
        started = self.client.post("/action", json={"type": "toggle", "pid": "1"})
        self.assertEqual(started.status_code, 200)
        with state_lock:
            self.assertTrue(state["players"]["1"]["running"])
            self.assertFalse(state["players"]["2"]["running"])

        handed_off = self.client.post("/action", json={"type": "toggle", "pid": "1"})
        self.assertEqual(handed_off.status_code, 200)
        with state_lock:
            self.assertFalse(state["players"]["1"]["running"])
            self.assertTrue(state["players"]["2"]["running"])

    def test_waiting_player_cannot_take_over_clock(self):
        self.client.post("/action", json={"type": "toggle", "pid": "1"})
        response = self.client.post("/action", json={"type": "toggle", "pid": "2"})

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.get_json()["ok"])
        with state_lock:
            self.assertTrue(state["players"]["1"]["running"])
            self.assertFalse(state["players"]["2"]["running"])

    def test_set_time_requires_both_players_paused(self):
        self.client.post("/action", json={"type": "toggle", "pid": "1"})
        response = self.client.post("/action", json={"type": "set_time", "time": 60})

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.get_json()["ok"])

    def test_timer_loop_ends_round_when_time_runs_out(self):
        with state_lock:
            state["round_time"] = 0.12
            state["game_over"] = False
            state["winner"] = None
            for pid in PLAYER_IDS:
                state["players"][pid]["time"] = 0.12
                state["players"][pid]["running"] = False

        response = self.client.post("/action", json={"type": "toggle", "pid": "1"})
        self.assertEqual(response.status_code, 200)

        time.sleep(0.35)

        with state_lock:
            self.assertTrue(state["game_over"])
            self.assertEqual(state["winner"], "2")
            self.assertFalse(state["players"]["1"]["running"])
            self.assertFalse(state["players"]["2"]["running"])
            self.assertEqual(state["players"]["1"]["time"], 0.0)

    def test_toggle_is_rejected_after_game_over(self):
        with state_lock:
            state["game_over"] = True
            state["winner"] = "2"

        response = self.client.post("/action", json={"type": "toggle", "pid": "1"})

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.get_json()["ok"])

    def test_player_connection_bookkeeping(self):
        update_player_connection("1", 1)
        with state_lock:
            self.assertTrue(state["players"]["1"]["connected"])

        update_player_connection("1", -1)
        with state_lock:
            self.assertFalse(state["players"]["1"]["connected"])

    def test_qr_endpoint_returns_svg(self):
        response = self.client.get("/qr?p=1", headers={"Host": "localhost:3000"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/svg+xml")
        self.assertIn(b"<svg", response.data)


if __name__ == "__main__":
    unittest.main()
