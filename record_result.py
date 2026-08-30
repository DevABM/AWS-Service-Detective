"""
AWS Service Detective — Record Result
--------------------------------------
Small HTTP-triggered Lambda behind API Gateway. The browser calls this once,
right when a Daily Mystery ends (solved or not), so the *next* agent run can
adapt difficulty based on how the player actually did.

Expected POST body:
  { "date": "YYYY-MM-DD", "difficulty": "easy|medium|hard",
    "solved": true|false, "cluesUsed": 1|2|3 }
"""

import boto3
import json
import os

s3 = boto3.client("s3")

BUCKET = os.environ["BUCKET_NAME"]
PERFORMANCE_KEY = os.environ.get("PERFORMANCE_KEY", "data/performance.json")
MAX_ENTRIES = int(os.environ.get("PERFORMANCE_MAX", "30"))

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Allow-Methods": "POST,OPTIONS",
}


def _response(status, body):
    return {"statusCode": status, "headers": CORS_HEADERS, "body": json.dumps(body)}


def _load():
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=PERFORMANCE_KEY)
        return json.loads(obj["Body"].read())
    except s3.exceptions.NoSuchKey:
        return {"entries": []}
    except Exception:
        return {"entries": []}


def handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "")
    if method == "OPTIONS":
        return _response(200, {"ok": True})

    try:
        payload = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "invalid JSON body"})

    date = payload.get("date")
    difficulty = payload.get("difficulty")
    solved = payload.get("solved")
    clues_used = payload.get("cluesUsed")

    valid = (
        isinstance(date, str) and date
        and difficulty in ("easy", "medium", "hard")
        and isinstance(solved, bool)
        and clues_used in (1, 2, 3)
    )
    if not valid:
        return _response(400, {"error": "missing or invalid fields"})

    data = _load()
    entries = data.get("entries", [])

    # Replace any existing entry for the same date (avoids double-counting
    # if the browser posts twice, e.g. a retry after a flaky network call)
    entries = [e for e in entries if e.get("date") != date]
    entries.append({
        "date": date,
        "difficulty": difficulty,
        "solved": solved,
        "cluesUsed": clues_used,
    })
    entries = entries[-MAX_ENTRIES:]

    s3.put_object(
        Bucket=BUCKET,
        Key=PERFORMANCE_KEY,
        Body=json.dumps({"entries": entries}),
        ContentType="application/json",
        CacheControl="no-cache",
    )

    return _response(200, {"ok": True})