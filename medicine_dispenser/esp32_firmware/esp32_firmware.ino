/*
  Smart Medicine Dispenser - ESP32 firmware (talks to the Flask API in app.py)

  Libraries (Arduino Library Manager): ArduinoJson (v7), RTClib, AccelStepper,
  LiquidCrystal I2C. WiFi and HTTPClient come with the ESP32 board package.

  Pins (from the project slides):
    Stepper ULN2003 IN1..IN4 -> 14, 27, 26, 25
    I2C (RTC + LCD)          -> SDA 21, SCL 22
    IR obstacle sensor OUT   -> 33   (LOW = object/hand detected)
    Button (to GND)          -> 32
    Buzzer 13, Red LED 12, Green LED 15  (12 and 15 are boot-strapping pins:
    if the board fails to boot, move them to 4 / 16 / 17 and edit below)
*/
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <RTClib.h>
#include <AccelStepper.h>
#include <LiquidCrystal_I2C.h>

// ------------------------- SETTINGS TO EDIT -------------------------
const char* WIFI_SSID = "YOUR_WIFI";
const char* WIFI_PASS = "YOUR_PASSWORD";
const char* SERVER    = "http://192.168.1.10:5000";   // PC running app.py
const char* DEVICE_KEY = "change-me-device-key";       // same as DEVICE_KEY on server
const unsigned long MISSED_AFTER_MS = 10UL * 60UL * 1000UL;  // 10 minutes
const unsigned long SYNC_EVERY_MS   = 60UL * 1000UL;
// --------------------------------------------------------------------

#define PIN_BUZZER 13
#define PIN_RED    12
#define PIN_GREEN  15
#define PIN_IR     33
#define PIN_BTN    32
const int STEPS_PER_REV = 4096;               // 28BYJ-48, half-step
const long STEPS_PER_SLOT = STEPS_PER_REV / 6; // 60 degrees

AccelStepper stepper(AccelStepper::HALF4WIRE, 14, 26, 27, 25);  // IN1, IN3, IN2, IN4
RTC_DS3231 rtc;
LiquidCrystal_I2C lcd(0x27, 16, 2);

struct Dose { int id; int slot; int h; int m; char name[24]; };
const int MAX_DOSES = 24;
Dose doses[MAX_DOSES];
int doseCount = 0;
long scheduleVersion = -1;

// Last day+minute a dose was started, so one dose triggers once per day.
int doneDay[MAX_DOSES];
int currentSlot = 1;          // slot currently under the opening
unsigned long lastSync = 0;

// ---- queued events (keep retrying if Wi-Fi is down) ----
struct Event { int doseId; char status[8]; char via[6]; char date[11]; char tm[6]; };
const int QMAX = 12;
Event queue_[QMAX];
int qLen = 0;

void lcdShow(const String& a, const String& b) {
  lcd.clear(); lcd.setCursor(0, 0); lcd.print(a.substring(0, 16));
  lcd.setCursor(0, 1); lcd.print(b.substring(0, 16));
}

bool wifiUp() {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.reconnect();
  return false;
}

// ------------------------------ HTTP ------------------------------
bool httpGet(const String& path, String& out) {
  if (!wifiUp()) return false;
  HTTPClient http;
  http.setTimeout(5000);
  http.begin(String(SERVER) + path);
  http.addHeader("X-API-Key", DEVICE_KEY);
  int code = http.GET();
  if (code == 200) out = http.getString();
  http.end();
  return code == 200;
}

// returns HTTP code, or -1 if not reachable
int httpPostEvent(const Event& e) {
  if (!wifiUp()) return -1;
  JsonDocument doc;
  doc["dose_id"] = e.doseId;
  doc["status"] = e.status;
  doc["via"] = e.via;
  doc["time"] = e.tm;
  doc["date"] = e.date;
  String body; serializeJson(doc, body);
  HTTPClient http;
  http.setTimeout(5000);
  http.begin(String(SERVER) + "/api/device/event");
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-Key", DEVICE_KEY);
  int code = http.POST(body);
  http.end();
  return code > 0 ? code : -1;
}

void flushQueue() {
  while (qLen > 0) {
    int code = httpPostEvent(queue_[0]);
    if (code == -1 || code >= 500) return;          // try again later
    // 2xx = saved, 4xx = server rejected it for good; drop either way
    for (int i = 1; i < qLen; i++) queue_[i - 1] = queue_[i];
    qLen--;
  }
}

void report(const Dose& d, const char* status, const char* via, const DateTime& now) {
  if (qLen >= QMAX) {                                // drop oldest
    for (int i = 1; i < qLen; i++) queue_[i - 1] = queue_[i];
    qLen--;
  }
  Event& e = queue_[qLen++];
  e.doseId = d.id;
  strlcpy(e.status, status, sizeof(e.status));
  strlcpy(e.via, via, sizeof(e.via));
  snprintf(e.date, sizeof(e.date), "%04d-%02d-%02d", now.year(), now.month(), now.day());
  snprintf(e.tm, sizeof(e.tm), "%02d:%02d", now.hour(), now.minute());
  flushQueue();
}

// --------------------------- Schedule sync ---------------------------
void syncSchedule() {
  String body;
  String path = "/api/device/schedule";
  if (scheduleVersion >= 0) path += "?version=" + String(scheduleVersion);
  if (!httpGet(path, body)) return;
  JsonDocument doc;
  if (deserializeJson(doc, body)) return;
  if (!doc["changed"].as<bool>()) return;

  doseCount = 0;
  for (JsonObject d : doc["doses"].as<JsonArray>()) {
    if (doseCount >= MAX_DOSES) break;
    const char* t = d["time"] | "00:00";
    Dose& x = doses[doseCount];
    x.id = d["id"];
    x.slot = d["slot"];
    x.h = atoi(t);
    x.m = atoi(t + 3);
    strlcpy(x.name, d["name"] | "Medicine", sizeof(x.name));
    doneDay[doseCount] = -1;
    doseCount++;
  }
  scheduleVersion = doc["version"];

  Serial.printf("Schedule v%ld: %d doses\n", scheduleVersion, doseCount);
}

// ----------------------------- Hardware -----------------------------
void alarm(bool on) {
  digitalWrite(PIN_BUZZER, on);
  digitalWrite(PIN_RED, on);
}

void rotateToSlot(int slot) {
  int diff = (slot - currentSlot + 6) % 6;
  if (diff == 0) return;
  stepper.move(diff * STEPS_PER_SLOT);
  while (stepper.distanceToGo() != 0) stepper.run();
  stepper.disableOutputs();                         // stop the coils getting hot
  currentSlot = slot;
}

bool pickedUp() {
  return digitalRead(PIN_IR) == LOW || digitalRead(PIN_BTN) == LOW;
}

// Runs one full dose: rotate, alarm, wait for pickup or timeout.
void handleDose(int idx) {
  Dose& d = doses[idx];
  DateTime now = rtc.now();
  rotateToSlot(d.slot);
  alarm(true);
  char l1[17]; snprintf(l1, sizeof(l1), "%02d:%02d  SLOT %d", now.hour(), now.minute(), d.slot);
  lcdShow(l1, d.name);
  report(d, "due", "", now);

  unsigned long start = millis();
  bool taken = false; const char* via = "";
  while (millis() - start < MISSED_AFTER_MS) {
    if (digitalRead(PIN_BTN) == LOW) { taken = true; via = "button"; break; }
    if (digitalRead(PIN_IR) == LOW)  { taken = true; via = "ir"; break; }
    // beep pattern, and keep retrying queued messages without blocking
    digitalWrite(PIN_BUZZER, (millis() / 400) % 2);
    if (millis() % 5000 < 20) flushQueue();
    delay(10);
  }
  alarm(false);
  now = rtc.now();
  if (taken) {
    digitalWrite(PIN_GREEN, HIGH);
    lcdShow("TAKEN  OK", d.name);
    report(d, "taken", via, now);
    delay(3000);
    digitalWrite(PIN_GREEN, LOW);
    while (digitalRead(PIN_BTN) == LOW) delay(10);   // wait for button release
  } else {
    lcdShow("MISSED", d.name);
    report(d, "missed", "timeout", now);
    delay(3000);
  }
}

void showIdle() {
  DateTime n = rtc.now();
  char a[17]; snprintf(a, sizeof(a), "%02d:%02d:%02d %s", n.hour(), n.minute(), n.second(),
                       WiFi.status() == WL_CONNECTED ? "WiFi" : "----");
  String b = "No doses";
  int best = 24 * 60 + 1, nowM = n.hour() * 60 + n.minute();
  for (int i = 0; i < doseCount; i++) {
    int t = doses[i].h * 60 + doses[i].m;
    if (t > nowM && t < best) { best = t; char buf[17]; snprintf(buf, sizeof(buf), "Next %02d:%02d S%d", doses[i].h, doses[i].m, doses[i].slot); b = buf; }
  }
  lcdShow(a, b);
}

// ------------------------------ Arduino ------------------------------
void setup() {
  Serial.begin(115200);
  pinMode(PIN_BUZZER, OUTPUT); pinMode(PIN_RED, OUTPUT); pinMode(PIN_GREEN, OUTPUT);
  pinMode(PIN_IR, INPUT); pinMode(PIN_BTN, INPUT_PULLUP);
  Wire.begin(21, 22);
  lcd.init(); lcd.backlight();
  lcdShow("Medicine box", "Starting...");

  if (!rtc.begin()) { lcdShow("RTC not found", "Check wiring"); while (true) delay(1000); }
  if (rtc.lostPower()) rtc.adjust(DateTime(F(__DATE__), F(__TIME__)));  // first-time set

  stepper.setMaxSpeed(900);
  stepper.setAcceleration(400);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) delay(250);
  syncSchedule();
  lastSync = millis();
  digitalWrite(PIN_RED, HIGH); delay(150); digitalWrite(PIN_RED, LOW);
}

void loop() {
  unsigned long ms = millis();
  if (ms - lastSync > SYNC_EVERY_MS) { syncSchedule(); flushQueue(); lastSync = ms; }

  DateTime now = rtc.now();
  int today = now.year() * 400 + now.month() * 32 + now.day();
  for (int i = 0; i < doseCount; i++) {
    if (now.hour() == doses[i].h && now.minute() == doses[i].m && doneDay[i] != today) {
      doneDay[i] = today;       // mark first so a reboot loop cannot re-trigger it this minute
      handleDose(i);
      showIdle();
    }
  }
  static unsigned long lastLcd = 0;
  if (ms - lastLcd > 1000) { showIdle(); lastLcd = ms; }
  delay(50);
}
