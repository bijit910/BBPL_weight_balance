/*
 * ESP8266 Flowmeter Simulator v2  (single file)
 * ---------------------------------------------------------------------------
 *  - Sends a 17-byte UDP packet (<BffII) to the WT32-ETH01 every interval_ms
 *  - Queues the same sample and POSTs it as JSON to the Flask endpoint
 *  - Every setting can be changed remotely, ALL IN ONE API (/nodemcu/config),
 *    over HTTP (port 80) and over UDP (port 4212). Settings persist in flash.
 *
 * Build : Board NodeMCU 1.0 (ESP-12E), ESP8266 core 2.7.x / 3.x
 *         Flash Size WITH a filesystem, e.g. "4MB (FS:1MB OTA:~1019KB)"
 *         Library: ArduinoJson 6.21.x (Library Manager)
 * Reset : hold the FLASH button (GPIO0) for 5 s while running -> defaults
 *
 * ---------------------------- HTTP API  (http://<ip>/nodemcu) ---------------
 *  GET  /nodemcu                 status + runtime + all settings
 *  GET  /nodemcu/discover        identity only (mac, ip, slave_id)
 *  GET  /nodemcu/config          all settings
 *  POST /nodemcu/config          change settings - send only the ones you want:
 *         slave_id, num_meters, interval_ms, udp_ip, udp_port, http_enable,
 *         http_url, wifi_ssid, wifi_pass, threshold, hold_ms,
 *         volume_totalizer, ntp_server, api_key      (+ "reboot":true optional)
 *
 *  POST /nodemcu/provision       bulk table (see UDP provision below)
 *  POST /nodemcu/reboot
 *  POST /nodemcu/factory-reset
 *  POST bodies are JSON (Content-Type: application/json). If an api_key is
 *  set, send header "X-API-Key: <key>" (or ?key=<key>).
 *
 * ---------------------------- UDP API  (port 4212) --------------------------
 *  JSON datagram to the board IP, or to the broadcast address (192.168.0.255)
 *  to reach every board. Reply goes back to the sender.
 *   {"cmd":"discover"}                       {"cmd":"info"}
 *   {"cmd":"get_config"}                     {"cmd":"set_config","config":{...}}
 *   {"cmd":"provision","key":"..","common":{...},
 *          "devices":{"AABBCCDDEEFF":{"slave_id":1}}}   <- bulk, matched by MAC
 *   {"cmd":"reboot"}  {"cmd":"factory_reset"}
 *  Add "key":"<api_key>" to every command except discover when a key is set.
 */

#include <ESP8266WiFi.h>
#include <ESP8266WebServer.h>
#include <ESP8266HTTPClient.h>
#include <WiFiClient.h>
#include <WiFiUdp.h>
#include <LittleFS.h>
#include <ArduinoJson.h>
#include <time.h>

#define FW_VERSION       "2.0.0"
#define MAX_METERS       8          // max simulated meters per board
#define CTRL_UDP_PORT    4212       // UDP control port (fixed so broadcast finds everyone)
#define DATA_LOCAL_PORT  4211       // local source port of the flow-data socket
#define HTTP_API_PORT    80
#define HTTP_QUEUE_SIZE  128
#define CONFIG_PATH      "/config.json"

// What changed after a config update - the main loop reacts to these.
enum ChangeFlag : uint8_t {
  CH_WIFI   = 1 << 0,
  CH_UDP    = 1 << 1,
  CH_HTTP   = 1 << 2,
  CH_METERS = 1 << 3,     // slave_id, num_meters, interval, threshold, hold, totalizer
  CH_NTP    = 1 << 4,
  CH_AUTH   = 1 << 5
};

struct DeviceConfig {
  uint8_t  slaveId;            // first simulated meter id (1..255)
  uint8_t  numMeters;          // 1..MAX_METERS
  char     wifiSsid[33];
  char     wifiPass[65];       // "" = open network
  char     udpIp[16];
  uint16_t udpPort;
  uint32_t intervalMs;         // 200..3600000
  bool     httpEnable;
  char     httpUrl[97];        // must start with http://
  float    threshold;          // m3/h
  uint32_t holdMs;             // minimum time on one side of the threshold
  bool     volumeTotalizer;
  char     ntpServer[41];
  char     apiKey[25];         // "" = API open
};

struct __attribute__((packed)) FlowPacket {
  uint8_t  slave_id;
  float    flow_rate;
  float    volume;
  uint32_t utc;
  uint32_t seq;
};
static_assert(sizeof(FlowPacket) == 17, "UDP packet must be 17 bytes");

struct HttpSample {
  uint8_t  id;
  float    flow;
  float    volume;
  uint32_t seq;
  uint32_t utc;
};

// ===========================================================================
//  CONFIG  - validated, persistent settings
// ===========================================================================
namespace Config {

DeviceConfig cfg;

void setDefaults(DeviceConfig& c) {
  memset(&c, 0, sizeof(c));
  c.slaveId    = 5;
  c.numMeters  = 1;
  strlcpy(c.wifiSsid, "Confrence Room 1", sizeof(c.wifiSsid));
  strlcpy(c.wifiPass, "admin@4321",       sizeof(c.wifiPass));
  strlcpy(c.udpIp,    "192.168.0.172",    sizeof(c.udpIp));
  c.udpPort    = 4210;
  c.intervalMs = 5000;
  c.httpEnable = true;
  strlcpy(c.httpUrl,  "http://192.168.0.242:5000/api/flow", sizeof(c.httpUrl));
  c.threshold       = 25.0f;
  c.holdMs          = 10000;
  c.volumeTotalizer = false;
  strlcpy(c.ntpServer, "pool.ntp.org", sizeof(c.ntpServer));
  c.apiKey[0] = 0;
}

// Readers leave 'out' untouched when the key is absent.
static bool readInt(JsonObjectConst in, const char* key, long lo, long hi, long& out, String& err) {
  JsonVariantConst v = in[key];
  if (v.isNull()) return true;
  if (!v.is<long>()) { err = String(key) + " must be an integer"; return false; }
  long n = v.as<long>();
  if (n < lo || n > hi) { err = String(key) + " must be " + String(lo) + ".." + String(hi); return false; }
  out = n;
  return true;
}

static bool readFloat(JsonObjectConst in, const char* key, float lo, float hi, float& out, String& err) {
  JsonVariantConst v = in[key];
  if (v.isNull()) return true;
  if (!v.is<float>()) { err = String(key) + " must be a number"; return false; }
  float f = v.as<float>();
  if (f < lo || f > hi) { err = String(key) + " must be " + String(lo, 1) + ".." + String(hi, 1); return false; }
  out = f;
  return true;
}

static bool readBool(JsonObjectConst in, const char* key, bool& out, String& err) {
  JsonVariantConst v = in[key];
  if (v.isNull()) return true;
  if (!v.is<bool>()) { err = String(key) + " must be true or false"; return false; }
  out = v.as<bool>();
  return true;
}

static bool readStr(JsonObjectConst in, const char* key, size_t minLen, size_t maxLen,
                    char* dst, size_t dstSize, String& err) {
  JsonVariantConst v = in[key];
  if (v.isNull()) return true;
  if (!v.is<const char*>()) { err = String(key) + " must be a string"; return false; }
  const char* s = v.as<const char*>();
  size_t n = strlen(s);
  if (n < minLen || n > maxLen) {
    err = String(key) + " length must be " + String((unsigned)minLen) + ".." + String((unsigned)maxLen);
    return false;
  }
  strlcpy(dst, s, dstSize);
  return true;
}

// Parse 'in' on top of 'c' (absent keys keep their value) and validate.
static bool parseInto(DeviceConfig& c, JsonObjectConst in, String& err) {
  long n;
  n = c.slaveId;    if (!readInt(in, "slave_id",    1, 255,        n, err)) return false; c.slaveId    = (uint8_t)n;
  n = c.numMeters;  if (!readInt(in, "num_meters",  1, MAX_METERS, n, err)) return false; c.numMeters  = (uint8_t)n;
  n = c.intervalMs; if (!readInt(in, "interval_ms", 200, 3600000L, n, err)) return false; c.intervalMs = (uint32_t)n;
  n = c.udpPort;    if (!readInt(in, "udp_port",    1, 65535,      n, err)) return false; c.udpPort    = (uint16_t)n;
  n = c.holdMs;     if (!readInt(in, "hold_ms",     0, 3600000L,   n, err)) return false; c.holdMs     = (uint32_t)n;

  if (!readStr(in, "wifi_ssid",  1, 32, c.wifiSsid,  sizeof(c.wifiSsid),  err)) return false;
  if (!readStr(in, "wifi_pass",  0, 64, c.wifiPass,  sizeof(c.wifiPass),  err)) return false;
  if (!readStr(in, "udp_ip",     7, 15, c.udpIp,     sizeof(c.udpIp),     err)) return false;
  if (!readStr(in, "http_url",   0, 96, c.httpUrl,   sizeof(c.httpUrl),   err)) return false;
  if (!readStr(in, "ntp_server", 1, 40, c.ntpServer, sizeof(c.ntpServer), err)) return false;
  if (!readStr(in, "api_key",    0, 24, c.apiKey,    sizeof(c.apiKey),    err)) return false;

  if (!readBool(in, "http_enable",      c.httpEnable,      err)) return false;
  if (!readBool(in, "volume_totalizer", c.volumeTotalizer, err)) return false;
  if (!readFloat(in, "threshold", 0.5f, 49.5f, c.threshold, err)) return false;

  if ((int)c.slaveId + (int)c.numMeters - 1 > 255) { err = "slave_id + num_meters - 1 must be <= 255"; return false; }
  if (c.wifiPass[0] && strlen(c.wifiPass) < 8)      { err = "wifi_pass must be empty (open network) or 8..64 chars"; return false; }
  IPAddress ip;
  if (!ip.fromString(c.udpIp))                      { err = "udp_ip is not a valid IPv4 address"; return false; }
  if (c.httpUrl[0] && strncmp(c.httpUrl, "http://", 7) != 0) { err = "http_url must start with http://"; return false; }
  if (c.httpEnable && !c.httpUrl[0])                { err = "http_enable needs a http_url"; return false; }
  return true;
}

// secrets=false hides wifi_pass / api_key (only reports whether they are set).
void toJson(const DeviceConfig& c, JsonObject out, bool secrets) {
  out["slave_id"]         = c.slaveId;
  out["num_meters"]       = c.numMeters;
  out["interval_ms"]      = c.intervalMs;
  out["wifi_ssid"]        = String(c.wifiSsid);
  out["udp_ip"]           = String(c.udpIp);
  out["udp_port"]         = c.udpPort;
  out["http_enable"]      = c.httpEnable;
  out["http_url"]         = String(c.httpUrl);
  out["threshold"]        = c.threshold;
  out["hold_ms"]          = c.holdMs;
  out["volume_totalizer"] = c.volumeTotalizer;
  out["ntp_server"]       = String(c.ntpServer);
  if (secrets) {
    out["wifi_pass"] = String(c.wifiPass);
    out["api_key"]   = String(c.apiKey);
  } else {
    out["wifi_pass_set"] = (c.wifiPass[0] != 0);
    out["api_key_set"]   = (c.apiKey[0] != 0);
  }
}

// Apply a (partial) JSON object atomically. Returns ChangeFlag bitmask;
// on error returns 0 and err is non-empty (cfg untouched).
uint8_t applyJson(JsonObjectConst in, String& err) {
  err = "";
  DeviceConfig n = cfg;
  if (!parseInto(n, in, err)) return 0;

  uint8_t ch = 0;
  if (strcmp(n.wifiSsid, cfg.wifiSsid) || strcmp(n.wifiPass, cfg.wifiPass))      ch |= CH_WIFI;
  if (strcmp(n.udpIp, cfg.udpIp) || n.udpPort != cfg.udpPort)                    ch |= CH_UDP;
  if (n.httpEnable != cfg.httpEnable || strcmp(n.httpUrl, cfg.httpUrl))          ch |= CH_HTTP;
  if (n.slaveId != cfg.slaveId || n.numMeters != cfg.numMeters ||
      n.intervalMs != cfg.intervalMs || n.threshold != cfg.threshold ||
      n.holdMs != cfg.holdMs || n.volumeTotalizer != cfg.volumeTotalizer)        ch |= CH_METERS;
  if (strcmp(n.ntpServer, cfg.ntpServer))                                        ch |= CH_NTP;
  if (strcmp(n.apiKey, cfg.apiKey))                                              ch |= CH_AUTH;

  cfg = n;
  return ch;
}

bool save() {
  DynamicJsonDocument doc(1024);
  JsonObject o = doc.to<JsonObject>();
  toJson(cfg, o, true);
  File f = LittleFS.open(CONFIG_PATH, "w");
  if (!f) return false;
  size_t n = serializeJson(doc, f);
  f.close();
  return n > 0;
}

bool begin() {
  setDefaults(cfg);
  if (!LittleFS.begin()) {
    Serial.println("LittleFS mount failed (choose a Flash Size with FS) - using defaults");
    return false;
  }
  File f = LittleFS.open(CONFIG_PATH, "r");
  if (!f) { Serial.println("No saved config - using defaults"); return false; }

  DynamicJsonDocument doc(1024);
  DeserializationError e = deserializeJson(doc, f);
  f.close();
  if (e) { Serial.printf("Saved config unreadable (%s) - using defaults\n", e.c_str()); return false; }

  DeviceConfig n = cfg;
  String err;
  if (!parseInto(n, doc.as<JsonObjectConst>(), err)) {
    Serial.printf("Saved config invalid (%s) - using defaults\n", err.c_str());
    return false;
  }
  cfg = n;
  Serial.println("Config loaded from flash");
  return true;
}

void factoryReset() {
  LittleFS.begin();
  LittleFS.remove(CONFIG_PATH);
}

}  // namespace Config

// ===========================================================================
//  NETMGR - Wi-Fi, hostname, NTP, rollback of bad Wi-Fi changes
// ===========================================================================
namespace NetMgr {

static const uint32_t WIFI_TRIAL_MS = 30000;   // new credentials get this long to connect

static bool     synced       = false;
static char     goodSsid[33] = "";             // last credentials that really connected
static char     goodPass[65] = "";
static bool     trial        = false;
static uint32_t trialStartMs = 0;

String hostname() { return String("nodemcu-") + String((unsigned)Config::cfg.slaveId); }

String macStr() {                              // "AABBCCDDEEFF" - the unique device key
  String m = WiFi.macAddress();
  m.replace(":", "");
  m.toUpperCase();
  return m;
}

bool connected()  { return WiFi.status() == WL_CONNECTED; }
bool timeSynced() { return synced; }

uint32_t currentUtc() {
  time_t t = time(nullptr);
  if (t < 1600000000) return 0;                // clock not valid yet
  return (uint32_t)t;
}

static void startWifi() {
  const DeviceConfig& c = Config::cfg;
  WiFi.hostname(hostname());
  WiFi.begin(c.wifiSsid, c.wifiPass[0] ? c.wifiPass : nullptr);
}

void syncTime() {
  synced = false;
  configTime(0, 0, Config::cfg.ntpServer, "time.google.com");
}

void begin() {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  startWifi();

  Serial.printf("Connecting to \"%s\"", Config::cfg.wifiSsid);
  uint32_t t0 = millis();
  while (!connected() && (millis() - t0) < 30000) {
    delay(250);
    Serial.print('.');
  }
  Serial.println();
  if (connected()) {
    Serial.print("Connected, IP ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("Not connected yet - will keep retrying in the background");
  }
  syncTime();
}

void reconnect() {
  Serial.printf("Re-joining Wi-Fi \"%s\"\n", Config::cfg.wifiSsid);
  trial        = true;
  trialStartMs = millis();
  WiFi.disconnect();
  startWifi();
}

void loop() {
  static uint32_t lastCheck = 0;
  uint32_t now = millis();
  if (now - lastCheck >= 500) {                // keeps String allocations rare
    lastCheck = now;
    const DeviceConfig& c = Config::cfg;
    bool differsFromGood = strcmp(goodSsid, c.wifiSsid) || strcmp(goodPass, c.wifiPass);

    if (connected()) {
      if ((differsFromGood || trial) && WiFi.SSID().equals(c.wifiSsid)) {
        strlcpy(goodSsid, c.wifiSsid, sizeof(goodSsid));      // these credentials work
        strlcpy(goodPass, c.wifiPass, sizeof(goodPass));
        trial = false;
      }
    } else if (trial && (now - trialStartMs) > WIFI_TRIAL_MS) {
      trial = false;
      if (goodSsid[0] && differsFromGood) {
        Serial.println("New Wi-Fi settings failed - rolling back to last working ones");
        strlcpy(Config::cfg.wifiSsid, goodSsid, sizeof(Config::cfg.wifiSsid));
        strlcpy(Config::cfg.wifiPass, goodPass, sizeof(Config::cfg.wifiPass));
        Config::save();
        WiFi.disconnect();
        startWifi();
      }
    }
  }

  if (!synced && time(nullptr) >= 1600000000) {
    synced = true;
    Serial.println("NTP time synced - packets now carry real UTC");
  }
}

}  // namespace NetMgr

// ===========================================================================
//  HTTPFWD - queued JSON POST to the Flask endpoint
// ===========================================================================
namespace HttpFwd {

static const uint16_t HTTP_TIMEOUT_MS       = 1500;   // blocks the loop at most this long
static const uint32_t HTTP_RETRY_BACKOFF_MS = 5000;   // pause after a failed connect

static HttpSample q[HTTP_QUEUE_SIZE];
static uint16_t   qHead = 0, qTail = 0, qCount = 0;
static uint32_t   retryAtMs = 0;

uint16_t queued() { return qCount; }

void announce() {
  if (Config::cfg.httpEnable) Serial.printf("HTTP -> POST %s (timeout %u ms)\n", Config::cfg.httpUrl, (unsigned)HTTP_TIMEOUT_MS);
  else                        Serial.println("HTTP forwarding disabled");
}

void onConfigChanged() {
  retryAtMs = 0;                                      // try the new URL straight away
  if (!Config::cfg.httpEnable) { qHead = qTail = qCount = 0; }
  announce();
}

bool push(const HttpSample& s) {
  if (qCount >= HTTP_QUEUE_SIZE) return false;
  q[qTail] = s;
  qTail = (qTail + 1) % HTTP_QUEUE_SIZE;
  qCount++;
  return true;
}

static void pop() {
  if (qCount == 0) return;
  qHead = (qHead + 1) % HTTP_QUEUE_SIZE;
  qCount--;
}

// Sends at most one queued sample per call so UDP timing is not starved.
void service() {
  if (!Config::cfg.httpEnable || qCount == 0) return;
  if (!NetMgr::connected()) return;

  uint32_t now = millis();
  if ((int32_t)(now - retryAtMs) < 0) return;         // backing off

  const HttpSample& s = q[qHead];

  char body[160];
  snprintf(body, sizeof(body),
           "{\"slave_id\":%u,\"flow_rate\":%.4f,\"volume\":%.4f,"
           "\"utc\":%lu,\"seq\":%lu,\"timestamp\":%lu}",
           (unsigned)s.id, (double)s.flow, (double)s.volume,
           (unsigned long)s.utc, (unsigned long)s.seq, (unsigned long)s.utc);

  WiFiClient client;
  HTTPClient http;
  http.setTimeout(HTTP_TIMEOUT_MS);
  http.setUserAgent("FlowSim/2.0");

  if (!http.begin(client, Config::cfg.httpUrl)) {
    Serial.println("HTTP begin() failed");
    retryAtMs = millis() + HTTP_RETRY_BACKOFF_MS;
    return;
  }
  http.addHeader("Content-Type", "application/json");
  http.addHeader("Accept", "application/json");

  int code = http.POST((uint8_t*)body, strlen(body));
  String err = (code <= 0) ? HTTPClient::errorToString(code) : String();
  http.end();

  if (code > 0) {
    Serial.printf("HTTP FM%u seq=%lu -> %d\n", (unsigned)s.id, (unsigned long)s.seq, code);
    pop();                                            // server answered: sample is done
  } else {
    Serial.printf("HTTP unreachable (%s); %u sample(s) queued\n", err.c_str(), (unsigned)qCount);
    retryAtMs = millis() + HTTP_RETRY_BACKOFF_MS;     // keep the sample, retry later
  }
}

}  // namespace HttpFwd

// ===========================================================================
//  FLOWSIM - flow generator + UDP data packets
// ===========================================================================
namespace FlowSim {

static const uint8_t CHANGE_PROBABILITY_PCT = 35;

struct Meter {
  uint8_t  id;
  bool     isHigh;
  uint32_t stateStartedMs;
  uint32_t nextSendMs;
  uint32_t seq;
  float    volume;       // only used when volume_totalizer = true
};

static Meter     meters[MAX_METERS];
static uint8_t   count = 0;
static WiFiUDP   udp;
static IPAddress serverIp;

static float randomFloat(float lo, float hi) {
  return lo + (hi - lo) * ((float)random(0, 1000001) / 1000000.0f);
}

// Next flow value; enforces the minimum dwell time per side of the threshold.
static float nextFlow(Meter& m, uint32_t now, bool& changed) {
  const DeviceConfig& c = Config::cfg;
  changed = false;
  if ((now - m.stateStartedMs) >= c.holdMs && random(0, 100) < (long)CHANGE_PROBABILITY_PCT) {
    m.isHigh = !m.isHigh;
    m.stateStartedMs = now;
    changed = true;
  }
  if (m.isHigh) return randomFloat(c.threshold + 0.1f, 50.0f);
  return randomFloat(0.0f, c.threshold - 0.1f);
}

static void sendSample(Meter& m, uint32_t now) {
  const DeviceConfig& c = Config::cfg;
  bool changed;
  float flow = nextFlow(m, now, changed);
  if (changed) {
    Serial.printf("FM%u threshold state changed to %s\n", (unsigned)m.id,
                  m.isHigh ? "HIGH (> threshold)" : "NORMAL (< threshold)");
  }

  float volume;
  if (c.volumeTotalizer) {
    m.volume += flow * ((float)c.intervalMs / 1000.0f) / 3600.0f;
    volume = m.volume;
  } else {
    volume = randomFloat(0.0f, 399.9f);
  }

  if (!NetMgr::connected()) {
    Serial.println("Wi-Fi down - sample skipped");
    return;
  }

  FlowPacket pkt;
  pkt.slave_id  = m.id;
  pkt.flow_rate = flow;
  pkt.volume    = volume;
  pkt.utc       = NetMgr::currentUtc();
  pkt.seq       = ++m.seq;

  udp.beginPacket(serverIp, c.udpPort);
  udp.write((const uint8_t*)&pkt, sizeof(pkt));
  bool ok = udp.endPacket();

  Serial.printf("UDP  FM%u seq=%lu flow=%6.2f m3/h  vol=%7.2f m3  utc=%lu%s\n",
                (unsigned)m.id, (unsigned long)pkt.seq, (double)flow, (double)volume,
                (unsigned long)pkt.utc, ok ? "" : "  [send failed]");

  if (c.httpEnable) {
    HttpSample hs = { m.id, flow, volume, pkt.seq, pkt.utc };
    if (!HttpFwd::push(hs)) Serial.println("HTTP queue full; UDP sample was still sent");
  }
}

// Re-read Config::cfg (ids, interval, UDP target, threshold ...). Safe to call any time.
void reconfigure() {
  const DeviceConfig& c = Config::cfg;
  if (!serverIp.fromString(c.udpIp)) Serial.println("ERROR: udp_ip is not a valid IPv4 address");

  uint32_t now = millis();
  uint8_t  old = count;
  count = c.numMeters > MAX_METERS ? MAX_METERS : c.numMeters;
  for (uint8_t i = 0; i < count; i++) {
    if (i >= old) {                                       // new meter slot
      meters[i].isHigh         = false;
      meters[i].stateStartedMs = now;
      meters[i].seq            = 0;
      meters[i].volume         = 0.0f;
    }
    meters[i].id         = (uint8_t)(c.slaveId + i);
    meters[i].nextSendMs = now + (uint32_t)i * c.intervalMs / count;   // staggered start
  }
  Serial.printf("UDP  -> %s:%u, %u meter(s) from #%u, every %lu ms\n",
                c.udpIp, (unsigned)c.udpPort, (unsigned)count,
                (unsigned)c.slaveId, (unsigned long)c.intervalMs);
}

void begin() {
  randomSeed((uint32_t)Config::cfg.slaveId * 7919UL);     // same seed rule as the Python script
  udp.begin(DATA_LOCAL_PORT);
  count = 0;
  reconfigure();
}

void loop() {
  uint32_t now = millis();
  const uint32_t interval = Config::cfg.intervalMs;
  for (uint8_t i = 0; i < count; i++) {
    Meter& m = meters[i];
    if ((int32_t)(now - m.nextSendMs) >= 0) {
      m.nextSendMs += interval;                            // fixed schedule, no drift
      if ((int32_t)(now - m.nextSendMs) > 0) {             // fell far behind: resync
        m.nextSendMs = now + interval;
      }
      sendSample(m, now);
    }
  }
}

}  // namespace FlowSim

// ===========================================================================
//  CONTROLAPI - one command engine, served over HTTP and UDP
// ===========================================================================
namespace ControlApi {

static ESP8266WebServer server(HTTP_API_PORT);
static WiFiUDP          ctrlUdp;
static uint8_t          pendingChanges = 0;
static bool             rebootArmed    = false;
static uint32_t         rebootAtMs     = 0;
static const char*      HDRS[]         = { "X-API-Key" };

static void armReboot() { rebootArmed = true; rebootAtMs = millis() + 700; }

uint8_t takeChanges() {
  uint8_t p = pendingChanges;
  pendingChanges = 0;
  return p;
}

static void fillIdentity(JsonObject o) {
  o["mac"]        = NetMgr::macStr();
  o["ip"]         = WiFi.localIP().toString();
  o["hostname"]   = NetMgr::hostname();
  o["slave_id"]   = Config::cfg.slaveId;
  o["num_meters"] = Config::cfg.numMeters;
  o["fw"]         = FW_VERSION;
}

static void fillRuntime(JsonObject o) {
  o["rssi"]        = WiFi.RSSI();
  o["uptime_s"]    = millis() / 1000;
  o["time_synced"] = NetMgr::timeSynced();
  o["utc"]         = NetMgr::currentUtc();
  o["http_queue"]  = HttpFwd::queued();
  o["free_heap"]   = ESP.getFreeHeap();
}

static bool authorized(JsonObjectConst req, const char* supplied) {
  const char* need = Config::cfg.apiKey;
  if (!need[0]) return true;                                   // no key set: open
  const char* got = (supplied && supplied[0]) ? supplied : (req["key"] | "");
  return strcmp(got, need) == 0;
}

static void addChanged(JsonObject resp, uint8_t ch) {
  JsonArray a = resp.createNestedArray("changed");
  if (ch & CH_WIFI)   a.add("wifi");
  if (ch & CH_UDP)    a.add("udp");
  if (ch & CH_HTTP)   a.add("http");
  if (ch & CH_METERS) a.add("meters");
  if (ch & CH_NTP)    a.add("ntp");
  if (ch & CH_AUTH)   a.add("api_key");
}

// Apply a config object, persist it, queue the follow-up actions.
static int doSet(JsonObjectConst cfgObj, JsonObjectConst req, JsonObject resp) {
  String err;
  uint8_t ch = Config::applyJson(cfgObj, err);
  if (err.length()) { resp["ok"] = false; resp["error"] = err; return 400; }
  if (ch) {
    if (!Config::save()) { resp["ok"] = false; resp["error"] = "applied but could not save to flash"; return 500; }
    pendingChanges |= ch;
  }
  if (req["reboot"] | false) { armReboot(); resp["rebooting"] = true; }
  resp["ok"] = true;
  addChanged(resp, ch);
  fillIdentity(resp);                                          // reports the NEW slave_id
  return 200;
}

static int execute(const char* cmd, JsonObjectConst req, const char* suppliedKey, JsonObject resp) {
  resp["cmd"] = String(cmd);
  resp["mac"] = NetMgr::macStr();

  if (!strcmp(cmd, "discover")) {                              // identity only - no key needed
    resp["ok"] = true;
    fillIdentity(resp);
    return 200;
  }

  if (!authorized(req, suppliedKey)) {
    resp["ok"] = false; resp["error"] = "unauthorized";
    return 401;
  }

  if (!strcmp(cmd, "info")) {
    resp["ok"] = true;
    fillIdentity(resp);
    fillRuntime(resp);
    Config::toJson(Config::cfg, resp.createNestedObject("config"), false);
    return 200;
  }

  if (!strcmp(cmd, "get_config")) {
    resp["ok"] = true;
    fillIdentity(resp);
    Config::toJson(Config::cfg, resp.createNestedObject("config"), false);
    return 200;
  }

  if (!strcmp(cmd, "set_config")) {
    // UDP form: {"cmd":"set_config","config":{...}}   HTTP form: body IS the config object
    JsonObjectConst nested = req["config"].as<JsonObjectConst>();
    return doSet(nested.isNull() ? req : nested, req, resp);
  }

  if (!strcmp(cmd, "provision")) {
    // {"cmd":"provision","common":{...},"devices":{"<MAC>":{...}},"only_listed":false}
    // Every board gets 'common'; the row matching ITS OWN MAC is layered on top.
    JsonObjectConst common  = req["common"].as<JsonObjectConst>();
    JsonObjectConst devices = req["devices"].as<JsonObjectConst>();
    String mac = NetMgr::macStr();
    JsonObjectConst mine = devices[mac.c_str()].as<JsonObjectConst>();
    bool listed = !mine.isNull();

    if ((req["only_listed"] | false) && !listed) {
      resp["ok"] = true; resp["listed"] = false; resp["skipped"] = true;
      fillIdentity(resp);
      return 200;
    }

    DynamicJsonDocument mdoc(1536);
    JsonObject merged = mdoc.to<JsonObject>();
    if (!common.isNull()) for (JsonPairConst kv : common) merged[kv.key().c_str()] = kv.value();
    if (listed)           for (JsonPairConst kv : mine)   merged[kv.key().c_str()] = kv.value();

    int code = doSet(merged, req, resp);
    resp["listed"] = listed;
    return code;
  }

  if (!strcmp(cmd, "reboot")) {
    armReboot();
    resp["ok"] = true; resp["rebooting"] = true;
    return 200;
  }

  if (!strcmp(cmd, "factory_reset")) {
    Config::factoryReset();
    armReboot();
    resp["ok"] = true; resp["rebooting"] = true;
    resp["note"] = "defaults (incl. default Wi-Fi) restored on reboot";
    return 200;
  }

  resp["ok"] = false; resp["error"] = "unknown cmd";
  return 404;
}

// ---- HTTP transport
static void httpDispatch(const char* cmd) {
  DynamicJsonDocument reqDoc(1536);
  String body = server.arg("plain");           // raw body (send Content-Type: application/json)
  if (body.length()) {
    if (deserializeJson(reqDoc, body)) {
      server.send(400, "application/json", "{\"ok\":false,\"error\":\"invalid JSON\"}");
      return;
    }
  }
  if (reqDoc.isNull()) reqDoc.to<JsonObject>();

  String key = server.header("X-API-Key");
  if (!key.length()) key = server.arg("key");  // also ?key=...

  DynamicJsonDocument respDoc(2048);
  JsonObject resp = respDoc.to<JsonObject>();
  int code = execute(cmd, reqDoc.as<JsonObjectConst>(), key.c_str(), resp);

  String out;
  serializeJson(respDoc, out);
  server.send(code, "application/json", out);
}

// ---- UDP transport
static void serviceUdp() {
  int n = ctrlUdp.parsePacket();
  if (n <= 0) return;

  static char buf[1400];
  if (n >= (int)sizeof(buf)) { ctrlUdp.flush(); return; }      // oversized: drop
  int len = ctrlUdp.read(buf, sizeof(buf) - 1);
  if (len <= 0) return;
  buf[len] = 0;
  IPAddress rip   = ctrlUdp.remoteIP();
  uint16_t  rport = ctrlUdp.remotePort();

  DynamicJsonDocument req(2560);
  DynamicJsonDocument respDoc(2048);
  JsonObject resp = respDoc.to<JsonObject>();

  if (deserializeJson(req, buf) || !req.is<JsonObject>()) {
    resp["ok"] = false; resp["error"] = "invalid JSON"; resp["mac"] = NetMgr::macStr();
  } else {
    const char* cmd = req["cmd"] | "";
    execute(cmd, req.as<JsonObjectConst>(), "", resp);
  }

  String out;
  serializeJson(respDoc, out);

  delay(random(5, 120));            // jitter so broadcast replies don't collide at the controller
  ctrlUdp.beginPacket(rip, rport);
  ctrlUdp.write((const uint8_t*)out.c_str(), out.length());
  ctrlUdp.endPacket();
}

void begin() {
  server.collectHeaders(HDRS, 1);

  server.on("/nodemcu",               HTTP_GET,  []() { httpDispatch("info"); });
  server.on("/nodemcu/discover",      HTTP_GET,  []() { httpDispatch("discover"); });
  server.on("/nodemcu/config",        HTTP_GET,  []() { httpDispatch("get_config"); });
  server.on("/nodemcu/config",        HTTP_POST, []() { httpDispatch("set_config"); });
  server.on("/nodemcu/config",        HTTP_PUT,  []() { httpDispatch("set_config"); });
  server.on("/nodemcu/provision",     HTTP_POST, []() { httpDispatch("provision"); });
  server.on("/nodemcu/reboot",        HTTP_POST, []() { httpDispatch("reboot"); });
  server.on("/nodemcu/factory-reset", HTTP_POST, []() { httpDispatch("factory_reset"); });

  server.onNotFound([]() {
    server.send(404, "application/json", "{\"ok\":false,\"error\":\"not found - try /nodemcu\"}");
  });
  server.begin();

  ctrlUdp.begin(CTRL_UDP_PORT);
  Serial.printf("API  -> HTTP :%u/nodemcu   UDP :%u\n", (unsigned)HTTP_API_PORT, (unsigned)CTRL_UDP_PORT);
}

void loop() {
  server.handleClient();
  serviceUdp();
  if (rebootArmed && (int32_t)(millis() - rebootAtMs) >= 0) {
    Serial.println("Rebooting...");
    delay(100);
    ESP.restart();
  }
}

}  // namespace ControlApi

// ===========================================================================
//  MAIN
// ===========================================================================
static const uint8_t  FACTORY_RESET_PIN = 0;        // NodeMCU FLASH button
static const uint32_t FACTORY_RESET_MS  = 5000;

static void serviceResetButton() {
  static uint32_t downSince = 0;
  if (digitalRead(FACTORY_RESET_PIN) == LOW) {
    if (!downSince) downSince = millis() | 1;
    else if (millis() - downSince >= FACTORY_RESET_MS) {
      Serial.println("FLASH held - factory reset");
      Config::factoryReset();
      delay(200);
      ESP.restart();
    }
  } else {
    downSince = 0;
  }
}

// React to config changes AFTER the API reply has already been sent.
static void applyPendingChanges() {
  uint8_t ch = ControlApi::takeChanges();
  if (!ch) return;
  if (ch & (CH_METERS | CH_UDP)) FlowSim::reconfigure();
  if (ch & CH_HTTP)              HttpFwd::onConfigChanged();
  if (ch & CH_NTP)               NetMgr::syncTime();
  if (ch & CH_WIFI)              NetMgr::reconnect();
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println("ESP8266 Flowmeter Simulator v" FW_VERSION " - UDP client + HTTP forwarder + remote config");

  pinMode(FACTORY_RESET_PIN, INPUT_PULLUP);

  Config::begin();
  NetMgr::begin();
  FlowSim::begin();
  HttpFwd::announce();
  ControlApi::begin();

  Serial.print("MAC key: ");
  Serial.println(NetMgr::macStr());
}

void loop() {
  FlowSim::loop();
  HttpFwd::service();
  ControlApi::loop();
  applyPendingChanges();
  NetMgr::loop();
  serviceResetButton();
  yield();
}
