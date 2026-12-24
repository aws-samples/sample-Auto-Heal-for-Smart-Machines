/**
 * Lidar scan parsing / fusion — ported verbatim from the vanilla lidar.js.
 * The robot publishes two ROS LaserScans (scan0, scan1) to S3 as JSON whose
 * `data` field is the ROS LaserScan YAML string. We parse both, fuse them into a
 * single [-π, π] scan, and drop only the returns that fall inside the robot's OWN
 * footprint (by position in base_link — NOT by distance from the sensor, which used to
 * hide any object within ~18 cm of a lidar, e.g. a cylinder just in front of the
 * front-right lidar). Runs of "no echo" samples (0) next to a near return are kept as
 * "shadow" points so a dark/absorbing object is shown instead of open space.
 * Keep the footprint + shadow constants in sync with the cloud gate (agentic app.py).
 */

export interface LaserScan {
  angle_min: number;
  angle_max?: number;
  angle_increment: number;
  ranges: number[];
  /** Parallel to ranges (fused scan only): true = inferred from a no-echo run. */
  shadow?: boolean[];
}

export const MAX_RANGE = 3.0; // meters
// Robot footprint in base_link (m) — matches the cloud gate / M3Pro.urdf wheel layout.
export const FOOT_FRONT = 0.135;
export const FOOT_REAR = -0.14;
export const FOOT_HALF_W = 0.125;
const SHADOW_MIN_RUN = 3; // consecutive no-echo samples treated as a possible object
const SHADOW_NEIGHBOUR_MAX = 1.0; // ...if a neighbouring return is this close (m)

/**
 * Sensor→base_link mounts for the two corner lidars, from the M3Pro URDF
 * (resources/M3Pro/urdf/M3Pro.urdf, both joints rpy=0 0 0):
 *   laser0_frame (scan0) origin xyz = (-0.11617,  0.09156, …)  → REAR-LEFT corner
 *   laser1_frame (scan1) origin xyz = ( 0.10766, -0.09078, …)  → FRONT-RIGHT corner
 *
 * The two lidars sit ~0.29 m apart diagonally. Fusing them by ANGLE ALONE (the old
 * code) ignores that offset, so a single flat wall is drawn as TWO parallel lines
 * ~0.2 m apart (observed: the "double wall on the right"). The fix fuses in CARTESIAN
 * base_link: each range is projected to a sensor-frame point, rotated by the sensor
 * yaw, TRANSLATED by the mount origin, then re-polarized in base frame. The scanners'
 * own zero-heading offset is already encoded in each scan's angle_min, so yaw here is
 * the URDF link rotation (0 for both). Keep these in sync with the URDF.
 */
interface Mount {
  x: number;
  y: number;
  yaw: number;
}
const MOUNTS: Record<"scan0" | "scan1", Mount> = {
  scan0: { x: -0.11617, y: 0.09156, yaw: 0.0 }, // laser0 = rear-left
  scan1: { x: 0.10766, y: -0.09078, yaw: 0.0 }, // laser1 = front-right
};

/** Parse a ROS LaserScan YAML string (or pass-through an already-parsed object). */
export function parseScanYaml(dataStr: unknown): LaserScan | null {
  if (typeof dataStr !== "string") {
    const obj = dataStr as { ranges?: number[] } | null;
    if (obj && obj.ranges) return obj as LaserScan;
    return null;
  }
  try {
    const result: Partial<LaserScan> = {};
    const min = dataStr.match(/angle_min:\s*([\d.\-e]+)/);
    if (min) result.angle_min = parseFloat(min[1]);
    const max = dataStr.match(/angle_max:\s*([\d.\-e]+)/);
    if (max) result.angle_max = parseFloat(max[1]);
    const inc = dataStr.match(/angle_increment:\s*([\d.\-e]+)/);
    if (inc) result.angle_increment = parseFloat(inc[1]);

    const rangesStart = dataStr.indexOf("ranges:");
    if (rangesStart === -1) return null;
    const rangesSection = dataStr.substring(rangesStart);
    const intensitiesStart = rangesSection.indexOf("intensities:");
    const rangesText =
      intensitiesStart > 0 ? rangesSection.substring(7, intensitiesStart) : rangesSection.substring(7);

    const ranges: number[] = [];
    for (const line of rangesText.split("\n")) {
      const m = line.match(/^-\s*([\d.\-e]+)/);
      if (m) ranges.push(parseFloat(m[1]));
    }
    result.ranges = ranges;
    return ranges.length > 0 ? (result as LaserScan) : null;
  } catch (e) {
    console.warn("Lidar scan parse error:", e);
    return null;
  }
}

/**
 * Project one sensor's scan into the merged base-frame polar grid.
 *
 * Each valid range becomes a point in the SENSOR frame (r,θ)→(x,y), is rotated by the
 * mount yaw and TRANSLATED by the mount origin into base_link, then re-expressed as
 * (range, bearing) in base frame and written to the nearest merged bin. This is what
 * makes the two displaced corner lidars agree on one wall instead of drawing two.
 */
function projectScanIntoMerged(
  scan: LaserScan | null,
  merged: LaserScan,
  numRanges: number,
  mount: Mount,
) {
  if (!scan || !scan.ranges) return;
  const cosY = Math.cos(mount.yaw);
  const sinY = Math.sin(mount.yaw);
  const raw = scan.ranges;
  const n = raw.length;
  const valid = (v: number) => isFinite(v) && v > 0.05 && v <= MAX_RANGE;
  // This lidar reports 0 for "no echo" (dark/absorbing or oblique surface); +inf means
  // nothing in range. Only 0/NaN are no-echo.
  const noEcho = (v: number) => !(v > 0);

  // Effective range per sample: the real return, or — for a run of >= SHADOW_MIN_RUN
  // no-echo samples next to a near return — that neighbour's range, flagged as shadow.
  const eff: (number | null)[] = new Array(n).fill(null);
  const shadow: boolean[] = new Array(n).fill(false);
  for (let i = 0; i < n; i++) if (valid(raw[i])) eff[i] = raw[i];
  for (let i = 0; i < n; ) {
    if (noEcho(raw[i])) {
      let j = i;
      while (j < n && noEcho(raw[j])) j++;
      if (j - i >= SHADOW_MIN_RUN) {
        const nb: number[] = [];
        if (i > 0 && valid(raw[i - 1])) nb.push(raw[i - 1]);
        if (j < n && valid(raw[j])) nb.push(raw[j]);
        const near = nb.filter((x) => x <= SHADOW_NEIGHBOUR_MAX);
        if (near.length) {
          const fill = Math.min(...near);
          for (let k = i; k < j; k++) {
            eff[k] = fill;
            shadow[k] = true;
          }
        }
      }
      i = j;
    } else i++;
  }

  for (let i = 0; i < n; i++) {
    const r = eff[i];
    if (r == null) continue;
    const theta = (scan.angle_min || 0) + i * (scan.angle_increment || 0.009);
    // Sensor-frame Cartesian point → rotate by mount yaw, translate by mount origin.
    const xs = r * Math.cos(theta);
    const ys = r * Math.sin(theta);
    const xb = cosY * xs - sinY * ys + mount.x;
    const yb = sinY * xs + cosY * ys + mount.y;
    // Drop only the robot's OWN body (by position), not everything near the sensor.
    if (xb >= FOOT_REAR && xb <= FOOT_FRONT && Math.abs(yb) <= FOOT_HALF_W) continue;
    const rb = Math.hypot(xb, yb);
    if (rb <= 0 || rb > MAX_RANGE) continue;
    const bearing = Math.atan2(yb, xb); // already in [-π, π]
    const idx = Math.round((bearing - merged.angle_min) / merged.angle_increment);
    if (idx >= 0 && idx < numRanges) {
      if (merged.ranges[idx] === 0 || rb < merged.ranges[idx]) {
        merged.ranges[idx] = rb;
        if (merged.shadow) merged.shadow[idx] = shadow[i];
      }
    }
  }
}

/**
 * Fuse scan0 (rear-left) + scan1 (front-right) into one base_link [-π, π] scan,
 * footprint-filtered. Fusion is done in CARTESIAN base frame using each lidar's URDF mount
 * (MOUNTS), so the ~0.29 m diagonal offset between the two corner lidars is corrected
 * — a single wall renders as ONE line, not two. A lone scan is still mount-corrected
 * so its geometry is in base frame (not the sensor corner).
 */
export function fuseLidarScans(scan0: LaserScan | null, scan1: LaserScan | null): LaserScan | null {
  if (!scan0 && !scan1) return null;

  const merged: LaserScan = {
    angle_min: -Math.PI,
    angle_max: Math.PI,
    angle_increment: 0.0058,
    ranges: [],
  };
  const numRanges = Math.ceil((merged.angle_max! - merged.angle_min) / merged.angle_increment);
  merged.ranges = new Array(numRanges).fill(0);
  merged.shadow = new Array(numRanges).fill(false);
  projectScanIntoMerged(scan0, merged, numRanges, MOUNTS.scan0);
  projectScanIntoMerged(scan1, merged, numRanges, MOUNTS.scan1);
  return merged;
}
