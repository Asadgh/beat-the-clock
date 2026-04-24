import json
import math
import queue
import socket
import threading
import time
from typing import Any, Dict, List, Optional

from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)


# Game state

PLAYER_IDS = ("1", "2")
DEFAULT_TIME = 30.0
MIN_ROUND_TIME = 10.0
MAX_ROUND_TIME = 600.0
MAX_NAME_LENGTH = 20
TICK_INTERVAL = 0.05

state: Dict[str, Any] = {
    "players": {
        "1": {
            "time": DEFAULT_TIME,
            "running": False,
            "name": "Player 1",
            "connected": False,
        },
        "2": {
            "time": DEFAULT_TIME,
            "running": False,
            "name": "Player 2",
            "connected": False,
        },
    },
    "round_time": DEFAULT_TIME,
    "game_over": False,
    "winner": None,
}
state_lock = threading.Lock()

connection_counts = {"1": 0, "2": 0}


# SSE subscribers

subscribers: List[queue.Queue] = []
subs_lock = threading.Lock()


# Single timer loop

loop_thread: Optional[threading.Thread] = None
loop_lock = threading.Lock()


def _state_snapshot_locked() -> Dict[str, Any]:
    return json.loads(json.dumps(state))


def state_snapshot() -> Dict[str, Any]:
    with state_lock:
        return _state_snapshot_locked()


def broadcast(data: Dict[str, Any]) -> None:
    msg = f"data: {json.dumps(data)}\n\n"
    dead = []
    with subs_lock:
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(msg)
            except queue.Full:
                dead.append(subscriber)

        for subscriber in dead:
            try:
                subscribers.remove(subscriber)
            except ValueError:
                pass


def broadcast_state() -> None:
    broadcast({"type": "state", "state": state_snapshot()})


def ensure_game_loop() -> None:
    global loop_thread

    with loop_lock:
        if loop_thread is not None and loop_thread.is_alive():
            return

        loop_thread = threading.Thread(target=game_loop, daemon=True)
        loop_thread.start()


def game_loop() -> None:
    last_tick = time.monotonic()

    while True:
        time.sleep(TICK_INTERVAL)
        now = time.monotonic()
        elapsed = now - last_tick
        last_tick = now

        tick_messages = []
        state_update = None

        with state_lock:
            if state["game_over"]:
                continue

            running_pids = [
                pid for pid in PLAYER_IDS if state["players"][pid]["running"]
            ]
            if not running_pids:
                continue

            for pid in running_pids:
                player = state["players"][pid]
                player["time"] = max(0.0, player["time"] - elapsed)
                tick_messages.append(
                    {"type": "tick", "pid": pid, "time": player["time"]}
                )

                if player["time"] <= 0:
                    winner = "2" if pid == "1" else "1"
                    for other_pid in PLAYER_IDS:
                        state["players"][other_pid]["running"] = False
                    state["game_over"] = True
                    state["winner"] = winner
                    state_update = _state_snapshot_locked()
                    break

        for message in tick_messages:
            broadcast(message)
        if state_update is not None:
            broadcast({"type": "state", "state": state_update})


def reset_game(round_time: Optional[float] = None) -> None:
    with state_lock:
        next_round_time = round_time if round_time is not None else state["round_time"]
        state["round_time"] = float(next_round_time)
        state["game_over"] = False
        state["winner"] = None

        for pid in PLAYER_IDS:
            state["players"][pid]["time"] = state["round_time"]
            state["players"][pid]["running"] = False

        snap = _state_snapshot_locked()

    broadcast({"type": "state", "state": snap})


def update_player_connection(pid: str, delta: int) -> None:
    state_update = None

    with state_lock:
        connection_counts[pid] = max(0, connection_counts[pid] + delta)
        connected = connection_counts[pid] > 0

        if state["players"][pid]["connected"] != connected:
            state["players"][pid]["connected"] = connected
            state_update = _state_snapshot_locked()

    if state_update is not None:
        broadcast({"type": "state", "state": state_update})


# Input validation

def json_error(message: str, status: int = 400):
    return jsonify({"ok": False, "error": message}), status


def json_ok():
    return jsonify({"ok": True})


def get_json_payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, json_error("Expected a JSON object.")
    return data, None


def parse_pid(data: Dict[str, Any]):
    pid = str(data.get("pid", ""))
    if pid not in PLAYER_IDS:
        return None, json_error("Player id must be '1' or '2'.")
    return pid, None


def parse_round_time(value: Any, field_name: str = "round_time"):
    try:
        round_time = float(value)
    except (TypeError, ValueError):
        return None, json_error(f"{field_name} must be a number.")

    if not math.isfinite(round_time):
        return None, json_error(f"{field_name} must be finite.")

    round_time = max(MIN_ROUND_TIME, min(MAX_ROUND_TIME, round_time))
    return round_time, None


def clean_player_name(value: Any, pid: str) -> str:
    name = str(value or "").strip()[:MAX_NAME_LENGTH]
    return name or f"Player {pid}"


def opponent_id(pid: str) -> str:
    return "2" if pid == "1" else "1"


# Routes

@app.route("/")
def host():
    return render_template(
        "host.html",
        player_urls={pid: player_url(pid) for pid in PLAYER_IDS},
    )


@app.route("/player")
def player():
    return render_template("player.html")


@app.route("/qr")
def qr_code():
    pid = str(request.args.get("p", ""))
    if pid not in PLAYER_IDS:
        return json_error("Player id must be '1' or '2'.")

    try:
        svg = make_qr_svg(player_url(pid))
    except ValueError as exc:
        return json_error(str(exc))

    return Response(
        svg,
        mimetype="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@app.route("/events")
def events():
    role = request.args.get("role", "host")
    pid = str(request.args.get("pid", ""))
    registered_pid = pid if role == "player" and pid in PLAYER_IDS else None

    subscriber_queue: queue.Queue = queue.Queue(maxsize=50)
    with subs_lock:
        subscribers.append(subscriber_queue)

    if registered_pid is not None:
        update_player_connection(registered_pid, 1)

    initial = f"data: {json.dumps({'type': 'state', 'state': state_snapshot()})}\n\n"

    def stream():
        try:
            yield initial
            while True:
                try:
                    msg = subscriber_queue.get(timeout=25)
                    yield msg
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            with subs_lock:
                try:
                    subscribers.remove(subscriber_queue)
                except ValueError:
                    pass
            if registered_pid is not None:
                update_player_connection(registered_pid, -1)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/action", methods=["POST"])
def action():
    data, error = get_json_payload()
    if error is not None:
        return error

    action_type = data.get("type")
    if action_type not in {"toggle", "reset", "set_name", "set_time"}:
        return json_error("Unknown action type.")

    if action_type == "toggle":
        pid, error = parse_pid(data)
        if error is not None:
            return error

        with state_lock:
            if state["game_over"]:
                return json_error("Round is over. Reset to play again.", 409)

            running_pid = next(
                (
                    player_id
                    for player_id in PLAYER_IDS
                    if state["players"][player_id]["running"]
                ),
                None,
            )

            if running_pid is None:
                state["players"][pid]["running"] = True
            elif running_pid == pid:
                other_pid = opponent_id(pid)
                state["players"][pid]["running"] = False
                state["players"][other_pid]["running"] = True
            else:
                return json_error("Wait for your clock to become active.", 409)

            snap = _state_snapshot_locked()

        ensure_game_loop()
        broadcast({"type": "state", "state": snap})
        return json_ok()

    if action_type == "reset":
        round_time = None
        if data.get("round_time") is not None:
            round_time, error = parse_round_time(data.get("round_time"))
            if error is not None:
                return error

        reset_game(round_time)
        return json_ok()

    if action_type == "set_name":
        pid, error = parse_pid(data)
        if error is not None:
            return error

        with state_lock:
            state["players"][pid]["name"] = clean_player_name(data.get("name"), pid)
            snap = _state_snapshot_locked()

        broadcast({"type": "state", "state": snap})
        return json_ok()

    if action_type == "set_time":
        round_time, error = parse_round_time(data.get("time"), "time")
        if error is not None:
            return error

        with state_lock:
            if state["game_over"]:
                return json_error("Round is over. Reset to change the time.", 409)
            either_running = any(
                state["players"][pid]["running"] for pid in PLAYER_IDS
            )
            if either_running:
                return json_error("Pause both players before changing the time.", 409)

        reset_game(round_time)
        return json_ok()

    return json_error("Unknown action type.")


# Network helpers

def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except Exception:
        return "localhost"


def local_base_url() -> str:
    host_part = request.host.split(":", 1)[0]
    port_part = request.host.split(":", 1)[1] if ":" in request.host else ""

    if host_part in {"localhost", "127.0.0.1", "0.0.0.0"}:
        host_part = get_local_ip()

    port_suffix = f":{port_part}" if port_part else ""
    return f"{request.scheme}://{host_part}{port_suffix}"


def player_url(pid: str) -> str:
    return f"{local_base_url()}/player?p={pid}"


# Minimal local QR generator.
# It emits version 4-L QR codes, which comfortably fit the LAN player URLs.

QR_VERSION = 4
QR_SIZE = 17 + 4 * QR_VERSION
QR_DATA_CODEWORDS = 80
QR_ECC_CODEWORDS = 20


def make_qr_svg(text: str, scale: int = 4, border: int = 4) -> str:
    matrix = make_qr_matrix(text)
    total_modules = len(matrix) + border * 2
    size = total_modules * scale
    rects = [
        f'<rect width="{size}" height="{size}" fill="#fff"/>',
    ]

    for row_index, row in enumerate(matrix):
        for col_index, dark in enumerate(row):
            if dark:
                x = (col_index + border) * scale
                y = (row_index + border) * scale
                rects.append(
                    f'<rect x="{x}" y="{y}" width="{scale}" height="{scale}" '
                    f'fill="#050509"/>'
                )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 {size} {size}" shape-rendering="crispEdges">'
        f'{"".join(rects)}</svg>'
    )


def make_qr_matrix(text: str) -> List[List[bool]]:
    codewords = make_qr_codewords(text)
    selected_mask = 0

    modules = [[False for _ in range(QR_SIZE)] for _ in range(QR_SIZE)]
    function_modules = [[False for _ in range(QR_SIZE)] for _ in range(QR_SIZE)]

    draw_function_patterns(modules, function_modules, selected_mask)
    draw_codewords(modules, function_modules, codewords, selected_mask)
    return modules


def make_qr_codewords(text: str) -> List[int]:
    data = text.encode("utf-8")
    bits: List[int] = []

    def append_bits(value: int, length: int) -> None:
        for index in range(length - 1, -1, -1):
            bits.append((value >> index) & 1)

    append_bits(0b0100, 4)
    append_bits(len(data), 8)
    for byte in data:
        append_bits(byte, 8)

    capacity_bits = QR_DATA_CODEWORDS * 8
    if len(bits) > capacity_bits:
        raise ValueError("Player URL is too long for the built-in QR generator.")

    bits.extend([0] * min(4, capacity_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)

    data_codewords = []
    for index in range(0, len(bits), 8):
        byte = 0
        for bit in bits[index:index + 8]:
            byte = (byte << 1) | bit
        data_codewords.append(byte)

    pad = 0xEC
    while len(data_codewords) < QR_DATA_CODEWORDS:
        data_codewords.append(pad)
        pad = 0x11 if pad == 0xEC else 0xEC

    return data_codewords + reed_solomon_remainder(data_codewords, QR_ECC_CODEWORDS)


def draw_function_patterns(
    modules: List[List[bool]], function_modules: List[List[bool]], mask: int
) -> None:
    def set_function(row: int, col: int, dark: bool) -> None:
        if 0 <= row < QR_SIZE and 0 <= col < QR_SIZE:
            modules[row][col] = dark
            function_modules[row][col] = True

    def draw_finder(top: int, left: int) -> None:
        for row_offset in range(-1, 8):
            for col_offset in range(-1, 8):
                row = top + row_offset
                col = left + col_offset
                is_border = (
                    0 <= row_offset <= 6
                    and 0 <= col_offset <= 6
                    and (
                        row_offset in {0, 6}
                        or col_offset in {0, 6}
                        or (2 <= row_offset <= 4 and 2 <= col_offset <= 4)
                    )
                )
                set_function(row, col, is_border)

    def draw_alignment(center_row: int, center_col: int) -> None:
        for row_offset in range(-2, 3):
            for col_offset in range(-2, 3):
                distance = max(abs(row_offset), abs(col_offset))
                set_function(
                    center_row + row_offset,
                    center_col + col_offset,
                    distance != 1,
                )

    draw_finder(0, 0)
    draw_finder(0, QR_SIZE - 7)
    draw_finder(QR_SIZE - 7, 0)

    for index in range(QR_SIZE):
        if not function_modules[6][index]:
            set_function(6, index, index % 2 == 0)
        if not function_modules[index][6]:
            set_function(index, 6, index % 2 == 0)

    for center_row in (6, 26):
        for center_col in (6, 26):
            if not function_modules[center_row][center_col]:
                draw_alignment(center_row, center_col)

    draw_format_bits(modules, function_modules, mask)
    set_function(QR_SIZE - 8, 8, True)


def draw_format_bits(
    modules: List[List[bool]], function_modules: List[List[bool]], mask: int
) -> None:
    data = (0b01 << 3) | mask
    remainder = data << 10
    for bit_index in range(14, 9, -1):
        if (remainder >> bit_index) & 1:
            remainder ^= 0x537 << (bit_index - 10)

    bits = ((data << 10) | (remainder & 0x3FF)) ^ 0x5412

    def get_bit(index: int) -> bool:
        return ((bits >> index) & 1) != 0

    def set_format(row: int, col: int, dark: bool) -> None:
        modules[row][col] = dark
        function_modules[row][col] = True

    for index in range(6):
        set_format(8, index, get_bit(index))
    set_format(8, 7, get_bit(6))
    set_format(8, 8, get_bit(7))
    set_format(7, 8, get_bit(8))
    for index in range(9, 15):
        set_format(14 - index, 8, get_bit(index))

    for index in range(8):
        set_format(8, QR_SIZE - 1 - index, get_bit(index))
    for index in range(8, 15):
        set_format(QR_SIZE - 15 + index, 8, get_bit(index))


def draw_codewords(
    modules: List[List[bool]],
    function_modules: List[List[bool]],
    codewords: List[int],
    mask: int,
) -> None:
    bits = []
    for codeword in codewords:
        for index in range(7, -1, -1):
            bits.append(((codeword >> index) & 1) != 0)

    bit_index = 0
    upward = True
    right = QR_SIZE - 1

    while right > 0:
        if right == 6:
            right -= 1

        rows = range(QR_SIZE - 1, -1, -1) if upward else range(QR_SIZE)
        for row in rows:
            for col in (right, right - 1):
                if function_modules[row][col]:
                    continue

                dark = bits[bit_index] if bit_index < len(bits) else False
                if mask_bit(mask, row, col):
                    dark = not dark
                modules[row][col] = dark
                bit_index += 1

        upward = not upward
        right -= 2


def mask_bit(mask: int, row: int, col: int) -> bool:
    if mask == 0:
        return (row + col) % 2 == 0
    if mask == 1:
        return row % 2 == 0
    if mask == 2:
        return col % 3 == 0
    if mask == 3:
        return (row + col) % 3 == 0
    if mask == 4:
        return (row // 2 + col // 3) % 2 == 0
    if mask == 5:
        return (row * col) % 2 + (row * col) % 3 == 0
    if mask == 6:
        return ((row * col) % 2 + (row * col) % 3) % 2 == 0
    return ((row + col) % 2 + (row * col) % 3) % 2 == 0


def reed_solomon_remainder(data: List[int], degree: int) -> List[int]:
    generator = [1]
    for index in range(degree):
        generator = gf_poly_multiply(generator, [1, gf_pow(index)])

    result = list(data) + [0] * degree
    for index in range(len(data)):
        factor = result[index]
        if factor == 0:
            continue
        for generator_index, coefficient in enumerate(generator):
            result[index + generator_index] ^= gf_multiply(coefficient, factor)

    return result[-degree:]


def gf_poly_multiply(left: List[int], right: List[int]) -> List[int]:
    result = [0] * (len(left) + len(right) - 1)
    for left_index, left_value in enumerate(left):
        for right_index, right_value in enumerate(right):
            result[left_index + right_index] ^= gf_multiply(left_value, right_value)
    return result


def gf_pow(power: int) -> int:
    result = 1
    for _ in range(power):
        result = gf_multiply(result, 2)
    return result


def gf_multiply(left: int, right: int) -> int:
    result = 0
    while right:
        if right & 1:
            result ^= left
        left <<= 1
        if left & 0x100:
            left ^= 0x11D
        right >>= 1
    return result


if __name__ == "__main__":
    ip = get_local_ip()
    port = 3000
    print("\nBeat The Clock is live!\n")
    print(f"   Host screen  ->  http://localhost:{port}/")
    print(f"   Player 1     ->  http://{ip}:{port}/player?p=1")
    print(f"   Player 2     ->  http://{ip}:{port}/player?p=2\n")
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
