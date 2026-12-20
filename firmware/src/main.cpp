#include <Arduino.h>
#include <DHT.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <PubSubClient.h>
#include <time.h>
#include <ArduinoJson.h>
#include "freertos/FreeRTOS.h"
#include "freertos/timers.h"
#include "esp_sntp.h"
#include "secrets.h"   // MQTT_USER, MQTT_PASS, CA_CERT
#include "model.h"      // Tache 5 : Random Forest de Mbr 2, smartdrip_predict(x)
#include "test_data.h"  // Tache 5 : 200 exemples de test (controle PC = ESP32)

// ---------- Pins ----------
#define PIN_SOIL  34
#define PIN_DHT   15
#define PIN_DS18  4
#define PIN_PUMP  26

// ---------- Network / contract ----------
// Step 2: direct TLS connection to the local Mosquitto broker.
// host.wokwi.internal = the PC running Wokwi for VS Code (Docker publishes 8883).
const char* MQTT_HOST = "host.wokwi.internal";
const int   MQTT_PORT = 8883;
const char* NODE_ID   = "esp32-01";

// J3 topic tree: smartdrip/<zone>/...
#define ZONE          "zone1"
#define TOPIC_PREFIX  "smartdrip/" ZONE "/"
#define T_SOIL        TOPIC_PREFIX "sensors/soil"
#define T_AIR         TOPIC_PREFIX "sensors/air"
#define T_ENERGY      TOPIC_PREFIX "sensors/energy"
#define T_PUMP_STATE  TOPIC_PREFIX "pump/state"
#define T_EVENT       TOPIC_PREFIX "event"
#define T_STATUS      TOPIC_PREFIX "status"
#define T_COMMAND     TOPIC_PREFIX "pump/cmd"
#define T_PREDICTION  TOPIC_PREFIX "edge/prediction"   // Tache 5 : prediction IA de l'ESP32

// ---------- Tache 5 : Edge AI ----------
// Le modele attend une mesure toutes les 15 min et 6 h d'historique (25 valeurs).
// AI_TIME_SCALE accelere le temps pour la demo dans Wokwi :
//   1  -> temps reel (1 echantillon / 15 min, 6 h avant la 1re prediction)
//   90 -> 1 echantillon / 10 s, 1re prediction apres 4 min (demo)
#define AI_TIME_SCALE      90
#define AI_SAMPLE_MS       (15UL * 60UL * 1000UL / AI_TIME_SCALE)
#define AI_HIST            25        // 6 h = 24 pas de 15 min + la mesure actuelle
#define AI_STEPS_1H        4
#define AI_UTC_OFFSET_H    1         // Algerie = UTC+1 (pour hour_sin / hour_cos)
#define AI_SOIL_MIN        0.05f     // domaine d'entrainement (EcoIrrigate : ~0.10-0.20)
#define AI_SOIL_MAX        0.35f

// ---------- Safety limits ----------
#define MAX_RUN_S          600
#define PERIOD_IDLE_MS     10000
#define PERIOD_PUMP_MS     2000

DHT dht(PIN_DHT, DHT22);
OneWire oneWire(PIN_DS18);
DallasTemperature ds18(&oneWire);

// ---------- Data types ----------
struct Measure {
  float soil_moisture, soil_temp_c, air_temp_c, air_rh;
};

struct TxMsg {
  char topic[48];
  char payload[400];
  bool retain;
};

struct Cmd {
  char cmd_id[16];
  char action[12];
  uint32_t max_s;
  time_t valid_until;
};

QueueHandle_t qRaw;
QueueHandle_t qTx;
QueueHandle_t qCmd;
QueueHandle_t qAi;             // Tache 5 : boite aux lettres (longueur 1) derniere mesure filtree

struct AiSample {              // Tache 5 : valeurs filtrees NON arrondies
  float soil, soil_temp_c, air_temp_c;
};

TimerHandle_t pumpTimer;
TaskHandle_t hT4;

volatile bool pumpOn = false;
char lastCmdId[16] = "";

WiFiClientSecure wifiClient;   // TLS
PubSubClient mqtt(wifiClient);

// ---------- Filter: sliding median (5) + moving average (3) ----------
struct Filter {
  float win[5];
  int n = 0;
  int idx = 0;

  float avg[3];
  int an = 0;
  int aidx = 0;

  float update(float x) {
    win[idx] = x;
    idx = (idx + 1) % 5;
    if (n < 5) n++;

    float tmp[5];

    for (int i = 0; i < n; i++)
      tmp[i] = win[i];

    for (int i = 1; i < n; i++) {
      float key = tmp[i];
      int j = i - 1;

      while (j >= 0 && tmp[j] > key) {
        tmp[j + 1] = tmp[j];
        j--;
      }

      tmp[j + 1] = key;
    }

    float med = tmp[n / 2];

    avg[aidx] = med;
    aidx = (aidx + 1) % 3;
    if (an < 3) an++;

    float sum = 0;

    for (int i = 0; i < an; i++)
      sum += avg[i];

    return sum / an;
  }
};

Filter fSoil, fSoilT, fAirT, fAirRH;

uint32_t seqNo = 0;

// ---------- Helpers ----------
String isoNow() {
  time_t now = time(nullptr);

  if (now < 100000)
    return "1970-01-01T00:00:00Z";

  struct tm t;
  gmtime_r(&now, &t);

  char buf[25];
  strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%SZ", &t);

  return String(buf);
}

time_t parseIso(const char* s) {
  struct tm t = {0};

  if (sscanf(s, "%d-%d-%dT%d:%d:%dZ",
             &t.tm_year, &t.tm_mon, &t.tm_mday,
             &t.tm_hour, &t.tm_min, &t.tm_sec) != 6)
    return 0;

  t.tm_year -= 1900;
  t.tm_mon -= 1;

  return mktime(&t);
}

void sendTx(const char* topic, const String& payload, bool retain) {
  TxMsg m;

  strlcpy(m.topic, topic, sizeof(m.topic));
  strlcpy(m.payload, payload.c_str(), sizeof(m.payload));
  m.retain = retain;

  if (xQueueSend(qTx, &m, 0) != pdTRUE)
    Serial.println("WARN: qTx full, message dropped");
}

void sendEvent(const char* type, const char* detail) {
  JsonDocument d;

  d["ts"] = isoNow();
  d["node"] = NODE_ID;
  d["type"] = type;
  d["detail"] = detail;

  String out;
  serializeJson(d, out);

  sendTx(T_EVENT, out, false);

  Serial.printf("[EVENT] %s: %s\n", type, detail);
}

// Retained: any client that connects later sees the pump state at once.
void sendPumpState(const char* reason) {
  JsonDocument d;

  d["ts"] = isoNow();
  d["node"] = NODE_ID;
  d["pump_on"] = (bool)pumpOn;
  d["cmd_id"] = lastCmdId;
  d["reason"] = reason;

  String out;
  serializeJson(d, out);

  sendTx(T_PUMP_STATE, out, true);
}

// ---------- MQTT callback ----------
void onMqttMessage(char* topic, byte* payload, unsigned int len) {
  if (strcmp(topic, T_COMMAND) != 0) return;

  JsonDocument d;

  if (deserializeJson(d, (const char*)payload, len)) {
    sendEvent("invalid_command", "bad JSON");
    return;
  }

  Cmd c;
  memset(&c, 0, sizeof(c));

  strlcpy(c.cmd_id, d["cmd_id"] | "", sizeof(c.cmd_id));
  strlcpy(c.action, d["action"] | "", sizeof(c.action));

  c.max_s = d["max_s"] | 0;
  c.valid_until = parseIso(d["valid_until"] | "");

  if (xQueueSend(qCmd, &c, 0) != pdTRUE)
    sendEvent("invalid_command", "command queue full");
}

// ---------- T1: Acquisition ----------
void taskAcquisition(void *pv) {
  for (;;) {
    Measure m;

    m.soil_moisture = analogRead(PIN_SOIL) / 4095.0;
    m.air_temp_c = dht.readTemperature();
    m.air_rh = dht.readHumidity();

    ds18.requestTemperatures();
    m.soil_temp_c = ds18.getTempCByIndex(0);

    if (isnan(m.air_temp_c) || isnan(m.air_rh))
      Serial.println("[T1] WARN: DHT22 read failed");

    else if (m.soil_temp_c == DEVICE_DISCONNECTED_C)
      Serial.println("[T1] WARN: DS18B20 not found");

    else if (xQueueSend(qRaw, &m, 0) != pdTRUE)
      Serial.println("[T1] WARN: queue full, sample dropped");

    vTaskDelay(pdMS_TO_TICKS(
      pumpOn ? PERIOD_PUMP_MS : PERIOD_IDLE_MS
    ));
  }
}

// ---------- T2: Processing ----------
void taskProcessing(void *pv) {
  Measure m;

  for (;;) {
    if (xQueueReceive(qRaw, &m, portMAX_DELAY) != pdTRUE)
      continue;

    bool ok =
      (m.soil_moisture >= 0.0 && m.soil_moisture <= 1.0) &&
      (m.soil_temp_c > -5.0 && m.soil_temp_c < 60.0) &&
      (m.air_temp_c > -10.0 && m.air_temp_c < 60.0) &&
      (m.air_rh >= 0.0 && m.air_rh <= 100.0);

    if (!ok) {
      Serial.println("[T2] INVALID measurement, discarded");
      continue;
    }

    float soil  = fSoil.update(m.soil_moisture);
    float soilT = fSoilT.update(m.soil_temp_c);
    float airT  = fAirT.update(m.air_temp_c);
    float airRH = fAirRH.update(m.air_rh);

    // Tache 5 : derniere mesure filtree pour T5 (ecrase l'ancienne, jamais bloquant)
    AiSample ai = { soil, soilT, airT };
    xQueueOverwrite(qAi, &ai);

    Serial.println();
    Serial.println("========== SENSOR READINGS ==========");
    Serial.printf("[T1] Soil Moisture: %.2f (raw) | %.2f (filtered)\n",
                  m.soil_moisture, soil);
    Serial.printf("[T1] Air Temperature: %.1f °C\n", airT);
    Serial.printf("[T1] Air Humidity: %.1f %%\n", airRH);
    Serial.printf("[T1] Soil Temperature: %.1f °C\n", soilT);
    Serial.println("=====================================");

    // Simulated power, pump current and flow values
    float pv_v = 17.7;
    float pv_w = 12.0 + 6.0 * sin(millis() / 30000.0);
    float pv_a = pv_w / pv_v;
    float batt_v = 12.4;
    float pump_a = pumpOn ? 0.7 : 0.0;
    float flow = pumpOn ? 2.0 : 0.0;

    String ts = isoNow();
    uint32_t seq = seqNo++;
    String out;

    // ----- smartdrip/zone1/sensors/soil -----
    {
      JsonDocument doc;
      doc["ts"] = ts;
      doc["node"] = NODE_ID;
      doc["seq"] = seq;
      doc["soil_moisture"] = round(soil * 100) / 100.0;
      doc["soil_temp_c"] = round(soilT * 10) / 10.0;
      out = "";
      serializeJson(doc, out);
      sendTx(T_SOIL, out, false);
    }

    // ----- smartdrip/zone1/sensors/air -----
    {
      JsonDocument doc;
      doc["ts"] = ts;
      doc["node"] = NODE_ID;
      doc["seq"] = seq;
      doc["air_temp_c"] = round(airT * 10) / 10.0;
      doc["air_rh"] = round(airRH * 10) / 10.0;
      out = "";
      serializeJson(doc, out);
      sendTx(T_AIR, out, false);
    }

    // ----- smartdrip/zone1/sensors/energy -----
    {
      JsonDocument doc;
      doc["ts"] = ts;
      doc["node"] = NODE_ID;
      doc["seq"] = seq;
      doc["pv_v"] = pv_v;
      doc["pv_a"] = round(pv_a * 100) / 100.0;
      doc["pv_w"] = round(pv_w * 10) / 10.0;
      doc["batt_v"] = batt_v;
      doc["pump_a"] = pump_a;
      doc["flow_lpm"] = flow;
      out = "";
      serializeJson(doc, out);
      sendTx(T_ENERGY, out, false);
    }
  }
}

// ---------- T5 : Inference IA embarquee (Tache 5) ----------
// Tache periodique (vTaskDelayUntil) : toutes les AI_SAMPLE_MS, lit la derniere
// mesure filtree (xQueuePeek sur qAi), l'ajoute a un historique circulaire,
// calcule les 10 entrees dans l'ordre de model.h, appelle smartdrip_predict()
// et publie le resultat sur smartdrip/zone1/edge/prediction (QoS 0).
void taskInference(void *pv) {
  float hSoil[AI_HIST], hAir[AI_HIST];
  int count = 0, head = 0;               // head = prochaine case a ecrire
  uint32_t seq = 0;
  TickType_t last = xTaskGetTickCount();

  // valeur il y a k pas (k = 0 -> mesure actuelle)
  auto ago = [&](float *h, int k) { return h[(head - 1 - k + AI_HIST) % AI_HIST]; };

  for (;;) {
    vTaskDelayUntil(&last, pdMS_TO_TICKS(AI_SAMPLE_MS));

    AiSample s;
    if (xQueuePeek(qAi, &s, 0) != pdTRUE) continue;   // pas encore de mesure

    hSoil[head] = s.soil;
    hAir[head]  = s.air_temp_c;
    head = (head + 1) % AI_HIST;
    if (count < AI_HIST) count++;

    if (count < AI_HIST) {
      Serial.printf("[T5] historique IA %d/%d (1re prediction dans %lu s)\n",
                    count, AI_HIST,
                    (unsigned long)((AI_HIST - count) * AI_SAMPLE_MS / 1000));
      continue;
    }

    // ----- 10 entrees, meme calcul que ia/generate_dataset.py -----
    float soil = ago(hSoil, 0);
    float mean = 0.0f, var = 0.0f;
    for (int k = 0; k < 3 * AI_STEPS_1H; k++) mean += ago(hSoil, k);
    mean /= 3 * AI_STEPS_1H;
    for (int k = 0; k < 3 * AI_STEPS_1H; k++) {
      float d = ago(hSoil, k) - mean;
      var += d * d;
    }
    float std3h = sqrtf(var / (3 * AI_STEPS_1H - 1));   // ecart-type n-1 sur 3 h

    time_t now = time(nullptr) + AI_UTC_OFFSET_H * 3600;
    struct tm t;
    gmtime_r(&now, &t);
    float hour = t.tm_hour + t.tm_min / 60.0f;

    float x[SD_N_FEATURES] = {
      soil,                                   // soil_moisture
      soil - ago(hSoil, 1 * AI_STEPS_1H),     // soil_moisture_delta_1h
      soil - ago(hSoil, 3 * AI_STEPS_1H),     // soil_moisture_delta_3h
      soil - ago(hSoil, 6 * AI_STEPS_1H),     // soil_moisture_delta_6h
      std3h,                                  // soil_moisture_std_3h
      s.soil_temp_c,                          // soil_temp_c
      s.air_temp_c,                           // air_temp_c
      s.air_temp_c - ago(hAir, AI_STEPS_1H),  // air_temp_delta_1h
      sinf(2.0f * PI * hour / 24.0f),         // hour_sin
      cosf(2.0f * PI * hour / 24.0f)          // hour_cos
    };

    uint32_t t0 = micros();
    float pred = smartdrip_predict(x);
    uint32_t dt = micros() - t0;
    pred = constrain(pred, 0.0f, 1.0f);

    bool inDomain = soil >= AI_SOIL_MIN && soil <= AI_SOIL_MAX;

    Serial.printf("[T5] IA : humidite %.4f -> prevue a H+6 : %.4f (%lu us)%s\n",
                  soil, pred, (unsigned long)dt,
                  inDomain ? "" : "  [hors domaine d'entrainement]");

    JsonDocument doc;
    doc["ts"] = isoNow();
    doc["node"] = NODE_ID;
    doc["seq"] = seq++;
    doc["soil_moisture"] = soil;
    doc["soil_pred_6h"] = pred;
    doc["horizon_h"] = 6;
    doc["model"] = "rf10_edge";
    doc["infer_us"] = dt;
    doc["in_domain"] = inDomain;
    String out;
    serializeJson(doc, out);
    sendTx(T_PREDICTION, out, false);
  }
}

// ---------- T3: Communication ----------
void taskComm(void *pv) {
  wifiClient.setCACert(CA_CERT);   // only trust our own CA
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMqttMessage);
  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(60);      // Wokwi can run slower than real time
  mqtt.setSocketTimeout(30);

  uint32_t backoff = 2000;

  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      WiFi.reconnect();
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }

    if (!mqtt.connected()) {
      // Fixed client ID: a reconnect replaces the old session at once,
      // so its Last Will can't arrive after the new "online".
      String cid = String("smartdrip-eq14-") + NODE_ID;

      // Last Will: the broker publishes "offline" (retained) if we disappear
      if (mqtt.connect(cid.c_str(), MQTT_USER, MQTT_PASS,
                       T_STATUS, 1, true, "offline")) {

        mqtt.subscribe(T_COMMAND, 1);
        mqtt.publish(T_STATUS, "online", true);
        sendPumpState("boot");

        Serial.println("[T3] MQTT connected");

        backoff = 2000;

      } else {
        char tlsErr[100];
        wifiClient.lastError(tlsErr, sizeof(tlsErr));
        // rc=5: bad user/password or ACL; rc=-2: network/TLS (see tls=...)
        Serial.printf("[T3] MQTT failed (rc=%d, tls=%s), retry in %lu ms\n",
                      mqtt.state(), tlsErr, (unsigned long)backoff);

        vTaskDelay(pdMS_TO_TICKS(backoff));

        if (backoff < 30000)
          backoff *= 2;

        continue;
      }
    }

    mqtt.loop();

    TxMsg m;

    while (xQueueReceive(qTx, &m, 0) == pdTRUE) {
      mqtt.publish(m.topic, m.payload, m.retain);
      Serial.printf("[T3] published %s\n", m.topic);
    }

    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// ---------- T4: Safety and pump control ----------
void pumpTimerCb(TimerHandle_t t) {
  xTaskNotifyGive(hT4);
}

void pumpSet(bool on, const char* reason) {
  digitalWrite(PIN_PUMP, on ? HIGH : LOW);
  pumpOn = on;
  sendPumpState(reason);
}

void stopPump(const char* type, const char* detail) {
  pumpSet(false, type);
  xTimerStop(pumpTimer, 0);
  sendEvent(type, detail);
}

void taskSafety(void *pv) {
  Cmd c;

  for (;;) {
    if (xQueueReceive(qCmd, &c, pdMS_TO_TICKS(100)) == pdTRUE) {
      time_t now = time(nullptr);

      if (strcmp(c.action, "pump_on") == 0) {

        if (now < 100000)
          sendEvent("invalid_command", "time not synced");

        else if (c.valid_until == 0 || now > c.valid_until)
          sendEvent("invalid_command", "expired or missing valid_until");

        else if (c.max_s == 0)
          sendEvent("invalid_command", "max_s missing");

        else {
          uint32_t run = (c.max_s > MAX_RUN_S)
                         ? MAX_RUN_S : c.max_s;

          strlcpy(lastCmdId, c.cmd_id, sizeof(lastCmdId));
          pumpSet(true, "cmd");

          xTimerChangePeriod(
            pumpTimer,
            pdMS_TO_TICKS(run * 1000),
            0
          );

          char d[48];

          snprintf(d, sizeof(d), "%s run<=%us",
                   c.cmd_id, (unsigned)run);

          sendEvent("pump_started", d);
        }

      } else if (strcmp(c.action, "pump_off") == 0) {

        if (pumpOn) {
          strlcpy(lastCmdId, c.cmd_id, sizeof(lastCmdId));
          stopPump("pump_stopped", "pump_off command");
        }

      } else {
        sendEvent("invalid_command", "unknown action");
      }
    }

    if (ulTaskNotifyTake(pdTRUE, 0) > 0 && pumpOn)
      stopPump("pump_stopped", "max run time reached");

    // valid_until only says until when a command may be STARTED (checked
    // above). Once running, the pump is stopped by the max_s timer
    // (<= MAX_RUN_S). Stopping it at valid_until (3 min) cut manual API runs
    // of 4-10 min short.
  }
}

// ---------- Setup ----------
// ===================== Tache 5 : Edge AI (Mbr 5) =====================
// Controle PC = ESP32 : rejoue les 200 exemples de test_data.h, compare
// smartdrip_predict() avec la prediction calculee sur PC (SD_PRED_PC) et
// mesure le temps d'inference. Resultat affiche sur le moniteur serie.
void edgeAiSelfTest() {
  const float TOL = 1e-5f;          // tolerance demandee par Mbr 2
  int same = 0;
  float maxDiff = 0.0f;
  double maeTrue = 0.0;             // erreur vs la vraie humidite (SD_Y_TEST)
  uint32_t tMin = UINT32_MAX, tMax = 0;
  uint64_t tSum = 0;

  for (int i = 0; i < SD_N_TEST; i++) {
    uint32_t t0 = micros();
    float p = smartdrip_predict(SD_X_TEST[i]);
    uint32_t dt = micros() - t0;

    tSum += dt;
    if (dt < tMin) tMin = dt;
    if (dt > tMax) tMax = dt;

    float d = fabsf(p - SD_PRED_PC[i]);
    if (d > maxDiff) maxDiff = d;
    if (d < TOL) same++;
    maeTrue += fabs((double)p - (double)SD_Y_TEST[i]);

    if (i < 5) {                    // quelques exemples pour la capture
      Serial.printf("[AI] #%d  ESP32=%.6f  PC=%.6f  reel=%.4f\n",
                    i, p, SD_PRED_PC[i], SD_Y_TEST[i]);
    }
  }

  Serial.println("[AI] ===== Controle PC = ESP32 (test_data.h) =====");
  Serial.printf("[AI] identiques (|ecart| < 1e-5) : %d / %d\n", same, SD_N_TEST);
  Serial.printf("[AI] ecart max ESP32 - PC       : %.3g\n", maxDiff);
  Serial.printf("[AI] MAE vs humidite reelle     : %.4f (%.3f pts)\n",
                maeTrue / SD_N_TEST, 100.0 * maeTrue / SD_N_TEST);
  Serial.printf("[AI] temps inference (us)       : moy %.1f  min %lu  max %lu\n",
                (double)tSum / SD_N_TEST, (unsigned long)tMin, (unsigned long)tMax);
  Serial.printf("[AI] modele : %d arbres, %d noeuds | tas libre %lu octets\n",
                SD_N_TREES, SD_N_NODES, (unsigned long)ESP.getFreeHeap());
  Serial.println(same == SD_N_TEST ? "[AI] RESULTAT : OK, PC = ESP32"
                                   : "[AI] RESULTAT : ECHEC, ecarts PC/ESP32");
}

void setup() {
  pinMode(PIN_PUMP, OUTPUT);
  digitalWrite(PIN_PUMP, LOW);

  Serial.begin(115200);
  delay(200);
  edgeAiSelfTest();   // Tache 5 : controle PC = ESP32 au demarrage

  dht.begin();
  ds18.begin();

  WiFi.mode(WIFI_STA);
  WiFi.begin("Wokwi-GUEST", "", 6);

  Serial.print("Connecting WiFi");

  int tries = 0;

  while (WiFi.status() != WL_CONNECTED && tries < 20) {
    delay(500);
    Serial.print(".");
    tries++;
  }

  Serial.println(
    WiFi.status() == WL_CONNECTED ? " connected" : " FAILED"
  );

  sntp_set_sync_interval(30000);
  configTime(0, 0, "pool.ntp.org", "time.google.com", "time.nist.gov");

  Serial.print("Syncing time");
  tries = 0;

  while (time(nullptr) < 100000 && tries < 60) {   // up to 30 s
    delay(500);
    Serial.print(".");
    tries++;
  }
  Serial.println();

  Serial.println("Time: " + isoNow());

  qRaw = xQueueCreate(5, sizeof(Measure));
  qTx = xQueueCreate(12, sizeof(TxMsg));   // 3 sensor messages per cycle
  qCmd = xQueueCreate(4, sizeof(Cmd));
  qAi = xQueueCreate(1, sizeof(AiSample));   // Tache 5

  pumpTimer = xTimerCreate(
    "pumpMax",
    pdMS_TO_TICKS(1000),
    pdFALSE,
    NULL,
    pumpTimerCb
  );

  if (!qRaw || !qTx || !qCmd || !qAi || !pumpTimer) {
    Serial.println("ERROR: RTOS objects");

    while (true)
      delay(1000);
  }

  // Task creation: function, name, stack, param, priority, handle, core
  xTaskCreatePinnedToCore(
    taskSafety, "T4_safe", 6144, NULL, 4, &hT4, 1
  );

  xTaskCreatePinnedToCore(
    taskAcquisition, "T1_acq", 4096, NULL, 3, NULL, 1
  );

  xTaskCreatePinnedToCore(
    taskProcessing, "T2_proc", 6144, NULL, 2, NULL, 1
  );

  xTaskCreatePinnedToCore(
    taskComm, "T3_comm", 12288, NULL, 1, NULL, 0
  );

  // Tache 5 : inference IA, priorite basse (ne doit pas gener T4 securite pompe)
  xTaskCreatePinnedToCore(
    taskInference, "T5_ia", 6144, NULL, 1, NULL, 1
  );
}

void loop() {
}
