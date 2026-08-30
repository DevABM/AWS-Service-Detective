"""
AWS Service Detective — Daily Mystery Agent
--------------------------------------------
Runs once a day (triggered by EventBridge Scheduler). Follows the workflow:

  wake up -> check recent challenges -> choose service -> choose difficulty
  -> generate 3 clues (Bedrock) -> validate -> save challenge -> go back to sleep

Design notes:
- Service + difficulty are chosen by *this code*, from curated pools, not left to
  the model to invent. This keeps difficulty labeling trustworthy and guarantees
  the answer is always a real, correctly-spelled AWS service.
- Bedrock's job is narrower and safer: write 3 clues + an explanation for a
  service/difficulty we already picked, returned via tool-use (function calling)
  so we get structured JSON back instead of parsing free text.
- Recent-history dedup avoids repeating the same service too often.
"""

import boto3
import json
import os
import datetime
import random

bedrock = boto3.client("bedrock-runtime")
s3 = boto3.client("s3")

BUCKET = os.environ["BUCKET_NAME"]
CHALLENGE_KEY = os.environ.get("OBJECT_KEY", "data/todays-challenge.json")
HISTORY_KEY = os.environ.get("HISTORY_KEY", "data/history.json")
PERFORMANCE_KEY = os.environ.get("PERFORMANCE_KEY", "data/performance.json")
ARCHIVE_PREFIX = os.environ.get("ARCHIVE_PREFIX", "data/archive/")
MODEL_ID = os.environ.get("MODEL_ID", "anthropic.claude-sonnet-4-6")
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "5"))
HISTORY_MAX = int(os.environ.get("HISTORY_MAX", "30"))

TIERS = ["easy", "medium", "hard"]

SERVICE_POOL = {
    "easy": ["Amazon S3", "Amazon EC2", "AWS Lambda", "Amazon RDS", "Amazon VPC",
             "AWS IAM", "Amazon CloudFront", "Amazon Route 53", "Amazon DynamoDB", "Amazon SNS"],
    "medium": ["AWS CloudFormation", "Amazon SQS", "AWS Elastic Beanstalk", "Amazon ECS",
               "AWS CodePipeline", "Amazon Cognito", "AWS Step Functions", "Amazon Kinesis",
               "AWS Systems Manager", "Elastic Load Balancing"],
    "hard": ["AWS Direct Connect", "Amazon Comprehend", "AWS Transit Gateway", "Amazon Connect",
             "AWS Glue", "Amazon Redshift", "AWS Outposts", "Amazon Macie",
             "AWS Organizations", "AWS Global Accelerator"],
}

TOOL_SCHEMA = {
    "name": "submit_mystery",
    "description": "Submit the 3 clues and explanation for the chosen AWS service.",
    "input_schema": {
        "type": "object",
        "properties": {
            "clues": {
                "type": "array", "items": {"type": "string"},
                "minItems": 3, "maxItems": 3,
                "description": "3 clues, first person, noir tone, vague to specific."
            },
            "explanation": {
                "type": "string",
                "description": "2-3 sentence explanation revealed after the answer."
            }
        },
        "required": ["clues", "explanation"]
    }
}


def _load_history():
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=HISTORY_KEY)
        return json.loads(obj["Body"].read())
    except s3.exceptions.NoSuchKey:
        return {"entries": []}
    except Exception:
        return {"entries": []}


def _recent_services(history):
    cutoff = datetime.date.today() - datetime.timedelta(days=LOOKBACK_DAYS)
    recent = set()
    for e in history.get("entries", []):
        try:
            if datetime.date.fromisoformat(e["date"]) >= cutoff:
                recent.add(e["service"])
        except Exception:
            continue
    return recent


def _load_performance():
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=PERFORMANCE_KEY)
        return json.loads(obj["Body"].read()).get("entries", [])
    except s3.exceptions.NoSuchKey:
        return []
    except Exception:
        return []


def _choose_difficulty(performance_entries):
    """
    - No history yet -> start at Easy.
    - Most recent mystery went unsolved after all 3 clues -> step down a tier.
    - Last 3 mysteries (in a row) each solved on clue 1 -> step up a tier.
    - Otherwise -> hold the current tier.
    Tiers are clamped at the Easy floor and Hard ceiling.
    """
    if not performance_entries:
        return "easy"

    last = performance_entries[-1]
    idx = TIERS.index(last["difficulty"]) if last.get("difficulty") in TIERS else 0

    if not last.get("solved"):
        return TIERS[max(0, idx - 1)]

    last_three = performance_entries[-3:]
    if len(last_three) == 3 and all(
        e.get("solved") and e.get("cluesUsed") == 1 for e in last_three
    ):
        return TIERS[min(len(TIERS) - 1, idx + 1)]

    return TIERS[idx]


def _choose_service(difficulty, recent):
    pool = [s for s in SERVICE_POOL[difficulty] if s not in recent]
    if not pool:
        pool = SERVICE_POOL[difficulty]  # tier exhausted this window; allow repeats
    return random.choice(pool)


def _generate_clues(service, difficulty):
    tone_hint = {
        "easy": "Keep phrasing straightforward; this service is widely known.",
        "medium": "Assume the player has hands-on AWS experience.",
        "hard": "This is a specialized or niche service; clues can be technical.",
    }[difficulty]

    prompt = (
        "You are writing content for a detective-themed AWS trivia game.\n"
        f"Service: {service}\nDifficulty: {difficulty}. {tone_hint}\n"
        "Write exactly 3 clues in first person, noir detective tone, ordered from "
        "vague (clue 1) to specific (clue 3). Do not say the service name in clue 1 "
        "or clue 2. Clue 3 may reference the name directly. Then write a short "
        "explanation (2-3 sentences) of what the service actually does, to reveal "
        "after the answer. Call the submit_mystery tool with your answer."
    )

    response = bedrock.invoke_model(
        modelId=MODEL_ID,
        contentType="application/json",
        accept="application/json",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1000,
            "tools": [TOOL_SCHEMA],
            "tool_choice": {"type": "tool", "name": "submit_mystery"},
            "messages": [{"role": "user", "content": prompt}],
        }),
    )

    payload = json.loads(response["body"].read())
    for block in payload.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == "submit_mystery":
            return block["input"]
    raise ValueError(f"No tool_use block in model response: {payload}")


def _validate(service, mystery):
    clues = mystery.get("clues", [])
    if len(clues) != 3 or any(not c or not c.strip() for c in clues):
        raise ValueError("Clues missing or malformed")
    bare_name = service.lower().replace("aws ", "").replace("amazon ", "")
    for c in clues[:2]:
        if bare_name in c.lower():
            raise ValueError(f"Service name leaked early: {c}")
    if not mystery.get("explanation", "").strip():
        raise ValueError("Missing explanation")


def _save(challenge, history):
    today = challenge["date"]
    s3.put_object(Bucket=BUCKET, Key=CHALLENGE_KEY, Body=json.dumps(challenge),
                   ContentType="application/json", CacheControl="no-cache")
    s3.put_object(Bucket=BUCKET, Key=f"{ARCHIVE_PREFIX}{today}.json",
                   Body=json.dumps(challenge), ContentType="application/json")

    history.setdefault("entries", []).append({
        "date": today, "service": challenge["service"], "difficulty": challenge["difficulty"]
    })
    history["entries"] = history["entries"][-HISTORY_MAX:]
    s3.put_object(Bucket=BUCKET, Key=HISTORY_KEY, Body=json.dumps(history),
                   ContentType="application/json", CacheControl="no-cache")


def handler(event, context):
    today = datetime.date.today().isoformat()

    history = _load_history()
    recent = _recent_services(history)
    performance = _load_performance()

    difficulty = _choose_difficulty(performance)
    service = _choose_service(difficulty, recent)

    mystery = _generate_clues(service, difficulty)
    _validate(service, mystery)

    challenge = {
        "date": today,
        "service": service,
        "difficulty": difficulty,
        "clues": mystery["clues"],
        "explanation": mystery["explanation"],
    }

    _save(challenge, history)

    return {"statusCode": 200, "date": today, "service": service, "difficulty": difficulty}
