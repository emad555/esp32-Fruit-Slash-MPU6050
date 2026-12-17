#include <Wire.h>
#include <Adafruit_MPU6050.h>
#include <Adafruit_Sensor.h>

// ESP32 DevKit + MPU6050. AD0 can stay unconnected (address 0x68).
// VCC -> 3V3, GND -> GND, SDA -> GPIO 21, SCL -> GPIO 22.
// Close the Serial Monitor before starting fruit_ninja.py (one program owns the port).

constexpr int SDA_PIN = 21;
constexpr int SCL_PIN = 22;
constexpr uint32_t SAMPLE_US = 10000;  // 100 Hz
constexpr float GYRO_TO_DEG = 180.0f / PI;

Adafruit_MPU6050 mpu;
float centerRoll = 0.0f;
float centerPitch = 0.0f;
float biasGx = 0.0f;
float biasGy = 0.0f;
float biasGz = 0.0f;
float filtRoll = 0.0f;
float filtPitch = 0.0f;
float lastGx = 0.0f;
float lastGy = 0.0f;
float lastGz = 0.0f;
bool filtReady = false;
uint32_t nextSampleUs = 0;

void readMotion(float& roll, float& pitch, float& gx, float& gy, float& gz) {
  sensors_event_t accel;
  sensors_event_t gyro;
  sensors_event_t temperature;
  mpu.getEvent(&accel, &gyro, &temperature);

  const float ax = accel.acceleration.x;
  const float ay = accel.acceleration.y;
  const float az = accel.acceleration.z;
  roll = atan2f(ay, az) * GYRO_TO_DEG;
  pitch = atan2f(-ax, sqrtf(ay * ay + az * az)) * GYRO_TO_DEG;
  gx = gyro.gyro.x * GYRO_TO_DEG;
  gy = gyro.gyro.y * GYRO_TO_DEG;
  gz = gyro.gyro.z * GYRO_TO_DEG;

  if (!filtReady) {
    filtRoll = roll;
    filtPitch = pitch;
    filtReady = true;
  } else {
    filtRoll += 0.35f * (roll - filtRoll);
    filtPitch += 0.35f * (pitch - filtPitch);
  }
  roll = filtRoll;
  pitch = filtPitch;
  lastGx = gx;
  lastGy = gy;
  lastGz = gz;
}

void setup() {
  Serial.setTxBufferSize(2048);
  Serial.begin(115200);
  Wire.begin(SDA_PIN, SCL_PIN);
  Wire.setClock(400000);

  if (!mpu.begin(0x68, &Wire) && !mpu.begin(0x69, &Wire)) {
    Serial.println("ERROR,MPU6050 not found; check 3.3V/GND/SDA 21/SCL 22");
    while (true) {
      delay(1000);
    }
  }

  // 1000 deg/s keeps a fast slice from clipping. Light filtering keeps the flick sharp.
  mpu.setAccelerometerRange(MPU6050_RANGE_4_G);
  mpu.setGyroRange(MPU6050_RANGE_1000_DEG);
  mpu.setFilterBandwidth(MPU6050_BAND_44_HZ);

  // Hold the board in the grip you will play with, and hold it still.
  float rollSum = 0.0f;
  float pitchSum = 0.0f;
  float gxSum = 0.0f;
  float gySum = 0.0f;
  float gzSum = 0.0f;
  for (int i = 0; i < 40; ++i) {
    float roll;
    float pitch;
    float gx;
    float gy;
    float gz;
    readMotion(roll, pitch, gx, gy, gz);
    rollSum += roll;
    pitchSum += pitch;
    gxSum += gx;
    gySum += gy;
    gzSum += gz;
    delay(10);
  }
  centerRoll = rollSum / 40.0f;
  centerPitch = pitchSum / 40.0f;
  biasGx = gxSum / 40.0f;
  biasGy = gySum / 40.0f;
  biasGz = gzSum / 40.0f;
  nextSampleUs = micros();
  Serial.println("READY,FRUIT");
}

void loop() {
  while (Serial.available()) {
    const char command = Serial.read();
    if (command == 'C' || command == 'c') {
      centerRoll = filtRoll;
      centerPitch = filtPitch;
      biasGx = lastGx;
      biasGy = lastGy;
      biasGz = lastGz;
      Serial.println("CENTERED");
    }
  }

  const uint32_t now = micros();
  if ((int32_t)(nextSampleUs - now) > 0) {
    const uint32_t wait = nextSampleUs - now;
    if (wait > 1500) {
      delay(1);
    }
    return;
  }
  nextSampleUs += SAMPLE_US;
  if ((int32_t)(now - nextSampleUs) > 50000) {
    nextSampleUs = now + SAMPLE_US;
  }

  float roll;
  float pitch;
  float gx;
  float gy;
  float gz;
  readMotion(roll, pitch, gx, gy, gz);

  Serial.print("SLASH,");
  Serial.print(roll - centerRoll, 1);
  Serial.print(',');
  Serial.print(pitch - centerPitch, 1);
  Serial.print(',');
  Serial.print(gx - biasGx, 1);
  Serial.print(',');
  Serial.print(gy - biasGy, 1);
  Serial.print(',');
  Serial.println(gz - biasGz, 1);
}
