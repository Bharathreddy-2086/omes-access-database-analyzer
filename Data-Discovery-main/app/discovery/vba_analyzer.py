"""Offline VBA analyzer.

Reads .bas/.cls modules exported from each database and separates screen-handling
code from business rules. Produces evidence for every classification.
Used as the primary (offline) analyzer; bedrock_analyzer.py is the optional supplement.
"""
import re
from pathlib import Path

# ── Procedure boundaries ──────────────────────────────────────────────────────

PROC_START = re.compile(
    r"^\s*(?:Public\s+|Private\s+|Friend\s+)?(?:Static\s+)?"
    r"(Sub|Function|Property\s+(?:Get|Let|Set))\s+(\w+)",
    re.IGNORECASE,
)
PROC_END = re.compile(r"^\s*End\s+(Sub|Function|Property)\b", re.IGNORECASE)

# Access event handler suffixes — these drive the UI, not business logic
EVENT_SUFFIX = re.compile(
    r"_(Click|DblClick|Load|Open|Close|Current|AfterUpdate|BeforeUpdate|Change|"
    r"GotFocus|LostFocus|Activate|Deactivate|KeyDown|KeyPress|KeyUp|Exit|Enter|"
    r"NoData|Format|Print|Timer|Unload|Dirty|Error|MouseDown|MouseUp|MouseMove|"
    r"BeforeInsert|AfterInsert|Delete|BeforeDelConfirm|AfterDelConfirm|"
    r"Resize|Scroll|ApplyFilter|Filter|Undo)$",
    re.IGNORECASE,
)

# ── Business-rule indicators ──────────────────────────────────────────────────

DECISION = re.compile(
    r"^\s*(If\b.*\bThen\b|ElseIf\b|Select\s+Case\b|Case\b(?!\s+Else)|"
    r"For\b|Do\b|Loop\b|While\b)|\bIIf\(",
    re.IGNORECASE,
)
ARITH = re.compile(r"=\s*[^\"\&]*[\w)]\s*[-+*/]\s*[\w(]")
POLICY_THRESHOLD = re.compile(
    r"\b(threshold|limit|cap|rate|percent|eligib|calcul|score|tier|band|"
    r"prorate|apportion|alloc|benefit|penalty|fee|tax|grant|award)\b",
    re.IGNORECASE,
)

# ── DML / database writes ─────────────────────────────────────────────────────

DML = re.compile(
    r"\b(DoCmd\s*\.\s*(RunSQL|OpenQuery)|CurrentDb\s*\(\s*\)\s*\.\s*Execute|"
    r"\.Execute\s*\(|INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM)\b",
    re.IGNORECASE,
)

# ── External / integration patterns ──────────────────────────────────────────

EXTERNAL_PATTERNS = {
    "Windows API calls": re.compile(
        r"\bDeclare\s+(PtrSafe\s+)?(Function|Sub)\b", re.IGNORECASE
    ),
    "Office automation (Excel, Outlook, Word)": re.compile(
        r'CreateObject\(\s*"(Excel|Outlook|Word|PowerPoint)\.', re.IGNORECASE
    ),
    "File import and export": re.compile(
        r"\b(TransferSpreadsheet|TransferText|FileSystemObject)\b"
        r"|\bOpen\s+.+\bFor\s+(Output|Input|Append)\b",
        re.IGNORECASE,
    ),
    "COM / ActiveX objects": re.compile(
        r'CreateObject\(\s*"(?!Excel|Outlook|Word|PowerPoint)', re.IGNORECASE
    ),
    "Database writes (DML)": DML,
    "Shell / process execution": re.compile(
        r"\bShell\s*\(|\bWScript\b|\bCreateObject\(\s*\"WScript", re.IGNORECASE
    ),
}

# ── Library / COM references ──────────────────────────────────────────────────

LIBRARY_REF = re.compile(
    r"^\s*'?\s*Reference\s*=\s*\*\\G\{|^\s*Attribute\s+VB_Ext_KEY\s*=",
    re.IGNORECASE,
)

# ── Deprecated Access APIs ────────────────────────────────────────────────────

DEPRECATED = re.compile(
    r"\b(DBEngine|Workspace|DAO\.Recordset|RDO\.|ADODB\.|ADOX\.|"
    r"OpenRecordset\s*\(|MoveFirst|MoveLast|MoveNext|MovePrevious)\b",
    re.IGNORECASE,
)

# ── Access-only functions ─────────────────────────────────────────────────────

ACCESS_ONLY = re.compile(
    r"\b(DLookup|DSum|DCount|DAvg|DMin|DMax|DFirst|DLast|"
    r"Nz\s*\(|IsLoaded\s*\(|CurrentProject|CurrentData|"
    r"Forms!\w|Reports!\w)\b",
    re.IGNORECASE,
)

# ── Macro indicators ────────────────────────────────────────────────────────

# AutoExec / AutoKeys are Access macros embedded as module names or DoCmd calls
MACRO_MODULE = re.compile(
    r"^(AutoExec|AutoKeys|AutoClose|AutoOpen|Macro\d*|mcrAuto|mcrStartup)",
    re.IGNORECASE,
)
# DoCmd.RunMacro or DoCmd.OpenMacro calls inside VBA signal macro orchestration
RUN_MACRO = re.compile(r"\bDoCmd\s*\.\s*(RunMacro|OpenMacro)\b", re.IGNORECASE)

# ── Query-embedded business logic ─────────────────────────────────────────────

# IIF() or complex WHERE in SQL strings passed to DoCmd.RunSQL / .Execute
QUERY_BRL = re.compile(
    r"(\bIIF\s*\(|\bSwitch\s*\(|\bChoose\s*\(|"
    r"WHERE\s+.{10,}\bAND\b|WHERE\s+.{10,}\bOR\b|"
    r"\bDSum\s*\(|\bDCount\s*\(|\bDLookup\s*\()",
    re.IGNORECASE,
)

# ── Header / metadata lines to skip ──────────────────────────────────────────

HEADER = re.compile(
    r"^\s*(VERSION\s|BEGIN\b|END\s*$|MultiUse\s*=|"
    r"Attribute\s+VB_|Option\s+)",
    re.IGNORECASE,
)


def _decode(raw: bytes) -> str:
    """Decode bytes handling UTF-16 BOM, UTF-8 BOM, and SaveAsText Latin-1."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw.decode("utf-8-sig")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _code_lines(text: str) -> list[str]:
    """Strip blank lines, comments, and VBA file headers."""
    lines = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("'") or s.upper().startswith("REM ") or HEADER.match(raw):
            continue
        lines.append(raw)
    return lines


def _split_code_behind(text: str) -> str:
    """SaveAsText form/report files embed layout before 'CodeBehindForm'."""
    if "CodeBehindForm" in text:
        return text.split("CodeBehindForm", 1)[1]
    return text


def analyze_folder(folder) -> dict:
    """Return analysis dict for every .bas/.cls module in folder."""
    folder = Path(folder)
    files = sorted(
        list(folder.glob("*.bas")) + list(folder.glob("*.cls"))
    ) if folder.is_dir() else []

    form_files = [f for f in files if f.stem.startswith("Form_")]
    report_files = [f for f in files if f.stem.startswith("Report_")]
    macro_files = [f for f in files if MACRO_MODULE.match(f.stem)]

    result = {
        "modules": len(files),
        "form_count": len(form_files),
        "report_count": len(report_files),
        "macro_count": len(macro_files),
        "query_business_rule_hits": 0,
        "vba_lines": 0,
        "ui_lines": 0,
        "business_rule_lines": 0,
        "procedures": 0,
        "rule_procedures": [],
        "event_procedures": [],
        "external_calls": [],
        "deprecated_apis": False,
        "access_only_functions": False,
        "dml_detected": False,
        "policy_keywords": [],
        "summary": "No VBA code found.",
        "complexity": "None",
        "holds_business_rules": False,
        "analysis_source": "heuristic",
        "module_evidence": [],   # per-module detail for audit
    }

    if not files:
        return result

    query_brl_hits = 0
    external: set = set()
    policy_hits: set = set()
    deprecated_found = False
    access_only_found = False
    dml_found = False

    for f in files:
        raw = f.read_bytes()
        text = _decode(raw)
        text = _split_code_behind(text)

        is_form = f.stem.startswith(("Form_", "Report_"))
        module_type = "form" if is_form else "standard"

        # Count macro orchestration calls as macro signals
        macro_calls = len(RUN_MACRO.findall(text))
        if macro_calls:
            result["macro_count"] += macro_calls

        # Count query-embedded business rule patterns
        query_brl_hits += len(QUERY_BRL.findall(text))

        for label, rx in EXTERNAL_PATTERNS.items():
            if rx.search(text):
                external.add(label)
                if label == "Database writes (DML)":
                    dml_found = True

        for m in POLICY_THRESHOLD.finditer(text):
            policy_hits.add(m.group(0).lower())

        if DEPRECATED.search(text):
            deprecated_found = True
        if ACCESS_ONLY.search(text):
            access_only_found = True

        lines = _code_lines(text)
        result["vba_lines"] += len(lines)

        module_rule_procs: list = []
        module_event_procs: list = []
        current_name: str | None = None
        current_start = 0
        body: list = []

        for line_no, line in enumerate(lines):
            m = PROC_START.match(line)
            if m and current_name is None and "Declare" not in line:
                current_name = m.group(2)
                current_start = line_no
                body = []
                continue

            if current_name is not None and PROC_END.match(line):
                result["procedures"] += 1
                decisions = sum(1 for b in body if DECISION.search(b))
                arith_ops = sum(1 for b in body if ARITH.search(b))
                policy = sum(1 for b in body if POLICY_THRESHOLD.search(b))
                is_event = bool(EVENT_SUFFIX.search(current_name))
                threshold = 3 if is_form else 2

                if is_event:
                    result["ui_lines"] += len(body) + 2
                    module_event_procs.append(current_name)
                elif decisions >= threshold or arith_ops >= threshold or policy >= 1:
                    result["business_rule_lines"] += len(body) + 2
                    result["rule_procedures"].append(current_name)
                    module_rule_procs.append(current_name)
                else:
                    result["ui_lines"] += len(body) + 2

                current_name = None
                body = []
                continue

            if current_name is not None:
                body.append(line)

        result["event_procedures"].extend(module_event_procs)
        result["module_evidence"].append({
            "source_file": f.name,
            "module_type": module_type,
            "rule_procedures": module_rule_procs,
            "event_procedures": module_event_procs,
        })

    result["query_business_rule_hits"] = query_brl_hits
    result["external_calls"] = sorted(external)
    result["deprecated_apis"] = deprecated_found
    result["access_only_functions"] = access_only_found
    result["dml_detected"] = dml_found
    result["policy_keywords"] = sorted(policy_hits)

    r = result["business_rule_lines"]
    result["holds_business_rules"] = r >= 30
    result["complexity"] = (
        "High" if r >= 120 or len(external) >= 2
        else ("Medium" if r >= 30 or external else "Low")
    )

    examples = ", ".join(result["rule_procedures"][:4])
    ellipsis = "..." if len(result["rule_procedures"]) > 4 else ""
    parts = [f"{result['modules']} modules, {result['vba_lines']} lines of code."]
    if result["form_count"]:
        parts.append(f"{result['form_count']} form module(s).")
    if result["report_count"]:
        parts.append(f"{result['report_count']} report module(s).")
    if result["macro_count"]:
        parts.append(f"{result['macro_count']} macro(s) detected.")
    if r:
        parts.append(
            f"About {r} lines hold business logic ({examples}{ellipsis})."
        )
    else:
        parts.append("No business logic detected.")
    parts.append(f"About {result['ui_lines']} lines handle forms and navigation.")
    if query_brl_hits:
        parts.append(f"{query_brl_hits} query-embedded business rule pattern(s) (IIF/DLookup/complex WHERE).")
    if external:
        parts.append("Reaches outside Access: " + "; ".join(sorted(external)) + ".")
    if deprecated_found:
        parts.append("Uses deprecated DAO/ADO APIs.")
    if dml_found:
        parts.append("Contains VBA that writes to the database (DML).")
    if policy_hits:
        parts.append(f"Policy/threshold keywords: {', '.join(sorted(policy_hits))}.")
    result["summary"] = " ".join(parts)
    return result
