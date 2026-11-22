/*
 * Weight checker with calibration API, network/server config API and 16x2 I2C LCD
 * Board: WT32-ETH01 (ESP32 + LAN8720 Ethernet)
 *
 * Flow:
 *   scale -> UART2 -> raw weight
 *   corrected = m * raw + c        (m, c stored in flash, set by the server)
 *   corrected -> LCD + HTTP GET to server -> pass/fail -> relay + buzzer
 *
 * API served by this board on port 80
 * (write endpoints need the key: header "X-API-Key: <key>" or ?key=<key>)
 *
 *   Calibration
 *     GET  /calibration                  -> {"m":1.000000,"c":0.000000}
 *     POST /calibrate  (m, c)            -> saves m and c to flash
 *          form/query:  /calibrate?m=1.0123&c=-0.05
 *          or JSON body: {"m":1.0123,"c":-0.05}
 *     POST /calibration/reset            -> back to m=1, c=0
 *
 *   Network + server settings (all fields optional, send only what changes)
 *     GET  /config                       -> current settings
 *     POST /config                       -> validate, save to flash
 *          fields: ip, subnet, gateway, dns,
 *                  server_host, server_port, server_path
 *          JSON body: {"ip":"192.168.0.60","subnet":"255.255.255.0"}
 *          Changing ip/subnet/gateway/dns restarts the board (about 1.5 s).
 *          Changing only the server_* fields takes effect immediately.
 *     POST /config/reset                 -> back to the defaults below, restarts
 *
 *   Recovery: hold a button between IO2 and GND while powering on to wipe the
 *   saved network/server settings and return to the defaults below.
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
// Key needed by every write endpoint (CHANGE THIS)
const char* CAL_API_KEY = "change-me";

// Defaults: used on first boot, after /config/reset, and by the recovery button.
// After that, the values saved through POST /config take over.
const IPAddress DEF_IP(192, 168, 0, 50);        // this board
const IPAddress DEF_MASK(255, 255, 255, 0);
const IPAddress DEF_GW(192, 168, 0, 1);         // your router
const IPAddress DEF_DNS(192, 168, 0, 1);
const char*     DEF_SERVER_HOST = "192.168.0.142";   // weight-check server (IP or hostname)
const uint16_t  DEF_SERVER_PORT = 5000;
const char*     DEF_SERVER_PATH = "/send_weight";

// Hold this pin to GND at power-up to restore the defaults (optional button)
#define RECOVERY_PIN 2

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
struct NetConfig {
  IPAddress ip, mask, gw, dns;
  String host;
  uint16_t port;
  String path;
};

NetConfig cfg;                // active network + server settings

WebServer server(80);
Preferences prefs;
LiquidCrystal_I2C *lcd = nullptr;   // created in setup() once the I2C address is found (0x27 or 0x3F)

bool lcdOk = false;
volatile bool ethConnected = false;
volatile bool ipJustAcquired = false;
bool serverStarted = false;

bool restartPending = false;
uint32_t restartAt = 0;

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

// ---------------------- Network / server config: validation ----------------------
uint32_t ipToU32(const IPAddress &a) {
  return ((uint32_t)a[0] << 24) | ((uint32_t)a[1] << 16) | ((uint32_t)a[2] << 8) | (uint32_t)a[3];
}

// Contiguous 1-bits followed by 0-bits, and at least 4 addresses (/30 or wider)
bool validMask(const IPAddress &m) {
  uint32_t v = ipToU32(m);
  uint32_t inv = ~v;
  return v != 0 && inv >= 3 && (inv & (inv + 1)) == 0;
}

// Usable host address: not 0.x, not 127.x, not multicast, not the network or broadcast address
bool validHostIp(const IPAddress &ip, const IPAddress &mask) {
  uint32_t i = ipToU32(ip);
  uint32_t inv = ~ipToU32(mask);
  return ip[0] >= 1 && ip[0] <= 223 && ip[0] != 127 && (i & inv) != 0 && (i & inv) != inv;
}

bool sameSubnet(const IPAddress &a, const IPAddress &b, const IPAddress &mask) {
  uint32_t m = ipToU32(mask);
  return (ipToU32(a) & m) == (ipToU32(b) & m);
}

bool validHost(const String &h) {
  if (h.length() < 1 || h.length() > 63) return false;
  if (h[0] == '.' || h[0] == '-') return false;
  for (size_t k = 0; k < h.length(); k++) {
    char ch = h[k];
    if (!(isalnum((unsigned char)ch) || ch == '.' || ch == '-')) return false;
  }
  return true;
}

bool validPath(const String &p) {
  if (p.length() < 1 || p.length() > 47 || p[0] != '/') return false;
  for (size_t k = 0; k < p.length(); k++) {
    char ch = p[k];
    if (!(isalnum((unsigned char)ch) || ch == '/' || ch == '_' || ch == '-' || ch == '.' || ch == '~')) return false;
  }
  return true;
}

// Checks that the settings make sense TOGETHER. Returns false and sets err if not.
bool validateNet(const NetConfig &n, String &err) {
  const IPAddress zero(0, 0, 0, 0);
  if (!validMask(n.mask)) { err = "invalid subnet mask"; return false; }
  if (!validHostIp(n.ip, n.mask)) { err = "invalid board ip for this subnet"; return false; }
  if (!(n.gw == zero)) {
    if (!sameSubnet(n.gw, n.ip, n.mask) || !validHostIp(n.gw, n.mask) || n.gw == n.ip) {
      err = "gateway must be a different address in the same subnet as ip";
      return false;
    }
  }
  IPAddress sip;
  if (sip.fromString(n.host)) {                 // server given as an IP address
    if (sip == n.ip) { err = "server_host must differ from the board ip"; return false; }
    if (!sameSubnet(sip, n.ip, n.mask) && n.gw == zero) {
      err = "server is outside the subnet: set a gateway";
      return false;
    }
  }
  return true;
}

// ---------------------- Network / server config: storage ----------------------
void setNetDefaults() {
  cfg.ip = DEF_IP;
  cfg.mask = DEF_MASK;
  cfg.gw = DEF_GW;
  cfg.dns = DEF_DNS;
  cfg.host = DEF_SERVER_HOST;
  cfg.port = DEF_SERVER_PORT;
  cfg.path = DEF_SERVER_PATH;
}

void loadNetConfig() {
  setNetDefaults();
  prefs.begin("net", false);
  IPAddress t;
  if (t.fromString(prefs.getString("ip", ""))) cfg.ip = t;
  if (t.fromString(prefs.getString("mask", ""))) cfg.mask = t;
  if (t.fromString(prefs.getString("gw", ""))) cfg.gw = t;
  if (t.fromString(prefs.getString("dns", ""))) cfg.dns = t;
  String h = prefs.getString("host", "");
  if (validHost(h)) cfg.host = h;
  uint16_t p = prefs.getUShort("port", 0);
  if (p > 0) cfg.port = p;
  String pa = prefs.getString("path", "");
  if (validPath(pa)) cfg.path = pa;
  prefs.end();

  String err;
  if (!validateNet(cfg, err)) {
    Serial.printf("[CFG] Saved settings are inconsistent (%s) - using default network settings\n", err.c_str());
    cfg.ip = DEF_IP;
    cfg.mask = DEF_MASK;
    cfg.gw = DEF_GW;
    cfg.dns = DEF_DNS;
  }
  Serial.printf("[CFG] Board %s / %s  gw %s  dns %s\n", cfg.ip.toString().c_str(),
                cfg.mask.toString().c_str(), cfg.gw.toString().c_str(), cfg.dns.toString().c_str());
  Serial.printf("[CFG] Server http://%s:%u%s\n", cfg.host.c_str(), cfg.port, cfg.path.c_str());
}

void saveNetConfig() {
  prefs.begin("net", false);
  prefs.putString("ip", cfg.ip.toString());
  prefs.putString("mask", cfg.mask.toString());
  prefs.putString("gw", cfg.gw.toString());
  prefs.putString("dns", cfg.dns.toString());
  prefs.putString("host", cfg.host);
  prefs.putUShort("port", cfg.port);
  prefs.putString("path", cfg.path);
  prefs.end();
}

void clearNetConfig() {
  prefs.begin("net", false);
  prefs.clear();
  prefs.end();
}

String serverUrl() {
  String u = "http://";
  u += cfg.host;
  u += ":";
  u += String(cfg.port);
  u += cfg.path;
  return u;
}

// ---------------------- Web API helpers ----------------------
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

void sendError(int code, const String &msg) {
  JsonDocument d;
  d["error"] = msg;
  String s;
  serializeJson(d, s);
  server.send(code, "application/json", s);
}

// ---------------------- Calibration API ----------------------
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

// ---------------------- Network / server config API ----------------------
String configJson() {
  JsonDocument d;
  d["ip"] = cfg.ip.toString();
  d["subnet"] = cfg.mask.toString();
  d["gateway"] = cfg.gw.toString();
  d["dns"] = cfg.dns.toString();
  d["server_host"] = cfg.host;
  d["server_port"] = cfg.port;
  d["server_path"] = cfg.path;
  d["server_url"] = serverUrl();
  d["restarting"] = restartPending;
  String s;
  serializeJson(d, s);
  return s;
}

void handleGetConfig() {
  server.send(200, "application/json", configJson());
}

void handleSetConfig() {
  if (!authorized()) {
    sendError(401, "unauthorized");
    return;
  }

  // Fields can come from the query string, a form body or a JSON body
  JsonDocument doc;
  bool hasJson = server.hasArg("plain") && !deserializeJson(doc, server.arg("plain"));
  auto field = [&](const char* name, String &out) -> bool {
    if (server.hasArg(name)) {
      out = server.arg(name);
      out.trim();
      return true;
    }
    if (hasJson && !doc[name].isNull()) {
      JsonVariant v = doc[name];
      out = v.is<const char*>() ? String(v.as<const char*>()) : String(v.as<long>());
      out.trim();
      return true;
    }
    return false;
  };

  NetConfig n = cfg;            // start from the current settings, change only what was sent
  String s, err;
  int fields = 0;
  if (field("ip", s))          { fields++; if (!n.ip.fromString(s))   err = "invalid ip"; }
  if (field("subnet", s))      { fields++; if (!n.mask.fromString(s)) err = "invalid subnet"; }
  if (field("gateway", s))     { fields++; if (!n.gw.fromString(s))   err = "invalid gateway"; }
  if (field("dns", s))         { fields++; if (!n.dns.fromString(s))  err = "invalid dns"; }
  if (field("server_host", s)) { fields++; if (!validHost(s)) err = "invalid server_host"; else n.host = s; }
  if (field("server_port", s)) {
    fields++;
    long p = s.toInt();
    if (p < 1 || p > 65535) err = "invalid server_port";
    else n.port = (uint16_t)p;
  }
  if (field("server_path", s)) { fields++; if (!validPath(s)) err = "invalid server_path"; else n.path = s; }

  if (fields == 0) { sendError(400, "no fields given"); return; }
  if (err.length()) { sendError(400, err); return; }
  if (!validateNet(n, err)) { sendError(400, err); return; }

  bool netChanged = !(n.ip == cfg.ip) || !(n.mask == cfg.mask) || !(n.gw == cfg.gw) || !(n.dns == cfg.dns);
  cfg = n;
  saveNetConfig();
  Serial.println("[CFG] Settings updated and saved to flash");

  if (netChanged) {
    restartPending = true;
    restartAt = millis() + 1500;       // lets the reply below go out first
    lcdShow("Config saved", "Restarting...");
  } else {
    lcdShow("Server settings", "saved");
    scheduleIdleScreen(3000);
  }
  server.send(200, "application/json", configJson());
}

void handleResetConfig() {
  if (!authorized()) {
    sendError(401, "unauthorized");
    return;
  }
  setNetDefaults();
  clearNetConfig();
  Serial.println("[CFG] Reset to defaults");
  restartPending = true;
  restartAt = millis() + 1500;
  lcdShow("Config reset", "Restarting...");
  server.send(200, "application/json", configJson());
}

void startWebServer() {
  const char* hdrs[] = {"X-API-Key"};
  server.collectHeaders(hdrs, 1);
  server.on("/calibration", HTTP_GET, handleGetCal);
  server.on("/calibrate", HTTP_POST, handleSetCal);
  server.on("/calibration/reset", HTTP_POST, handleResetCal);
  server.on("/config", HTTP_GET, handleGetConfig);
  server.on("/config", HTTP_POST, handleSetConfig);
  server.on("/config/reset", HTTP_POST, handleResetConfig);
  server.onNotFound([]() { server.send(404, "application/json", "{\"error\":\"not found\"}"); });
  server.begin();
  Serial.println("[HTTP] API listening on port 80");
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
  String url = serverUrl();
  url += "?weight=";
  url += String(corrected, 2);
  url += "&raw=";
  url += String(raw, 2);
  Serial.printf("[>] Sending to API: %s\n", url.c_str());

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

  pinMode(RECOVERY_PIN, INPUT_PULLUP);   // reads HIGH when nothing is connected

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

  // Recovery button held at power-up: forget saved network/server settings
  delay(20);
  if (digitalRead(RECOVERY_PIN) == LOW) {
    clearNetConfig();
    Serial.println("[CFG] Recovery pin held: saved network/server settings erased");
    lcdShow("Net defaults", "restored");
    delay(1500);
  }

  loadNetConfig();
  loadCalibration();

  WiFi.onEvent(onNetEvent);
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ETH.begin(ETH_PHY_LAN8720, PHY_ADDR, PHY_MDC_PIN, PHY_MDIO_PIN, PHY_POWER_PIN, ETH_CLOCK_GPIO0_IN);
#else
  // arduino-esp32 2.x argument order
  ETH.begin(PHY_ADDR, PHY_POWER_PIN, PHY_MDC_PIN, PHY_MDIO_PIN, ETH_PHY_LAN8720, ETH_CLOCK_GPIO0_IN);
#endif
  ETH.config(cfg.ip, cfg.gw, cfg.mask, cfg.dns);
  Serial.println("[i] Ready, waiting for scale data...");
}

void loop() {
  // Start the web API once the network is up
  if (ethConnected && !serverStarted) {
    startWebServer();
    serverStarted = true;
  }
  if (serverStarted) server.handleClient();

  // A new IP / subnet / gateway / DNS was saved: restart so it takes effect
  if (restartPending && (int32_t)(millis() - restartAt) >= 0) {
    Serial.println("[CFG] Restarting to apply network settings...");
    delay(100);
    ESP.restart();
  }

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
