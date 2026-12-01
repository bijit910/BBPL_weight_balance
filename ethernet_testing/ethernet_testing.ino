
#include <ETH.h>
#include <WebServer.h>
#include <ArduinoJson.h>

// WT32-ETH01 LAN8720 configuration
#define ETH_ADDR       1
#define ETH_MDC        23
#define ETH_MDIO       18
#define ETH_POWER      16
#define ETH_TYPE       ETH_PHY_LAN8720
#define ETH_CLK        ETH_CLOCK_GPIO0_IN

WebServer server(80);

bool ethernetConnected = false;
unsigned long lastHeartbeat = 0;
String lastMessage = "No message received";

// ------------------------------------------------
// Ethernet initialization
// ------------------------------------------------
void setupEthernet() {

  Serial.println("\nStarting Ethernet...");

  bool started;

  #if ESP_ARDUINO_VERSION_MAJOR >= 3
    started = ETH.begin(
      ETH_TYPE,
      ETH_ADDR,
      ETH_MDC,
      ETH_MDIO,
      ETH_POWER,
      ETH_CLK
    );
  #else
    started = ETH.begin(
      ETH_ADDR,
      ETH_POWER,
      ETH_MDC,
      ETH_MDIO,
      ETH_TYPE,
      ETH_CLK
    );
  #endif

  if (!started) {
    Serial.println("ERROR: Ethernet initialization failed!");
    return;
  }

  Serial.println("Ethernet driver started.");
  Serial.println("Waiting for DHCP...");

  unsigned long startTime = millis();

  while (ETH.localIP() == IPAddress(0, 0, 0, 0)) {

    if (millis() - startTime > 30000) {
      Serial.println("DHCP TIMEOUT!");
      Serial.println("Check router DHCP and Ethernet cable.");
      return;
    }

    delay(500);
    Serial.print(".");
  }

  ethernetConnected = true;

  Serial.println("\n\n========== ETHERNET CONNECTED ==========");

  Serial.print("IP Address : ");
  Serial.println(ETH.localIP());

  Serial.print("Gateway    : ");
  Serial.println(ETH.gatewayIP());

  Serial.print("Subnet     : ");
  Serial.println(ETH.subnetMask());

  Serial.print("MAC        : ");
  Serial.println(ETH.macAddress());

  Serial.print("Link Speed : ");
  Serial.print(ETH.linkSpeed());
  Serial.println(" Mbps");

  Serial.println("========================================");
}

// ------------------------------------------------
// Status endpoint
// GET /api/status
// ------------------------------------------------
void handleStatus() {

  StaticJsonDocument<256> doc;

  doc["device"] = "WT32-ETH01";
  doc["ethernet"] = ETH.linkUp();
  doc["ip"] = ETH.localIP().toString();
  doc["gateway"] = ETH.gatewayIP().toString();
  doc["mac"] = ETH.macAddress();
  doc["speed"] = ETH.linkSpeed();
  doc["uptime"] = millis() / 1000;
  doc["last_message"] = lastMessage;

  String response;
  serializeJson(doc, response);

  server.send(200, "application/json", response);
}

// ------------------------------------------------
// Message endpoint
// POST /api/message
// ------------------------------------------------
void handleMessage() {

  if (!server.hasArg("plain")) {
    server.send(400, "application/json",
                "{\"error\":\"Empty request\"}");
    return;
  }

  StaticJsonDocument<256> doc;

  DeserializationError error =
    deserializeJson(doc, server.arg("plain"));

  if (error) {
    server.send(400, "application/json",
                "{\"error\":\"Invalid JSON\"}");
    return;
  }

  lastMessage = doc["message"].as<String>();

  Serial.println("\n========== MESSAGE RECEIVED ==========");
  Serial.print("Message: ");
  Serial.println(lastMessage);
  Serial.println("======================================");

  StaticJsonDocument<256> responseDoc;

  responseDoc["success"] = true;
  responseDoc["received"] = lastMessage;
  responseDoc["device"] = "WT32-ETH01";

  String response;
  serializeJson(responseDoc, response);

  server.send(200, "application/json", response);
}

// ------------------------------------------------
// Root endpoint
// GET /
// ------------------------------------------------
void handleRoot() {

  String page = "<h1>WT32-ETH01 Ethernet Test</h1>";
  page += "<p>IP: " + ETH.localIP().toString() + "</p>";
  page += "<p>Ethernet: ";
  page += ETH.linkUp() ? "CONNECTED" : "DISCONNECTED";
  page += "</p>";

  server.send(200, "text/html", page);
}

// ------------------------------------------------
// Setup
// ------------------------------------------------
void setup() {

  Serial.begin(115200);
  delay(1500);

  Serial.println("\n\nWT32-ETH01 ETHERNET TEST");
  Serial.println("========================");

  setupEthernet();

  server.on("/", HTTP_GET, handleRoot);
  server.on("/api/status", HTTP_GET, handleStatus);
  server.on("/api/message", HTTP_POST, handleMessage);

  server.onNotFound([]() {
    server.send(404, "text/plain", "Endpoint not found");
  });

  server.begin();

  Serial.println("\nHTTP server started on port 80");

  if (ETH.localIP() != IPAddress(0, 0, 0, 0)) {
    Serial.print("Open: http://");
    Serial.println(ETH.localIP());
  }
}

// ------------------------------------------------
// Main loop
// ------------------------------------------------
void loop() {

  server.handleClient();

  if (millis() - lastHeartbeat >= 5000) {

    lastHeartbeat = millis();

    Serial.print("[ETH] Link: ");
    Serial.print(ETH.linkUp() ? "UP" : "DOWN");

    Serial.print(" | IP: ");
    Serial.print(ETH.localIP());

    Serial.print(" | Speed: ");
    Serial.print(ETH.linkSpeed());

    Serial.println(" Mbps");

  }
}
