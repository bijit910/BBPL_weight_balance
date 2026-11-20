/*
  Bottle weight station - WT32-ETH01
  ==================================
  Balance (serial) -> WT32-ETH01 -> PC server (Ethernet)

  MEASURING (normal mode)
    1. Read a weight line from the balance on Serial2.
    2. Find the weight class whose window holds the RAW weight.
    3. corrected = raw x calibration factor of that class.
    4. Show it on the 16x2 LCD and send it to the server:
         GET /send_weight?weight=<corrected>&raw=<raw>&nominal=<class>
       The server answers {"result":"pass"|"fail", ...} -> PASS / FAIL relay.

  CALIBRATION (the server drives this through the WT32 web API, port 80)
    POST /calibration   (X-API-Key)  store classes + factors in flash
    GET  /calibration                read the stored table
    GET  /raw                        last raw reading + reading counter
    POST /mode          (X-API-Key)  {"calibration":true|false}; in calibration
                                     mode readings are NOT checked or sent.
                                     Falls back to measuring after 3 minutes
                                     without any request from the server.

  Libraries: ESP32 board package (Espressif), ArduinoJson v7,
             LiquidCrystal I2C (Frank de Brabander)

  Pins: Scale RX IO5 | PASS relay IO4 | FAIL relay IO14 | Buzzer IO17
        LCD SDA IO32 | LCD SCL IO33   (relays and buzzer are active-low)
*/
#include <WiFi.h>
#include <ETH.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <Preferences.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>

// ---------- Pins ----------
#define SCALE_RX    5
#define PASS_PIN    4
#define FAIL_PIN    14
#define BUZZER_PIN  17
#define LCD_SDA     32
#define LCD_SCL     33

// ---------- LCD ----------
#define LCD_ADDR 0x27                 // try 0x3F if the screen stays blank
LiquidCrystal_I2C lcd(LCD_ADDR, 16, 2);

// ---------- Ethernet (WT32-ETH01 fixed hardware settings) ----------
#define MY_PHY_ADDR   1
#define MY_PHY_POWER  16
#define MY_PHY_MDC    23
#define MY_PHY_MDIO   18

IPAddress localIP(169, 254, 120, 150);     // this WT32
IPAddress gatewayIP(169, 254, 120, 142);   // the server PC
IPAddress subnetMask(255, 255, 0, 0);
const char* API_BASE = "http://169.254.120.142:5000/send_weight";

// ---------- Calibration settings (keep in step with server.py) ----------
#define MAX_CLASSES          12
#define FACTOR_MIN           0.98f
#define FACTOR_MAX           1.02f
#define ALLOW_UNCORRECTED    1      // 1: a weight that fits no class is sent uncorrected (server decides)
                                    // 0: a weight that fits no class is rejected here as FAIL
#define CAL_MODE_TIMEOUT_MS  180000UL
const char* CAL_API_KEY = "change-me-123";   // same value as API_KEY in server.py

// ---------- Timing / serial ----------
const uint32_t BAUD      = 9600;
const uint32_t BUZZER_MS = 2000;
const uint32_t LED_MS    = 3000;

// ---------- Calibration table (kept in RAM, stored in flash) ----------
struct CalClass { float nominal, minW, maxW, factor; };
CalClass cal[MAX_CLASSES];
uint8_t  calCount = 0;

Preferences prefs;
WebServer   web(80);
bool        webStarted = false;

// ---------- State ----------
volatile bool evGotIp = false, evLinkDown = false;   // set by the Ethernet event task
bool ethConnected = false;
bool calMode = false;
uint32_t calLastActivity = 0;
float    lastRaw = NAN;
uint32_t rawSeq = 0;
uint32_t buzzerOffAt = 0, passOffAt = 0, failOffAt = 0;
String lineBuf;

inline void outOn(int p)  { digitalWrite(p, LOW);  }
inline void outOff(int p) { digitalWrite(p, HIGH); }

// Print on an LCD row, padded to 16 characters so old text is erased
void lcdRow(uint8_t row, const char* text) {
  char buf[17];
  snprintf(buf, sizeof(buf), "%-16.16s", text);
  lcd.setCursor(0, row);
  lcd.print(buf);
}

void showReady() {
  char l1[17];
  if (calCount) snprintf(l1, sizeof(l1), "Classes: %u", calCount);
  else          snprintf(l1, sizeof(l1), "NOT CALIBRATED");
  lcdRow(0, "Ready");
  lcdRow(1, l1);
}

// =====================================================
//  Calibration storage (flash, via Preferences / NVS)
//  The ESP32 has no real EEPROM; NVS is flash with wear levelling and
//  survives power loss. It is written only when the server sends a calibration.
// =====================================================
void loadCalibration() {
  prefs.begin("cal", true);
  uint8_t n = prefs.getUChar("count", 0);
  if (n > 0 && n <= MAX_CLASSES && prefs.getBytesLength("cls") == n * sizeof(CalClass)) {
    prefs.getBytes("cls", cal, n * sizeof(CalClass));
    calCount = n;
  } else {
    calCount = 0;
  }
  prefs.end();
  Serial.printf("[CAL] Loaded %u classes\n", calCount);
}

void saveCalibration() {
  prefs.begin("cal", false);
  prefs.putBytes("cls", cal, calCount * sizeof(CalClass));
  prefs.putUChar("count", calCount);
  prefs.end();
}

// Class index (0-based) whose window holds the raw weight, or -1
int findClass(float raw) {
  for (uint8_t i = 0; i < calCount; i++) {
    bool last = (i == calCount - 1);
    if (raw >= cal[i].minW && (raw < cal[i].maxW || (last && raw <= cal[i].maxW))) return i;
  }
  return -1;
}

// =====================================================
//  Web API (called by the server)
// =====================================================
void sendJson(int code, const String& body) { web.send(code, "application/json", body); }
void sendErr(int code, const char* msg) {
  char b[128];
  snprintf(b, sizeof(b), "{\"status\":\"error\",\"msg\":\"%s\"}", msg);
  sendJson(code, b);
}
bool authorized() { return web.header("X-API-Key") == CAL_API_KEY; }

void handleCalPost() {
  if (!authorized()) { sendErr(401, "unauthorized"); return; }

  JsonDocument doc;
  if (deserializeJson(doc, web.arg("plain"))) { sendErr(400, "bad json"); return; }
  JsonArray arr = doc["classes"].as<JsonArray>();
  if (arr.isNull() || arr.size() == 0 || arr.size() > MAX_CLASSES) {
    sendErr(400, "classes must hold 1 to 12 entries"); return;
  }

  CalClass tmp[MAX_CLASSES];
  uint8_t n = 0;
  for (JsonObject c : arr) {
    if (!c["nominal"].is<float>() || !c["min"].is<float>() ||
        !c["max"].is<float>() || !c["factor"].is<float>()) {
      sendErr(400, "each class needs numeric nominal, min, max, factor"); return;
    }
    tmp[n].nominal = c["nominal"].as<float>();
    tmp[n].minW    = c["min"].as<float>();
    tmp[n].maxW    = c["max"].as<float>();
    tmp[n].factor  = c["factor"].as<float>();

    if (!(tmp[n].minW < tmp[n].maxW) || tmp[n].nominal < tmp[n].minW || tmp[n].nominal > tmp[n].maxW) {
      sendErr(400, "invalid window: need min < nominal < max"); return;
    }
    if (!(tmp[n].factor >= FACTOR_MIN && tmp[n].factor <= FACTOR_MAX)) {
      sendErr(400, "factor outside allowed range"); return;
    }
    if (n > 0 && (tmp[n].nominal <= tmp[n - 1].nominal || tmp[n].minW < tmp[n - 1].maxW)) {
      sendErr(400, "classes must ascend and not overlap"); return;
    }
    n++;
  }

  memcpy(cal, tmp, n * sizeof(CalClass));      // all valid: commit
  calCount = n;
  saveCalibration();
  calLastActivity = millis();
  Serial.printf("[CAL] Saved %u classes\n", n);

  char l1[17];
  snprintf(l1, sizeof(l1), "Classes: %u", n);
  lcdRow(0, "CAL UPDATED");
  lcdRow(1, l1);

  char resp[64];
  snprintf(resp, sizeof(resp), "{\"status\":\"ok\",\"classes\":%u}", n);
  sendJson(200, resp);
}

void handleCalGet() {
  JsonDocument doc;
  JsonArray arr = doc["classes"].to<JsonArray>();
  for (uint8_t i = 0; i < calCount; i++) {
    JsonObject o = arr.add<JsonObject>();
    o["nominal"] = cal[i].nominal;
    o["min"]     = cal[i].minW;
    o["max"]     = cal[i].maxW;
    o["factor"]  = cal[i].factor;
  }
  String out;
  serializeJson(doc, out);
  sendJson(200, out);
}

void handleRawGet() {
  if (calMode) calLastActivity = millis();     // the server is alive
  char resp[96];
  if (isnan(lastRaw)) snprintf(resp, sizeof(resp), "{\"raw\":null,\"seq\":%lu,\"cal\":%s}",
                               (unsigned long)rawSeq, calMode ? "true" : "false");
  else                snprintf(resp, sizeof(resp), "{\"raw\":%.3f,\"seq\":%lu,\"cal\":%s}",
                               lastRaw, (unsigned long)rawSeq, calMode ? "true" : "false");
  sendJson(200, resp);
}

void handleModePost() {
  if (!authorized()) { sendErr(401, "unauthorized"); return; }
  JsonDocument doc;
  if (deserializeJson(doc, web.arg("plain")) || !doc["calibration"].is<bool>()) {
    sendErr(400, "body must be a json object with boolean field calibration"); return;
  }
  bool on = doc["calibration"].as<bool>();
  if (on != calMode) {
    calMode = on;
    if (on) { lcdRow(0, "CALIBRATION MODE"); lcdRow(1, "Waiting..."); }
    else    { showReady(); }
    Serial.println(on ? "[CAL] Calibration mode ON" : "[CAL] Calibration mode OFF");
  }
  calLastActivity = millis();
  char resp[64];
  snprintf(resp, sizeof(resp), "{\"status\":\"ok\",\"calibration\":%s}", calMode ? "true" : "false");
  sendJson(200, resp);
}

void startWebServer() {
  if (webStarted) return;
  const char* hdrs[] = {"X-API-Key"};
  web.collectHeaders(hdrs, 1);
  web.on("/calibration", HTTP_POST, handleCalPost);
  web.on("/calibration", HTTP_GET,  handleCalGet);
  web.on("/raw",         HTTP_GET,  handleRawGet);
  web.on("/mode",        HTTP_POST, handleModePost);
  web.begin();
  webStarted = true;
  Serial.println("[WEB] Calibration API listening on port 80");
}

// =====================================================
//  Ethernet events (run in another task: only set flags here)
// =====================================================
void onEvent(arduino_event_id_t event) {
  switch (event) {
    case ARDUINO_EVENT_ETH_START:
      ETH.setHostname("wt32-weight");
      ETH.config(localIP, gatewayIP, subnetMask);
      break;
    case ARDUINO_EVENT_ETH_GOT_IP:
      evGotIp = true;
      break;
    case ARDUINO_EVENT_ETH_DISCONNECTED:
    case ARDUINO_EVENT_ETH_STOP:
      evLinkDown = true;
      break;
    default: break;
  }
}

// =====================================================
//  Indicators
// =====================================================
void showPass() { outOff(FAIL_PIN); outOn(PASS_PIN); passOffAt = millis() + LED_MS; Serial.println("Status: PASS"); }
void showFail() { outOff(PASS_PIN); outOn(FAIL_PIN); failOffAt = millis() + LED_MS; Serial.println("Status: FAIL"); }
void beep()     { outOn(BUZZER_PIN); buzzerOffAt = millis() + BUZZER_MS; }

// =====================================================
//  Send the corrected weight to the server
//  returns 1 = pass, 0 = fail, -1 = communication error (reason in errOut)
// =====================================================
int sendToApi(float corrected, float raw, int classIdx, char* errOut, size_t errLen) {
  errOut[0] = '\0';
  if (!ethConnected) { strlcpy(errOut, "ETH DOWN", errLen); return -1; }

  char url[160];
  if (classIdx >= 0)
    snprintf(url, sizeof(url), "%s?weight=%.2f&raw=%.2f&nominal=%.3f", API_BASE, corrected, raw, cal[classIdx].nominal);
  else
    snprintf(url, sizeof(url), "%s?weight=%.2f&raw=%.2f", API_BASE, corrected, raw);
  Serial.printf("[>] GET %s\n", url);

  HTTPClient http;
  http.setTimeout(5000);
  http.begin(url);
  int code = http.GET();
  if (code != 200) {
    snprintf(errOut, errLen, "HTTP %d", code);
    http.end();
    return -1;
  }
  String body = http.getString();
  http.end();

  JsonDocument doc;
  if (deserializeJson(doc, body)) { strlcpy(errOut, "BAD JSON", errLen); return -1; }
  String result = doc["result"] | "";
  result.toLowerCase();
  return (result == "pass") ? 1 : 0;
}

// =====================================================
//  One line from the balance
// =====================================================
void handleLine(String line) {
  line.trim();
  if (line.length() == 0) return;

  char* endp;
  float raw = strtof(line.c_str(), &endp);
  if (endp == line.c_str() || *endp != '\0') {
    Serial.printf("[!] Ignored: '%s'\n", line.c_str());
    return;
  }
  lastRaw = raw;
  rawSeq++;

  char l0[17], l1[17];

  // ---- Calibration mode: only show the raw value, nothing is checked or sent ----
  if (calMode) {
    snprintf(l1, sizeof(l1), "Raw:%.3f g", raw);
    lcdRow(0, "CALIBRATION MODE");
    lcdRow(1, l1);
    return;
  }

  // ---- Measuring: find class, apply its factor ----
  int ci = findClass(raw);
  float factor = 1.0f;
  if (ci >= 0) {
    factor = cal[ci].factor;
  } else if (!ALLOW_UNCORRECTED) {
    Serial.printf("[!] No class for raw %.3f; rejected\n", raw);
    snprintf(l1, sizeof(l1), "Raw:%.2f", raw);
    lcdRow(0, calCount ? "NO CLASS" : "NOT CALIBRATED");
    lcdRow(1, l1);
    beep();
    showFail();
    return;
  }

  float corrected = raw * factor;
  Serial.printf("Raw %.3f x %.6f (class %.1f) = %.3f\n", raw, factor, ci >= 0 ? cal[ci].nominal : 0.0f, corrected);
  beep();

  char err[17];
  int r = sendToApi(corrected, raw, ci, err, sizeof(err));

  if (r == -1) {
    lcdRow(0, "COMM ERROR");
    lcdRow(1, err);
    showFail();
    return;
  }

  snprintf(l0, sizeof(l0), "Wt:%.2f %s", corrected, r ? "PASS" : "FAIL");
  if (ci >= 0) snprintf(l1, sizeof(l1), "C%.0f raw %.1f", cal[ci].nominal, raw);
  else         snprintf(l1, sizeof(l1), "No class %.1f", raw);
  lcdRow(0, l0);
  lcdRow(1, l1);
  if (r) showPass(); else showFail();
}

// =====================================================
void setup() {
  pinMode(PASS_PIN, OUTPUT);   outOff(PASS_PIN);
  pinMode(FAIL_PIN, OUTPUT);   outOff(FAIL_PIN);
  pinMode(BUZZER_PIN, OUTPUT); outOff(BUZZER_PIN);

  Serial.begin(115200);

  Wire.begin(LCD_SDA, LCD_SCL);
  lcd.init();
  lcd.backlight();
  lcdRow(0, "Weight Checker");
  lcdRow(1, "Starting...");

  loadCalibration();

  Serial2.setRxBufferSize(1024);
  Serial2.begin(BAUD, SERIAL_8N1, SCALE_RX, -1);   // receive only

  WiFi.onEvent(onEvent);
  // ESP32 Arduino core 3.x:
  ETH.begin(ETH_PHY_LAN8720, MY_PHY_ADDR, MY_PHY_MDC, MY_PHY_MDIO,
            MY_PHY_POWER, ETH_CLOCK_GPIO0_IN);
  // ESP32 Arduino core 2.x instead uses:
  // ETH.begin(MY_PHY_ADDR, MY_PHY_POWER, MY_PHY_MDC, MY_PHY_MDIO,
  //           ETH_PHY_LAN8720, ETH_CLOCK_GPIO0_IN);
}

void loop() {
  // Ethernet events are handled here, in the main task
  if (evGotIp) {
    evGotIp = false;
    ethConnected = true;
    Serial.print("[ETH] IP: ");
    Serial.println(ETH.localIP());
    startWebServer();
    if (!calMode) showReady();
  }
  if (evLinkDown) {
    evLinkDown = false;
    ethConnected = false;
    Serial.println("[ETH] Link down");
    lcdRow(0, "ETH DISCONNECTED");
    lcdRow(1, "Check cable");
  }

  if (webStarted) web.handleClient();

  // Calibration mode ends by itself if the server stops talking to us
  if (calMode && (uint32_t)(millis() - calLastActivity) > CAL_MODE_TIMEOUT_MS) {
    calMode = false;
    Serial.println("[CAL] Calibration mode timed out");
    showReady();
  }

  // Balance data, one line at a time
  while (Serial2.available()) {
    char c = Serial2.read();
    if (c == '\n') { handleLine(lineBuf); lineBuf = ""; }
    else if (c != '\r' && c != '\0') {
      if (lineBuf.length() < 64) lineBuf += c;
      else lineBuf = "";
    }
  }

  // Timed turn-off of buzzer and relays (replaces delay)
  uint32_t now = millis();
  if (buzzerOffAt && (int32_t)(now - buzzerOffAt) >= 0) { outOff(BUZZER_PIN); buzzerOffAt = 0; }
  if (passOffAt   && (int32_t)(now - passOffAt)   >= 0) { outOff(PASS_PIN);   passOffAt = 0; }
  if (failOffAt   && (int32_t)(now - failOffAt)   >= 0) { outOff(FAIL_PIN);   failOffAt = 0; }
}
