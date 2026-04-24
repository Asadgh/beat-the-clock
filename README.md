# Beat The Clock

A real-time multiplayer countdown game for a local network.
One computer is the host screen, and two phones connect as player controllers.

## Requirements

- Python 3.8+
- Flask

Install Flask if needed:

```bash
pip install flask
```

## Run

```bash
python app.py
```

The server prints URLs like:

```text
Beat The Clock is live!

   Host screen  ->  http://localhost:3000/
   Player 1     ->  http://192.168.1.42:3000/player?p=1
   Player 2     ->  http://192.168.1.42:3000/player?p=2
```

## How To Play

1. Open the host screen on your computer or TV.
2. Scan the Player 1 and Player 2 QR codes with two phones on the same Wi-Fi.
3. Players can set their names on their phone screens.
4. Tap the big button to start your clock.
5. When your turn is over, tap again to pass the clock to the other player.
6. The last player with time remaining wins.

## Features

- Local QR codes for quick phone setup.
- Live connected/waiting indicators on the host screen.
- Server-Sent Events for real-time updates.
- Validated player actions with clamped round times.
- Single shared server timer loop for simpler game timing.
- Chess-clock style handoff between player timers.
- Mobile tap debounce, reconnect status, and vibration feedback where supported.

## Tests

```bash
python -m unittest
```

## Architecture

- Flask serves HTML templates over HTTP.
- Server-Sent Events push game state updates to connected clients.
- Player and host actions use JSON `POST` requests to `/action`.
- The game state is stored in memory, so restarting the server starts fresh.
