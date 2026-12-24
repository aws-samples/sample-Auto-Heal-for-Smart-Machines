/**
 * Lidar data hook — polls S3 for the NEWEST scan0 + scan1 objects every 2s and
 * fuses them (ported from the vanilla lidar.js S3-polling model; the scans are
 * written to s3://<sharedBucket>/iot-data/auto-heal/scan{0,1}/<timestamp>.json).
 */
import { useEffect, useRef, useState } from "react";
import {
  S3Client,
  ListObjectsV2Command,
  GetObjectCommand,
  type _Object,
} from "@aws-sdk/client-s3";
import { config } from "../config";
import type { Session } from "../auth";
import { parseScanYaml, fuseLidarScans, type LaserScan } from "../util/lidar";

interface LatestScan {
  scan: LaserScan | null;
  /** Age of the newest object in seconds (client clock vs the object's ms-timestamp key). */
  ageS: number | null;
}

async function listWindow(s3: S3Client, bucket: string, prefix: string, windowMs: number): Promise<string[]> {
  // Keys are millisecond timestamps, listed in ascending order. StartAfter = now-window
  // returns everything newer than that; the NEWEST object is the LAST key. (The previous
  // code took MaxKeys=5 from a 30 s window and used the 5th, i.e. one ~20+ s old, and its
  // fallback listed only the first 1000 — the OLDEST — keys. Both showed stale scans.)
  const keys: string[] = [];
  let token: string | undefined;
  const startAfter = prefix + (Date.now() - windowMs).toString();
  do {
    const list = await s3.send(
      new ListObjectsV2Command({
        Bucket: bucket,
        Prefix: prefix,
        StartAfter: token ? undefined : startAfter,
        ContinuationToken: token,
        MaxKeys: 1000,
      }),
    );
    for (const o of list.Contents ?? []) if (o.Key) keys.push(o.Key);
    token = list.IsTruncated ? list.NextContinuationToken : undefined;
  } while (token);
  return keys;
}

async function fetchLatestScan(s3: S3Client, bucket: string, prefix: string): Promise<LatestScan> {
  // Widen the window only if nothing recent exists, so a dead feed shows an honest age
  // instead of silently serving (or hiding) old data.
  let keys: string[] = [];
  for (const windowMs of [10_000, 60_000, 600_000]) {
    keys = await listWindow(s3, bucket, prefix, windowMs);
    if (keys.length) break;
  }
  if (!keys.length) return { scan: null, ageS: null };
  const key = keys.sort()[keys.length - 1];
  const obj = await s3.send(new GetObjectCommand({ Bucket: bucket, Key: key }));
  const payload = JSON.parse((await obj.Body!.transformToString()) || "{}");
  const keyMs = parseInt(key.slice(prefix.length), 10);
  return {
    scan: parseScanYaml(payload.data || payload),
    ageS: Number.isFinite(keyMs) ? Math.max(0, (Date.now() - keyMs) / 1000) : null,
  };
}

export function useLidar(session: Session | null, active: boolean) {
  const [scan, setScan] = useState<LaserScan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [ageS, setAgeS] = useState<number | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!session || !active || !config.sharedBucket) return;
    let cancelled = false;
    const s3 = new S3Client({ region: config.region, credentials: session.credentials });

    const poll = async () => {
      try {
        const [s0, s1] = await Promise.all([
          fetchLatestScan(s3, config.sharedBucket, "iot-data/auto-heal/scan0/"),
          fetchLatestScan(s3, config.sharedBucket, "iot-data/auto-heal/scan1/"),
        ]);
        const fused = fuseLidarScans(s0.scan, s1.scan);
        if (!cancelled && fused && fused.ranges.length > 0) {
          setScan(fused);
          setError(null);
          // Report the OLDER of the two so a single dead lidar is not hidden.
          const ages = [s0.ageS, s1.ageS].filter((a): a is number => a != null);
          setAgeS(ages.length ? Math.max(...ages) : null);
        }
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      }
      if (!cancelled && active) timerRef.current = setTimeout(poll, 2000);
    };
    poll();

    return () => {
      cancelled = true;
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [session, active]);

  return { scan, error, ageS };
}
