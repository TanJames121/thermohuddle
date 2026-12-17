#include <Wire.h>
#include <Adafruit_ADS1X15.h>
#include "DHT.h"

// ==========================================
// ThermoHuddle Pin & Hardware Configuration
// ==========================================
// WARNING: Schematic Fig 4.7 specifies DHT22=GPIO15, Relay=GPIO26/27,
// DS18B20=GPIO4, and Zero-Cross Dimmer=GPIO18/19. Ensure 5 V MQ-137
// AOUT/DO signals are divided/level-shifted before 3.3 V ADS1115/ESP32 pins.
#include "mq137.h"
// Observation build ONLY. Physical loads must be disconnected.
// No GPIO writes to relays or dimmer; serial commands are never actuated.
#ifdef TH_FIG47
#include <OneWire.h>
#include <DallasTemperature.h>
#define DHTPIN 15
OneWire bus(4);
DallasTemperature probes(&bus);
// Populate verified A/B/C/D addresses, not discovery order.
DeviceAddress zones[4] = {};
#else
#define DHTPIN 13
#endif
#define DHTTYPE DHT22
#define MQ137_DO_PIN 25
#define I2C_SDA 21
#define I2C_SCL 22

const unsigned long SAMPLE_INTERVAL_MS = 2000;
unsigned long lastSampleTime = 0;

// Unknown until measured. Zero disables estimation, NOT input protection.
const float RL_KOHM = 0, R0_KOHM = 0, ADC_FRACTION = 0;
DHT dht(DHTPIN, DHTTYPE);
Adafruit_ADS1115 ads;
bool adsInitialized = false;

void setup() {
  Serial.begin(115200);
  while (!Serial) { delay(10); }

  pinMode(MQ137_DO_PIN, INPUT);
#ifdef TH_FIG47
  probes.begin();
  probes.setWaitForConversion(false);
  probes.requestTemperatures();
#endif

  dht.begin();

  Wire.begin(I2C_SDA, I2C_SCL);
  if (ads.begin(0x48)) {
    adsInitialized = true;
    ads.setGain(GAIN_ONE);
  } else {
    Serial.println("{\"status\":\"error\",\"msg\":\"ADS1115 not detected at 0x48\"}");
  }
}

void loop() {
  // Drain without interpreting any command as authorization to actuate.
  for (int n=0; n<64 && Serial.available(); ++n) Serial.read();

  unsigned long currentMillis = millis();
  if (currentMillis - lastSampleTime < SAMPLE_INTERVAL_MS) {
    return;
  }
  lastSampleTime = currentMillis;

  // 1. Read DHT22
  float humidity = dht.readHumidity();
  float tempC = dht.readTemperature();
  bool dhtValid = !(isnan(humidity) || isnan(tempC));

  // 2. Read MQ-137 via ADS1115
  int16_t adc0 = 0;
  float mqVolts = 0.0;
  float nh3EstPpm = NAN;

  if (adsInitialized) {
    adc0 = ads.readADC_SingleEnded(0);
    mqVolts = ads.computeVolts(adc0);
    if (currentMillis >= 300000UL)
      nh3EstPpm = relativeNH3(mqVolts, RL_KOHM, R0_KOHM, ADC_FRACTION);
  }
  bool digitalAlert = (digitalRead(MQ137_DO_PIN) == LOW);

  // Fan and dimmer outputs stay disconnected in this observation build.

  // 4. Emit Single-Line JSON Payload to Raspberry Pi 5
  Serial.print("{");
  Serial.print("\"status\":\"");
  Serial.print((dhtValid && adsInitialized && isfinite(nh3EstPpm)) ? "ok" : "degraded");
  Serial.print("\",");

  if (dhtValid) {
    Serial.print("\"ambient_temp_c\":");
    Serial.print(tempC, 2);
    Serial.print(",\"humidity_pct\":");
    Serial.print(humidity, 2);
    Serial.print(",");
  } else {
    Serial.print("\"ambient_temp_c\":null,\"humidity_pct\":null,");
  }

  Serial.print("\"mq137_raw\":");
  Serial.print(adc0);
  Serial.print(",\"mq137_volts\":");
  Serial.print(mqVolts, 4);
  Serial.print(",\"nh3_rel_ppm\":");
  if (isfinite(nh3EstPpm)) Serial.print(nh3EstPpm, 2); else Serial.print("null");
  Serial.print(",\"mq137_do_alert\":");
  Serial.print(digitalAlert ? "true" : "false");
  Serial.print(",\"fan_on\":");
  Serial.print("false,\"observation_only\":true,\"dimmer_pct\":0,\"floor_c\":{");
  for (int i = 0; i < 4; ++i) {
    if (i) Serial.print(',');
    Serial.printf("\"%c\":", 'A'+i);
    float t = NAN;
#ifdef TH_FIG47
    if (zones[i][0] == 0x28 && OneWire::crc8(zones[i], 7) == zones[i][7])
      t = probes.getTempC(zones[i]);
#endif
    if (isfinite(t) && t > -40 && t < 85) Serial.print(t, 2); else Serial.print("null");
  }
  Serial.print('}');
#ifdef TH_FIG47
  probes.requestTemperatures();
#endif
  Serial.println("}");
}
