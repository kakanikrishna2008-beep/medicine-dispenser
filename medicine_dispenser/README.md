# Smart medicine dispenser: dashboard, API and ESP32 firmware

```
app.py                      Flask server: dashboard API, ESP32 API, Telegram, Gemini scan
templates/index.html        Web dashboard
esp32_firmware/             Arduino sketch for the ESP32
test_api.py                 Automated API tests (python3 test_api.py)
```

## 1. Run the server

```
pip install -r requirements.txt
export DEVICE_KEY="pick-a-long-random-string"
export TELEGRAM_TOKEN="123456:ABC..."        # optional
export TELEGRAM_CHAT_ID="123456789"          # patient
export CAREGIVER_CHAT_ID="987654321"         # optional, defaults to the patient chat
export GEMINI_API_KEY="..."                  # optional, enables prescription scan
python3 app.py
```

Open http://localhost:5000. Use "Load demo data" to try it. On Windows use `set` instead of `export`.
Find your PC's IP (`ipconfig` / `ip a`) and allow port 5000 through the firewall so the ESP32 can reach it.

## 2. Flash the ESP32

Open `esp32_firmware/esp32_firmware.ino`, set `WIFI_SSID`, `WIFI_PASS`, `SERVER` (for example `http://192.168.1.10:5000`)
and `DEVICE_KEY` (same value as on the server). Install the libraries listed at the top of the sketch.

## 3. ESP32 API

All device routes need the header `X-API-Key: <DEVICE_KEY>`.

| Route | Purpose |
|---|---|
| `GET /api/device/schedule?version=N` | Returns `{changed:false}` if the schedule is unchanged, else every dose: `id, slot, time, name`, plus `version` |
| `POST /api/device/event` | Body `{dose_id, status: due/taken/missed, via, time, date}`. Safe to repeat: duplicates return `duplicate:true` |

The server lowers stock on `taken`, sends Telegram alerts (reminder, taken, missed, low stock), and the dashboard
shows the device as online while it keeps polling (offline after 3 minutes).

## Dashboard API

`GET /api/status`, `GET/POST /api/schedule`, `POST /api/schedule/bulk`, `DELETE /api/schedule/<dose_id>`,
`PUT/DELETE /api/slot/<n>`, `GET /api/logs`, `POST /api/scan` (multipart field `image`), `POST /api/demo/seed`.

## Before real use

- The dashboard has no login. Run it on a trusted home network only, or put it behind a password or VPN before exposing it.
- AI prescription scans must always be checked by a person against the original prescription.
- This is a prototype aid, not a certified medical device.
