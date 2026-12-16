/*
 * Weight checker with calibration API, network/server config API and 16x2 I2C LCD
 * Board: WT32-ETH01 (ESP32 + LAN8720 Ethernet)
 *
 * Flow:
 *   scale -> UART2 -> raw weight
 *   corrected = m * raw + c        (m, c come from the range containing the raw reading,
 *                                   or the default m, c; all stored in flash)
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
 *     (this is the DEFAULT calibration, used when no range matches the reading)
 *
 *   Range calibration (a separate m and c for each part of the load cell's range)
 *     GET  /ranges                       -> all ranges (add ?weight=600 to see which one applies)
 *     POST /ranges  (JSON body)          -> replace ALL ranges at once:
 *          {"ranges":[{"from":0,"to":500,"m":1.01,"c":-0.2},{"from":500,"to":1000,"m":0.99,"c":0.4}]}
 *     POST /range   (from, to, m, c)     -> add one range, or update the one with the same from/to
 *     POST /range/delete (from, to)      -> delete one range
 *     POST /ranges/clear                 -> delete all ranges
 *     The RAW reading picks the range: from <= raw < to (the top edge of the highest
 *     range is included). Up to 10 ranges, no overlaps. A reading outside every range
 *     uses the default calibration.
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
 *     GET  /handshake                    -> board calls http://server_host:server_port/ping and
 *                                           reports {"ok":true,"http_code":200,"ms":12,...}
 *     IP change procedure (driven by the PC app):
 *       1. POST /config {"ip":"<new board ip>"}   -> board restarts on the new IP, PC pings it
 *       2. POST /config {"server_host":"<new PC ip>"} -> no restart
 *       3. change the PC's IP, then GET /handshake to confirm both directions
 *
 *   Outputs (PASS LED, FAIL LED, buzzer)
 *     GET  /outputs                      -> settings of the 3 outputs + allowed pins
 *     POST /outputs (JSON, all optional) -> {"pass":{"enabled":true,"pin":32,"active_low":true,"ms":3000},
 *                                            "fail":{...}, "buzzer":{..., "mode":"each"|"fail"}}
 *          ms = on time; 0 keeps a PASS/FAIL output on until the next reading.
 *          buzzer mode: "each" = beep on every reading, "fail" = beep only on FAIL / no reply.
 *     POST /outputs/test {"name":"pass"} -> switches that output on once
 *     POST /outputs/reset                -> back to the defaults
 *
 *   LCD: row 0 = corrected weight (left) + PC reply (right: PASS / FAIL / "..." = no reply yet
 *   or PC unreachable), row 1 = raw reading. The display stays until the next reading.
 *   Sending to the PC runs in its own task, so the LCD and scale never wait for the PC.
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
#include "driver/gpio.h"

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

// Outputs: defaults below, changeable from the PC through POST /outputs
enum { OUT_PASS = 0, OUT_FAIL = 1, OUT_BUZZER = 2, OUT_COUNT = 3 };
const char* OUT_NAMES[OUT_COUNT] = {"pass", "fail", "buzzer"};
struct OutCfg { uint8_t pin; uint8_t activeLow; uint8_t enabled; uint32_t ms; };
const OutCfg OUT_DEFAULTS[OUT_COUNT] = {
  {32, 1, 1, 3000},   // PASS LED / relay   (active-low relay module)
  {33, 1, 1, 3000},   // FAIL LED / relay
  {4,  1, 1, 2000},   // buzzer
};
// Free output pins on the WT32-ETH01: 5/17 = scale UART, 14/15 = LCD, 2 = recovery button,
// 12 = boot strapping pin (unsafe), 35/36/39 = input only
const uint8_t OUT_PINS_ALLOWED[] = {4, 32, 33};
enum { BUZZ_EACH = 0, BUZZ_FAIL = 1 };
const char* BUZZ_MODES[] = {"each", "fail"};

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

// Range-based calibration: each range has its own m and c (kept sorted by "from")
struct CalRange { float from, to, m, c; };
#define MAX_RANGES 10
CalRange ranges[MAX_RANGES];
uint8_t rangeCount = 0;

String lineBuf;
bool idlePending = false;     // a temporary message is on the LCD; home screen returns at idleAt
uint32_t idleAt = 0;

OutCfg outs[OUT_COUNT];
uint8_t buzzerMode = BUZZ_EACH;
bool outOn[OUT_COUNT], outTimed[OUT_COUNT];
uint32_t outOffAt[OUT_COUNT];

// Last reading shown on the LCD (kept until the next reading)
bool haveReading = false;
float lastWeight = 0, lastRaw = 0;
const char* lastResult = "...";

// Readings go to the PC from a separate task so the LCD/scale never wait on the network
struct WeightJob { uint32_t seq; char url[200]; };
struct WeightResult { uint32_t seq; int r; };
QueueHandle_t jobQueue, resultQueue;
uint32_t readingSeq = 0;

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

// Home screen: last weight (left) + PC reply (right), raw reading below
void drawHome() {
  if (!haveReading) {
    lcdShow("Place weight", "Ready");
    return;
  }
  char w[16], l0[24], l1[24];
  snprintf(w, sizeof(w), "%.2f %s", lastWeight, WEIGHT_UNIT);
  snprintf(l0, sizeof(l0), "%-12.12s%4s", w, lastResult);
  snprintf(l1, sizeof(l1), "Raw %.2f %s", lastRaw, WEIGHT_UNIT);
  lcdShow(l0, l1);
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

// ---------------------- Range-based calibration ----------------------
// The RAW reading picks the range:  from <= raw < to  (the top edge of the highest
// range is included). A reading inside no range uses the default calibration
// (calM, calC), which is the one set through /calibrate.
bool rangeFieldsValid(const CalRange &r) {
  return isfinite(r.from) && isfinite(r.to) && isfinite(r.m) && isfinite(r.c) &&
         r.from < r.to && fabsf(r.from) <= 1e6f && fabsf(r.to) <= 1e6f &&
         fabsf(r.m) >= 1e-6f && fabsf(r.m) <= 1e6f && fabsf(r.c) <= 1e6f;
}

void sortRanges(CalRange *t, uint8_t n) {
  for (uint8_t i = 1; i < n; i++) {
    CalRange key = t[i];
    int j = (int)i - 1;
    while (j >= 0 && t[j].from > key.from) {
      t[j + 1] = t[j];
      j--;
    }
    t[j + 1] = key;
  }
}

// Table must be sorted by "from". Checks every range and that none overlap.
bool rangesValid(const CalRange *t, uint8_t n, String &err) {
  for (uint8_t i = 0; i < n; i++) {
    if (!rangeFieldsValid(t[i])) {
      err = "invalid range from=" + String(t[i].from, 2) + " to=" + String(t[i].to, 2) +
            " (need from < to, numeric m and c, m not 0)";
      return false;
    }
    if (i > 0 && t[i].from < t[i - 1].to) {
      err = "range " + String(t[i].from, 2) + "-" + String(t[i].to, 2) +
            " overlaps range " + String(t[i - 1].from, 2) + "-" + String(t[i - 1].to, 2);
      return false;
    }
  }
  return true;
}

void loadRanges() {
  rangeCount = 0;
  prefs.begin("cal", false);
  uint8_t n = prefs.getUChar("rn", 0);
  if (n > 0 && n <= MAX_RANGES &&
      prefs.getBytes("rt", ranges, n * sizeof(CalRange)) == (size_t)(n * sizeof(CalRange))) {
    rangeCount = n;
  }
  prefs.end();
  String err;
  if (rangeCount > 0 && !rangesValid(ranges, rangeCount, err)) {
    Serial.printf("[RNG] Saved ranges are invalid (%s) - ignored\n", err.c_str());
    rangeCount = 0;
  }
  Serial.printf("[RNG] %u range(s) loaded\n", rangeCount);
}

void saveRanges() {
  prefs.begin("cal", false);
  if (rangeCount > 0) prefs.putBytes("rt", ranges, rangeCount * sizeof(CalRange));
  else prefs.remove("rt");
  prefs.putUChar("rn", rangeCount);
  prefs.end();
}

// Picks the calibration for a raw reading. Returns the index of the range used
// (-1 = default calibration) and fills m and c.
int selectCalibration(float raw, float &m, float &c) {
  for (uint8_t i = 0; i < rangeCount; i++) {
    bool inside = raw >= ranges[i].from &&
                  (raw < ranges[i].to || (i == rangeCount - 1 && raw <= ranges[i].to));
    if (inside) {
      m = ranges[i].m;
      c = ranges[i].c;
      return i;
    }
  }
  m = calM;
  c = calC;
  return -1;
}

String rangesJson(bool withMatch, float weight) {
  JsonDocument d;
  d["default"]["m"] = calM;
  d["default"]["c"] = calC;
  d["count"] = rangeCount;
  d["max"] = MAX_RANGES;
  JsonArray a = d["ranges"].to<JsonArray>();
  for (uint8_t i = 0; i < rangeCount; i++) {
    JsonObject o = a.add<JsonObject>();
    o["index"] = i + 1;
    o["from"] = ranges[i].from;
    o["to"] = ranges[i].to;
    o["m"] = ranges[i].m;
    o["c"] = ranges[i].c;
  }
  if (withMatch) {
    float m, c;
    int idx = selectCalibration(weight, m, c);
    JsonObject mt = d["match"].to<JsonObject>();
    mt["raw"] = weight;
    mt["source"] = idx >= 0 ? "range" : "default";
    if (idx >= 0) mt["range_index"] = idx + 1;
    mt["m"] = m;
    mt["c"] = c;
    mt["corrected"] = m * weight + c;
  }
  String s;
  serializeJson(d, s);
  return s;
}

bool readFloatField(JsonDocument &doc, bool hasJson, const char *name, float &out) {
  if (server.hasArg(name)) return parseFloatStrict(server.arg(name), out);
  if (hasJson && doc[name].is<float>()) {
    out = doc[name].as<float>();
    return true;
  }
  return false;
}

void finishRangeChange(const char *lcdTitle) {
  saveRanges();
  Serial.printf("[RNG] Table saved, %u range(s)\n", rangeCount);
  char l1[24];
  snprintf(l1, sizeof(l1), "%u range(s)", rangeCount);
  lcdShow(lcdTitle, l1);
  scheduleIdleScreen(3000);
  server.send(200, "application/json", rangesJson(false, 0));
}

void handleGetRanges() {
  if (server.hasArg("weight")) {
    float w;
    if (!parseFloatStrict(server.arg("weight"), w)) {
      sendError(400, "invalid weight");
      return;
    }
    server.send(200, "application/json", rangesJson(true, w));
    return;
  }
  server.send(200, "application/json", rangesJson(false, 0));
}

// POST /ranges - replace the whole table
void handleReplaceRanges() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }

  JsonDocument doc;
  if (!server.hasArg("plain") || deserializeJson(doc, server.arg("plain"))) {
    sendError(400, "send a JSON body: {\"ranges\":[{\"from\":0,\"to\":500,\"m\":1,\"c\":0}, ...]}");
    return;
  }
  JsonArray arr = doc.is<JsonArray>() ? doc.as<JsonArray>() : doc["ranges"].as<JsonArray>();
  if (arr.isNull()) { sendError(400, "missing \"ranges\" array"); return; }
  if (arr.size() > MAX_RANGES) { sendError(400, "too many ranges (max 10)"); return; }

  CalRange t[MAX_RANGES];
  uint8_t n = 0;
  for (JsonObject o : arr) {
    if (!o["from"].is<float>() || !o["to"].is<float>() || !o["m"].is<float>() || !o["c"].is<float>()) {
      sendError(400, "each range needs numeric from, to, m and c");
      return;
    }
    t[n].from = o["from"].as<float>();
    t[n].to = o["to"].as<float>();
    t[n].m = o["m"].as<float>();
    t[n].c = o["c"].as<float>();
    n++;
  }
  sortRanges(t, n);
  String err;
  if (!rangesValid(t, n, err)) { sendError(400, err); return; }

  memcpy(ranges, t, sizeof(ranges));
  rangeCount = n;
  finishRangeChange("Ranges replaced");
}

// POST /range - add one range, or update the one with identical from/to
void handleSetRange() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }

  JsonDocument doc;
  bool hasJson = server.hasArg("plain") && !deserializeJson(doc, server.arg("plain"));
  CalRange r;
  if (!readFloatField(doc, hasJson, "from", r.from) || !readFloatField(doc, hasJson, "to", r.to) ||
      !readFloatField(doc, hasJson, "m", r.m) || !readFloatField(doc, hasJson, "c", r.c)) {
    sendError(400, "send numbers: from, to, m, c");
    return;
  }
  if (!rangeFieldsValid(r)) {
    sendError(400, "invalid values: need from < to, m not 0");
    return;
  }

  CalRange t[MAX_RANGES];
  memcpy(t, ranges, sizeof(ranges));
  uint8_t n = rangeCount;
  int same = -1;
  for (uint8_t i = 0; i < n; i++) {
    if (t[i].from == r.from && t[i].to == r.to) same = i;
  }
  if (same >= 0) {
    t[same] = r;
  } else {
    if (n >= MAX_RANGES) { sendError(400, "range table is full (max 10)"); return; }
    t[n++] = r;
  }
  sortRanges(t, n);
  String err;
  if (!rangesValid(t, n, err)) { sendError(409, err); return; }

  memcpy(ranges, t, sizeof(ranges));
  rangeCount = n;
  Serial.printf("[RNG] %s range %.2f-%.2f  m=%.6f c=%.6f\n", same >= 0 ? "Updated" : "Added", r.from, r.to, r.m, r.c);
  finishRangeChange(same >= 0 ? "Range updated" : "Range added");
}

// POST /range/delete - remove the range with exactly this from/to
void handleDeleteRange() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }

  JsonDocument doc;
  bool hasJson = server.hasArg("plain") && !deserializeJson(doc, server.arg("plain"));
  float from, to;
  if (!readFloatField(doc, hasJson, "from", from) || !readFloatField(doc, hasJson, "to", to)) {
    sendError(400, "send numbers: from, to");
    return;
  }
  int idx = -1;
  for (uint8_t i = 0; i < rangeCount; i++) {
    if (ranges[i].from == from && ranges[i].to == to) idx = i;
  }
  if (idx < 0) { sendError(404, "no range with this from/to (see GET /ranges)"); return; }
  for (uint8_t i = idx; i + 1 < rangeCount; i++) ranges[i] = ranges[i + 1];
  rangeCount--;
  finishRangeChange("Range deleted");
}

void handleClearRanges() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }
  rangeCount = 0;
  finishRangeChange("Ranges cleared");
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

// ---------------------- Outputs: drive, storage, API ----------------------
void outWrite(uint8_t i, bool on) {
  on = on && outs[i].enabled;
  digitalWrite(outs[i].pin, (on == (bool)outs[i].activeLow) ? LOW : HIGH);
  outOn[i] = on;
}

// ms = 0: stay on until the next reading switches it off
void outPulse(uint8_t i, uint32_t ms) {
  outWrite(i, true);
  outTimed[i] = ms > 0;
  outOffAt[i] = millis() + ms;
}

// All outputs OFF at start-up. On core 3.x digitalWrite() is ignored until pinMode() has run, and
// pinMode(OUTPUT) starts the pin LOW = ON for active-low relays: that turned the LEDs and hooter on.
// So the OFF level is preloaded straight into the GPIO latch, then the pin becomes an output.
void initOutputPins() {
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    gpio_set_level((gpio_num_t)outs[i].pin, outs[i].activeLow ? 1 : 0);   // OFF level, before output
    pinMode(outs[i].pin, OUTPUT);
    outWrite(i, false);              // and once more through Arduino, now that the pin is an output
    outTimed[i] = false;
  }
}

bool pinAllowed(uint8_t p) {
  for (uint8_t a : OUT_PINS_ALLOWED) if (a == p) return true;
  return false;
}

bool outputsValid(const OutCfg *o, String &err) {
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    if (!pinAllowed(o[i].pin)) { err = String(OUT_NAMES[i]) + ": pin not allowed (use 4, 32 or 33)"; return false; }
    for (uint8_t j = 0; j < i; j++)
      if (o[j].pin == o[i].pin) { err = String(OUT_NAMES[i]) + " and " + OUT_NAMES[j] + " use the same pin"; return false; }
    uint32_t lo = (i == OUT_BUZZER) ? 20 : 0;      // a buzzer must switch off by itself
    if (o[i].ms < lo || o[i].ms > 600000) {
      err = String(OUT_NAMES[i]) + ": ms must be " + String(lo) + "-600000";
      return false;
    }
  }
  return true;
}

void loadOutputs() {
  memcpy(outs, OUT_DEFAULTS, sizeof(outs));
  buzzerMode = BUZZ_EACH;
  prefs.begin("out", false);
  OutCfg t[OUT_COUNT];
  String err;
  if (prefs.getBytes("cfg", t, sizeof(t)) == sizeof(t) && outputsValid(t, err)) memcpy(outs, t, sizeof(outs));
  uint8_t bm = prefs.getUChar("bm", BUZZ_EACH);
  if (bm <= BUZZ_FAIL) buzzerMode = bm;
  prefs.end();
}

void saveOutputs() {
  prefs.begin("out", false);
  prefs.putBytes("cfg", outs, sizeof(outs));
  prefs.putUChar("bm", buzzerMode);
  prefs.end();
}

String outputsJson() {
  JsonDocument d;
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    JsonObject o = d[OUT_NAMES[i]].to<JsonObject>();
    o["enabled"] = (bool)outs[i].enabled;
    o["pin"] = outs[i].pin;
    o["active_low"] = (bool)outs[i].activeLow;
    o["ms"] = outs[i].ms;
  }
  d["buzzer"]["mode"] = BUZZ_MODES[buzzerMode];
  JsonArray a = d["allowed_pins"].to<JsonArray>();
  for (uint8_t p : OUT_PINS_ALLOWED) a.add(p);
  String s;
  serializeJson(d, s);
  return s;
}

// Switch off everything on the old pins, release pins no longer used, set up the new ones
void applyOutputs(const OutCfg *n, uint8_t mode) {
  for (uint8_t i = 0; i < OUT_COUNT; i++) outWrite(i, false);
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    bool stillUsed = false;
    for (uint8_t j = 0; j < OUT_COUNT; j++) if (n[j].pin == outs[i].pin) stillUsed = true;
    if (!stillUsed) pinMode(outs[i].pin, INPUT);
  }
  memcpy(outs, n, sizeof(outs));
  buzzerMode = mode;
  initOutputPins();
  saveOutputs();
}

void handleGetOutputs() {
  server.send(200, "application/json", outputsJson());
}

void handleSetOutputs() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }
  JsonDocument doc;
  if (!server.hasArg("plain") || deserializeJson(doc, server.arg("plain")) || !doc.is<JsonObject>()) {
    sendError(400, "send a JSON body, e.g. {\"buzzer\":{\"ms\":1000}}");
    return;
  }
  OutCfg n[OUT_COUNT];
  memcpy(n, outs, sizeof(n));
  uint8_t mode = buzzerMode;
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    JsonVariant o = doc[OUT_NAMES[i]];
    if (o.isNull()) continue;
    if (!o["pin"].isNull())        { if (!o["pin"].is<int>() || o["pin"].as<int>() < 0 || o["pin"].as<int>() > 39) { sendError(400, "pin must be a GPIO number"); return; } n[i].pin = o["pin"].as<int>(); }
    if (!o["ms"].isNull())         { if (!o["ms"].is<long>() || o["ms"].as<long>() < 0) { sendError(400, "ms must be a number >= 0"); return; } n[i].ms = o["ms"].as<long>(); }
    if (!o["enabled"].isNull())    { if (!o["enabled"].is<bool>()) { sendError(400, "enabled must be true/false"); return; } n[i].enabled = o["enabled"].as<bool>(); }
    if (!o["active_low"].isNull()) { if (!o["active_low"].is<bool>()) { sendError(400, "active_low must be true/false"); return; } n[i].activeLow = o["active_low"].as<bool>(); }
  }
  const char *m = doc["buzzer"]["mode"] | "";
  if (*m) {
    if (strcmp(m, "each") == 0) mode = BUZZ_EACH;
    else if (strcmp(m, "fail") == 0) mode = BUZZ_FAIL;
    else { sendError(400, "buzzer mode must be \"each\" or \"fail\""); return; }
  }
  String err;
  if (!outputsValid(n, err)) { sendError(400, err); return; }
  applyOutputs(n, mode);
  Serial.println("[OUT] Output settings saved");
  lcdShow("Outputs", "updated");
  scheduleIdleScreen(2000);
  server.send(200, "application/json", outputsJson());
}

void handleTestOutput() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }
  JsonDocument doc;
  String name = server.arg("name");
  if (name.length() == 0 && server.hasArg("plain") && !deserializeJson(doc, server.arg("plain")))
    name = doc["name"] | "";
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    if (name != OUT_NAMES[i]) continue;
    if (!outs[i].enabled) { sendError(409, name + " is disabled"); return; }
    outPulse(i, outs[i].ms ? outs[i].ms : 1000);   // "hold" outputs are tested for 1 s
    server.send(200, "application/json", "{\"ok\":true}");
    return;
  }
  sendError(400, "name must be pass, fail or buzzer");
}

void handleResetOutputs() {
  if (!authorized()) { sendError(401, "unauthorized"); return; }
  applyOutputs(OUT_DEFAULTS, BUZZ_EACH);
  server.send(200, "application/json", outputsJson());
}

// ---------------------- Handshake: can the board reach the PC? ----------------------
void handleHandshake() {
  String url = "http://" + cfg.host + ":" + String(cfg.port) + "/ping";
  uint32_t t0 = millis();
  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(3000);
  int code = -1;
  if (http.begin(url)) {
    code = http.GET();
    http.end();
  }
  JsonDocument d;
  d["ok"] = code == 200;
  d["http_code"] = code;
  d["ms"] = millis() - t0;
  d["url"] = url;
  d["board_ip"] = ETH.localIP().toString();
  d["server_url"] = serverUrl();
  String s;
  serializeJson(d, s);
  Serial.printf("[NET] Handshake with %s -> %d\n", url.c_str(), code);
  server.send(200, "application/json", s);
}

void startWebServer() {
  const char* hdrs[] = {"X-API-Key"};
  server.collectHeaders(hdrs, 1);
  server.on("/calibration", HTTP_GET, handleGetCal);
  server.on("/calibrate", HTTP_POST, handleSetCal);
  server.on("/calibration/reset", HTTP_POST, handleResetCal);
  server.on("/ranges", HTTP_GET, handleGetRanges);
  server.on("/ranges", HTTP_POST, handleReplaceRanges);
  server.on("/ranges/clear", HTTP_POST, handleClearRanges);
  server.on("/range", HTTP_POST, handleSetRange);
  server.on("/range/delete", HTTP_POST, handleDeleteRange);
  server.on("/config", HTTP_GET, handleGetConfig);
  server.on("/config", HTTP_POST, handleSetConfig);
  server.on("/config/reset", HTTP_POST, handleResetConfig);
  server.on("/handshake", HTTP_GET, handleHandshake);
  server.on("/outputs", HTTP_GET, handleGetOutputs);
  server.on("/outputs", HTTP_POST, handleSetOutputs);
  server.on("/outputs/test", HTTP_POST, handleTestOutput);
  server.on("/outputs/reset", HTTP_POST, handleResetOutputs);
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
// r: 1 = pass, 0 = fail, -1 = no reply (counts as FAIL on the outputs, "..." on the LCD)
void applyResult(int r) {
  uint8_t i = (r == 1) ? OUT_PASS : OUT_FAIL;
  outPulse(i, outs[i].ms);
  if (buzzerMode == BUZZ_FAIL && r != 1) outPulse(OUT_BUZZER, outs[OUT_BUZZER].ms);
  Serial.println(r == 1 ? "Status: PASS" : (r == 0 ? "Status: FAIL" : "Status: NO REPLY (FAIL output)"));
}

void updateOutputs() {
  uint32_t now = millis();
  for (uint8_t i = 0; i < OUT_COUNT; i++) {
    if (outOn[i] && outTimed[i] && (int32_t)(now - outOffAt[i]) >= 0) outWrite(i, false);
  }
  if (idlePending && (int32_t)(now - idleAt) >= 0) {
    idlePending = false;
    drawHome();                          // back to the last reading (it is never cleared)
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
// Runs in pcSenderTask, never in loop(). url already holds ?weight=..&raw=..
// Returns 1 = pass, 0 = fail, -1 = error (no link / HTTP / JSON problem)
int checkWeight(const char *url) {
  if (!ethConnected) {
    Serial.println("[!] No Ethernet connection");
    return -1;
  }
  Serial.printf("[>] Sending to API: %s\n", url);

  HTTPClient http;
  http.setConnectTimeout(3000);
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

// Sends queued readings to the PC one by one and posts each reply back to loop()
void pcSenderTask(void *) {
  WeightJob j;
  for (;;) {
    if (xQueueReceive(jobQueue, &j, portMAX_DELAY) != pdTRUE) continue;
    WeightResult res = {j.seq, checkWeight(j.url)};
    xQueueSend(resultQueue, &res, portMAX_DELAY);
  }
}

// ---------------------- Setup / loop ----------------------
void setup() {
  // Output pins come from flash; levels are set BEFORE the pins become outputs
  loadOutputs();
  initOutputPins();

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
  loadRanges();

  WiFi.onEvent(onNetEvent);
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ETH.begin(ETH_PHY_LAN8720, PHY_ADDR, PHY_MDC_PIN, PHY_MDIO_PIN, PHY_POWER_PIN, ETH_CLOCK_GPIO0_IN);
#else
  // arduino-esp32 2.x argument order
  ETH.begin(PHY_ADDR, PHY_POWER_PIN, PHY_MDC_PIN, PHY_MDIO_PIN, ETH_PHY_LAN8720, ETH_CLOCK_GPIO0_IN);
#endif
  ETH.config(cfg.ip, cfg.gw, cfg.mask, cfg.dns);

  // ponytail: 8 readings can wait for the PC; more than that are dropped (logged)
  jobQueue = xQueueCreate(8, sizeof(WeightJob));
  resultQueue = xQueueCreate(8, sizeof(WeightResult));
  xTaskCreate(pcSenderTask, "pc_sender", 8192, nullptr, 1, nullptr);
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

  // Replies from the PC: only the newest reading drives the LCD and outputs
  WeightResult res;
  while (xQueueReceive(resultQueue, &res, 0) == pdTRUE) {
    if (res.seq != readingSeq) {
      Serial.printf("[i] Reply for older reading #%u ignored (newer reading on display)\n", (unsigned)res.seq);
      continue;
    }
    lastResult = res.r == 1 ? "PASS" : (res.r == 0 ? "FAIL" : "...");
    if (!idlePending) drawHome();
    applyResult(res.r);
  }

  String line;
  if (!readScaleLine(line)) return;

  Serial.printf("Received: '%s'\n", line.c_str());

  float raw;
  if (!parseWeight(line, raw)) {
    Serial.println("[!] Invalid number; ignoring.");
    return;
  }

  // Pick the calibration for this raw reading: the range that contains it,
  // otherwise the default m, c. Then corrected = m * raw + c
  float m, c;
  int ri = selectCalibration(raw, m, c);
  float corrected = m * raw + c;
  if (ri >= 0) {
    Serial.printf("Raw: %.2f  Corrected: %.2f  (range #%d %.2f-%.2f, m=%.6f c=%.6f)\n",
                  raw, corrected, ri + 1, ranges[ri].from, ranges[ri].to, m, c);
  } else {
    Serial.printf("Raw: %.2f  Corrected: %.2f  (default calibration, m=%.6f c=%.6f)\n",
                  raw, corrected, m, c);
  }

  // LCD first, independent of the PC: weight now, PASS/FAIL replaces "..." when the PC answers
  readingSeq++;
  haveReading = true;
  lastWeight = corrected;
  lastRaw = raw;
  lastResult = "...";
  idlePending = false;
  drawHome();

  outWrite(OUT_PASS, false);   // clear the previous result (also ones held with ms = 0)
  outWrite(OUT_FAIL, false);
  if (buzzerMode == BUZZ_EACH) outPulse(OUT_BUZZER, outs[OUT_BUZZER].ms);

  WeightJob j;
  j.seq = readingSeq;
  snprintf(j.url, sizeof(j.url), "%s?weight=%.2f&raw=%.2f", serverUrl().c_str(), corrected, raw);
  if (xQueueSend(jobQueue, &j, 0) != pdTRUE) {
    Serial.println("[!] PC is not keeping up - reading NOT sent");
    applyResult(-1);           // LCD keeps "..."
  }
}
