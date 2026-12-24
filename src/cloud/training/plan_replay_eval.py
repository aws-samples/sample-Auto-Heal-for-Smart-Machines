#!/usr/bin/env python3
"""Replay the Cosmos 3 planner on recorded planning inputs and score the plans.

Each episode recorded with the grounded planner stores its exact planning inputs
(plans[i].inputs: scene_state, kb_facts, front frame key, side-camera frame keys).
This script rebuilds the same request with the CURRENT prompt (planner.py), calls the
Cosmos 3 endpoint, and scores the result: validity (actions, arguments, sequencing) and
the golden plan properties from eval_harness (pick before relative place, no driving
while carrying). Use it to compare a prompt or model change against what production
produced, on a fixed set of real scenes.

  python3 src/cloud/training/plan_replay_eval.py --region us-east-1 --limit 20
  python3 src/cloud/training/plan_replay_eval.py --region us-east-1 --episodes golden.txt --out report.json

--episodes: a file of episode ids (one per line) to pin a frozen evaluation set.
--no-side-frames: replay with the front view only (to measure the side clip's effect).
"""

import argparse
import base64
import json
import os
import sys
import time

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "agentic"))
sys.path.insert(0, HERE)
import planner  # noqa: E402
import eval_harness  # noqa: E402

MODEL_ID = "nvidia/cosmos3-nano-reasoner"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile")
    ap.add_argument("--bucket")
    ap.add_argument("--episodes", help="file of episode ids to evaluate (frozen set)")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--no-side-frames", action="store_true")
    ap.add_argument("--no-repair", action="store_true")
    ap.add_argument("--mode", choices=("tools", "skills"), default="tools",
                    help="tools = tool-level prompt (planner.build_messages); skills = skill "
                         "planner (facts + citations + JSON schema)")
    ap.add_argument("--max-side-frames", type=int, default=1,
                    help="side frames to replay (production uses 1)")
    ap.add_argument("--out")
    args = ap.parse_args()

    import boto3
    sess = boto3.session.Session(profile_name=args.profile, region_name=args.region)
    acct = sess.client("sts").get_caller_identity()["Account"]
    bucket = args.bucket or os.environ.get("TRAINING_BUCKET") or f"auto-heal-training-{acct}-{args.region}"
    s3 = sess.client("s3")
    smr = sess.client("sagemaker-runtime")
    endpoint = sess.client("ssm").get_parameter(Name="/auto-heal/cosmos3/endpoint-name")["Parameter"]["Value"]
    wanted = set(open(args.episodes).read().split()) if args.episodes else None

    def chat(messages, schema=None, max_tokens=4096, temperature=0.2):
        body = {"model": MODEL_ID, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "plan", "schema": schema}}
        r = smr.invoke_endpoint(EndpointName=endpoint, ContentType="application/json",
                                Accept="application/json", Body=json.dumps(body).encode())
        return json.loads(r["Body"].read())["choices"][0]["message"]["content"]

    def img(key):
        if not key:
            return None
        return base64.b64encode(s3.get_object(Bucket=bucket, Key=key)["Body"].read()).decode()

    cases = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="episodes/"):
        for o in sorted(page.get("Contents", []), key=lambda x: x["Key"], reverse=True):
            k = o["Key"]
            if not k.endswith(".json") or k.count("/") != 2:
                continue
            ep = json.loads(s3.get_object(Bucket=bucket, Key=k)["Body"].read())
            if wanted is not None and ep.get("episode_id") not in wanted:
                continue
            for p in ep.get("plans") or []:
                if isinstance(p.get("inputs"), dict):
                    cases.append((ep, p))
                    break
            if wanted is None and len(cases) >= args.limit:
                break
        if wanted is None and len(cases) >= args.limit:
            break

    results = []
    for ep, prod in cases:
        inp = prod["inputs"]
        side_keys = (inp.get("side_frame_keys") or [])[-args.max_side_frames:] if args.max_side_frames else []
        side = [] if args.no_side_frames else [b for b in (img(k) for k in side_keys) if b]
        front = img(inp.get("front_frame_key"))
        t0 = time.time()
        think = ""
        parsed = None
        try:
            if args.mode == "skills":
                msgs, facts, schema = planner.build_skill_messages(
                    ep["goal"], inp.get("kb_facts"), inp["scene_state"], front, side)
                text = chat(msgs, schema=schema, max_tokens=700, temperature=0.0)
                try:
                    parsed = json.loads(text)
                except ValueError:
                    _, parsed = planner.parse_response(text)
                plan = planner.skill_plan_from_answer(parsed, inp["scene_state"], facts)
            else:
                msgs = planner.build_messages(ep["goal"], inp.get("kb_facts"), inp["scene_state"],
                                              front, side)
                text = chat(msgs, max_tokens=2048)
                think, parsed = planner.parse_response(text)
                plan = planner.plan_from_answer(parsed, inp["scene_state"])
                if not plan["valid"] and not args.no_repair:
                    t2 = chat(planner.build_repair_messages(msgs, text, plan["issues"]))
                    _, p2 = planner.parse_response(t2)
                    plan2 = planner.plan_from_answer(p2, inp["scene_state"])
                    if plan2["steps"] and (plan2["valid"] or len(plan2["issues"]) < len(plan["issues"])):
                        plan = {**plan2, "repaired": True}
            err = None
        except Exception as e:  # noqa: BLE001
            plan, think, err = {"steps": [], "issues": [], "valid": False}, "", str(e)[:200]
        latency = round(time.time() - t0, 1)
        # Physics check on the MODEL's own decisions: the skill expansion (skills) or the
        # model's tool steps before code fixes (tools), against the same derived facts.
        own_steps = plan["steps"] if args.mode == "skills" else \
            planner.validate_plan(parsed if not err else None, inp["scene_state"])["steps"]
        physics = planner.physics_contradictions(own_steps, inp["scene_state"], ep["goal"])
        golden = {
            "pick_before_place_ref": eval_harness._order_ok_pick_before_placeref(plan),
            "no_drive_after_grasp": eval_harness._no_drive_after_grasp(plan),
        }
        results.append({
            "episode_id": ep["episode_id"], "goal": ep["goal"],
            "prod": {"valid": prod.get("valid"), "model_valid": prod.get("model_valid"),
                     "issues": len(prod.get("issues") or [])},
            "replay": {"mode": args.mode, "valid": plan["valid"], "model_valid": plan.get("model_valid"),
                       "model_issues": plan.get("model_issues", []),
                       "auto_fixes": plan.get("auto_fixes", []), "issues": plan["issues"],
                       "repaired": plan.get("repaired", False), "skills": plan.get("skills"),
                       "grounding": plan.get("grounding"), "physics_contradictions": physics,
                       "steps": plan["steps"], "golden": golden, "latency_s": latency,
                       "think_chars": len(think or ""), "error": err},
        })
        print(f"{ep['episode_id']}: prod model_valid={prod.get('model_valid')} -> replay "
              f"model_valid={plan.get('model_valid')} physics={len(physics)} "
              f"golden={all(golden.values())} {latency}s"
              + (f" skills={[s['skill'] + ':' + (s.get('side') or s.get('target') or '') for s in plan.get('skills') or []]}"
                 if args.mode == "skills" else "") + (f" ERR {err}" if err else ""), flush=True)

    n = len(results) or 1
    lat = sorted(r["replay"]["latency_s"] for r in results)
    gr = [r["replay"]["grounding"] for r in results if r["replay"].get("grounding")]
    summary = {
        "mode": args.mode,
        "cases": len(results), "side_frames": 0 if args.no_side_frames else args.max_side_frames,
        "prod_model_valid_rate": round(sum(1 for r in results if r["prod"]["model_valid"]) / n, 3),
        "replay_valid_rate": round(sum(1 for r in results if r["replay"]["valid"]) / n, 3),
        "replay_model_valid_rate": round(sum(1 for r in results if r["replay"].get("model_valid")) / n, 3),
        "replay_golden_pass_rate": round(sum(1 for r in results if all(r["replay"]["golden"].values())) / n, 3),
        "plans_with_physics_contradiction": sum(1 for r in results if r["replay"]["physics_contradictions"]),
        "latency_s_median": lat[len(lat) // 2] if lat else None, "latency_s_max": lat[-1] if lat else None,
        "mean_relevant_citation_rate": round(sum(g["relevant_citation_rate"] or 0 for g in gr) / len(gr), 3) if gr else None,
        "errors": sum(1 for r in results if r["replay"]["error"]),
    }
    print(json.dumps(summary, indent=2))
    if args.out:
        json.dump({"summary": summary, "results": results}, open(args.out, "w"), indent=2)


if __name__ == "__main__":
    main()
