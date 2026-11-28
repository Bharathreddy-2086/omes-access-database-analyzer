"""Amazon Bedrock VBA analyzer.

Sends exported VBA modules to Bedrock via the Converse API.
Returns the same fields as vba_analyzer.analyze_folder so the classifier
can use either source transparently.

Security controls:
  - Only called when the database record has bedrock_authorized=1.
  - Credentials and PII patterns are redacted before submission.
  - Identical code hashes are cached; no re-submission.
  - Never modifies owner_decision.
  - Gracefully falls back to heuristic result if Bedrock is unavailable.

Requires: pip install boto3
"""
import hashlib
import json
import re
import time
from pathlib import Path

PROMPT_VERSION = "2.0.0"

PROMPT_TEMPLATE = """\
You are reviewing VBA code exported from a Microsoft Access database that a state \
agency may migrate to AWS. Decide whether the code only drives the screens (opening \
forms, navigation, formatting, simple required-field checks) or holds business rules \
(eligibility, calculations, scoring, scheduling, policy thresholds, data transformations).

Reply with ONLY a JSON object, no markdown, no other text:
{{"summary": "<2-3 plain-English sentences>",
  "complexity": "Low" | "Medium" | "High",
  "holds_business_rules": true | false,
  "business_rule_lines": <integer>,
  "external_calls": [<zero or more of: "Windows API calls", \
"Office automation (Excel, Outlook, Word)", "File import and export", \
"COM / ActiveX objects", "Database writes (DML)", "Shell / process execution">],
  "rule_procedures": [<procedure names>],
  "deprecated_apis": true | false,
  "dml_detected": true | false}}

Database: {name}
Code:
{code}
"""

# Strict output schema
OUTPUT_SCHEMA = {
    "summary": str,
    "complexity": ("Low", "Medium", "High"),
    "holds_business_rules": bool,
    "business_rule_lines": int,
    "external_calls": list,
    "rule_procedures": list,
    "deprecated_apis": bool,
    "dml_detected": bool,
}

MAX_CHARS = 60_000          # hard limit before submission
MAX_COST_USD = 5.0          # per-run cost ceiling; raise in config if needed
COST_PER_1K_IN  = 0.000003  # approximate; update for chosen model
COST_PER_1K_OUT = 0.000015

# Patterns to redact before submission
_REDACT = [
    (re.compile(r'(?i)(password|pwd|passwd)\s*=\s*"[^"]*"'), r'\1="***"'),
    (re.compile(r'(?i)(connectionstring\s*=\s*")[^"]*(")', re.IGNORECASE), r'\1***\2'),
    (re.compile(r'\b\d{3}-\d{2}-\d{4}\b'), "***-**-****"),          # SSN
    (re.compile(r'\b\d{9}\b'), "*********"),                          # 9-digit numbers
    (re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'), "<email>"),
]

# In-process cache: code_hash -> result dict
_CACHE: dict = {}


def _redact(code: str) -> str:
    for pattern, replacement in _REDACT:
        code = pattern.sub(replacement, code)
    return code


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _validate_output(data: dict) -> None:
    for key, expected in OUTPUT_SCHEMA.items():
        if key not in data:
            raise ValueError(f"Bedrock output missing field: {key}")
        val = data[key]
        if isinstance(expected, tuple):
            if val not in expected:
                raise ValueError(f"Bedrock field {key}={val!r} not in {expected}")
        elif not isinstance(val, expected):
            raise ValueError(f"Bedrock field {key} expected {expected.__name__}, got {type(val).__name__}")


def _estimate_cost(tokens_in: int, tokens_out: int) -> float:
    return (tokens_in / 1000) * COST_PER_1K_IN + (tokens_out / 1000) * COST_PER_1K_OUT


def analyze_with_bedrock(
    folder,
    db_name: str,
    model_id: str,
    region: str | None = None,
    heuristic: dict | None = None,
    max_cost_usd: float = MAX_COST_USD,
    cross_region_fallback: bool = False,
) -> dict:
    """Analyze VBA with Bedrock. Falls back to heuristic on any error."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    folder = Path(folder)
    files = sorted(
        list(folder.glob("*.bas")) + list(folder.glob("*.cls"))
    ) if folder.is_dir() else []

    if not files:
        return heuristic or {}

    # Build code string with file boundaries preserved
    code_parts = []
    for f in files:
        raw = f.read_bytes()
        body = (
            raw.decode("utf-16")
            if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
            else raw.decode("utf-8", errors="replace")
        )
        if "CodeBehindForm" in body:
            body = body.split("CodeBehindForm", 1)[1]
        code_parts.append(f"' ===== {f.name} =====\n{body}")

    code = "\n".join(code_parts)
    if len(code) > MAX_CHARS:
        code = code[:MAX_CHARS] + "\n' [truncated — remaining code not submitted]"

    code = _redact(code)
    ch = _code_hash(code)

    # Cache hit — no re-submission
    if ch in _CACHE:
        cached = dict(_CACHE[ch])
        cached["analysis_source"] = f"bedrock-cached:{model_id}"
        return {**(heuristic or {}), **cached}

    prompt = PROMPT_TEMPLATE.format(name=db_name, code=code)
    tokens_in_est = len(prompt) // 4

    if _estimate_cost(tokens_in_est, 500) > max_cost_usd:
        print(f"[bedrock] cost ceiling reached for {db_name}; using heuristic")
        return heuristic or {}

    retry_config = Config(
        retries={"max_attempts": 4, "mode": "adaptive"},
        read_timeout=120,
    )
    regions = [region] if region else [None]
    if cross_region_fallback and region and region != "us-east-1":
        regions.append("us-east-1")

    last_error: Exception | None = None
    for attempt_region in regions:
        kw = {"config": retry_config}
        if attempt_region:
            kw["region_name"] = attempt_region
        client = boto3.client("bedrock-runtime", **kw)
        try:
            resp = client.converse(
                modelId=model_id,
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": 800, "temperature": 0},
            )
            break
        except ClientError as e:
            last_error = e
            code_str = e.response["Error"]["Code"]
            if code_str in ("ThrottlingException", "ServiceUnavailableException"):
                time.sleep(2)
                continue
            # Non-retryable
            print(f"[bedrock] ClientError {code_str} for {db_name}; using heuristic")
            return heuristic or {}
        except Exception as e:
            last_error = e
            continue
    else:
        print(f"[bedrock] unavailable for {db_name} ({last_error}); using heuristic")
        return heuristic or {}

    text = "".join(
        c.get("text", "")
        for c in resp["output"]["message"]["content"]
    )
    # Extract JSON object from response
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        print(f"[bedrock] non-JSON reply for {db_name}; using heuristic")
        return heuristic or {}

    try:
        data = json.loads(match.group(0))
        _validate_output(data)
    except (json.JSONDecodeError, ValueError) as e:
        print(f"[bedrock] invalid output for {db_name}: {e}; using heuristic")
        return heuristic or {}

    usage = resp.get("usage", {})
    tokens_in  = usage.get("inputTokens",  tokens_in_est)
    tokens_out = usage.get("outputTokens", 200)
    cost = _estimate_cost(tokens_in, tokens_out)

    result = {
        **(heuristic or {}),
        "summary":              data["summary"],
        "complexity":           data["complexity"],
        "holds_business_rules": bool(data["holds_business_rules"]),
        "business_rule_lines":  int(data["business_rule_lines"]),
        "external_calls":       sorted(
            set(data.get("external_calls", [])) |
            set((heuristic or {}).get("external_calls", []))
        ),
        "rule_procedures":      data.get("rule_procedures", []),
        "deprecated_apis":      bool(data.get("deprecated_apis", False)),
        "dml_detected":         bool(data.get("dml_detected", False)),
        "analysis_source":      f"bedrock:{model_id}",
        "bedrock_model_id":     model_id,
        "bedrock_prompt_version": PROMPT_VERSION,
        "bedrock_code_hash":    ch,
        "bedrock_tokens_in":    tokens_in,
        "bedrock_tokens_out":   tokens_out,
        "bedrock_cost_usd":     round(cost, 6),
    }

    _CACHE[ch] = result
    return result
