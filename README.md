# Limore Cloud Gaming Launcher

A modern Python desktop alternative for Limore Cloud Gaming built with PyQt6.

## Features

- Dark mode UI with card-based layout
- JWT token authentication (saved to `token.txt`)
- Server browser with sorting (queue, performance, latency)
- Real-time queue monitoring and animated status
- Session creation, polling, and WebSocket signaling
- Auto-select best server
- Console log panel with export to TXT
- Auto-retry and auto-refresh (every 30s)

## Setup

```bash
cd limore-client
pip install -r requirements.txt
python main.py
```

## Token

Paste your `x-token` JWT on the login screen. It will be saved to `token.txt`
for automatic login next time.

## File Structure

```
limore-client/
├── main.py               # Entry point
├── api.py                # Limore API wrapper (all endpoints)
├── dispatcher.py         # Queue/session manager with polling
├── websocket_client.py   # WebSocket signaling layer
├── token.txt             # Saved JWT token (auto-created)
├── requirements.txt
└── ui/
    ├── styles.py          # Dark theme stylesheet
    ├── main_window.py     # Main application window
    ├── login_widget.py    # Token login screen
    ├── user_card.py       # User info (ID, nickname, minutes, coins)
    ├── server_browser.py  # Server list with sorting and connect
    ├── session_widget.py  # Queue status + session control
    └── log_console.py     # Console panel with export
```

## API Base URL

All requests go to: `https://cpc.limorecloud.com`

## Cost Types

- **Experience (Free)**: cost_type=1, cost_scope=0
- **Payment (Coins)**: cost_type=2, cost_scope=1

## Config IDs

- **Config 1**: Basic (lower queue, weaker machine)
- **Config 3**: Performance (higher queue, stronger machine)
