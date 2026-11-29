"""Local research-desk GUI. Bind to localhost only."""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import sys
import threading
import traceback
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from bs4 import (
    BeautifulSoup,
    CData,
    Comment,
    Declaration,
    Doctype,
    ProcessingInstruction,
)
from dotenv import load_dotenv
from flask import Flask, abort, jsonify, render_template, request, send_file
from markdown import markdown

PROJECT_ROOT = Path(__file__).resolve().parent
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

from main import run_pipeline  # noqa: E402
from equity_research.tools.pdf_memo import (  # noqa: E402
    pdf_download_stem,
    write_memo_pdf,
)
from equity_research.tools.report_pack import build_report_pack  # noqa: E402
from equity_research.utils.llm_client import redact_secrets  # noqa: E402

REPORTS_DIR = PROJECT_ROOT / "outputs" / "reports"
TEMPLATE_DIR = PROJECT_ROOT / "gui_templates"
STATIC_DIR = PROJECT_ROOT / "gui_static"

app = Flask(
    __name__,
    template_folder=str(TEMPLATE_DIR),
    static_folder=str(STATIC_DIR),
    static_url_path="/static",
)

logger = logging.getLogger("ResearchDeskGUI")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
)

JOBS: Dict[str, Dict[str, Any]] = {}
JOB_LOCK = threading.Lock()
RUN_LOCK = threading.Lock()


def _parse_symbols(raw: str) -> List[str]:
    symbols: List[str] = []
    for token in (raw or "").replace(",", " ").split():
        clean = token.strip().upper()
        if clean and clean not in symbols:
            symbols.append(clean)
    return symbols


def _env_status() -> Dict[str, bool]:
    user_agent = os.getenv("SEC_USER_AGENT", "")
    placeholder = (
        not user_agent.strip()
        or "example.com" in user_agent.lower()
        or "yourname@" in user_agent.lower()
        or "your.email" in user_agent.lower()
    )
    return {
        "openai": bool(os.getenv("OPENAI_API_KEY", "").strip()),
        "gemini": bool(
            os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip()
        ),
        "finnhub": bool(os.getenv("FINNHUB_API_KEY", "").strip()),
        "sec_user_agent_ok": not placeholder,
    }


_ALLOWED_MEMO_TAGS = frozenset(
    {
        "p",
        "br",
        "hr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "strong",
        "b",
        "em",
        "i",
        "code",
        "pre",
        "blockquote",
        "ul",
        "ol",
        "li",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "a",
        "span",
        "div",
        "sup",
        "sub",
        "del",
        "dl",
        "dt",
        "dd",
    }
)
_DROP_MEMO_TAGS = frozenset(
    {
        "script",
        "style",
        "iframe",
        "object",
        "embed",
        "svg",
        "math",
        "template",
        "applet",
        "noscript",
        "img",
        "audio",
        "video",
        "source",
        "link",
        "meta",
        "base",
        "form",
        "input",
        "button",
        "textarea",
        "select",
    }
)
_TABLE_ALIGN_STYLE_RE = re.compile(
    r"(?i)^text-align\s*:\s*(?:left|center|right)\s*;?$"
)
_CODE_LANG_CLASS_RE = re.compile(r"^language-[A-Za-z0-9_+-]+$")


def _safe_memo_href(raw_url: Any) -> str:
    if not isinstance(raw_url, str):
        return "#"
    raw = raw_url.strip()
    if not raw or re.search(r"[\x00-\x1f\x7f]", raw):
        return "#"
    decoded = html.unescape(raw).strip()
    if not decoded or re.search(r"[\x00-\x1f\x7f]", decoded):
        return "#"
    if re.match(r"(?i)^(?:https?://|#)", raw) and re.match(
        r"(?i)^(?:https?://|#)", decoded
    ):
        return raw
    return "#"


def _sanitize_rendered_html(rendered: str) -> str:
    """DOM-level tag and attribute allowlist after Markdown rendering."""
    soup = BeautifulSoup(rendered or "", "html.parser")
    for node in list(
        soup.find_all(
            string=lambda text: isinstance(
                text, (Comment, ProcessingInstruction, Doctype, Declaration, CData)
            )
        )
    ):
        node.extract()

    for tag in list(soup.find_all(True)):
        if getattr(tag, "decomposed", False) or tag.parent is None:
            continue
        name = (tag.name or "").lower()
        if name in _DROP_MEMO_TAGS:
            tag.decompose()
            continue
        if name not in _ALLOWED_MEMO_TAGS:
            tag.unwrap()
            continue

        clean_attrs: Dict[str, Any] = {}
        if name == "a":
            href = _safe_memo_href(tag.get("href"))
            clean_attrs["href"] = href
            if href.lower().startswith(("http://", "https://")):
                clean_attrs["target"] = "_blank"
                clean_attrs["rel"] = "noopener noreferrer"
            title = tag.get("title")
            if isinstance(title, str) and title.strip():
                clean_attrs["title"] = title
        elif name in {"th", "td"}:
            style = str(tag.get("style") or "").strip()
            if _TABLE_ALIGN_STYLE_RE.fullmatch(style):
                clean_attrs["style"] = style
            align = str(tag.get("align") or "").strip().lower()
            if align in {"left", "center", "right"}:
                clean_attrs["align"] = align
        elif name == "code":
            classes = tag.get("class") or []
            if isinstance(classes, str):
                classes = classes.split()
            safe_classes = [
                str(cls)
                for cls in classes
                if _CODE_LANG_CLASS_RE.fullmatch(str(cls))
            ]
            if safe_classes:
                clean_attrs["class"] = safe_classes
        tag.attrs = clean_attrs
    return str(soup)


def _render_memo_html(text: str) -> str:
    # Escape raw HTML tags in scraped/filing prose before Markdown conversion while preserving <https://...> autolinks.
    safe_md = re.sub(
        r"<(?!(?:https?://[^>\s]+)>)(?=[A-Za-z!/\?])",
        "&lt;",
        text or "",
    )
    rendered = markdown(
        safe_md,
        extensions=["tables", "fenced_code"],
        output_format="html",
    )
    return _sanitize_rendered_html(rendered)


def _finite_float(value: Any) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _json_clean(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf) with None for RFC 8259 JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_clean(v) for v in value]
    if isinstance(value, tuple):
        return [_json_clean(v) for v in value]
    return value


def summarize_state(state: Dict[str, Any]) -> Dict[str, Any]:
    summary = state.get("valuation_summary") or {}
    inputs = summary.get("valuation_date_inputs") or {}
    classification = summary.get("firm_classification") or {}
    dcf = summary.get("dcf") or {}
    overrides = state.get("dcf_overrides") or {}
    cost_of_debt = summary.get("cost_of_debt") or {}
    price = _finite_float(inputs.get("share_price"))
    raw_value = _finite_float(state.get("calculated_dcf_value"))
    display_value = max(raw_value, 0.0) if raw_value is not None else None
    gap = None
    if price is not None and display_value is not None and price > 0:
        gap = display_value / price - 1.0

    memo_path = state.get("final_equity_memo_path")
    pdf_path = state.get("final_equity_memo_pdf_path")
    memo_text = ""
    if memo_path and Path(memo_path).is_file():
        memo_text = Path(memo_path).read_text(encoding="utf-8")

    pack = summary.get("report_pack")
    if not isinstance(pack, dict) or not pack.get("key_data"):
        try:
            pack = build_report_pack(state)
        except Exception:
            logger.exception("Could not rebuild report pack for GUI summary.")
            pack = pack if isinstance(pack, dict) else {}

    handoffs = []
    for item in state.get("agent_messages") or []:
        handoffs.append(
            {
                "from_agent": item.get("from_agent"),
                "to_agent": item.get("to_agent"),
                "kind": item.get("kind"),
                "body": item.get("body"),
            }
        )

    payload = {
        "ticker": state.get("ticker"),
        "company_name": pack.get("company_name"),
        "industry": pack.get("industry"),
        "sector": pack.get("sector"),
        "country": pack.get("country"),
        "target_year": state.get("target_year"),
        "firm_type": classification.get("firm_type"),
        "valuation_method": summary.get("valuation_method")
        or state.get("valuation_method")
        or "corporate_fcff",
        "is_financial": bool(state.get("is_financial")),
        "verified": bool(state.get("is_math_verified")),
        "share_price": pack.get("share_price") if pack.get("share_price") is not None else price,
        "model_value": raw_value,
        "display_value": display_value,
        "fair_value": pack.get("fair_value"),
        "price_target_12m": pack.get("price_target_12m"),
        "upside_to_pt": pack.get("upside_to_pt"),
        "upside_to_fair_value": pack.get("upside_to_fair_value"),
        "model_rating": pack.get("model_rating"),
        "model_rating_note": pack.get("model_rating_note"),
        "dcf_value": pack.get("dcf_value"),
        "relative_value": pack.get("relative_value"),
        "dcf_weight": pack.get("dcf_weight"),
        "relative_weight": pack.get("relative_weight"),
        "gap": gap,
        "wacc": state.get("discount_rate"),
        "cost_of_equity": summary.get("cost_of_equity"),
        "cost_of_debt_method": cost_of_debt.get("method_used"),
        "terminal_share": dcf.get("terminal_value_share_of_enterprise_value"),
        "high_growth_rate": (summary.get("applied_dcf_assumptions") or {}).get(
            "high_growth_rate"
        ),
        "desk_mode": overrides.get("desk_mode"),
        "decisions": overrides.get("decisions") or [],
        "rationales": overrides.get("rationales") or {},
        "handoffs": handoffs,
        "peer_selection": state.get("peer_selection"),
        "discovered_bond_isins": state.get("discovered_bond_isins"),
        "review_findings": state.get("review_findings") or [],
        "audit_report": state.get("audit_report"),
        "industry_macro_packet": state.get("industry_macro_packet"),
        "company_products_packet": state.get("company_products_packet"),
        "operations_packet": state.get("operations_packet"),
        "growth_path_packet": state.get("growth_path_packet"),
        "valuation_mix_packet": state.get("valuation_mix_packet"),
        "assumption_audit": state.get("assumption_audit"),
        "architect_choices": overrides.get("architect_choices"),
        "report_pack": pack,
        "memo_markdown": memo_text,
        "memo_html": _render_memo_html(memo_text),
        "memo_name": Path(memo_path).name if memo_path else None,
        "pdf_name": Path(pdf_path).name if pdf_path else None,
        "pdf_download_name": pack.get("pdf_download_name"),
        "has_pdf": bool(pdf_path and Path(pdf_path).is_file()),
    }
    return _json_clean(payload)


def _write_sidecar(summary: Dict[str, Any]) -> None:
    name = summary.get("memo_name")
    if not name:
        return
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    sidecar = REPORTS_DIR / name.replace("_memo.md", "_gui.json")
    slim = _json_clean({key: value for key, value in summary.items() if key != "memo_html"})
    sidecar.write_text(
        json.dumps(slim, indent=2, default=str, allow_nan=False),
        encoding="utf-8",
    )


def _list_reports(limit: int = 12) -> List[Dict[str, Any]]:
    if not REPORTS_DIR.is_dir():
        return []
    files = sorted(
        REPORTS_DIR.glob("*_memo.md"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    items = []
    for path in files[:limit]:
        sidecar = REPORTS_DIR / path.name.replace("_memo.md", "_gui.json")
        ticker = path.name.split("_")[0]
        items.append(
            {
                "memo_name": path.name,
                "ticker": ticker,
                "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(
                    timespec="seconds"
                ),
                "has_sidecar": sidecar.is_file(),
            }
        )
    return items


class _JobLogHandler(logging.Handler):
    def __init__(self, job_id: str):
        super().__init__()
        self.job_id = job_id
        self.setFormatter(logging.Formatter("%(asctime)s | %(name)s | %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "werkzeug":
            return
        line = redact_secrets(self.format(record))
        with JOB_LOCK:
            job = JOBS.get(self.job_id)
            if job is not None:
                job["logs"].append(line)
                job["log_total"] = int(job.get("log_total") or 0) + 1


def _report_date_from_name(name: str) -> date:
    match = re.search(r"_(\d{4}-\d{2}-\d{2})_memo\.", name or "")
    if match:
        try:
            return date.fromisoformat(match.group(1))
        except ValueError:
            pass
    return date.today()


def _safe_report_path(name: str) -> Path:
    if not name or "/" in name or "\\" in name or ":" in name or ".." in name:
        abort(400)
    base = REPORTS_DIR.resolve()
    candidate = (REPORTS_DIR / name).resolve()
    if candidate.parent != base:
        abort(400)
    return candidate


def _refresh_memo_pdf(pdf_path: Path, as_stem: Optional[str] = None) -> str:
    """Rebuild the research-note PDF and return the short download stem."""
    ticker = pdf_path.name.split("_")[0]
    markdown_path = pdf_path.with_name(re.sub(r"(?i)_memo\.pdf$", "_memo.md", pdf_path.name))
    sidecar_path = pdf_path.with_name(re.sub(r"(?i)_memo\.pdf$", "_gui.json", pdf_path.name))
    summary: Dict[str, Any] = {}
    if sidecar_path.is_file():
        try:
            loaded = json.loads(sidecar_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                summary = loaded
        except json.JSONDecodeError:
            summary = {}
    pack = summary.get("report_pack") or {}
    stem = pdf_download_stem(as_stem or summary.get("pdf_download_name"), ticker)
    if markdown_path.is_file():
        markdown_text = markdown_path.read_text(encoding="utf-8")
        identity = {
            "ticker": ticker,
            "company_name": pack.get("company_name") or summary.get("company_name"),
            "exchange": pack.get("exchange"),
            "industry": pack.get("industry") or summary.get("industry"),
            "country": pack.get("country") or summary.get("country"),
            "rating": pack.get("model_rating") or summary.get("model_rating"),
            "price_target": (
                pack.get("price_target_12m")
                if pack.get("price_target_12m") is not None
                else summary.get("price_target_12m")
            ),
            "share_price": (
                pack.get("share_price")
                if pack.get("share_price") is not None
                else summary.get("share_price")
            ),
            "upside": (
                pack.get("upside_to_pt")
                if pack.get("upside_to_pt") is not None
                else summary.get("upside_to_pt")
            ),
            "valuation_date": _report_date_from_name(pdf_path.name),
        }
        write_memo_pdf(markdown_text, pdf_path, identity=identity)
        return stem
    return stem


def _run_job(
    job_id: str,
    ticker: str,
    year: str,
    peers: List[str],
    bonds: List[str],
    openai_api_key: str,
    openai_model: str,
    llm_provider: str,
) -> None:
    handler = _JobLogHandler(job_id)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        if not RUN_LOCK.acquire(blocking=False):
            with JOB_LOCK:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = "Another run is already in progress."
            return
        try:
            with JOB_LOCK:
                JOBS[job_id]["status"] = "running"
            state = run_pipeline(
                ticker=ticker,
                target_year=year,
                peer_tickers=peers,
                target_bonds=bonds,
                openai_api_key=openai_api_key or None,
                openai_model=openai_model or None,
                llm_provider=llm_provider or None,
            )
            summary = summarize_state(state)
            _write_sidecar(summary)
            with JOB_LOCK:
                JOBS[job_id]["status"] = "done"
                JOBS[job_id]["summary"] = summary
        finally:
            RUN_LOCK.release()
    except Exception as exc:
        logger.exception("GUI pipeline run failed.")
        with JOB_LOCK:
            JOBS[job_id]["status"] = "error"
            JOBS[job_id]["error"] = redact_secrets(str(exc))
            JOBS[job_id]["trace"] = redact_secrets(traceback.format_exc())
    finally:
        root.removeHandler(handler)


def _job_public(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": job["id"],
        "status": job["status"],
        "logs": job["logs"][-400:],
        "log_total": int(job.get("log_total") or len(job["logs"])),
        "error": job.get("error"),
        "summary": job.get("summary"),
    }


@app.get("/")
def index():
    return render_template("index.html", default_year=str(date.today().year))


@app.get("/api/meta")
def api_meta():
    return jsonify({"env": _env_status(), "reports": _list_reports()})


@app.post("/api/run")
def api_run():
    payload = request.get_json(silent=True) or {}
    raw_ticker = str(payload.get("ticker") or "").strip()
    if not raw_ticker:
        return jsonify({"error": "Ticker is required."}), 400
    from equity_research.tools.sec_api import resolve_listed_symbol

    ticker = (resolve_listed_symbol(raw_ticker) or raw_ticker).strip().upper()
    year = str(payload.get("target_year") or date.today().year).strip()
    peers = _parse_symbols(str(payload.get("peers") or ""))
    bonds = _parse_symbols(str(payload.get("bonds") or ""))
    openai_api_key = str(payload.get("openai_api_key") or "").strip()
    openai_model = str(payload.get("openai_model") or "").strip()
    llm_provider = str(payload.get("llm_provider") or "auto").strip().lower()
    if RUN_LOCK.locked():
        return jsonify({"error": "A run is already in progress."}), 409
    job_id = uuid.uuid4().hex[:10]
    with JOB_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "logs": [],
            "error": None,
            "summary": None,
        }
    thread = threading.Thread(
        target=_run_job,
        args=(job_id, ticker, year, peers, bonds, openai_api_key, openai_model, llm_provider),
        daemon=True,
    )
    thread.start()
    return jsonify({"job_id": job_id})


@app.get("/api/jobs/<job_id>")
def api_job(job_id: str):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            abort(404)
        return jsonify(_json_clean(_job_public(job)))


@app.get("/api/reports/<name>")
def api_report(name: str):
    if not name.endswith("_memo.md"):
        abort(400)
    path = _safe_report_path(name)
    if not path.is_file():
        abort(404)
    text = path.read_text(encoding="utf-8")
    sidecar = path.with_name(name.replace("_memo.md", "_gui.json"))
    pdf = path.with_name(name.replace("_memo.md", "_memo.pdf"))
    summary: Optional[Dict[str, Any]] = None
    if sidecar.is_file():
        try:
            loaded = json.loads(sidecar.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                summary = loaded
        except json.JSONDecodeError:
            summary = None
    if summary is not None:
        summary["memo_markdown"] = text
        summary["memo_html"] = _render_memo_html(text)
        summary["has_pdf"] = pdf.is_file() or path.is_file()
        summary["pdf_name"] = pdf.name
        summary["pdf_download_name"] = summary.get("pdf_download_name") or name.split("_")[0]
        summary["memo_name"] = name
    else:
        ticker = name.split("_")[0]
        summary = {
            "ticker": ticker,
            "memo_markdown": text,
            "memo_html": _render_memo_html(text),
            "memo_name": name,
            "has_pdf": pdf.is_file() or path.is_file(),
            "pdf_name": pdf.name,
            "pdf_download_name": ticker,
            "partial": True,
        }
    return jsonify(_json_clean(summary))


@app.get("/api/files/<name>")
def api_file(name: str):
    path = _safe_report_path(name)
    if name.lower().endswith(".pdf"):
        markdown_path = (
            path.with_name(name[:-9] + "_memo.md")
            if name.lower().endswith("_memo.pdf")
            else None
        )
        has_md = bool(markdown_path and markdown_path.is_file())
        if not path.is_file() and not has_md:
            abort(404)
        stem = pdf_download_stem(request.args.get("as"), name.split("_")[0])
        needs_build = has_md and (
            not path.is_file()
            or markdown_path.stat().st_mtime > path.stat().st_mtime
        )
        if needs_build:
            try:
                stem = _refresh_memo_pdf(path, request.args.get("as"))
            except Exception:
                logger.exception("Could not build PDF %s.", name)
        if not path.is_file():
            abort(404)
        return send_file(path, as_attachment=True, download_name=f"{stem}.pdf")
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True)


def main() -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    print("Research desk GUI  http://127.0.0.1:5050")
    print("Paste an OpenAI or Gemini API key in the form, or set it in .env.")
    app.run(host="127.0.0.1", port=5050, debug=False, threaded=True)


if __name__ == "__main__":
    main()
