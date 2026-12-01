/*
 * Weight checker with calibration API + 16x2 I2C LCD
 * Board: WT32-ETH01 (ESP32 + LAN8720 Ethernet)
 *
 * Flow:
 *   scale -> UART2 -> raw weight
 *   corrected = m * raw + c        (m, c stored in flash, set by the server)
 *   corrected -> LCD + HTTP GET to server -> pass/fail -> relay + buzzer
 *
 * Calibration API (served by this board on port 80):
 *   GET  /calibration                  -> {"m":1.000000,"c":0.000000}
 *   POST /calibrate  (m, c)            -> saves m and c to flash
 *        form/query:  /calibrate?m=1.0123&c=-0.05
 *        or JSON body: {"m":1.0123,"c":-0.05}
 *   POST /calibration/reset            -> back to m=1, c=0
 *   Write endpoints need the API key: header "X-API-Key: <key>" or ?key=<key>
 *
 * Libraries (Library Manager): ArduinoJson v7, LiquidCrystal I2C (by Frank de Brabander)
 * Core: arduino-esp32 3.x (2.x differences are marked).
 * Note: Arduino requires the .ino to sit in a folder with the same name.
 */
#include <ETH.h>
#include <WiFi.h>
#include <WebServer.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>

// ---------------------- Configuration ----------------------
// Weight-check server (same address as the original Python script)
const char* API_BASE = "http://192.168.0.142:5000/send_weight";

// Key the server must send to change calibration (CHANGE THIS)
const char* CAL_API_KEY = "change-me";

// The server is on a 169.254.x.x (link-local) address, so this board needs a fixed
// IP in the same range. The ESP32 does not self-assign link-local addresses.
// The server must also be able to reach this board, so a fixed IP is needed anyway.
#define USE_STATIC_IP 1
IPAddress localIP(192, 168, 0, 50);     // any free address in 169.254.x.x, not the server's
IPAddress gateway(192, 168, 0, 142);    // direct cable: point at the server (no router)
IPAddress subnet(255, 255, 0, 0);
IPAddress dnsIP(0, 0, 0, 0);

// Unit shown on the LCD
const char* WEIGHT_UNIT = "g";

// Scale serial (UART2) - pins labelled RXD / TXD on the board
#define SCALE_RX_PIN 5     // <- scale TX
#define SCALE_TX_PIN 17    // -> scale RX
const uint32_t SCALE_BAUD = 9600;

// I2C LCD
#define LCD_SDA_PIN 15
#define LCD_SCL_PIN 14

// Outputs (active-low relay modules and buzzer)
#define PASS_PIN   32
#define FAIL_PIN   33
#define BUZZER_PIN 4
#define OUT_ON  LOW
#define OUT_OFF HIGH

const uint32_t BEEP_MS = 2000;
const uint32_t LED_MS  = 3000;

// LAN8720 wiring on the WT32-ETH01 (fixed by the board)
#define PHY_ADDR      1
#define PHY_POWER_PIN 16
#define PHY_MDC_PIN   23
#define PHY_MDIO_PIN  18

// ---------------------- State ----------------------
WebServer server(80);
Preferences prefs;
LiquidCrystal_I2C *lcd = nullptr;   // created in setup() once the I2C address is found (0x27 or 0x3F)

bool lcdOk = false;
volatile bool ethConnected = false;
volatile bool ipJustAcquired = false;
bool serverStarted = false;

float calM = 1.0f;            // slope
float calC = 0.0f;            // intercept

String lineBuf;
bool buzzerOn = false, ledOn = false;
uint32_t buzzerOffAt = 0, ledOffAt = 0;
bool idlePending = false;
uint32_t idleAt = 0;

// ---------------------- LCD helpers ----------------------
bool i2cPresent(uint8_t addr) {
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

void lcdLine(uint8_t row, const char* text) {
  if (!lcdOk) return;
  char b[17];
  snprintf(b, sizeof(b), "%-16.16s", text);   // pad / truncate to 16 chars
  lcd->setCursor(0, row);
  lcd->print(b);
}

void lcdShow(const char* l0, const char* l1) {
  lcdLine(0, l0);
  lcdLine(1, l1);
}

void scheduleIdleScreen(uint32_t afterMs) {
  idlePending = true;
  idleAt = millis() + afterMs;
}

// ---------------------- Calibration storage ----------------------
// ESP32 has no real EEPROM; Preferences (NVS) stores values in flash and
// survives power cycles. It replaces the old EEPROM library.
void loadCalibration() {
  prefs.begin("cal", false);
  calM = prefs.getFloat("m", 1.0f);
  calC = prefs.getFloat("c", 0.0f);
  prefs.end();
  Serial.printf("[CAL] Loaded m=%.6f c=%.6f\n", calM, calC);
}

void saveCalibration() {
  prefs.begin("cal", false);
  prefs.putFloat("m", calM);
  prefs.putFloat("c", calC);
  prefs.end();
}

// ---------------------- Calibration API ----------------------
bool parseFloatStrict(String s, float &out) {
  s.trim();
  if (s.length() == 0) return false;
  char *end;
  out = strtof(s.c_str(), &end);
  return (*end == '\0') && isfinite(out);
}

bool authorized() {
  String key = server.header("X-API-Key");
  if (key.length() == 0) key = server.arg("key");
  return key == CAL_API_KEY;
}

void sendCalJson(int code) {
  char b[96];
  snprintf(b, sizeof(b), "{\"m\":%.6f,\"c\":%.6f}", calM, calC);
  server.send(code, "application/json", b);
}

void showCalOnLcd(const char* title) {
  char l1[24];
  snprintf(l1, sizeof(l1), "m=%.4f c=%.2f", calM, calC);
  lcdShow(title, l1);
  scheduleIdleScreen(3000);
}

void handleGetCal() {
  sendCalJson(200);
}

void handleSetCal() {
  if (!authorized()) {
    server.send(401, "application/json", "{\"error\":\"unauthorized\"}");
    return;
  }

  float m = NAN, c = NAN;
  if (server.hasArg("m") && server.hasArg("c")) {              // form or query string
    if (!parseFloatStrict(server.arg("m"), m) || !parseFloatStrict(server.arg("c"), c)) {
      m = NAN; c = NAN;
    }
  } else if (server.hasArg("plain")) {                         // JSON body
    JsonDocument doc;
    if (!deserializeJson(doc, server.arg("plain")) &&
        doc["m"].is<float>() && doc["c"].is<float>()) {
      m = doc["m"].as<float>();
      c = doc["c"].as<float>();
    }
  }

  if (!isfinite(m) || !isfinite(c) || fabsf(m) < 1e-6f || fabsf(m) > 1e6f || fabsf(c) > 1e6f) {
    server.send(400, "application/json",
                "{\"error\":\"send valid numbers m and c (m must not be 0)\"}");
    return;
  }

  calM = m;
  calC = c;
  saveCalibration();
  Serial.printf("[CAL] Updated m=%.6f c=%.6f (saved to flash)\n", calM, calC);
  showCalOnLcd("Calibration set");
  sendCalJson(200);
}

void handleResetCal() {
  if (!authorized()) {
    server.send(401, "application/json", "{\"error\":\"unauthorized\"}");
    return;
  }
  calM = 1.0f;
  calC = 0.0f;
  saveCalibration();
  Serial.println("[CAL] Reset to m=1 c=0");
  showCalOnLcd("Calibration reset");
  sendCalJson(200);
}

void startWebServer() {
  const char* hdrs[] = {"X-API-Key"};
  server.collectHeaders(hdrs, 1);
  server.on("/calibration", HTTP_GET, handleGetCal);
  server.on("/calibrate", HTTP_POST, handleSetCal);
  server.on("/calibration/reset", HTTP_POST, handleResetCal);
  server.onNotFound([]() { server.send(404, "application/json", "{\"error\":\"not found\"}"); });
  server.begin();
  Serial.println("[HTTP] Calibration API listening on port 80");
}

// ---------------------- Ethernet events ----------------------
void onNetEvent(arduino_event_id_t event) {
  switch (event) {
    case ARDUINO_EVENT_ETH_START:
      ETH.setHostname("wt32-weight");
      break;
    case ARDUINO_EVENT_ETH_CONNECTED:
      Serial.println("[ETH] Link up");
      break;
    case ARDUINO_EVENT_ETH_GOT_IP:
      Serial.print("[ETH] IP: ");
      Serial.println(ETH.localIP());
      ethConnected = true;
      ipJustAcquired = true;
      break;
    case ARDUINO_EVENT_ETH_DISCONNECTED:
    case ARDUINO_EVENT_ETH_STOP:
      Serial.println("[ETH] Link down");
      ethConnected = false;
      break;
    default:
      break;
  }
}

// ---------------------- Outputs (non-blocking) ----------------------
void startBeep() {
  digitalWrite(BUZZER_PIN, OUT_ON);
  buzzerOn = true;
  buzzerOffAt = millis() + BEEP_MS;
}

void showResult(bool pass) {
  digitalWrite(PASS_PIN, pass ? OUT_ON : OUT_OFF);
  digitalWrite(FAIL_PIN, pass ? OUT_OFF : OUT_ON);
  ledOn = true;
  ledOffAt = millis() + LED_MS;
  Serial.println(pass ? "Status: PASS" : "Status: FAIL");
}

void updateOutputs() {
  uint32_t now = millis();
  if (buzzerOn && (int32_t)(now - buzzerOffAt) >= 0) {
    digitalWrite(BUZZER_PIN, OUT_OFF);
    buzzerOn = false;
  }
  if (ledOn && (int32_t)(now - ledOffAt) >= 0) {
    digitalWrite(PASS_PIN, OUT_OFF);
    digitalWrite(FAIL_PIN, OUT_OFF);
    ledOn = false;
    lcdLine(1, "Ready");                  // keep the last weight on row 0
  }
  if (idlePending && (int32_t)(now - idleAt) >= 0) {
    idlePending = false;
    lcdShow("Place weight", "Ready");
  }
}

// ---------------------- Scale input ----------------------
bool readScaleLine(String &out) {
  while (Serial2.available()) {
    char c = (char)Serial2.read();
    if (c == '\n' || c == '\r') {
      if (lineBuf.length() > 0) {
        out = lineBuf;
        lineBuf = "";
        return true;
      }
    } else if (c != '\0' && lineBuf.length() < 64) {
      lineBuf += c;
    }
  }
  return false;
}

// Pulls the first number out of text such as "12.50", " 12.50 kg" or "ST,GS, 12.50kg"
bool parseWeight(const String &s, float &w) {
  const char *p = s.c_str();
  while (*p && !(isdigit((unsigned char)*p) || *p == '-' || *p == '+' || *p == '.')) p++;
  if (!*p) return false;
  char *end;
  w = strtof(p, &end);
  return end != p;
}

// ---------------------- Weight-check API call ----------------------
// Sends the corrected weight (and the raw one for traceability).
// Returns 1 = pass, 0 = fail, -1 = error (no link / HTTP / JSON problem)
int checkWeight(float corrected, float raw) {
  if (!ethConnected) {
    Serial.println("[!] No Ethernet connection");
    return -1;
  }
  char url[220];
  snprintf(url, sizeof(url), "%s?weight=%.2f&raw=%.2f", API_BASE, corrected, raw);
  Serial.printf("[>] Sending to API: %s\n", url);

  HTTPClient http;
  http.setTimeout(5000);
  if (!http.begin(url)) return -1;
  int code = http.GET();
  if (code != 200) {
    Serial.printf("[!] HTTP error: %d\n", code);
    http.end();
    return -1;
  }
  String body = http.getString();
  http.end();

  JsonDocument doc;
  if (deserializeJson(doc, body)) {
    Serial.println("[!] API returned non-JSON response");
    return -1;
  }
  const char *result = doc["result"] | "";
  return (strcasecmp(result, "pass") == 0) ? 1 : 0;
}

// ---------------------- Setup / loop ----------------------
void setup() {
  // Set levels BEFORE making pins outputs so relays never glitch on at boot
  digitalWrite(PASS_PIN, OUT_OFF);
  digitalWrite(FAIL_PIN, OUT_OFF);
  digitalWrite(BUZZER_PIN, OUT_OFF);
  pinMode(PASS_PIN, OUTPUT);
  pinMode(FAIL_PIN, OUTPUT);
  pinMode(BUZZER_PIN, OUTPUT);

  Serial.begin(115200);
  Serial2.begin(SCALE_BAUD, SERIAL_8N1, SCALE_RX_PIN, SCALE_TX_PIN);

  // Wire.begin() with our pins must come BEFORE lcd->init()
  Wire.begin(LCD_SDA_PIN, LCD_SCL_PIN);
  uint8_t lcdAddr = i2cPresent(0x27) ? 0x27 : (i2cPresent(0x3F) ? 0x3F : 0);
  if (lcdAddr) {
    lcd = new LiquidCrystal_I2C(lcdAddr, 16, 2);   // address, columns, rows
    lcd->init();
    lcd->backlight();
    lcdOk = true;
    Serial.printf("[LCD] Found at 0x%02X\n", lcdAddr);
  } else {
    Serial.println("[!] LCD not found at 0x27 or 0x3F - check wiring / address");
  }
  lcdShow("Weight Checker", "Starting...");

  loadCalibration();

  WiFi.onEvent(onNetEvent);
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ETH.begin(ETH_PHY_LAN8720, PHY_ADDR, PHY_MDC_PIN, PHY_MDIO_PIN, PHY_POWER_PIN, ETH_CLOCK_GPIO0_IN);
#else
  // arduino-esp32 2.x argument order
  ETH.begin(PHY_ADDR, PHY_POWER_PIN, PHY_MDC_PIN, PHY_MDIO_PIN, ETH_PHY_LAN8720, ETH_CLOCK_GPIO0_IN);
#endif
#if USE_STATIC_IP
  ETH.config(localIP, gateway, subnet, dnsIP);
#endif
  Serial.println("[i] Ready, waiting for scale data...");
}

void loop() {
  // Start the calibration API once the network is up
  if (ethConnected && !serverStarted) {
    startWebServer();
    serverStarted = true;
  }
  if (serverStarted) server.handleClient();

  // Show the IP on the LCD whenever one is obtained
  if (ipJustAcquired) {
    ipJustAcquired = false;
    lcdShow("IP address:", ETH.localIP().toString().c_str());
    scheduleIdleScreen(4000);
  }

  updateOutputs();

  String line;
  if (!readScaleLine(line)) return;

  startBeep();
  idlePending = false;
  Serial.printf("Received: '%s'\n", line.c_str());

  float raw;
  if (!parseWeight(line, raw)) {
    Serial.println("[!] Invalid number; ignoring.");
    return;
  }

  // Apply calibration: corrected = m * raw + c
  float corrected = calM * raw + calC;
  Serial.printf("Raw: %.2f  Corrected: %.2f  (m=%.6f c=%.6f)\n", raw, corrected, calM, calC);

  char l0[24];
  snprintf(l0, sizeof(l0), "Wt:%8.2f %s", corrected, WEIGHT_UNIT);
  lcdShow(l0, "Checking...");

  int r = checkWeight(corrected, raw);
  if (r < 0) Serial.println("[!] No valid response from API.");

  lcdLine(1, r == 1 ? "PASS" : (r == 0 ? "FAIL" : "SERVER ERROR"));
  showResult(r == 1);          // an error counts as FAIL, same as before
}
