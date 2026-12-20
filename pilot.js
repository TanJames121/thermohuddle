/* Read-only pilot: detections and classifier outputs are not comfort diagnoses. */
const pilotNumber = (value, low, high) => Number.isFinite(value) && value >= low && value <= high;
const pilotAudioClasses = ['Healthy', 'Noise', 'Unhealthy'];
const pilotAssessmentStates = ['UNKNOWN', 'CROWDING', 'POSSIBLE_COLD', 'POSSIBLE_HOT', 'POSSIBLE_DRAFT', 'COMFY_CANDIDATE'];
const pilotProbabilitiesValid = probabilities => !!probabilities && !Array.isArray(probabilities)
  && Object.keys(probabilities).length === 3
  && pilotAudioClasses.every(key => pilotNumber(probabilities[key], 0, 1))
  && Math.abs(pilotAudioClasses.reduce((sum, key) => sum + probabilities[key], 0) - 1) <= 0.001;
const pilotAssessmentValid = assessment => !!assessment
  && pilotAssessmentStates.includes(assessment.state) && pilotAssessmentStates.includes(assessment.candidate)
  && ['CLUSTERED', 'DISPERSED', 'ASYMMETRIC', 'EVEN', 'NO_DETECTIONS', 'INSUFFICIENT'].includes(assessment.pattern)
  && ['uncalibrated', 'warming_up', 'observation_only'].includes(assessment.status)
  && assessment.control_allowed === false && pilotNumber(assessment.window_s, 0, 86400)
  && Number.isInteger(assessment.samples) && assessment.samples >= 0 && assessment.samples <= 1000000
  && ['abnormal_vocalization', 'healthy_vocalization', 'noise', 'unavailable'].includes(assessment.audio_support)
  && typeof assessment.reason === 'string' && assessment.reason.length <= 512
  && !/[\u0000-\u001f\u007f-\u009f]/.test(assessment.reason);
const pilotSensorsValid = (sensors, now = Date.now()) => !!sensors && typeof sensors === 'object'
  && !Array.isArray(sensors) && sensors.available === true
  && ['ok', 'degraded', 'error'].includes(sensors.status)
  && (!('ts' in sensors) || (Number.isFinite(sensors.ts) && now - sensors.ts * 1000 >= -5000 && now - sensors.ts * 1000 < 30000));

window.pilotViewState = function (sample, now = Date.now()) {
  const timestamp = sample && Number.isFinite(sample.ts) ? sample.ts * 1000 : NaN;
  const age = now - timestamp;
  const fresh = Number.isFinite(age) && age >= 0 && age < 30000;
  const cameraLive = fresh && sample.cam_ok === true;
  const vision = sample && sample.vision;
  const detector = !!vision && ['PoultryVision-YOLOv11m', 'ChickDetector-YOLOv8n'].includes(vision.model)
    && vision.coordinate_system === 'uncalibrated_camera' && vision.calibrated === false
    && pilotNumber(vision.inference_ms, 0, 3600000) && pilotNumber(vision.confidence_min, 0, 1);
  const positionsValid = !!sample && Array.isArray(sample.chicks) && sample.chicks.length === sample.count
    && sample.chicks.every(point => Array.isArray(point) && point.length === 2
      && point.every(value => pilotNumber(value, -10000, 10000)));
  const count = cameraLive && Number.isInteger(sample.count) && sample.count >= 0 && sample.count <= 1000
    && (!detector || positionsValid) ? sample.count : null;
  const audio = sample && sample.audio && typeof sample.audio === 'object' && !Array.isArray(sample.audio) ? sample.audio : null;
  const audioFresh = fresh && !!audio && (!('ts' in audio)
    || (Number.isFinite(audio.ts) && now - audio.ts * 1000 >= 0 && now - audio.ts * 1000 < 30000));
  const micLive = audioFresh && pilotNumber(audio.level_db, -200, 10);
  const classifier = !!audio && audio.model === 'chicken-vocalization-classifier';
  const classifierLive = audioFresh && classifier && audio.available === true
    && [...pilotAudioClasses, 'Unknown'].includes(audio.label) && pilotProbabilitiesValid(audio.probabilities)
    && pilotNumber(audio.inference_ms, 0, 3600000);
  const probability = classifierLive && pilotAudioClasses.includes(audio.label) ? audio.probabilities[audio.label] : null;
  const mfccAudio = audioFresh && !!audio && ['QUIET', 'CALM_CHIRPING', 'DISTRESS_CHIRPING', 'AMBIENT_NOISE', 'FAN_MASKED'].includes(audio.audio_class);
  const mfccLabels = {
    DISTRESS_CHIRPING: 'Distress chirping · 16 kHz MFCC',
    CALM_CHIRPING: 'Calm chirping · 16 kHz MFCC',
    AMBIENT_NOISE: 'Ambient noise · suppressed',
    FAN_MASKED: 'Fan masked · audio paused',
    QUIET: 'Quiet brooder',
  };
  const label = classifierLive ? `${audio.label} · classifier label` : classifier ? 'Classifier unavailable / Unknown'
    : mfccAudio ? mfccLabels[audio.audio_class]
    : micLive ? ({ quiet: 'Quiet input', normal: 'Sound detected', loud: 'Loud input', distress_like: 'High-band activity' }[audio.label] || 'Sound detected') : 'Awaiting microphone';
  const audioDetail = classifierLive
    ? `${label} · ${probability === null ? 'uncertain' : `${Math.round(probability * 100)}% uncalibrated probability`} · not a health or thermal diagnosis`
    : classifier ? `${label} · not a health or thermal diagnosis`
      : mfccAudio ? `${label} · distress score ${pilotNumber(audio.distress_score, 0, 1) ? Math.round(audio.distress_score * 100) + '%' : '—'}`
      : micLive ? `${label} · heuristic, not a diagnosis` : 'Waiting for live sound samples';
  const assessment = sample && sample.assessment;
  const usableAssessment = cameraLive && detector && positionsValid && count > 0
    && pilotAssessmentValid(assessment) && assessment.samples > 0
    && !['NO_DETECTIONS', 'INSUFFICIENT'].includes(assessment.pattern);
  const candidate = usableAssessment ? assessment.candidate : 'UNKNOWN';
  // Audio-model distress flag: real classifier or 16 kHz MFCC distress evidence AND chicks detected in view,
  // so room noise with no birds can never trigger the alarm.
  const mfccDistress = mfccAudio && audio.audio_class === 'DISTRESS_CHIRPING' && count > 0;
  const distress = (classifierLive && audio.label === 'Unhealthy' && count > 0) || mfccDistress;
  const distressTitle = distress
    ? (mfccDistress
        ? `⚠ CHICK DISTRESS CHIRPING — ${pilotNumber(audio.distress_score, 0, 1) ? Math.round(audio.distress_score * 100) : 0}% 16 kHz MFCC score`
        : `⚠ UNHEALTHY VOCALIZATION — ${Math.round(audio.probabilities.Unhealthy * 100)}% classifier probability`)
    : '—';
  const distressDetail = distress
    ? (mfccDistress
        ? '16 kHz MFCC + 2–5 kHz vocalization detector flags chick distress chirping while birds are in view. Check brooder floor and heat directly.'
        : `Audio model flags Unhealthy · uncalibrated. Possible distress or illness — check the brooder directly. Not an automated diagnosis; no equipment is triggered.`)
    : '—';
  const arucoMapped = cameraLive && detector && vision.aruco_mapped === true;
  const arucoMarkers = cameraLive && detector && Array.isArray(vision.aruco_markers)
    ? vision.aruco_markers.filter(id => [0, 1, 2, 3].includes(id))
    : [];
  const arucoLabel = arucoMapped ? `Mapped (${arucoMarkers.length}/4 IDs)`
    : arucoMarkers.length > 0 ? `Partial (${arucoMarkers.length}/4 IDs)` : 'Awaiting 4 corners';
  const sensors = sample && sample.sensors;
  const sensorsLive = (fresh || (!!sensors && Number.isFinite(sensors.ts)
    && now - sensors.ts * 1000 >= -5000 && now - sensors.ts * 1000 < 30000))
    && pilotSensorsValid(sensors, now);
  return {
    fresh, cameraLive, micLive, detector, detectorModel: detector ? vision.model : null, classifierLive,
    arucoMapped, arucoMarkers, arucoLabel,
    sensorsLive,
    sensorStatus: sensorsLive ? sensors.status : null,
    ambientTempC: sensorsLive && pilotNumber(sensors.ambient_temp_c, -40, 125) ? sensors.ambient_temp_c : null,
    humidityPct: sensorsLive && pilotNumber(sensors.humidity_pct, 0, 100) ? sensors.humidity_pct : null,
    nh3Ppm: sensorsLive && pilotNumber(sensors.nh3_rel_ppm, 0, 10000) ? sensors.nh3_rel_ppm : null,
    mqVolts: sensorsLive && pilotNumber(sensors.mq137_volts, -1, 10) ? sensors.mq137_volts : null,
    mqRaw: sensorsLive && Number.isInteger(sensors.mq137_raw) ? sensors.mq137_raw : null,
    mqAlert: sensorsLive && typeof sensors.mq137_do_alert === 'boolean' ? sensors.mq137_do_alert : false,
    fanOn: sensorsLive && typeof sensors.fan_on === 'boolean' ? sensors.fan_on : null,
    age: Number.isFinite(age) ? Math.max(0, Math.floor(age / 1000)) : null,
    count, candidate, assessmentState: 'UNKNOWN', controlAllowed: false,
    distress, distressTitle, distressDetail,
    assessmentTitle: `${candidate} · unvalidated candidate`,
    assessmentDetail: usableAssessment
      ? `${assessment.pattern} · ${assessment.status} · ${assessment.samples} samples / ${assessment.window_s}s. Model note (unvalidated): ${assessment.reason}`
      : 'UNKNOWN: no fresh, valid chicken-detection assessment. No comfort inference is available.',
    cameraLabel: !cameraLive ? 'Waiting for a valid camera sample' : detector
      ? `Chicken detections · ${vision.model === 'ChickDetector-YOLOv8n' ? 'YOLOv8n' : 'YOLOv11m'} · uncalibrated` : 'Motion regions · not a chick count',
    level: micLive ? audio.level_db.toFixed(1) : null,
    peak: micLive && pilotNumber(audio.peak_hz, 0, 96000) ? Math.round(audio.peak_hz) : null,
    label, audioDetail,
    title: cameraLive && micLive ? 'Eyes & ears online' : cameraLive ? 'Camera online · mic waiting' : micLive ? 'Mic online · camera waiting' : 'Waiting for the brooder',
  };
};

window.PILOT_SAMPLE = null;
window.PILOT_AUDIO = [];
let pilotLastKey = '', pilotLastPaint = 0;
window.ingestPilotSample = function (sample) {
  if (!sample || !Number.isFinite(sample.ts) || sample.ts * 1000 > Date.now() || typeof sample.cam_ok !== 'boolean') return;
  // Older packets and retained messages must not overwrite newer observations.
  if (window.PILOT_SAMPLE && sample.ts < window.PILOT_SAMPLE.ts) return;
  const prevSensors = window.PILOT_SAMPLE && window.PILOT_SAMPLE.sensors;
  const keepSensors = !sample.sensors && prevSensors && pilotSensorsValid(prevSensors, Date.now());
  window.PILOT_SAMPLE = keepSensors ? { ...sample, sensors: prevSensors } : sample;
  const state = window.pilotViewState(window.PILOT_SAMPLE);
  const key = `${sample.boot_id || ''}:${sample.seq || ''}:${sample.ts}`;
  if (state.micLive && key !== pilotLastKey) {
    pilotLastKey = key;
    window.PILOT_AUDIO.push(sample.audio.level_db);
    if (window.PILOT_AUDIO.length > 36) window.PILOT_AUDIO.shift();
    const chart = document.getElementById('audio-chart');
    chart.replaceChildren(...window.PILOT_AUDIO.map(level => {
      const bar = document.createElement('span');
      bar.style.height = `${Math.max(4, Math.min(100, (level + 70) / 70 * 100))}%`;
      bar.title = `${level.toFixed(1)} dBFS`;
      return bar;
    }));
  }
  pilotLastPaint = 0;
};

window.ingestEsp32Sensors = function (raw, now = Date.now()) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return;
  const src = raw.sensors && typeof raw.sensors === 'object' ? raw.sensors : raw;
  const ts = Number.isFinite(src.ts) ? src.ts : (Number.isFinite(raw.ts) ? raw.ts : now / 1000);
  const status = ['ok', 'degraded', 'error'].includes(src.status) ? src.status : 'ok';
  const temp = src.ambient_temp_c !== undefined ? src.ambient_temp_c : src.temp_air;
  const hum = src.humidity_pct !== undefined ? src.humidity_pct : src.rh;
  const nh3 = src.nh3_rel_ppm !== undefined ? src.nh3_rel_ppm : src.nh3_ppm;
  const sensors = {
    available: true,
    status,
    ts,
    ambient_temp_c: pilotNumber(temp, -40, 125) ? temp : null,
    humidity_pct: pilotNumber(hum, 0, 100) ? hum : null,
    mq137_raw: Number.isInteger(src.mq137_raw) ? src.mq137_raw : null,
    mq137_volts: pilotNumber(src.mq137_volts, -1, 10) ? src.mq137_volts : null,
    nh3_rel_ppm: pilotNumber(nh3, 0, 10000) ? nh3 : null,
    mq137_do_alert: typeof src.mq137_do_alert === 'boolean' ? src.mq137_do_alert : false,
    fan_on: !src.observation_only && typeof src.fan_on === 'boolean' ? src.fan_on : null,
  };
  if (window.PILOT_SAMPLE && typeof window.PILOT_SAMPLE === 'object') {
    window.PILOT_SAMPLE = { ...window.PILOT_SAMPLE, sensors };
  } else {
    window.PILOT_SAMPLE = { ts: 0, cam_ok: false, count: 0, chicks: [], sensors };
  }
  pilotLastPaint = 0;
  if (typeof window.renderPilot === 'function') window.renderPilot();
};

window.renderPilot = function () {
  const now = Date.now();
  if (now - pilotLastPaint < 250) return;
  pilotLastPaint = now;
  const view = window.pilotViewState(window.PILOT_SAMPLE, now);
  const put = (id, text) => { const e = document.getElementById(id); if (e && e.textContent !== String(text)) e.textContent = text; };
  const zones = view.fresh && window.PILOT_SAMPLE && window.PILOT_SAMPLE.zones;
  const zoneRows = zones ? Array.from('ABCD', (z, i) =>
    `${z}: ${zones.counts && zones.counts[i] !== undefined ? zones.counts[i] : '—'} visible / ${zones.floors && zones.floors[i] !== null && zones.floors[i] !== undefined ? zones.floors[i] : '—'} °C`) : [];
  if (zones) {
    zoneRows.push(`${zones.visible ?? '—'}/${zones.flock} visible`, `Lamp request: ${zones.heat}`);
    if (zones.alerts && zones.alerts.length) zoneRows.push(`Inspect: ${zones.alerts.join(', ')}`);
    else if (zones.watching && zones.watching.length) zoneRows.push(`Rechecking: ${zones.watching.join(', ')}`);
  }
  put('zone-values', zoneRows.join(' · ') || 'Awaiting four-zone sample');
  put('subtitle', 'BEHAVIORAL COMFORT LAB');
  put('sbstate', navigator.onLine ? view.title : 'Offline · last observation');
  document.getElementById('sbstate').style.color = 'var(--ink)';
  const dot = document.getElementById('sbdot');
  dot.style.background = navigator.onLine && view.cameraLive && view.micLive ? 'var(--green)' : 'var(--amber)';
  dot.style.boxShadow = navigator.onLine && view.cameraLive && view.micLive
    ? '0 0 0 5px var(--green-soft)'
    : '0 0 0 5px var(--amber-soft)';
  put('sbsub', !navigator.onLine ? 'Cached observation only. Reconnect for live updates.' : view.fresh ? 'Observation only. Thermal sensing comes next.' : location.protocol === 'https:' ? 'No fresh cloud observations. Check the Pi and cloud bridge.' : 'No fresh telemetry. Check the Pi or connect MQTT.');
  put('sbtemp', view.age === null ? '—' : `${view.age}s`);
  put('signal-count', view.count === null ? '—' : view.count);
  put('signal-level', view.level === null ? '—' : view.level);
  put('signal-camera-state', view.cameraLabel);
  put('signal-mic-state', view.label);
  put('audio-level', view.level === null ? '—' : view.level);
  put('audio-peak', view.peak === null ? 'Peak —' : `Peak ${view.peak} Hz`);
  put('audio-label', view.audioDetail);
  put('audio-window', `${window.PILOT_AUDIO.length} received samples`);
  document.getElementById('audio-chart').style.opacity = view.micLive ? '1' : '.25';
  put('camera-source', view.cameraLive ? 'NoIR camera · receiving' : 'NoIR camera · waiting');
  put('vplabel', view.cameraLive ? `CAMERA POSITIONS / ${view.count === null ? '—' : view.count} ${view.detector ? 'DETECTIONS' : 'REGIONS'}` : 'SPATIAL VIEW / WAITING');
  document.getElementById('viewport').setAttribute('aria-label', view.detector
    ? 'Uncalibrated camera chicken detections; not physical floor coordinates'
    : 'Interactive spatial view of camera-derived motion regions');
  const keyLabel = document.querySelector('.view-key');
  if (keyLabel) keyLabel.textContent = view.detector ? 'Chicken detections' : 'Motion regions';
  const countLabel = document.getElementById('m-count').parentElement.querySelector('.k');
  if (countLabel) countLabel.textContent = view.detector ? 'detections' : 'motion regions';
  put('transport-state', !navigator.onLine ? 'Offline · cached observation' : view.fresh ? (window.__mqttLive ? 'Cloud MQTT · receiving' : window.__pilotSource === 'cloud' ? 'Cloud feed · auto-updating' : 'Pi JSON · receiving') : 'No fresh observations');
  put('sample-state', view.age === null ? 'Waiting for a sample' : `Last sample ${view.age}s ago`);
  const validStats = view.cameraLive && view.count > 1 && typeof sim !== 'undefined' && sim.stats;
  const stats = validStats ? sim.stats : null;
  put('m-nnd', stats ? stats.nnd.toFixed(1) : '—');
  put('m-ent', stats ? stats.entropyN.toFixed(2) : '—');
  put('m-r', stats ? stats.clarkEvans.toFixed(2) : '—');
  put('m-count', view.count === null ? '—' : view.count);
  put('m-cell', stats ? `${Math.round(stats.cellFrac * 100)}%` : '—');
  put('m-set', '—'); put('m-duty', 'Off'); put('m-nh3', '—');
  const cls = (id, name, on) => { const e = document.getElementById(id); if (e && e.classList) e.classList.toggle(name, !!on); };
  put('esp32-status-badge', view.sensorsLive ? (view.sensorStatus === 'ok' ? 'ESP32 · LIVE' : `ESP32 · ${view.sensorStatus.toUpperCase()}`) : 'ESP32 · WAITING');
  put('esp32-temp-val', view.ambientTempC !== null ? `${view.ambientTempC.toFixed(1)} °C` : '—');
  put('esp32-hum-val', view.humidityPct !== null ? `${view.humidityPct.toFixed(1)} %` : '—');
  put('esp32-nh3-val', view.nh3Ppm !== null ? `${view.nh3Ppm.toFixed(2)} ppm` : '—');
  put('esp32-nh3-sub', view.mqVolts !== null ? `ADS1115 ${view.mqVolts.toFixed(3)}V${view.mqAlert ? ' · DO ALERT' : ''}` : 'MQ-137 · ADS1115 A0');
  put('esp32-fan-val', view.fanOn === null ? '—' : view.fanOn ? 'ON' : 'OFF');
  put('sensor-aruco-state', view.arucoLabel);
  put('sensor-dht-state', view.ambientTempC !== null && view.humidityPct !== null ? `${view.ambientTempC.toFixed(1)}°C · ${view.humidityPct.toFixed(0)}% RH` : view.sensorsLive ? 'Sensor degraded' : 'Not connected');
  put('sensor-mq-state', view.nh3Ppm !== null ? `${view.nh3Ppm.toFixed(2)} ppm${view.mqAlert ? ' · ALERT' : ''}` : view.sensorsLive ? 'Sensor error' : 'Not connected');
  put('sensor-fan-state', view.fanOn !== null ? (view.fanOn ? 'Relay ON' : 'Standby (OFF)') : 'Not connected');
  cls('esp32-status-badge', 'live', view.sensorsLive && view.sensorStatus === 'ok');
  cls('esp32-status-badge', 'warn', view.sensorsLive && view.sensorStatus !== 'ok');
  cls('sensor-aruco-state', 'live', view.arucoMapped);
  cls('sensor-aruco-state', 'warn', !view.arucoMapped && view.arucoMarkers.length > 0);
  cls('sensor-dht-state', 'live', view.ambientTempC !== null);
  cls('sensor-dht-state', 'warn', view.sensorsLive && view.ambientTempC === null);
  cls('sensor-mq-state', 'live', view.nh3Ppm !== null && !view.mqAlert);
  cls('sensor-mq-state', 'warn', view.mqAlert || (view.sensorsLive && view.nh3Ppm === null));
  cls('sensor-fan-state', 'live', view.fanOn === true);
  put('aruco-hud-text', view.arucoMapped
    ? 'ARUCO 4×4 · BOX MAPPED (4/4 CORNERS)'
    : view.arucoMarkers.length > 0
      ? `ARUCO 4×4 · PARTIAL (${view.arucoMarkers.length}/4 CORNERS)`
      : 'ARUCO 4×4 · AWAITING CORNERS [0–3]');
  put('aruco-status-badge', view.arucoMapped
    ? 'HOMOGRAPHY LOCKED'
    : view.arucoMarkers.length > 0 ? `PARTIAL ${view.arucoMarkers.length}/4` : 'AWAITING TAGS');
  cls('aruco-hud', 'live', view.arucoMapped);
  cls('aruco-hud', 'warn', !view.arucoMapped && view.arucoMarkers.length > 0);
  cls('aruco-status-badge', 'live', view.arucoMapped);
  cls('aruco-status-badge', 'warn', !view.arucoMapped && view.arucoMarkers.length > 0);
  const arucoTags = [
    [0, 'TL', '(-50,-50)'],
    [1, 'TR', '(+50,-50)'],
    [2, 'BL', '(-50,+50)'],
    [3, 'BR', '(+50,+50)'],
  ];
  for (const [id, corner, coords] of arucoTags) {
    const detected = view.arucoMarkers.includes(id);
    cls(`aruco-tag-${id}`, 'live', detected);
    put(`aruco-tag-${id}`, detected ? `ID ${id} · ${corner} · ✓ DETECTED` : `ID ${id} · ${corner} ${coords}`);
  }
  const pts = view.cameraLive && window.PILOT_SAMPLE && Array.isArray(window.PILOT_SAMPLE.chicks)
    ? window.PILOT_SAMPLE.chicks : [];
  let closePairs = 0;
  const clusteredSet = new Set();
  for (let i = 0; i < pts.length; i++) {
    for (let j = i + 1; j < pts.length; j++) {
      if (Array.isArray(pts[i]) && Array.isArray(pts[j]) && pts[i].length === 2 && pts[j].length === 2) {
        if (Math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) < 14) {
          closePairs++;
          clusteredSet.add(i);
          clusteredSet.add(j);
        }
      }
    }
  }
  const clumpState = !view.cameraLive || pts.length === 0 ? 'Waiting'
    : pts.length < 2 ? 'Single bird'
    : closePairs >= Math.max(2, Math.floor(pts.length * 0.45)) || (stats && stats.clarkEvans < 0.72) ? 'CLUMPING'
    : closePairs > 0 ? 'MODERATE' : 'DISPERSED';
  put('clump-state-val', clumpState);
  cls('clump-state-val', 'warn', clumpState === 'CLUMPING');
  cls('clump-state-val', 'live', clumpState === 'DISPERSED');
  put('clump-pairs-val', view.cameraLive && pts.length > 1 ? `${closePairs} (${clusteredSet.size}/${pts.length})` : '—');
  put('clump-nnd-val', stats ? `${stats.nnd.toFixed(1)} · R=${stats.clarkEvans.toFixed(2)}` : '—');
  document.getElementById('m-cellwrap').classList.remove('warn');
  document.getElementById('m-nh3').parentElement.classList.remove('warn');
  document.getElementById('crowdcard').classList.remove('show');
  document.getElementById('distresscard').classList.toggle('show', view.distress === true);
  put('distress-title', view.distressTitle);
  put('distress-sub', view.distressDetail);
  put('whyico', 'i');
  put('whyt', view.assessmentTitle);
  put('whyb', `${view.assessmentDetail} ${view.detector
    ? (view.detectorModel === 'ChickDetector-YOLOv8n'
        ? 'ChickDetector-YOLOv8n detects day-old chicks, not individual identities. Coordinates and spatial metrics are uncalibrated.'
        : 'PoultryVision-YOLOv11m detects chickens, not individual identities. Coordinates and spatial metrics are uncalibrated.')
    : 'Positions come from motion blobs, not a trained chick detector. Calibrate the floor area and scale before interpreting spatial metrics.'} Healthy is an audio class, not evidence of comfort. Health and thermal interpretation are not validated. Heater and fan control are disabled.`);
};

window.setPilotMode = function (live) {
  const zoneLabel = document.getElementById('zone-values');
  if (zoneLabel && !live) zoneLabel.textContent = 'Live probe readings unavailable in demo';
  document.body.dataset.mode = live ? 'live' : 'demo';
  document.getElementById('sbtemp-label').textContent = live ? 'sample age' : 'demo floor';
  document.getElementById('pilot-mode-name').textContent = live ? 'Camera + mic pilot' : 'Simulation · not live';
  const qLabel = document.getElementById('quick-scen-label');
  if (qLabel) qLabel.textContent = live ? 'Demo Scenarios' : 'Simulating · Switch';
  document.getElementById('observation-note').textContent = live
    ? 'Camera-derived positions, not live video. Drag to orbit; scroll to zoom.'
    : 'Simulated flock and thermal values. No hardware is controlled by this demo.';
  pilotLastPaint = 0;
};

// Respect reduced motion without stopping incoming telemetry or freshness updates.
window.addEventListener('load', () => {
  window.setPilotMode(true);
  window.renderPilot();
});
