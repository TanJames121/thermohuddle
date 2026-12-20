#pragma once
#include <math.h>

// Divider fraction = measured ADC voltage / module voltage.
// RL is the effective load including any parallel divider path.
inline float relativeNH3(float adc, float rl, float r0, float fraction) {
  if (!(adc > 0 && adc < 3.3f && rl > 0 && r0 > 0 && fraction > 0 && fraction < 1)) return NAN;
  const float v = adc / fraction;
  if (!(v > 0.01f && v < 4.99f)) return NAN;
  const float ratio = (5.0f - v) * rl / (v * r0);
  if (!isfinite(ratio) || ratio <= 0) return NAN;
  const float ppm = 34.67f * powf(ratio, -3.19f);
  return isfinite(ppm) && ppm > 0 && ppm <= 10000 ? ppm : NAN;
}
