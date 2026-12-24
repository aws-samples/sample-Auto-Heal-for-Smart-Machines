"""Knowledge base access for the Cosmos 3 supervised planner.

Thin, best-effort wrapper over:
  - Bedrock Titan Text Embeddings v2  (amazon.titan-embed-text-v2:0)
  - OpenSearch Serverless (AOSS) VECTORSEARCH collection  (auto-heal-robot-kb)

Design intent (see docs/cosmos-planner-design.md):
  - retrieve(query, k)      -> list[str] of relevant fact/learning texts
  - write_learning(text, meta) -> best-effort index of a new learning
  - ensure_index()          -> create the knn index if missing (idempotent)
  - seed_if_empty()         -> load URDF/reach facts on first run

EVERY function is best-effort: any failure (AOSS down, no endpoint configured,
auth error) is logged and swallowed so robot control is never blocked by the KB.
The interface is deliberately small so the backing store could be swapped for a
DynamoDB vector table without touching app.py.
"""

import datetime
import json
import logging
import os
import time
import uuid

import boto3

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REGION = os.environ.get("AWS_REGION_NAME") or os.environ.get("AWS_REGION")
if not REGION:
    raise RuntimeError(
        "No AWS region configured: set AWS_REGION_NAME or AWS_REGION. "
        "Refusing to start with a hardcoded fallback region."
    )

# --- Endpoint resolution: SSM Parameter Store is the source of truth ---------
# No endpoint is hardcoded. Resolution order:
#   1. AOSS_ENDPOINT env var (explicit override, e.g. local testing)
#   2. SSM Parameter Store parameter named by AOSS_ENDPOINT_PARAM
#      (default /auto-heal/kb/aoss-endpoint, written by KnowledgeBaseStack)
# The resolved value is cached in-process and also exported back into the
# environment so downstream code sees a normal env var.
AOSS_ENDPOINT_PARAM = os.environ.get("AOSS_ENDPOINT_PARAM", "/auto-heal/kb/aoss-endpoint")
INDEX_PARAM = os.environ.get("AOSS_INDEX_PARAM", "/auto-heal/kb/index-name")

_ssm = boto3.client("ssm", region_name=REGION)


def _get_ssm_param(name, default=None):
    """Fetch an SSM parameter value, returning default on any failure."""
    try:
        resp = _ssm.get_parameter(Name=name)
        return resp["Parameter"]["Value"]
    except Exception as e:  # noqa: BLE001 - best effort
        logger.warning("kb: SSM parameter %s unavailable: %s", name, e)
        return default


def _resolve_endpoint():
    """Resolve the AOSS collection host (no scheme) from env or SSM."""
    raw = os.environ.get("AOSS_ENDPOINT", "").strip()
    if not raw:
        raw = (_get_ssm_param(AOSS_ENDPOINT_PARAM) or "").strip()
        if raw:
            # Ingest into the environment so the resolved endpoint is visible to
            # any other code in this process that reads AOSS_ENDPOINT.
            os.environ["AOSS_ENDPOINT"] = raw
            logger.info("kb: resolved AOSS endpoint from SSM %s", AOSS_ENDPOINT_PARAM)
    return raw.replace("https://", "").replace("http://", "").rstrip("/")


def _resolve_index():
    """Resolve the index name from env or SSM, defaulting to robot-knowledge."""
    name = os.environ.get("AOSS_INDEX", "").strip()
    if not name:
        name = (_get_ssm_param(INDEX_PARAM) or "").strip() or "robot-knowledge"
        os.environ["AOSS_INDEX"] = name
    return name


AOSS_HOST = _resolve_endpoint()
INDEX_NAME = _resolve_index()
EMBED_MODEL_ID = "amazon.titan-embed-text-v2:0"
EMBED_DIM = 1024

_bedrock = boto3.client("bedrock-runtime", region_name=REGION)

# Lazily-created OpenSearch client (import kept local so the module imports even
# if opensearch-py is not installed in some environments).
_os_client = None


def _client():
    """Return a cached AOSS OpenSearch client, or None if unavailable."""
    global _os_client
    if _os_client is not None:
        return _os_client
    if not AOSS_HOST:
        logger.warning("kb: AOSS_ENDPOINT not set; KB disabled")
        return None
    try:
        from opensearchpy import OpenSearch, RequestsHttpConnection
        from requests_aws4auth import AWS4Auth

        creds = boto3.Session().get_credentials()
        awsauth = AWS4Auth(
            creds.access_key,
            creds.secret_key,
            REGION,
            "aoss",
            session_token=creds.token,
        )
        _os_client = OpenSearch(
            hosts=[{"host": AOSS_HOST, "port": 443}],
            http_auth=awsauth,
            use_ssl=True,
            verify_certs=True,
            connection_class=RequestsHttpConnection,
            pool_maxsize=4,
            timeout=10,
        )
        return _os_client
    except Exception as e:  # noqa: BLE001 - best effort
        logger.warning("kb: failed to build AOSS client: %s", e)
        return None


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------

def embed(text: str):
    """Return a Titan v2 embedding for text, or None on failure."""
    try:
        resp = _bedrock.invoke_model(
            modelId=EMBED_MODEL_ID,
            body=json.dumps({"inputText": text, "dimensions": EMBED_DIM, "normalize": True}),
        )
        payload = json.loads(resp["body"].read())
        return payload.get("embedding")
    except Exception as e:  # noqa: BLE001
        logger.warning("kb: embed failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# Index lifecycle
# ---------------------------------------------------------------------------

def ensure_index():
    """Create the knn vector index if it does not already exist. Idempotent."""
    client = _client()
    if client is None:
        return False
    try:
        if client.indices.exists(index=INDEX_NAME):
            return True
        body = {
            "settings": {"index": {"knn": True}},
            "mappings": {
                "properties": {
                    "text": {"type": "text"},
                    "kind": {"type": "keyword"},
                    "embedding": {
                        "type": "knn_vector",
                        "dimension": EMBED_DIM,
                        "method": {
                            "name": "hnsw",
                            "space_type": "cosinesimil",
                            "engine": "faiss",
                        },
                    },
                    "metadata": {"type": "object", "enabled": True},
                }
            },
        }
        client.indices.create(index=INDEX_NAME, body=body)
        # AOSS index creation is eventually consistent; give it a moment.
        time.sleep(2)
        logger.info("kb: created index %s", INDEX_NAME)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("kb: ensure_index failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------

def retrieve(query: str, k: int = 5):
    """Return up to k relevant fact/learning texts for query. Empty list on failure."""
    client = _client()
    if client is None:
        return []
    vector = embed(query)
    if vector is None:
        return []
    try:
        body = {
            "size": k,
            "query": {"knn": {"embedding": {"vector": vector, "k": k}}},
            "_source": ["text", "kind", "metadata"],
        }
        resp = client.search(index=INDEX_NAME, body=body)
        hits = resp.get("hits", {}).get("hits", [])
        return [h["_source"]["text"] for h in hits if h.get("_source", {}).get("text")]
    except Exception as e:  # noqa: BLE001
        logger.warning("kb: retrieve failed: %s", e)
        return []


# ---------------------------------------------------------------------------
# Write-back
# ---------------------------------------------------------------------------

def write_learning(text: str, metadata: dict = None):
    """Best-effort index of a new learning document. Returns doc id or None."""
    client = _client()
    if client is None:
        return None
    vector = embed(text)
    if vector is None:
        return None
    doc_id = f"learning-{datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    meta = {"source": "runtime", "created_at": datetime.datetime.utcnow().isoformat() + "Z"}
    if metadata:
        meta.update(metadata)
    try:
        # NOTE: OpenSearch Serverless (AOSS) does NOT accept a client-supplied document
        # id on index/create — doing so returns 400 "Document ID is not supported in
        # create/index operation request" and silently dropped every learning write.
        # AOSS auto-generates the id; we keep our logical id inside the document instead.
        client.index(
            index=INDEX_NAME,
            body={"text": text, "kind": "learning", "embedding": vector,
                  "metadata": meta, "doc_id": doc_id},
        )
        logger.info("kb: wrote learning %s", doc_id)
        return doc_id
    except Exception as e:  # noqa: BLE001
        logger.warning("kb: write_learning failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# Seed content (URDF / reach / calibration facts + bootstrap learning)
# ---------------------------------------------------------------------------

SEED_DOCS = [
    ("urdf_fact", "The M3Pro arm has 5 revolute joints arm1-arm5. arm1 is the base yaw (rotates the whole arm left/right, servo 0-180, center 90). arm2-arm5 each move +/-90 degrees. The IK solver uses arm1 rotation to reach objects that are off-center laterally, so objects anywhere from image x=80 to x=560 are reachable without driving sideways."),
    ("urdf_fact", "M3Pro arm link lengths: arm2->arm3 = 82.85mm, arm3->arm4 = 82.85mm, arm4->arm5 = 74.815mm. This is a short arm; total forward reach from the arm base is limited, which is why the robot must be close to the object."),
    ("reach_fact", "The M3Pro gripper can grasp objects at 200-310mm depth from the robot base. Results are most reliable at or below ~250mm. Beyond ~280mm the IK solution often requires joint clamping, which makes the gripper miss the object. When measured depth exceeds ~250mm, drive closer with move_to_object before calling pick_object."),
    ("reach_fact", "Do NOT use the object's vertical pixel position (center_y) as a proxy for distance. center_y depends on camera tilt and is unreliable. Always rely on the measured depth reported by the robot during the pick, and approach if depth is near the far edge of the reach envelope."),
    ("calibration", "Grasp calibration offsets applied on the robot: x=+0.035m (forward), y=+0.017m, z=+0.001m. Camera intrinsics: fx=477.57, fy=477.56, cx=319.38, cy=238.64. The camera is mounted on the arm (tilt is joint4); calling arm_control('init') or tilting the camera invalidates any prior detection coordinates, so re-detect afterward."),
    ("reach_fact", "Gripper servo values: ~30 = open, ~140 = closed. After a successful grasp (hold then lift) the robot is CARRYING the object; the only safe next actions are place, place_left, or place_right. Calling init, open, or release while carrying drops the object."),
    ("learning", "A pick of a cylinder attempted at ~280mm depth required IK joint clamping (about 7 degrees) and the gripper missed the object while the system reported success. Lesson: when depth is greater than ~250mm, call move_to_object to approach first, then re-detect and pick. Treat a clamped IK result as a failure that needs a closer approach, not a success."),
    ("reach_fact", "The depth reported by the camera is SMALLER than the distance the arm must reach, because the camera sits forward of the arm base. Observed: camera depth 245mm gave a world target of 292mm (reachable), while camera depth 268-270mm gave world targets of 348-354mm (beyond the ~310mm envelope, IK clamped, gripper missed). The gap grows the higher the object appears in the frame. Stopping at ~215mm camera depth keeps the world target near 290-300mm."),
    ("learning", "After a pick returns needs_closer, pick_failed, or pick_unverified, the arm has been retracted and the gripper is EMPTY. Never call hold, lift, or place in that state — the gripper closes on air and the task falsely appears to succeed. Approach closer, re-detect, and retry the pick instead."),
    ("learning", "arm_control('place_left') and ('place_right') rotate the arm to a FIXED angle and release; they ignore where any reference object is. For a goal like 'place it to the left of the red cylinder' they simply swing left and drop the object in the wrong spot. Use place_at_object instead: arm_control('survey'), then detect_objects to locate the reference object, then place_at_object(reference, x, y, side). Detection and 'survey' are safe while carrying; only init/open/release drop the object."),
    ("reach_fact", "Grasp accuracy degrades toward the left and right edges of the camera frame because the pixel-to-world transform depends on the camera mount calibration and its error grows with field angle. An object detected at x=58 produced a world height about 35mm above objects on the same surface detected near the centre, and the grasp missed. Before picking, strafe with drive('left'/'right') until the object is within about 140px of the image centre (centre x = 320). Strafing translates sideways without rotating, so the view is preserved."),
    ("learning", "When rearranging several objects into an order, check whether each destination slot is already OCCUPIED before placing. Placing into an occupied slot knocks the existing object over. Either move the blocking object to free space first, or sequence the placements so each one lands in empty space, and verify with detect_objects after each placement."),
]


def seed_if_empty():
    """Load the seed facts into the index if it appears empty. Idempotent-ish
    (safe to call repeatedly; only seeds when the index has no documents)."""
    client = _client()
    if client is None:
        return False
    if not ensure_index():
        return False
    try:
        count = client.count(index=INDEX_NAME).get("count", 0)
        if count and count > 0:
            return True
    except Exception:  # noqa: BLE001 - index may be brand new
        pass
    ok = 0
    for kind, text in SEED_DOCS:
        vector = embed(text)
        if vector is None:
            continue
        try:
            client.index(
                index=INDEX_NAME,
                body={
                    "text": text,
                    "kind": kind,
                    "embedding": vector,
                    "metadata": {"source": "urdf" if kind != "learning" else "bootstrap"},
                },
            )
            ok += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("kb: seed doc failed: %s", e)
    logger.info("kb: seeded %d/%d docs", ok, len(SEED_DOCS))
    return ok > 0
