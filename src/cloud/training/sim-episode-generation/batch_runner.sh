#!/bin/bash
# Batch runner for Isaac Sim M3Pro training episodes.
# Drives N coverage-balanced episodes: >=8 distinct goals across task families,
# 40-60% success, >=15% discrepancy (false-success hard negatives). Each episode is
# generated to disk then `aws s3 sync`ed (upload decoupled from Isaac so the
# intermittent shutdown segfault can't lose data). Writes a per-batch manifest.jsonl.
#
# Usage: batch_runner.sh <N> <batch_id> <date>
set -u
N="${1:-50}"
BATCH="${2:-sim-batch-run}"
DATE="${3:-$(date -u +%Y-%m-%d)}"
# All deployment-specific locations are env-overridable so this is portable to any
# account/instance. generate_episode.py is resolved next to THIS script by default
# (so a fresh checkout runs in-place), falling back to $SIM_DIR.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SIM_DIR="${SIM_DIR:-$SCRIPT_DIR}"
GEN="${GEN:-$SCRIPT_DIR/generate_episode.py}"
OUT="${OUT:-$HOME/sim_out}"
PYSH="${ISAAC_PYTHON:-$HOME/isaacsim/python.sh}"
AWS_REGION="${AWS_REGION:-us-east-2}"
# Default: the account/region-scoped bucket TrainingStack creates (never a bare name).
if [ -z "${TRAINING_BUCKET:-}" ]; then
  _ACCT="$(aws sts get-caller-identity --query Account --output text)" || { echo "cannot resolve the AWS account; set TRAINING_BUCKET" >&2; exit 1; }
  TRAINING_BUCKET="auto-heal-training-${_ACCT}-${AWS_REGION}"
fi
export TRAINING_BUCKET
S3BASE="s3://${TRAINING_BUCKET}/sim_episodes/dt=${DATE}"
MANIFEST="${OUT}/${BATCH}.manifest.jsonl"
LOG="${OUT}/batch.log"

mkdir -p "$OUT"; : > "$MANIFEST"; : > "$LOG"
echo "BATCH=$BATCH N=$N DATE=$DATE" | tee -a "$LOG"

# --- Coverage plan: (task_family, goal_template, pick_id, pick_color, place_id, place_color, side) ---
# 24 distinct goal specs spanning all families so a 500-episode run is genuinely diverse.
SPECS=(
  # pick_place_relative — all colors x all sides
  "pick_place_relative|pick the green cylinder and place it to the left of the red cylinder|green_cylinder|green|red_cylinder|red|left"
  "pick_place_relative|pick the blue cylinder and place it to the right of the yellow cylinder|blue_cylinder|blue|yellow_cylinder|yellow|right"
  "pick_place_relative|pick the orange cylinder and place it in front of the purple cylinder|orange_cylinder|orange|purple_cylinder|purple|front"
  "pick_place_relative|pick the cyan cylinder and place it behind the red cylinder|cyan_cylinder|cyan|red_cylinder|red|behind"
  "pick_place_relative|pick the yellow cylinder and place it to the left of the blue cylinder|yellow_cylinder|yellow|blue_cylinder|blue|left"
  "pick_place_relative|pick the purple cylinder and place it to the right of the green cylinder|purple_cylinder|purple|green_cylinder|green|right"
  "pick_place_relative|pick the red cylinder and place it in front of the cyan cylinder|red_cylinder|red|cyan_cylinder|cyan|front"
  "pick_place_relative|pick the white cylinder and place it behind the orange cylinder|white_cylinder|white|orange_cylinder|orange|behind"
  # pick_place_absolute — named destinations
  "pick_place_absolute|pick the green cylinder and place it at the drop zone|green_cylinder|green|dropzone_marker|yellow|left"
  "pick_place_absolute|pick the blue cylinder and put it in the bin|blue_cylinder|blue|bin_marker|orange|left"
  "pick_place_absolute|pick the orange cylinder and place it on the pallet|orange_cylinder|orange|pallet_marker|cyan|front"
  "pick_place_absolute|pick the cyan cylinder and place it at the staging area|cyan_cylinder|cyan|staging_marker|white|right"
  # pick_only
  "pick_only|pick up the yellow cylinder|yellow_cylinder|yellow|red_cylinder|red|left"
  "pick_only|pick up the purple cylinder|purple_cylinder|purple|blue_cylinder|blue|right"
  "pick_only|pick up the green cylinder|green_cylinder|green|orange_cylinder|orange|left"
  "pick_only|pick up the red cylinder|red_cylinder|red|cyan_cylinder|cyan|front"
  # multi_object — stacking
  "multi_object|stack the green cylinder on the blue cylinder|green_cylinder|green|blue_cylinder|blue|front"
  "multi_object|stack the yellow cylinder on the red cylinder|yellow_cylinder|yellow|red_cylinder|red|front"
  "multi_object|stack the orange cylinder on the purple cylinder|orange_cylinder|orange|purple_cylinder|purple|front"
  "multi_object|stack the cyan cylinder on the green cylinder|cyan_cylinder|cyan|green_cylinder|green|front"
  # clutter — target among distractors
  "clutter|pick the red cylinder among distractors and place it left of the green cylinder|red_cylinder|red|green_cylinder|green|left"
  "clutter|pick the blue cylinder among distractors and place it right of the yellow cylinder|blue_cylinder|blue|yellow_cylinder|yellow|right"
  "clutter|pick the purple cylinder among distractors and place it in front of the cyan cylinder|purple_cylinder|purple|cyan_cylinder|cyan|front"
  "clutter|pick the orange cylinder among distractors and place it behind the white cylinder|orange_cylinder|orange|white_cylinder|white|behind"
)

# Scenario mix per index (repeats every 10): ~50% success, ~20% discrepancy, rest failures.
# s=success d=discrepancy g=fail_missed_grasp p=fail_place_miss u=fail_unreachable
SCEN=(s s s s s d d g p u)
declare -A SMAP=( [s]=success [d]=discrepancy [g]=fail_missed_grasp [p]=fail_place_miss [u]=fail_unreachable )

ok=0; fail=0
for ((i=0; i<N; i++)); do
  spec="${SPECS[$((i % ${#SPECS[@]}))]}"
  IFS='|' read -r fam goal pid pcol qid qcol side <<< "$spec"
  sc="${SCEN[$((i % ${#SCEN[@]}))]}"; scenario="${SMAP[$sc]}"
  seed=$((1000 + i))
  echo "[$((i+1))/$N] scenario=$scenario family=$fam seed=$seed goal=\"$goal\"" | tee -a "$LOG"

  pkill -9 -f 'kit/kit' 2>/dev/null; sleep 2
  before=$(ls -d ${OUT}/sim-ep-* 2>/dev/null | wc -l)
  timeout 700 sudo -u ubuntu env HOME="$HOME" "$PYSH" "$GEN" \
    --scenario "$scenario" --task-family "$fam" --goal "$goal" \
    --pick-id "$pid" --pick-color "$pcol" --place-id "$qid" --place-color "$qcol" \
    --place-side "$side" --seed "$seed" --batch "$BATCH" --out "$OUT" \
    >> "$LOG" 2>&1

  # newest episode dir (data is written before any shutdown segfault)
  epdir=$(ls -td ${OUT}/sim-ep-* 2>/dev/null | head -1)
  if [ -z "$epdir" ] || [ ! -f "$epdir/episode.json" ]; then
    echo "  !! no episode produced" | tee -a "$LOG"; fail=$((fail+1)); continue
  fi
  epid=$(basename "$epdir")
  # sync to S3 (instance role; PutObject scoped to sim_episodes/)
  sudo -u ubuntu aws s3 sync "$epdir" "${S3BASE}/${epid}/" --region "$AWS_REGION" --only-show-errors >> "$LOG" 2>&1
  # append manifest line derived from episode.json
  python3 - "$epdir" >> "$MANIFEST" <<'PY'
import json,sys,os
d=sys.argv[1]; e=json.load(open(f"{d}/episode.json")); gt=e["sim_ground_truth"]
fam=None
try: fam=json.load(open(f"{d}/meta.json")).get("task_family")
except Exception: pass
nf=len(os.listdir(f"{d}/front_camera/frames")); ns=len(os.listdir(f"{d}/side_camera/frames"))
print(json.dumps({"episode_id":e["episode_id"],"goal":e["goal"],"task_family":fam,
 "verified_outcome":gt["verified_outcome"],"failure_mode":gt["failure_mode"],"discrepancy":gt["discrepancy"],
 "n_frames_front":nf,"n_frames_side":ns,"duration_ms":e["t_end_ms"]}))
PY
  ok=$((ok+1))
  echo "  ok[$ok] -> ${S3BASE}/${epid}/  outcome=$(python3 -c "import json;print(json.load(open('$epdir/episode.json'))['sim_ground_truth']['verified_outcome'])")" | tee -a "$LOG"
  # Free local disk once uploaded (S3 is the source of truth for the batch).
  rm -rf "$epdir"
  # Checkpoint the manifest to S3 periodically so progress is queryable mid-run.
  if (( ok % 25 == 0 )); then
    sudo -u ubuntu aws s3 cp "$MANIFEST" "${S3BASE}/${BATCH}.manifest.jsonl" --region "$AWS_REGION" --only-show-errors >> "$LOG" 2>&1
  fi
done

# Upload manifest
sudo -u ubuntu aws s3 cp "$MANIFEST" "${S3BASE}/${BATCH}.manifest.jsonl" --region "$AWS_REGION" --only-show-errors >> "$LOG" 2>&1
echo "DONE ok=$ok fail=$fail manifest=${S3BASE}/${BATCH}.manifest.jsonl" | tee -a "$LOG"
