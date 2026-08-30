"""
AWS Service Detective — Scoreboard
------------------------------------
One Lambda, two jobs, routed by HTTP method + path (both live behind the
same API Gateway HTTP API as record_result.py):

  POST /score        { "score": 0-300, "difficulty": "easy|medium|hard" }
                      Requires a valid Cognito JWT (API Gateway enforces
                      this before the Lambda ever runs). The player's
                      identity comes from the verified token claims —
                      never from anything the client sends in the body —
                      so nobody can submit a score under someone else's name.
  GET  /leaderboard   Public, no auth required. Returns the top 5 by best score.

Why the JWT claims and not a request field: API Gateway's JWT authorizer
validates the token's signature, issuer, and audience before this code
ever runs, and passes the verified claims through in the event. Trusting
those claims (not a "nickname" field the browser could set to anything)
is the entire reason this migrated off the old nickname-only design.
"""

import boto3
import json
import os

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(os.environ["TABLE_NAME"])

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
}

MAX_SCORE = 300


def _response(status, body):
    return {"statusCode": status, "headers": CORS_HEADERS, "body": json.dumps(body)}


def handler(event, context):
    http = event.get("requestContext", {}).get("http", {})
    method = http.get("method", "")
    path = http.get("path", "")

    if method == "OPTIONS":
        return _response(200, {"ok": True})
    if method == "POST" and path.endswith("/score"):
        return _submit_score(event)
    if method == "GET" and path.endswith("/leaderboard"):
        return _get_leaderboard()
    return _response(404, {"error": "not found"})


def _submit_score(event):
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    user_id = claims.get("sub")
    if not user_id:
        # Shouldn't happen — the route requires the JWT authorizer — but
        # never trust that alone; fail closed if claims are missing.
        return _response(401, {"error": "unauthenticated"})

    nickname = claims.get("nickname") or (claims.get("email", "").split("@")[0]) or "Detective"

    try:
        payload = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "invalid JSON body"})

    score = payload.get("score")
    difficulty = payload.get("difficulty", "")

    if not isinstance(score, int) or not (0 <= score <= MAX_SCORE):
        return _response(400, {"error": f"score must be an integer 0-{MAX_SCORE}"})

    existing = table.get_item(Key={"userId": user_id}).get("Item")
    if existing and existing.get("score", 0) >= score:
        return _response(200, {
            "ok": True, "updated": False, "bestScore": int(existing["score"]), "nickname": nickname
        })

    table.put_item(Item={
        "userId": user_id, "nickname": nickname, "score": score, "difficulty": difficulty,
    })
    return _response(200, {"ok": True, "updated": True, "bestScore": score, "nickname": nickname})


def _get_leaderboard():
    result = table.scan(ProjectionExpression="nickname, score, difficulty")
    items = result.get("Items", [])
    items.sort(key=lambda i: i.get("score", 0), reverse=True)
    top5 = [
        {"nickname": i.get("nickname", "Detective"), "score": int(i["score"]), "difficulty": i.get("difficulty", "")}
        for i in items[:5]
    ]
    return _response(200, {"leaderboard": top5})
