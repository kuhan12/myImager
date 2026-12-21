/*
 * WellScan MCU sequencer - reference implementation (Arduino API, any 5 V / 3.3 V board).
 *
 * Paces the sequence stored on the Zaber controller and triggers the Basler camera.
 * 4-phase handshake per scan position (matches wellscan/hw/zaber_stage.py):
 *
 *   MCU  STEP  (-> Zaber DI1)   ____/‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾\______________/‾‾‾‾ ...
 *   Zaber READY (-> MCU, DO1)   __________/‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾\________ ...
 *                                   move+settle   |trigger|expose|
 *   MCU  TRIG  (-> cam Line1)   _______________/‾\__________________________
 *   cam  EXPOSING (Line2 ->MCU) ________________/‾‾‾‾‾‾\____________________
 *
 *   1. STEP = 1            request next position
 *   2. wait READY = 1      stage is in position and settled   (or DONE = 1 -> finished)
 *   3. pulse TRIG          camera exposes one frame
 *   4. wait exposure end   EXPOSING input, or fixed delay if not wired
 *   5. STEP = 0            image taken
 *   6. wait READY = 0      controller acknowledged -> back to 1
 *
 * Multi-channel:
 *   - wheel on the XY controller ("all channels at every position"): nothing changes here - each
 *     channel is simply one more frame; the controller turns the wheel, the camera sequencer
 *     switches exposure.
 *   - separate wheel ("one pass per channel"): after each pass DONE goes high, the PC turns the
 *     wheel and re-arms the stage, which drives DONE low again.  With AUTO_CONTINUE the MCU waits
 *     for that and runs the next pass by itself.
 *
 * Start a run with the START button (active low) or by sending 'S' over USB serial.
 * Send 'X' to abort.  Status is printed on the serial port (115200 baud).
 *
 * !! ELECTRICAL: check the IO specifications of your Zaber controller (digital
 * inputs/outputs voltage and sink/source type) and of the camera (Line1 is an
 * opto-isolated input, Line2 an opto-isolated output that needs a pull-up).
 * Use level shifters / optocouplers / pull-up resistors as required.  Tie all grounds
 * (Zaber IO ground, camera IO ground, MCU ground) as the manuals describe.
 */

// ---------------------------------------------------------------- pin map
const uint8_t PIN_STEP      = 2;   // out -> Zaber DI1   (step request)
const uint8_t PIN_READY     = 3;   // in  <- Zaber DO1   (in position)
const uint8_t PIN_DONE      = 4;   // in  <- Zaber DO2   (sequence finished)
const uint8_t PIN_TRIG      = 5;   // out -> camera Line1 (frame trigger, rising edge)
const uint8_t PIN_EXPOSING  = 6;   // in  <- camera Line2 (ExposureActive), optional
const uint8_t PIN_START     = 7;   // in, button to GND (internal pull-up)
const uint8_t PIN_LED       = LED_BUILTIN;

// ---------------------------------------------------------------- settings
const bool     READY_ACTIVE_HIGH    = true;   // invert if the Zaber output is open-collector w/ pull-up
const bool     DONE_ACTIVE_HIGH     = true;
const bool     USE_EXPOSING_INPUT   = true;   // false: wait EXPOSURE_FALLBACK_US instead
const bool     EXPOSING_ACTIVE_HIGH = false;  // opto output with pull-up usually reads LOW when active
const uint32_t TRIG_PULSE_US        = 100;    // trigger pulse width
const uint32_t EXPOSURE_FALLBACK_US = 20000;  // >= exposure time + readout margin
const uint32_t MOVE_TIMEOUT_MS      = 10000;  // longest expected move + settle
const uint32_t ACK_TIMEOUT_MS       = 1000;
const uint32_t EXPOSE_TIMEOUT_MS    = 2000;
const bool     AUTO_CONTINUE        = true;   // multi-pass: continue when the PC re-arms (DONE -> low)
const uint32_t REARM_TIMEOUT_MS     = 60000;  // how long to wait for the next pass

// ---------------------------------------------------------------- helpers
static inline bool readyActive()    { return digitalRead(PIN_READY) == (READY_ACTIVE_HIGH ? HIGH : LOW); }
static inline bool doneActive()     { return digitalRead(PIN_DONE)  == (DONE_ACTIVE_HIGH ? HIGH : LOW); }
static inline bool exposingActive() { return digitalRead(PIN_EXPOSING) == (EXPOSING_ACTIVE_HIGH ? HIGH : LOW); }

static bool abortRequested() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == 'X' || c == 'x') return true;
  }
  return false;
}

// wait until cond() == want; returns false on timeout / abort
template <typename F>
static bool waitFor(F cond, bool want, uint32_t timeout_ms) {
  uint32_t t0 = millis();
  while (cond() != want) {
    if (millis() - t0 > timeout_ms) return false;
    if (abortRequested()) return false;
  }
  return true;
}

enum Result { OK, FINISHED, FAILED };

static Result capturePosition(uint32_t index) {
  digitalWrite(PIN_STEP, HIGH);                                    // 1
  uint32_t t0 = millis();                                          // 2
  while (!readyActive()) {
    if (doneActive()) { digitalWrite(PIN_STEP, LOW); return FINISHED; }
    if (millis() - t0 > MOVE_TIMEOUT_MS || abortRequested()) {
      Serial.print(F("ERR timeout waiting READY at ")); Serial.println(index);
      digitalWrite(PIN_STEP, LOW);
      return FAILED;
    }
  }
  digitalWrite(PIN_TRIG, HIGH);                                    // 3
  delayMicroseconds(TRIG_PULSE_US);
  digitalWrite(PIN_TRIG, LOW);

  if (USE_EXPOSING_INPUT) {                                        // 4
    if (!waitFor(exposingActive, true, 50) ||                      //   exposure started
        !waitFor(exposingActive, false, EXPOSE_TIMEOUT_MS)) {      //   exposure finished
      Serial.print(F("WARN no ExposureActive signal at ")); Serial.println(index);
      delayMicroseconds(EXPOSURE_FALLBACK_US);
    }
  } else {
    delayMicroseconds(EXPOSURE_FALLBACK_US);
  }

  digitalWrite(PIN_STEP, LOW);                                     // 5
  if (!waitFor(readyActive, false, ACK_TIMEOUT_MS)) {              // 6
    Serial.print(F("ERR no READY ack at ")); Serial.println(index);
    return FAILED;
  }
  return OK;
}

static void runSequence() {
  Serial.println(F("RUN start"));
  digitalWrite(PIN_LED, HIGH);
  uint32_t n = 0, pass = 1, t0 = millis();
  if (readyActive()) {
    Serial.println(F("ERR READY already active - is the controller armed and idle?"));
  }
  for (;;) {
    Result r = capturePosition(n);
    if (r == OK) {
      ++n;
      if (n % 10 == 0) { Serial.print(F("FRAME ")); Serial.println(n); }
    } else if (r == FINISHED) {
      Serial.print(F("PASS ")); Serial.print(pass); Serial.print(F(" done, frames so far: ")); Serial.println(n);
      // multi-pass: wait for the PC to change the filter and re-arm (DONE goes low again)
      if (AUTO_CONTINUE && waitFor(doneActive, false, REARM_TIMEOUT_MS)) {
        ++pass;
        Serial.print(F("PASS ")); Serial.print(pass); Serial.println(F(" start"));
        continue;
      }
      Serial.print(F("RUN done, frames: ")); Serial.print(n);
      Serial.print(F(", passes: ")); Serial.print(pass);
      Serial.print(F(", seconds: ")); Serial.println((millis() - t0) / 1000.0);
      break;
    } else {
      Serial.print(F("RUN aborted after ")); Serial.println(n);
      break;
    }
  }
  digitalWrite(PIN_STEP, LOW);
  digitalWrite(PIN_LED, LOW);
}

void setup() {
  pinMode(PIN_STEP, OUTPUT);  digitalWrite(PIN_STEP, LOW);
  pinMode(PIN_TRIG, OUTPUT);  digitalWrite(PIN_TRIG, LOW);
  pinMode(PIN_READY, INPUT);
  pinMode(PIN_DONE, INPUT);
  pinMode(PIN_EXPOSING, INPUT_PULLUP);
  pinMode(PIN_START, INPUT_PULLUP);
  pinMode(PIN_LED, OUTPUT);
  Serial.begin(115200);
  Serial.println(F("WellScan MCU ready - press START or send 'S'"));
}

void loop() {
  bool start = digitalRead(PIN_START) == LOW;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == 'S' || c == 's') start = true;
  }
  if (start) {
    delay(30);                                   // debounce
    runSequence();
    while (digitalRead(PIN_START) == LOW) {}     // wait for button release
  }
}
