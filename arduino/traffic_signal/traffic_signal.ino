// TrafficMonitor IoT: Uno R3, USB Serial at 9600 baud.
// Single-Axis 6-State FSM (1 central millis() clock; never concurrent greens in AUTO).
// A: red D2, yellow D3, green D4. B: red D5, yellow D6, green D7.
// Commands:
//   STATUS
//   AUTO <greenA> <yellowA> <allRedAfterA> <greenB> <yellowB> <allRedAfterB> [CYCLE|NOW|RESET]
//   MANUAL <A_GREEN|A_YELLOW|ALL_RED_AFTER_A|B_GREEN|B_YELLOW|ALL_RED_AFTER_B|ALL_RED|ALL_YELLOW>
// Response (12 tokens):
//   STATE <phase> <a_rem_ms> <b_rem_ms> <greenA> <yellowA> <allRedAfterA> <greenB> <yellowB> <allRedAfterB> <mode> <pending>
#include <stdio.h>
#include <string.h>

const byte pins[] = {2, 3, 4, 5, 6, 7};
const char *phases[] = {
  "A_GREEN", "A_YELLOW", "ALL_RED_AFTER_A",
  "B_GREEN", "B_YELLOW", "ALL_RED_AFTER_B",
  "ALL_RED", "ALL_YELLOW"
};
enum Phase {
  A_GREEN, A_YELLOW, ALL_RED_AFTER_A,
  B_GREEN, B_YELLOW, ALL_RED_AFTER_B,
  ALL_RED, ALL_YELLOW
};
enum RoadColor { COLOR_RED, COLOR_YELLOW, COLOR_GREEN };
const byte PHASE_COUNT = 8;

struct SignalCfg {
  unsigned int greenA;
  unsigned int yellowA;
  unsigned int allRedAfterA;
  unsigned int greenB;
  unsigned int yellowB;
  unsigned int allRedAfterB;
};

enum AutoApplyMode { APPLY_CYCLE, APPLY_NOW, APPLY_RESET };
void applyAutoConfig(const SignalCfg &cfg, AutoApplyMode mode, unsigned long now);

struct FsmStep {
  Phase phase;
  byte roadIndex; // 0 = A, 1 = B
  RoadColor color;
  unsigned long startMs;
  unsigned long endMs;
  unsigned long durationMs;
};

SignalCfg activeCfg = {15, 3, 2, 15, 3, 2}; // Standalone default: 40s cycle
SignalCfg pendingCfg = {15, 3, 2, 15, 3, 2};
bool hasPendingCfg = false;

FsmStep steps[6];
byte stepCount = 0;
byte currentStepIdx = 0;
unsigned long totalCycleMs = 40000UL;
unsigned long greenStartMs[2] = {0UL, 20000UL};
unsigned long cycleStartMs = 0UL;
unsigned long stepEndMs = 0UL;

Phase phase = A_GREEN;
Phase pendingPhase = ALL_RED;
bool automatic = true;
bool transitioning = false;
unsigned long phaseStarted = 0UL;

const unsigned long clearanceMs = 500UL;
const unsigned long yellowFlashMs = 500UL;

// Safe handoff before a forced AUTO restart, e.g. B_GREEN -> B_YELLOW ->
// ALL_RED_AFTER_B -> A_GREEN. The cleanup uses the NEW configuration's yellow
// and all-red-after values; the manual clearanceMs (500 ms) stays separate.
struct PreludeStep {
  Phase phase;
  unsigned long durationMs;
};
PreludeStep prelude[2];
byte preludeCount = 0;
byte preludeIdx = 0;
unsigned long preludeBoundaryMs = 0UL;
Phase preludeResumePhase = A_GREEN;
char command[96];
byte commandLength = 0;
bool lineOverflow = false;
bool lastYellowFlashOn = false;

void roadsForPhase(Phase p, RoadColor &a, RoadColor &b) {
  switch (p) {
    case A_GREEN: a = COLOR_GREEN; b = COLOR_RED; break;
    case A_YELLOW: a = COLOR_YELLOW; b = COLOR_RED; break;
    case B_GREEN: a = COLOR_RED; b = COLOR_GREEN; break;
    case B_YELLOW: a = COLOR_RED; b = COLOR_YELLOW; break;
    case ALL_YELLOW: a = COLOR_YELLOW; b = COLOR_YELLOW; break;
    case ALL_RED_AFTER_A:
    case ALL_RED_AFTER_B:
    case ALL_RED:
    default: a = COLOR_RED; b = COLOR_RED; break;
  }
}

void applyRoadLamps(RoadColor a, RoadColor b, bool flashingAllYellow) {
  for (byte i = 0; i < 6; ++i) digitalWrite(pins[i], LOW);
  if (a == COLOR_RED) digitalWrite(2, HIGH);
  else if (a == COLOR_YELLOW) digitalWrite(3, HIGH);
  else digitalWrite(4, HIGH);

  if (b == COLOR_RED) digitalWrite(5, HIGH);
  else if (b == COLOR_YELLOW) digitalWrite(6, HIGH);
  else digitalWrite(7, HIGH);

  lastYellowFlashOn = flashingAllYellow;
}

void showPhase(Phase next, unsigned long now) {
  RoadColor a, b;
  roadsForPhase(next, a, b);
  phase = next;
  phaseStarted = now;
  applyRoadLamps(a, b, next == ALL_YELLOW);
}

void buildSteps(const SignalCfg &cfg) {
  unsigned long cursor = 0UL;
  stepCount = 0;

  greenStartMs[0] = cursor;
  unsigned long d = (unsigned long)cfg.greenA * 1000UL;
  steps[stepCount++] = {A_GREEN, 0, COLOR_GREEN, cursor, cursor + d, d};
  cursor += d;

  d = (unsigned long)cfg.yellowA * 1000UL;
  steps[stepCount++] = {A_YELLOW, 0, COLOR_YELLOW, cursor, cursor + d, d};
  cursor += d;

  if (cfg.allRedAfterA > 0) {
    d = (unsigned long)cfg.allRedAfterA * 1000UL;
    steps[stepCount++] = {ALL_RED_AFTER_A, 0, COLOR_RED, cursor, cursor + d, d};
    cursor += d;
  }

  greenStartMs[1] = cursor;
  d = (unsigned long)cfg.greenB * 1000UL;
  steps[stepCount++] = {B_GREEN, 1, COLOR_GREEN, cursor, cursor + d, d};
  cursor += d;

  d = (unsigned long)cfg.yellowB * 1000UL;
  steps[stepCount++] = {B_YELLOW, 1, COLOR_YELLOW, cursor, cursor + d, d};
  cursor += d;

  if (cfg.allRedAfterB > 0) {
    d = (unsigned long)cfg.allRedAfterB * 1000UL;
    steps[stepCount++] = {ALL_RED_AFTER_B, 1, COLOR_RED, cursor, cursor + d, d};
    cursor += d;
  }

  totalCycleMs = cursor;
}

bool hasPrelude() {
  return preludeIdx < preludeCount;
}

byte preludeResumeIndex() {
  for (byte i = 0; i < stepCount; ++i) {
    if (steps[i].phase == preludeResumePhase) return i;
  }
  return 0;
}

// Finish the active safe-handoff step(s), then start the new cycle atomically:
// cycleStartMs, currentStepIdx and stepEndMs always move together.
void advancePrelude(unsigned long now) {
  if (!automatic || !hasPrelude()) return;
  while (hasPrelude() && (long)(now - preludeBoundaryMs) >= 0) {
    unsigned long boundary = preludeBoundaryMs;
    preludeIdx++;
    if (hasPrelude()) {
      preludeBoundaryMs = boundary + prelude[preludeIdx].durationMs;
      showPhase(prelude[preludeIdx].phase, boundary);
    } else {
      preludeCount = 0;
      preludeIdx = 0;
      currentStepIdx = preludeResumeIndex();
      cycleStartMs = boundary - steps[currentStepIdx].startMs;
      stepEndMs = boundary + steps[currentStepIdx].durationMs;
      showPhase(steps[currentStepIdx].phase, boundary);
    }
  }
}

void advanceFsm(unsigned long now) {
  if (!automatic || transitioning || hasPrelude() || stepCount == 0) return;
  bool changed = false;
  // Compare with signed difference so millis() wrap-around remains safe.
  while ((long)(now - stepEndMs) >= 0) {
    unsigned long boundary = stepEndMs;
    if (currentStepIdx + 1 < stepCount) {
      currentStepIdx++;
    } else {
      // End of cycle: seamlessly apply pendingCfg if queued.
      if (hasPendingCfg) {
        activeCfg = pendingCfg;
        hasPendingCfg = false;
        buildSteps(activeCfg);
      }
      currentStepIdx = 0;
      cycleStartMs = boundary;
    }
    stepEndMs = boundary + steps[currentStepIdx].durationMs;
    changed = true;
  }
  if (changed && steps[currentStepIdx].phase != phase) {
    showPhase(steps[currentStepIdx].phase, now);
  }
}

// Build the pre-new-cycle handoff when the current lamp conflicts with steps[0].
// Uses the NEW configuration's yellow and all-red-after values only; the manual
// clearanceMs protection is a separate mechanism and is never added here.
byte buildSafePrelude(
    Phase prevPhase,
    bool wasAuto,
    unsigned long prevStepStartMs,
    unsigned long prevStepDurationMs,
    unsigned long now) {
  preludeCount = 0;
  if (prevPhase == steps[0].phase) return 0;
  bool isGreen = (prevPhase == A_GREEN || prevPhase == B_GREEN);
  bool isYellow = (prevPhase == A_YELLOW || prevPhase == B_YELLOW);
  if (!isGreen && !isYellow) return 0;
  byte road = (prevPhase == A_GREEN || prevPhase == A_YELLOW) ? 0 : 1;
  if (isGreen && road == 0) return 0;

  unsigned long yellowMs;
  if (isGreen) {
    yellowMs = (unsigned long)(road == 0 ? activeCfg.yellowA : activeCfg.yellowB) * 1000UL;
  } else if (wasAuto) {
    // Timed yellow: finish only the remainder of that step.
    unsigned long elapsed = now - prevStepStartMs;
    yellowMs = elapsed >= prevStepDurationMs ? 0UL : prevStepDurationMs - elapsed;
  } else {
    // Manual yellow has no deadline: finish one configured yellow for that route.
    yellowMs = (unsigned long)(road == 0 ? activeCfg.yellowA : activeCfg.yellowB) * 1000UL;
  }
  if (yellowMs > 0UL && preludeCount < 2) {
    prelude[preludeCount].phase = road == 0 ? A_YELLOW : B_YELLOW;
    prelude[preludeCount].durationMs = yellowMs;
    preludeCount++;
  }
  unsigned int allRedAfter = road == 0 ? activeCfg.allRedAfterA : activeCfg.allRedAfterB;
  if (allRedAfter > 0 && preludeCount < 2) {
    prelude[preludeCount].phase = road == 0 ? ALL_RED_AFTER_A : ALL_RED_AFTER_B;
    prelude[preludeCount].durationMs = (unsigned long)allRedAfter * 1000UL;
    preludeCount++;
  }
  return preludeCount;
}

void applyAutoConfig(const SignalCfg &cfg, AutoApplyMode mode, unsigned long now) {
  if (automatic && !transitioning) {
    advancePrelude(now);
    advanceFsm(now);
  }

  // A safe handoff is already running: update the target config, keep its wait.
  if (hasPrelude()) {
    if (mode == APPLY_CYCLE) {
      pendingCfg = cfg;
      hasPendingCfg = true;
    } else {
      activeCfg = cfg;
      hasPendingCfg = false;
      buildSteps(activeCfg);
      if (mode == APPLY_RESET) preludeResumePhase = A_GREEN;
    }
    return;
  }

  if (automatic && !transitioning && mode == APPLY_CYCLE) {
    pendingCfg = cfg;
    hasPendingCfg = true;
    return;
  }

  bool wasAuto = automatic && !transitioning && stepCount > 0;
  Phase prevPhase = phase;
  bool activeClearance = wasAuto && (prevPhase == ALL_RED_AFTER_A || prevPhase == ALL_RED_AFTER_B);
  unsigned long clearanceEndMs = stepEndMs;
  if (transitioning) {
    clearanceEndMs = phaseStarted + clearanceMs;
    activeClearance = (long)(clearanceEndMs - now) > 0;
  }
  unsigned long prevStepStartMs = 0UL;
  unsigned long prevStepDurationMs = 0UL;
  if (wasAuto) {
    prevStepStartMs = cycleStartMs + steps[currentStepIdx].startMs;
    prevStepDurationMs = steps[currentStepIdx].durationMs;
  }

  activeCfg = cfg;
  hasPendingCfg = false;
  automatic = true;
  transitioning = false;
  buildSteps(activeCfg);
  preludeCount = 0;
  preludeIdx = 0;
  preludeResumePhase = A_GREEN;

  if (activeClearance) {
    // Keep the already active clearance even when the new config sets it to zero.
    prelude[0] = {prevPhase, clearanceEndMs - now};
    preludeCount = 1;
    preludeBoundaryMs = clearanceEndMs;
    if (mode == APPLY_NOW && prevPhase == ALL_RED_AFTER_A) preludeResumePhase = B_GREEN;
    return;
  }

  if (!wasAuto || mode == APPLY_RESET || mode == APPLY_CYCLE) {
    byte count = buildSafePrelude(prevPhase, wasAuto, prevStepStartMs, prevStepDurationMs, now);
    if (count > 0) {
      preludeIdx = 0;
      preludeBoundaryMs = now + prelude[0].durationMs;
      showPhase(prelude[0].phase, now);
      return;
    }
    currentStepIdx = 0;
    cycleStartMs = now;
    stepEndMs = now + steps[0].durationMs;
    showPhase(steps[0].phase, now);
    return;
  }

  // Immediate safe resume: keep same FSM state if possible (clamp elapsed),
  // or advance cleanly in FSM order (never jump A_GREEN -> B_GREEN).
  unsigned long prevElapsedInStep = now - prevStepStartMs;
  byte targetIdx = 0;
  unsigned long clampedElapsed = 0UL;
  bool found = false;
  for (byte i = 0; i < stepCount; ++i) {
    if (steps[i].phase == prevPhase) {
      found = true;
      if (prevElapsedInStep < steps[i].durationMs) {
        targetIdx = i;
        clampedElapsed = prevElapsedInStep;
      } else {
        targetIdx = (i + 1) % stepCount;
        clampedElapsed = 0UL;
      }
      break;
    }
  }
  if (!found && prevPhase == ALL_RED_AFTER_A) {
    for (byte i = 0; i < stepCount; ++i) {
      if (steps[i].phase == B_GREEN) { targetIdx = i; break; }
    }
  } else if (!found && prevPhase == ALL_RED_AFTER_B) {
    targetIdx = 0;
  }

  currentStepIdx = targetIdx;
  cycleStartMs = now - (steps[targetIdx].startMs + clampedElapsed);
  stepEndMs = cycleStartMs + steps[targetIdx].endMs;
  showPhase(steps[targetIdx].phase, now);
}

void requestManualPhase(Phase next, unsigned long now) {
  // A manual clearance is already running: repeated presses must not shorten it.
  if (transitioning) return;
  // A manual command cancels any running safe handoff.
  preludeCount = 0;
  preludeIdx = 0;

  bool crossing = (phase == A_GREEN || phase == A_YELLOW) &&
                  (next == B_GREEN || next == B_YELLOW);
  crossing |= (phase == B_GREEN || phase == B_YELLOW) &&
              (next == A_GREEN || next == A_YELLOW);
  bool yellowToGreen =
      (phase == A_YELLOW && next == B_GREEN) || (phase == B_YELLOW && next == A_GREEN);

  hasPendingCfg = false;
  if (crossing && !yellowToGreen) {
    pendingPhase = next;
    transitioning = true;
    showPhase(ALL_RED, now);
  } else {
    transitioning = false;
    showPhase(next, now);
  }
}

unsigned long remainingRoadMs(byte roadIdx, unsigned long elapsed) {
  const FsmStep &cur = steps[currentStepIdx];
  if (cur.roadIndex == roadIdx && (cur.color == COLOR_GREEN || cur.color == COLOR_YELLOW)) {
    return cur.endMs > elapsed ? cur.endMs - elapsed : 0UL;
  }
  unsigned long target = greenStartMs[roadIdx];
  unsigned long rem = (target >= elapsed)
      ? (target - elapsed)
      : (totalCycleMs - (elapsed - target));
  return rem == 0UL ? totalCycleMs : rem;
}

void reportState(unsigned long now) {
  unsigned long aRem = 0UL;
  unsigned long bRem = 0UL;
  if (automatic && !transitioning) {
    advancePrelude(now);
  }
  if (transitioning) {
    unsigned long el = now - phaseStarted;
    unsigned long rem = el >= clearanceMs ? 0UL : clearanceMs - el;
    aRem = rem;
    bRem = rem;
  } else if (hasPrelude()) {
    unsigned long remainingCur = (long)(preludeBoundaryMs - now) >= 0 ? preludeBoundaryMs - now : 0UL;
    unsigned long futureMs = 0UL;
    for (byte i = preludeIdx + 1; i < preludeCount; ++i) futureMs += prelude[i].durationMs;
    unsigned long totalHandoff = remainingCur + futureMs;
    unsigned long resumeOffset = steps[preludeResumeIndex()].startMs;
    unsigned long toGreenA = (totalCycleMs + greenStartMs[0] - resumeOffset) % totalCycleMs;
    unsigned long toGreenB = (totalCycleMs + greenStartMs[1] - resumeOffset) % totalCycleMs;
    RoadColor pa, pb;
    roadsForPhase(prelude[preludeIdx].phase, pa, pb);
    aRem = (pa == COLOR_RED) ? totalHandoff + toGreenA : remainingCur;
    bRem = (pb == COLOR_RED) ? totalHandoff + toGreenB : remainingCur;
  } else if (automatic) {
    advanceFsm(now);
    unsigned long elapsed = (now - cycleStartMs) % totalCycleMs;
    aRem = remainingRoadMs(0, elapsed);
    bRem = remainingRoadMs(1, elapsed);
  }
  Serial.print(F("STATE "));
  Serial.print(phases[phase]); Serial.print(' ');
  Serial.print(aRem); Serial.print(' ');
  Serial.print(bRem); Serial.print(' ');
  Serial.print(activeCfg.greenA); Serial.print(' ');
  Serial.print(activeCfg.yellowA); Serial.print(' ');
  Serial.print(activeCfg.allRedAfterA); Serial.print(' ');
  Serial.print(activeCfg.greenB); Serial.print(' ');
  Serial.print(activeCfg.yellowB); Serial.print(' ');
  Serial.print(activeCfg.allRedAfterB); Serial.print(' ');
  Serial.print(automatic ? F("AUTO ") : F("MANUAL "));
  Serial.println(hasPendingCfg ? '1' : '0');
}

void handleCommand(char *line) {
  unsigned long now = millis();
  if (strcmp(line, "STATUS") == 0) { reportState(now); return; }

  unsigned int gA, yA, arA, gB, yB, arB;
  char modeBuf[12];
  char extra;
  if (strchr(line, '-') == NULL) {
    int count = sscanf(
      line, "AUTO %u %u %u %u %u %u %11s %c",
      &gA, &yA, &arA, &gB, &yB, &arB, modeBuf, &extra
    );
    bool validMode = (count == 6) ||
                     (count == 7 && (strcmp(modeBuf, "CYCLE") == 0 ||
                                     strcmp(modeBuf, "NOW") == 0 ||
                                     strcmp(modeBuf, "RESET") == 0));
    if (validMode &&
        gA >= 1 && gA <= 300 && gB >= 1 && gB <= 300 &&
        yA >= 1 && yA <= 30 && yB >= 1 && yB <= 30 &&
        arA <= 60 && arB <= 60) {
      AutoApplyMode applyMode = APPLY_CYCLE;
      if (count == 7) {
        if (strcmp(modeBuf, "NOW") == 0) applyMode = APPLY_NOW;
        else if (strcmp(modeBuf, "RESET") == 0) applyMode = APPLY_RESET;
      }
      SignalCfg cfg = {gA, yA, arA, gB, yB, arB};
      applyAutoConfig(cfg, applyMode, now);
      reportState(now);
      return;
    }
  }

  if (strncmp(line, "MANUAL ", 7) == 0) {
    for (byte i = 0; i < PHASE_COUNT; ++i) {
      if (strcmp(line + 7, phases[i]) == 0) {
        automatic = false;
        requestManualPhase((Phase)i, now);
        reportState(now);
        return;
      }
    }
  }
  Serial.println(F("ERROR invalid_command"));
}

void setup() {
  for (byte i = 0; i < 6; ++i) { pinMode(pins[i], OUTPUT); digitalWrite(pins[i], LOW); }
  unsigned long now = millis();
  buildSteps(activeCfg);
  currentStepIdx = 0;
  cycleStartMs = now;
  stepEndMs = now + steps[0].durationMs;
  showPhase(steps[0].phase, now);
  Serial.begin(9600);
}

void loop() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      if (!lineOverflow) {
        command[commandLength] = '\0';
        if (commandLength && command[commandLength - 1] == '\r') command[--commandLength] = '\0';
        handleCommand(command);
      }
      lineOverflow = false;
      commandLength = 0;
    } else if (lineOverflow) {
      // Drop characters until newline resyncs.
    } else if (commandLength < sizeof(command) - 1) {
      command[commandLength++] = c;
    } else {
      commandLength = 0;
      lineOverflow = true;
      Serial.println(F("ERROR command_too_long"));
    }
  }
  unsigned long now = millis();
  if (phase == ALL_YELLOW && !transitioning) {
    unsigned long elapsed = now - phaseStarted;
    bool lampsOn = (elapsed / yellowFlashMs) % 2 == 0;
    if (lampsOn != lastYellowFlashOn) {
      digitalWrite(3, lampsOn ? HIGH : LOW);
      digitalWrite(6, lampsOn ? HIGH : LOW);
      lastYellowFlashOn = lampsOn;
    }
  }
  if (transitioning && (long)(now - (phaseStarted + clearanceMs)) >= 0) {
    transitioning = false;
    showPhase(pendingPhase, now);
  } else if (automatic && !transitioning) {
    advancePrelude(now);
    advanceFsm(now);
  }
}
