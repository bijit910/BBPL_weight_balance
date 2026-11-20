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
#define LCD_ADDR 0x27                 // try 0x3F if blank
LiquidCrystal_I2C lcd(LCD_ADDR, 16, 2);

// ---------- Ethernet (WT32-ETH01 fixed hardware settings) ----------
#define MY_PHY_ADDR   1
#define MY_PHY_POWER  16
#define MY_PHY_MDC    23
#define MY_PHY_MDIO   18

IPAddress localIP(169, 254, 120, 150);
IPAddress gatewayIP(169, 254, 120, 142);
IPAddress subnetMask(255, 255, 0, 0);
const char* API_BASE = "http://169.254.120.142:5000/send_weight";

// ---------- Calibration ----------
#define MAX_CLASSES        10
#define FACTOR_MIN         0.5f
#define FACTOR_MAX         1.5f
#define ALLOW_UNCORRECTED  1          // 1 = weight outside all classes is sent with factor 1.0 (LCD shows C--)
                                      // 0 = weight outside all classes is rejected
const char* CAL_API_KEY = "change-me-123";   // server must send this in X-API-Key

struct CalClass { float minW, maxW, factor; };
CalClass cal[MAX_CLASSES];
uint8_t  calCount = 0;

Preferences prefs;
WebServer   web(80);
bool        webStarted = false;

// ---------- Settings ----------
const uint32_t BAUD = 9600;
const uint32_t BUZZER_MS = 2000;
const uint32_t LED_MS    = 3000;

bool ethConnected = false;
uint32_t buzzerOffAt = 0, passOffAt = 0, failOffAt = 0;
String lineBuf;
float lastRaw = NAN;

inline void outOn(int p)  { digitalWrite(p, LOW);  }
inline void outOff(int p) { digitalWrite(p, HIGH); }

void lcdRow(uint8_t row, const char* text) {
  char buf[17];
  snprintf(buf, sizeof(buf), "%-16.16s", text);
  lcd.setCursor(0, row);
  lcd.print(buf);
}

// =====================================================
//  Calibration storage
// =====================================================
void loadCalibration() {
  prefs.begin("cal", true);                       // read-only
  uint8_t n = prefs.getUChar("count", 0);
  if (n > 0 && n <= MAX_CLASSES &&
      prefs.getBytesLength("cls") == n * sizeof(CalClass)) {
    prefs.getBytes("cls", cal, n * sizeof(CalClass));
    calCount = n;
  } else {
    calCount = 0;
  }
  prefs.end();
  Serial.printf("[CAL] Loaded %u classes\n", calCount);
}

void saveCalibration() {
  prefs.begin("cal", false);                      // read-write
  prefs.putBytes("cls", cal, calCount * sizeof(CalClass));
  prefs.putUChar("count", calCount);
  prefs.end();
}

// Returns class index (0-based) or -1 if none matches
int findClass(float raw) {
  for (uint8_t i = 0; i < calCount; i++) {
    bool last = (i == calCount - 1);
    if (raw >= cal[i].minW && (raw < cal[i].maxW || (last && raw <= cal[i].maxW)))
      return i;
  }
  return -1;
}

// =====================================================
//  Calibration API handlers
// =====================================================
void sendJson(int code, const String& body) {
  web.send(code, "application/json", body);
}

bool authorized() {
  return web.header("X-API-Key") == CAL_API_KEY;
}

void handleCalPost() {
  if (!authorized()) { sendJson(401, "{\"status\":\"error\",\"msg\":\"unauthorized\"}"); return; }

  JsonDocument doc;
  if (deserializeJson(doc, web.arg("plain"))) {
    sendJson(400, "{\"status\":\"error\",\"msg\":\"bad json\"}"); return;
  }
  JsonArray arr = doc["classes"].as<JsonArray>();
  if (arr.isNull() || arr.size() == 0 || arr.size() > MAX_CLASSES) {
    sendJson(400, "{\"status\":\"error\",\"msg\":\"classes must have 1-10 entries\"}"); return;
  }

  CalClass tmp[MAX_CLASSES];
  uint8_t n = 0;
  for (JsonObject c : arr) {
    if (!c["min"].is<float>() || !c["max"].is<float>() || !c["factor"].is<float>()) {
      sendJson(400, "{\"status\":\"error\",\"msg\":\"each class needs numeric min, max, factor\"}"); return;
    }
    tmp[n].minW   = c["min"].as<float>();
    tmp[n].maxW   = c["max"].as<float>();
    tmp[n].factor = c["factor"].as<float>();

    if (!(tmp[n].minW < tmp[n].maxW) ||
        !(tmp[n].factor >= FACTOR_MIN && tmp[n].factor <= FACTOR_MAX) ||
        (n > 0 && tmp[n].minW < tmp[n - 1].maxW)) {
      sendJson(400, "{\"status\":\"error\",\"msg\":\"invalid range/order or factor out of 0.5-1.5\"}"); return;
    }
    n++;
  }

  // All valid: commit
  memcpy(cal, tmp, n * sizeof(CalClass));
  calCount = n;
  saveCalibration();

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
    o["min"] = cal[i].minW;
    o["max"] = cal[i].maxW;
    o["factor"] = cal[i].factor;
  }
  String out;
  serializeJson(doc, out);
  sendJson(200, out);
}

void handleRawGet() {
  char resp[48];
  if (isnan(lastRaw)) snprintf(resp, sizeof(resp), "{\"raw\":null}");
  else                snprintf(resp, sizeof(resp), "{\"raw\":%.3f}", lastRaw);
  sendJson(200, resp);
}

void startWebServer() {
  if (webStarted) return;
  const char* hdrs[] = {"X-API-Key"};
  web.collectHeaders(hdrs, 1);
  web.on("/calibration", HTTP_POST, handleCalPost);
  web.on("/calibration", HTTP_GET,  handleCalGet);
  web.on("/raw",         HTTP_GET,  handleRawGet);
  web.begin();
  webStarted = true;
  Serial.println("[WEB] Calibration API started on port 80");
}

// =====================================================
//  Ethernet events
// =====================================================
void onEvent(arduino_event_id_t event) {
  switch (event) {
    case ARDUINO_EVENT_ETH_START:
      ETH.setHostname("wt32-weight");
      ETH.config(localIP, gatewayIP, subnetMask);
      break;
    case ARDUINO_EVENT_ETH_CONNECTED:
      Serial.println("[ETH] Link up");
      break;
    case ARDUINO_EVENT_ETH_GOT_IP:
      Serial.print("[ETH] IP: ");
      Serial.println(ETH.localIP());
      ethConnected = true;
      startWebServer();
      lcdRow(0, "Ready");
      lcdRow(1, calCount ? "Calibrated" : "NOT CALIBRATED");
      break;
    case ARDUINO_EVENT_ETH_DISCONNECTED:
    case ARDUINO_EVENT_ETH_STOP:
      Serial.println("[ETH] Link down");
      ethConnected = false;
      lcdRow(0, "ETH DISCONNECTED");
      lcdRow(1, "Check cable");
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
//  Server communication: 1 = pass, 0 = fail, -1 = comm error
// =====================================================
int sendToApi(float weight, char* errOut, size_t errLen) {
  errOut[0] = '\0';
  if (!ethConnected) { strlcpy(errOut, "ETH DOWN", errLen); return -1; }

  char url[128];
  snprintf(url, sizeof(url), "%s?weight=%.2f", API_BASE, weight);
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
//  One scale reading
// =====================================================
void handleLine(String line) {
  line.trim();
  if (line.length() == 0) return;
  Serial.printf("Received: '%s'\n", line.c_str());

  char* endp;
  float raw = strtof(line.c_str(), &endp);
  if (endp == line.c_str() || *endp != '\0') {
    Serial.println("[!] Invalid float data; ignoring.");
    return;
  }
  lastRaw = raw;

  // ---- Apply correction ----
  int ci = findClass(raw);
  float factor = 1.0f;
  char l0[17], l1[17];

  if (ci >= 0) {
    factor = cal[ci].factor;
  } else if (!ALLOW_UNCORRECTED) {
    Serial.println("[!] No calibration class for this weight; rejected");
    lcdRow(0, calCount ? "NO CLASS" : "NOT CALIBRATED");
    snprintf(l1, sizeof(l1), "Raw:%.2f", raw);
    lcdRow(1, l1);
    beep();
    showFail();
    return;
  }

  float corrected = raw * factor;
  Serial.printf("Raw %.3f x %.5f (class %d) = %.3f\n", raw, factor, ci >= 0 ? ci + 1 : 0, corrected);
  beep();

  // ---- Send corrected value to server ----
  char err[17];
  int r = sendToApi(corrected, err, sizeof(err));

  // ---- Show on LCD ----
  if (r == -1) {
    lcdRow(0, "COMM ERROR");
    lcdRow(1, err);
    showFail();
  } else {
    snprintf(l0, sizeof(l0), "Wt:%.2f %s", corrected, r ? "PASS" : "FAIL");
    if (ci >= 0) snprintf(l1, sizeof(l1), "Raw:%.2f C%d", raw, ci + 1);
    else         snprintf(l1, sizeof(l1), "Raw:%.2f C--", raw);
    lcdRow(0, l0);
    lcdRow(1, l1);
    if (r) showPass(); else showFail();
  }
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
  Serial2.begin(BAUD, SERIAL_8N1, SCALE_RX, -1);

  WiFi.onEvent(onEvent);
  // ESP32 Arduino core 3.x:
  ETH.begin(ETH_PHY_LAN8720, MY_PHY_ADDR, MY_PHY_MDC, MY_PHY_MDIO,
            MY_PHY_POWER, ETH_CLOCK_GPIO0_IN);
  // ESP32 Arduino core 2.x instead uses:
  // ETH.begin(MY_PHY_ADDR, MY_PHY_POWER, MY_PHY_MDC, MY_PHY_MDIO,
  //           ETH_PHY_LAN8720, ETH_CLOCK_GPIO0_IN);
}

void loop() {
  if (webStarted) web.handleClient();

  while (Serial2.available()) {
    char c = Serial2.read();
    if (c == '\n') { handleLine(lineBuf); lineBuf = ""; }
    else if (c != '\r' && c != '\0') {
      if (lineBuf.length() < 64) lineBuf += c;
      else lineBuf = "";
    }
  }

  uint32_t now = millis();
  if (buzzerOffAt && (int32_t)(now - buzzerOffAt) >= 0) { outOff(BUZZER_PIN); buzzerOffAt = 0; }
  if (passOffAt   && (int32_t)(now - passOffAt)   >= 0) { outOff(PASS_PIN);   passOffAt = 0; }
  if (failOffAt   && (int32_t)(now - failOffAt)   >= 0) { outOff(FAIL_PIN);   failOffAt = 0; }
}