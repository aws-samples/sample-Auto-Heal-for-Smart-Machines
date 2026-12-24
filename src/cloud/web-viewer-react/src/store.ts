/**
 * Global app store (zustand) — mirrors the SmartMachines store pattern.
 * Holds the authenticated session and simple UI state shared across the AMR
 * control surface.
 */
import { create } from "zustand";
import type { Session } from "./auth";

export interface Detection {
  label: string;
  center: [number, number];
  bbox: [number, number, number, number];
  confidence?: number;
}

interface AppState {
  session: Session | null;
  setSession: (s: Session | null) => void;

  /** Latest object detections from the detect Lambda (clickable → move). */
  detections: Detection[];
  setDetections: (d: Detection[]) => void;

  /** Label of the object the operator moved to (enables the Grasp action). */
  moveTarget: string | null;
  setMoveTarget: (label: string | null) => void;
}

export const useStore = create<AppState>((set) => ({
  session: null,
  setSession: (session) => set({ session }),

  detections: [],
  setDetections: (detections) => set({ detections }),

  moveTarget: null,
  setMoveTarget: (moveTarget) => set({ moveTarget }),
}));
