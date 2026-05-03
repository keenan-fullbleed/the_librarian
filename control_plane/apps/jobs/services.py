from __future__ import annotations

import difflib
import inspect
import os
import json
import html as html_lib
import py_compile
import re
import shutil
import traceback
import uuid
import time
import tempfile
import subprocess
import sys
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from django.conf import settings
from django.db import transaction

from apps.obs import ContractValidator, ObsEventEmitter
from apps.runner import (
    ClaudeOrchestratorRunner,
    ClaudeRunnerError,
    CodexRunner,
    CodexRunnerError,
    FullbleedRunner,
    FullbleedRunnerError,
)
from apps.runner.fullbleed_runner import assert_stage_result_contract

from .models import (
    Artifact,
    Attempt,
    AttemptStatus,
    AuditEvent,
    Issue,
    Job,
    JobStatus,
    StageName,
    Task,
    TaskStatus,
)
from .gates import evaluate_quality_gates
from .storage import ArtifactStore, LocalFilesystemArtifactStore


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


DEFAULT_TASK_MAX_RETRIES = 2
DEFAULT_TASK_BACKOFF_SECONDS = 1.0
DEFAULT_TASK_BACKOFF_MULTIPLIER = 2.0
DEFAULT_ATTEMPT_BUDGET = 1
DEFAULT_ORCHESTRATOR_MODEL = "gpt-5.3-codex"
DEFAULT_ORCHESTRATOR_PAGE_PREVIEW_CHARS = 20000
DEFAULT_ORCHESTRATOR_SOURCE_PAGE_PREVIEW_CHARS = 3000
DEFAULT_TEXT_AND_LOOK_MAX_SPOT_CHECKS = 8
DEFAULT_TEXT_AND_LOOK_SPOTCHECK_MIN_MATCH_RATIO = 0.65
DEFAULT_TEXT_AND_LOOK_SOURCE_PREVIEW_IMAGE_PAGES = 4
DEFAULT_VERACITY_REMEDIATION_MAX_MISMATCHES = 6
DEFAULT_TEMPLATE_OVERLAY_ENABLED = False
DEFAULT_FALLBACK_REFERENCE_SCAFFOLD_ENABLED = False
DEFAULT_SCAFFOLD_JOB_REPORT_AUTHORING_ENABLED = True
AUTHORING_RUNTIME_PREVIEW_IMAGE_PATTERNS = (
    r"source_page_\d+\.png",
    r"[/\\\\]source_page_previews[/\\\\]",
    r"visual_blueprint_page_\d+\.png",
    r"[/\\\\]visual_blueprint_previews[/\\\\]",
    r"annotation_image_path",
    r"resolve_source_page_image",
    r"verify\.output\.page\d+\.png",
    r"[/\\\\]verify\.output\.verify\.images[/\\\\]",
)
AUTHORING_FACSIMILE_MARKERS = (
    "facsimile",
    "page-facsimile",
    "full-page image",
    "full page image",
    "object-fit: fill",
    "object-fit: cover",
)
AUTHORING_TRANSCRIPT_MARKERS = (
    "page-transcript",
    "transcript-overlay",
    "transcript overlay",
    "accessible overlay",
    "text overlay",
    "page-transcript-wrap",
)
AUTHORING_HIDDEN_TEXT_PATTERNS = (
    r"opacity\s*:\s*0(?:[;}]|\b)",
    r"color\s*:\s*transparent\b",
    r"color\s*:\s*(?:white|#fff(?:fff)?)\b",
    r"clip\s*:\s*rect\(",
    r"clip-path\s*:\s*inset\(",
    r"text-indent\s*:\s*-\d{3,}",
    r"font-size\s*:\s*0(?:px|pt|rem|em|%)?\b",
)
REFERENCE_FULLBLEED_REPO = Path(
    os.getenv("THE_LIBRARIAN_FULLBLEED_REFERENCE_DIR", "")
    or Path(settings.BASE_DIR).parent / "references" / "fullbleed-official"
).expanduser()
FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR = (
    REFERENCE_FULLBLEED_REPO
    / "python"
    / "fullbleed_cli"
    / "scaffold_templates"
    / "new"
    / "accessible"
)
FULLBLEED_ACCESSIBLE_SCAFFOLD_RUNTIME_FIXTURE_DIR = (
    Path(settings.BASE_DIR).parent / "tmp_accessible_scaffold"
)
FULLBLEED_ACCESSIBILITY_MARKUP_GUIDE = """Framework-first constraints for orchestration outputs:
- Primary deliverable is Python authoring: report.py plus reusable components/styles. Generated HTML/CSS are render outputs from report.py, not the primary authored artifact.
- Generated output must be complete HTML with one deterministic root and one page wrapper per source page.
- Author through report.py and shared python components first; avoid one-off inline structure when reusable primitives can be created.
- Use and extend primitives from fullbleed.ui.accessibility first; do not create a parallel component taxonomy when the local scaffold or python/fullbleed/ui/accessibility.py already covers the pattern.
- Treat generic fullbleed.ui helpers as minimal glue only (for example Document/el/validation), not as the authoring component vocabulary.
- Creating new reusable components is allowed, but those components should be composed from fullbleed.ui.accessibility primitives and semantic HTML rather than generic visual kits.
- Use fullbleed-style semantic structure:
  - Root: <main class=\"fb-document-root ui-main\" data-fb-role=\"document-root\">...</main>
  - Scaffold-friendly alternatives from local accessible starter are acceptable:
    - root: <main class=\"scaffold-root\">
    - section blocks: class \"ui-section\"
    - heading: class \"ui-heading\"
    - field list: class \"ui-field-grid\" with \"ui-dt\"/\"ui-dd\"
    - table: class \"ui-semantic-table\" with \"ui-col-header\"/\"ui-row-header\"/\"ui-data-cell\"
  - Page sections: <section class=\"fb-page ui-section\" role=\"region\" aria-label=\"Page N\" data-fb-page=\"N\">...</section>
  - Prefer <h1>/<h2>/<h3> headings, <p>, <ul>/<ol>, <table> and <dl>/<dt>/<dd>.
- For any non-tabular key/value block, use <dl><dt><dd>.
- For data tables, use canonical classes: ui-table, ui-thead, ui-tbody, ui-tr, ui-th, ui-td.
- Preserve reading order exactly as source page order.
- Add deterministic @page sizing/margins, no script, no external stylesheet links.
- Include explicit page breaks so total output pages maps to source pages.
- Avoid visual styling shortcuts that shift layout (no vw/vh, no calc, no viewport-driven sizing).
- Assume the engine has broad Bootstrap 5.0.0 CSS support plus fonts, assets, SVG/logo/image placement, rendered page-image emission, and observability traces unless supplied runtime evidence says otherwise.
- The packaged 0.6.9 accessible scaffold may not enable Bootstrap by default; treat Bootstrap as available engine/runtime support that may still need vendoring or activation in report.py.
- If source imagery exists (logo, seal, figure, signature mark, chart, photo), use supported asset/image/decorative primitives rather than omitting it.
- When isolated image regions are available as job-local asset crops, treat them as approved source-derived assets and place them deliberately under assets/ rather than reusing page previews.
- For simple marks, logos, rules, or icons with obvious geometry, recreating them as inline SVG/CSS primitives is allowed and often preferable to raster use.
- Treat attached source-page previews, visual-blueprint previews, and previous output page images as inspection evidence only; never embed those runtime/debug images back into the authored output.
- Do not author full-page facsimile backgrounds/screenshots of the source document.
- Do not hide transcript text with transparent/white/opacity-zero/clipped overlays to game parity metrics.
Manual parity heuristics for form-like source documents:
- Calibrate page margins and typography first (for this corpus, many forms fit best near 0.70in-0.80in with 8.5pt-11pt text bands).
- Preserve brand lockups as a dedicated component and tune glyph scale/letterspacing; avoid oversized all-caps substitutions.
- Keep label lines and signature rows from wrapping by using deterministic column widths and `white-space: nowrap` on short headers.
- Signature sections should keep line geometry stable across passes: one pre-signature line row, one label row, one post-signature line row unless the source proves otherwise.
- For key/value forms, prioritize thin line-rule geometry and spacing parity over decorative styling.
"""
PARITY_DENSITY_CSS = """/* Control-plane parity recovery hardening */
.cav-page,
.page,
.page-section {
  page-break-before: auto !important;
  page-break-after: auto !important;
  break-before: auto !important;
  break-after: auto !important;
  break-inside: auto !important;
}
.cav-page,
.page,
.page-section {
  page-break-inside: auto !important;
}
body,
html {
  margin: 0 !important;
  padding: 0 !important;
  font-size: 10pt !important;
  line-height: 1.2 !important;
}
*,
*::before,
*::after {
  margin: 0;
  padding: 0;
}
h1,
h2,
h3,
h4,
h5,
h6,
p,
ul,
ol,
li,
dl,
dt,
dd,
table,
tr,
th,
td {
  margin-top: 0.2rem !important;
  margin-bottom: 0.2rem !important;
  padding-top: 0 !important;
  padding-bottom: 0 !important;
}
ol,
ul {
  padding-left: 1.5rem !important;
}
td,
th {
  padding-right: 0.25rem !important;
}"""


_EMBEDDED_STYLE_RE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.I | re.S)


def _runtime_root() -> Path:
    return Path(settings.BASE_DIR) / "runtime"


def _scaffold_library_root() -> Path:
    configured = str(os.getenv("THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR", "") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (_runtime_root() / "scaffold_library").resolve()


def _copy_seed_file_if_missing(source_path: Path, destination_path: Path) -> bool:
    if not source_path.exists() or destination_path.exists():
        return False
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    destination_path.write_bytes(source_path.read_bytes())
    return True


def _copy_seed_tree_if_missing(source_root: Path, destination_root: Path) -> list[str]:
    copied_paths: list[str] = []
    if not source_root.exists() or not source_root.is_dir():
        return copied_paths
    for source_path in source_root.rglob("*"):
        if not source_path.is_file():
            continue
        relative = source_path.relative_to(source_root)
        destination_path = destination_root / relative
        if _copy_seed_file_if_missing(source_path, destination_path):
            copied_paths.append(str(destination_path))
    return copied_paths


def _fullbleed_builtin_bootstrap_asset_path() -> Path | None:
    try:
        import fullbleed_assets  # type: ignore
    except Exception:
        return None
    try:
        asset_path = Path(fullbleed_assets.asset_path("bootstrap.min.css"))
    except Exception:
        return None
    return asset_path if asset_path.exists() else None


def _enable_bootstrap_in_scaffold_report(report_path: Path) -> bool:
    if not report_path.exists():
        return False
    try:
        original = report_path.read_text(encoding="utf-8")
    except Exception:
        return False
    updated = original.replace("bootstrap=False,", "bootstrap=True,", 1)
    if updated == original:
        return False
    report_path.write_text(updated, encoding="utf-8")
    return True


def _ensure_scaffold_library_workspace() -> dict[str, Any]:
    root = _scaffold_library_root()
    components_dir = root / "components"
    styles_dir = root / "styles"
    vendor_dir = root / "vendor"
    fonts_dir = root / "fonts"
    assets_dir = root / "assets"
    job_inputs_dir = root / "job_inputs"
    reports_dir = root / "reports"
    promotions_dir = root / "promotions"
    for path in (
        root,
        components_dir,
        styles_dir,
        vendor_dir,
        fonts_dir,
        assets_dir,
        job_inputs_dir,
        reports_dir,
        promotions_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)

    seeded_paths: list[str] = []
    for relative in ("README.md", "report.py", "styles/report.css"):
        source_path = FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR / relative
        destination_path = root / relative
        if _copy_seed_file_if_missing(source_path, destination_path):
            seeded_paths.append(str(destination_path))
    seeded_paths.extend(
        _copy_seed_tree_if_missing(
            FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR / "vendor",
            vendor_dir,
        )
    )
    bootstrap_asset_path = _fullbleed_builtin_bootstrap_asset_path()
    if bootstrap_asset_path is not None:
        bootstrap_destination_path = vendor_dir / "css" / "bootstrap.min.css"
        if _copy_seed_file_if_missing(bootstrap_asset_path, bootstrap_destination_path):
            seeded_paths.append(str(bootstrap_destination_path))
    if _enable_bootstrap_in_scaffold_report(root / "report.py"):
        seeded_paths.append(str(root / "report.py"))

    created_ts = utc_now().replace(microsecond=0).isoformat()
    manifest_path = root / "scaffold_library.manifest.json"
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(existing_manifest, dict):
                created_ts = str(existing_manifest.get("created_ts") or created_ts)
        except Exception:
            pass
    manifest_payload = {
        "schema": "org.the_librarian.scaffold_library_manifest.v1",
        "created_ts": created_ts,
        "updated_ts": utc_now().replace(microsecond=0).isoformat(),
        "root": str(root),
        "paths": {
            "components_dir": str(components_dir),
            "styles_dir": str(styles_dir),
            "vendor_dir": str(vendor_dir),
            "fonts_dir": str(fonts_dir),
            "assets_dir": str(assets_dir),
            "job_inputs_dir": str(job_inputs_dir),
            "reports_dir": str(reports_dir),
            "promotions_dir": str(promotions_dir),
            "report_py": str(root / "report.py"),
            "readme": str(root / "README.md"),
        },
        "seeded_files": seeded_paths,
    }
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "enabled": True,
        "root": str(root),
        "manifest_path": str(manifest_path),
        **manifest_payload["paths"],
    }


def _build_scaffold_job_report_py(*, job_id: str, source_pdf_path: str) -> str:
    job_id_json = json.dumps(job_id, ensure_ascii=True)
    source_pdf_path_json = json.dumps(source_pdf_path, ensure_ascii=True)
    lines = [
        "from __future__ import annotations",
        "",
        "import html",
        "import json",
        "import sys",
        "from pathlib import Path",
        "",
        f"JOB_ID = {job_id_json}",
        f"SOURCE_PDF_PATH = {source_pdf_path_json}",
        "ROOT = Path(__file__).resolve().parent",
        "LIBRARY_ROOT = ROOT.parent.parent",
        "COMPONENTS_DIR = LIBRARY_ROOT / \"components\"",
        "STYLES_DIR = LIBRARY_ROOT / \"styles\"",
        "DATA_PATH = ROOT / \"document.data.json\"",
        "LAYOUT_PATH = ROOT / \"document.layout.json\"",
        "VISUAL_MAP_PATH = ROOT / \"document.visual_map.json\"",
        "VISUAL_ASSETS_PATH = ROOT / \"document.visual_assets.json\"",
        "OUTPUT_DIR = ROOT / \"output\"",
        "OUTPUT_HTML = OUTPUT_DIR / \"document.generated.html\"",
        "OUTPUT_CSS = OUTPUT_DIR / \"document.generated.css\"",
        "RUN_REPORT = OUTPUT_DIR / \"report.run.json\"",
        "",
        "def _bootstrap_import_paths() -> None:",
        "    for candidate in (LIBRARY_ROOT, ROOT, ROOT.parent):",
        "        if candidate.exists():",
        "            candidate_text = str(candidate)",
        "            if candidate_text not in sys.path:",
        "                sys.path.insert(0, candidate_text)",
        "",
        "_bootstrap_import_paths()",
        "",
        "def _load_json(path: Path) -> dict:",
        "    if not path.exists():",
        "        return {}",
        "    try:",
        "        payload = json.loads(path.read_text(encoding=\"utf-8\"))",
        "    except Exception:",
        "        return {}",
        "    return payload if isinstance(payload, dict) else {}",
        "",
        "def _build_sections(pages: list[dict]) -> str:",
        "    sections: list[str] = []",
        "    for idx, page in enumerate(pages, start=1):",
        "        page_no = idx",
        "        if isinstance(page, dict):",
        "            try:",
        "                page_no = int(page.get(\"page\") or idx)",
        "            except (TypeError, ValueError):",
        "                page_no = idx",
        "        page_text = str(page.get(\"text\") or \"\").strip() if isinstance(page, dict) else \"\"",
        "        page_break = \" page-break\" if idx > 1 else \"\"",
        "        if page_text:",
        "            body = (",
        "                \"      <p class=\\\"page-note\\\">Extracted source text.</p>\\n\"",
        "                + \"      <pre class=\\\"page-text\\\">\"",
        "                + html.escape(page_text[:12000])",
        "                + \"</pre>\\n\"",
        "            )",
        "        else:",
        "            body = (",
        "                \"      <p class=\\\"page-note\\\">No extractable text for this page.</p>\\n\"",
        "                \"      <p class=\\\"page-note\\\">Author semantic content for parity and accessibility.</p>\\n\"",
        "            )",
        "        sections.append(",
        "            \"    <section class=\\\"report-page\"",
        "            + page_break",
        "            + \"\\\" aria-labelledby=\\\"page-\"",
        "            + str(page_no)",
        "            + \"-heading\\\">\\n\"",
        "            + \"      <h2 id=\\\"page-\"",
        "            + str(page_no)",
        "            + \"-heading\\\">Source Page \"",
        "            + str(page_no)",
        "            + \"</h2>\\n\"",
        "            + body",
        "            + \"    </section>\"",
        "        )",
        "    return \"\\n\".join(sections)",
        "",
        "def _build_html(data_payload: dict) -> str:",
        "    title = str(data_payload.get(\"document_title\") or (\"job_\" + JOB_ID))",
        "    pages_obj = data_payload.get(\"pages\")",
        "    pages = pages_obj if isinstance(pages_obj, list) else []",
        "    if not pages:",
        "        pages = [{\"page\": 1, \"text\": \"\"}]",
        "    sections = _build_sections(pages)",
        "    return (",
        "        \"<!doctype html>\\n\"",
        "        \"<html lang=\\\"en\\\">\\n\"",
        "        \"<head>\\n\"",
        "        \"  <meta charset=\\\"utf-8\\\" />\\n\"",
        "        \"  <meta name=\\\"viewport\\\" content=\\\"width=device-width, initial-scale=1\\\" />\\n\"",
        "        \"  <title>\" + html.escape(title) + \"</title>\\n\"",
        "        \"</head>\\n\"",
        "        \"<body role=\\\"document\\\">\\n\"",
        "        \"  <header class=\\\"report-header\\\">\\n\"",
        "        \"    <h1>\" + html.escape(title) + \"</h1>\\n\"",
        "        \"    <p>Job: \" + html.escape(JOB_ID) + \"</p>\\n\"",
        "        \"    <p>Source: \" + html.escape(SOURCE_PDF_PATH) + \"</p>\\n\"",
        "        \"  </header>\\n\"",
        "        \"  <main class=\\\"report-main\\\" aria-label=\\\"Document pages\\\">\\n\"",
        "        + sections",
        "        + \"\\n  </main>\\n\"",
        "        \"</body>\\n\"",
        "        \"</html>\\n\"",
        "    )",
        "",
        "def _build_css() -> str:",
        "    return (",
        "        \"@page { size: letter; margin: 0.5in; }\\n\"",
        "        \"body { font-family: Helvetica, Arial, sans-serif; font-size: 11pt; color: #111827; }\\n\"",
        "        \".report-header { border: 1px solid #d1d5db; padding: 12px; margin-bottom: 12px; }\\n\"",
        "        \".report-header h1 { font-size: 18pt; margin: 0 0 8px 0; }\\n\"",
        "        \".report-header p { margin: 2px 0; }\\n\"",
        "        \".report-page { border: 1px solid #d1d5db; padding: 12px; margin-bottom: 10px; }\\n\"",
        "        \".report-page h2 { font-size: 14pt; margin: 0 0 8px 0; }\\n\"",
        "        \".page-note { margin: 4px 0; }\\n\"",
        "        \".page-text { white-space: pre-wrap; font-size: 10pt; line-height: 1.35; background: #f9fafb; border: 1px solid #e5e7eb; padding: 10px; }\\n\"",
        "        \".page-break { break-before: page; }\\n\"",
        "    )",
        "",
        "def main() -> int:",
        "    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)",
        "    data_payload = _load_json(DATA_PATH)",
        "    layout_payload = _load_json(LAYOUT_PATH)",
        "    visual_map_payload = _load_json(VISUAL_MAP_PATH)",
        "    visual_assets_payload = _load_json(VISUAL_ASSETS_PATH)",
        "    html_text = _build_html(data_payload)",
        "    css_text = _build_css()",
        "    OUTPUT_HTML.write_text(html_text, encoding=\"utf-8\")",
        "    OUTPUT_CSS.write_text(css_text, encoding=\"utf-8\")",
        "    report_payload = {",
        "        \"schema\": \"org.the_librarian.scaffold_job_report_run.v1\",",
        "        \"job_id\": JOB_ID,",
        "        \"source_pdf_path\": SOURCE_PDF_PATH,",
        "        \"data_path\": str(DATA_PATH),",
        "        \"layout_path\": str(LAYOUT_PATH),",
        "        \"visual_map_path\": str(VISUAL_MAP_PATH),",
        "        \"visual_map_page_count\": int(visual_map_payload.get(\"page_count\") or 0),",
        "        \"visual_assets_path\": str(VISUAL_ASSETS_PATH),",
        "        \"visual_asset_count\": int(visual_assets_payload.get(\"asset_count\") or 0),",
        "        \"components_dir\": str(COMPONENTS_DIR),",
        "        \"styles_dir\": str(STYLES_DIR),",
        "        \"output_html\": str(OUTPUT_HTML),",
        "        \"output_css\": str(OUTPUT_CSS),",
        "        \"page_count\": int(len(data_payload.get(\"pages\") or [])),",
        "        \"layout_page_count\": int(layout_payload.get(\"page_count\") or 0),",
        "    }",
        "    RUN_REPORT.write_text(",
        "        json.dumps(report_payload, ensure_ascii=True, indent=2) + \"\\n\",",
        "        encoding=\"utf-8\",",
        "    )",
        "    print(\"[scaffold-job-report] wrote \" + str(OUTPUT_HTML))",
        "    print(\"[scaffold-job-report] wrote \" + str(OUTPUT_CSS))",
        "    print(\"[scaffold-job-report] wrote \" + str(RUN_REPORT))",
        "    return 0",
        "",
        "if __name__ == \"__main__\":",
        "    raise SystemExit(main())",
    ]
    return "\n".join(lines) + "\n"


def _ensure_scaffold_report_proxy_package(
    *,
    report_dir: Path,
    package_name: str,
    target_dir: Path,
) -> Path:
    package_dir = report_dir / package_name
    package_dir.mkdir(parents=True, exist_ok=True)
    target_text = str(target_dir.resolve())
    marker = "# librarian-scaffold-shared-path"
    proxy_source = "\n".join(
        [
            marker,
            "from pkgutil import extend_path as _librarian_extend_path",
            "from pathlib import Path as _FarpPath",
            "",
            "__path__ = _librarian_extend_path(__path__, __name__)",
            f"_SHARED_DIR = _FarpPath({json.dumps(target_text, ensure_ascii=True)})",
            "if _SHARED_DIR.exists():",
            "    _shared_text = str(_SHARED_DIR)",
            "    if _shared_text not in __path__:",
            "        __path__.append(_shared_text)",
            "",
        ]
    )
    init_path = package_dir / "__init__.py"
    existing = init_path.read_text(encoding='utf-8') if init_path.exists() else ""
    if marker in existing:
        return init_path
    if existing.strip():
        init_path.write_text(existing.rstrip() + "\n\n" + proxy_source, encoding="utf-8")
    else:
        init_path.write_text(proxy_source, encoding="utf-8")
    return init_path


def _ensure_scaffold_report_runtime_packages(
    *,
    report_dir: Path,
    scaffold_root: Path,
) -> dict[str, str]:
    proxy_package_paths: dict[str, str] = {}
    for package_name in ("components", "styles"):
        target_dir = scaffold_root / package_name
        if not target_dir.exists():
            continue
        proxy_init = _ensure_scaffold_report_proxy_package(
            report_dir=report_dir,
            package_name=package_name,
            target_dir=target_dir,
        )
        proxy_package_paths[package_name] = str(proxy_init)
    return proxy_package_paths


def _copy_tree_contents(*, source_dir: Path, destination_dir: Path) -> None:
    if not source_dir.exists() or not source_dir.is_dir():
        return
    for child in source_dir.iterdir():
        target = destination_dir / child.name
        if child.is_dir():
            shutil.copytree(child, target, dirs_exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(child, target)


def _remove_pycache_dirs(root_dir: Path) -> None:
    if not root_dir.exists() or not root_dir.is_dir():
        return
    for candidate in root_dir.rglob("__pycache__"):
        if candidate.is_dir():
            shutil.rmtree(candidate, ignore_errors=True)


def _reset_scaffold_job_report_workspace(*, job_report_dir: Path) -> dict[str, Any]:
    job_report_dir.mkdir(parents=True, exist_ok=True)
    removed_paths: list[str] = []
    for name in ("components", "styles", "assets", "fonts", "output"):
        target = job_report_dir / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed_paths.append(str(target))
        elif target.exists():
            try:
                target.unlink()
                removed_paths.append(str(target))
            except Exception:
                pass
    _remove_pycache_dirs(job_report_dir)
    return {
        "job_report_dir": str(job_report_dir),
        "removed_paths": removed_paths,
    }


def _refresh_scaffold_attempt_workspace(
    *,
    job_report_dir: Path,
    attempt_dir: Path,
    copy_job_local_modules: bool = True,
) -> dict[str, str]:
    if attempt_dir.exists():
        shutil.rmtree(attempt_dir, ignore_errors=True)
    attempt_dir.mkdir(parents=True, exist_ok=True)
    for filename in (
        "report.py",
        "report.manifest.json",
        "document.data.json",
        "document.layout.json",
        "document.visual_map.json",
    ):
        source_file = job_report_dir / filename
        if source_file.exists() and source_file.is_file():
            shutil.copy2(source_file, attempt_dir / filename)
    module_dirs = ("components", "styles") if copy_job_local_modules else ()
    for dirname in (*module_dirs, "assets", "fonts"):
        _copy_tree_contents(
            source_dir=job_report_dir / dirname,
            destination_dir=attempt_dir / dirname,
        )
    return {
        "attempt_dir": str(attempt_dir),
        "report_py_path": str(attempt_dir / "report.py"),
    }


def _is_starter_scaffold_report_py(
    *,
    report_py_text: str,
    job_id: str,
    source_pdf_path: str,
) -> bool:
    candidate = _strip_markdown_fence(report_py_text).strip()
    if not candidate:
        return False
    starter = _build_scaffold_job_report_py(
        job_id=job_id,
        source_pdf_path=source_pdf_path,
    ).strip()
    return candidate == starter


def _looks_like_starter_scaffold_output(html_text: str) -> bool:
    lowered = str(html_text or "").strip().lower()
    if not lowered:
        return False
    starter_markers = (
        '<section class="report-page',
        "extracted source text.",
        "no extractable text for this page.",
        "<p>job:",
        "<p>source:",
        "source page 1",
    )
    hit_count = sum(1 for marker in starter_markers if marker in lowered)
    return hit_count >= 3


def _stage_scaffold_job_bundle(
    *,
    job: Job,
    attempt: Attempt,
    source_path: Path,
    scaffold_inputs: dict[str, Any] | None,
    template_overlay_config: dict[str, Any] | None,
    authoring_html_path: Path,
    authoring_css_path: Path,
) -> dict[str, Any] | None:
    if not isinstance(scaffold_inputs, dict) or not bool(scaffold_inputs.get("enabled")):
        return None

    workspace = _ensure_scaffold_library_workspace()
    job_inputs_text = str(workspace.get("job_inputs_dir") or "").strip()
    if not job_inputs_text:
        return None
    job_inputs_dir = Path(job_inputs_text)
    reports_dir_text = str(workspace.get("reports_dir") or "").strip()
    reports_dir = (
        Path(reports_dir_text)
        if reports_dir_text
        else Path(str(workspace.get("root") or "")).resolve() / "reports"
    )
    reports_dir.mkdir(parents=True, exist_ok=True)

    bundle_dir = job_inputs_dir / f"job_{job.id}" / f"attempt_{attempt.attempt_number}"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    job_report_dir = reports_dir / f"job_{job.id}"
    job_report_dir.mkdir(parents=True, exist_ok=True)
    _reset_scaffold_job_report_workspace(job_report_dir=job_report_dir)
    report_attempt_dir = job_report_dir / "attempts" / f"attempt_{attempt.attempt_number}"
    if report_attempt_dir.exists():
        shutil.rmtree(report_attempt_dir, ignore_errors=True)
    report_attempt_dir.mkdir(parents=True, exist_ok=True)

    def _copy_if_exists(
        candidate_path: Path | None,
        destination_name: str,
        *,
        target_dir: Path = bundle_dir,
    ) -> str:
        if candidate_path is None or not candidate_path.exists() or not candidate_path.is_file():
            return ""
        target = target_dir / destination_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(candidate_path.read_bytes())
        return str(target)

    def _optional_path(raw: Any) -> Path | None:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            return Path(text)
        except Exception:
            return None

    data_source = _optional_path(scaffold_inputs.get("data_path"))
    layout_source = _optional_path(scaffold_inputs.get("layout_path"))
    visual_map_source = _optional_path(scaffold_inputs.get("visual_map_path"))
    visual_assets_source = _optional_path(scaffold_inputs.get("visual_assets_path"))
    binding_source = _optional_path((template_overlay_config or {}).get("template_binding_path"))
    templates_source = _optional_path((template_overlay_config or {}).get("templates_json_path"))

    copied_data = _copy_if_exists(data_source, "document.data.json")
    copied_layout = _copy_if_exists(layout_source, "document.layout.json")
    copied_visual_map = _copy_if_exists(visual_map_source, "document.visual_map.json")
    copied_visual_assets = _copy_if_exists(visual_assets_source, "document.visual_assets.json")
    copied_binding = _copy_if_exists(binding_source, "template.binding.json")
    copied_templates = _copy_if_exists(templates_source, "template.templates.json")
    copied_html = _copy_if_exists(authoring_html_path, authoring_html_path.name)
    copied_css = _copy_if_exists(authoring_css_path, authoring_css_path.name)
    report_data = _copy_if_exists(data_source, "document.data.json", target_dir=job_report_dir)
    report_layout = _copy_if_exists(layout_source, "document.layout.json", target_dir=job_report_dir)
    report_visual_map = _copy_if_exists(
        visual_map_source,
        "document.visual_map.json",
        target_dir=job_report_dir,
    )
    report_visual_assets = _copy_if_exists(
        visual_assets_source,
        "document.visual_assets.json",
        target_dir=job_report_dir,
    )
    report_attempt_data = _copy_if_exists(
        data_source,
        "document.data.json",
        target_dir=report_attempt_dir,
    )
    report_attempt_layout = _copy_if_exists(
        layout_source,
        "document.layout.json",
        target_dir=report_attempt_dir,
    )
    report_attempt_visual_map = _copy_if_exists(
        visual_map_source,
        "document.visual_map.json",
        target_dir=report_attempt_dir,
    )
    report_attempt_visual_assets = _copy_if_exists(
        visual_assets_source,
        "document.visual_assets.json",
        target_dir=report_attempt_dir,
    )

    job_report_path = job_report_dir / "report.py"
    if not job_report_path.exists():
        job_report_path.write_text(
            _build_scaffold_job_report_py(
                job_id=str(job.id),
                source_pdf_path=str(source_path.resolve()),
            ),
            encoding="utf-8",
        )
    report_manifest_payload = {
        "schema": "org.the_librarian.scaffold_job_report_manifest.v1",
        "created_ts": utc_now().replace(microsecond=0).isoformat(),
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": int(attempt.attempt_number),
        "source_pdf_path": str(source_path.resolve()),
        "paths": {
            "reports_root": str(reports_dir),
            "job_report_dir": str(job_report_dir),
            "job_report_py": str(job_report_path),
            "job_data_json": report_data or None,
            "job_layout_json": report_layout or None,
            "job_visual_map_json": report_visual_map or None,
            "job_visual_assets_json": report_visual_assets or None,
            "attempt_dir": str(report_attempt_dir),
            "attempt_data_json": report_attempt_data or None,
            "attempt_layout_json": report_attempt_layout or None,
            "attempt_visual_map_json": report_attempt_visual_map or None,
            "attempt_visual_assets_json": report_attempt_visual_assets or None,
            "shared_components_dir": str(workspace.get("components_dir") or ""),
            "shared_styles_dir": str(workspace.get("styles_dir") or ""),
        },
    }
    report_manifest_path = job_report_dir / "report.manifest.json"
    report_manifest_path.write_text(
        json.dumps(report_manifest_payload, ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )

    manifest_payload = {
        "schema": "org.the_librarian.scaffold_job_bundle.v1",
        "created_ts": utc_now().replace(microsecond=0).isoformat(),
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": int(attempt.attempt_number),
        "source_pdf_path": str(source_path.resolve()),
        "scaffold_library_root": str(workspace.get("root") or ""),
        "paths": {
            "bundle_dir": str(bundle_dir),
            "data_json": copied_data or None,
            "layout_json": copied_layout or None,
            "visual_map_json": copied_visual_map or None,
            "visual_assets_json": copied_visual_assets or None,
            "template_binding_json": copied_binding or None,
            "template_templates_json": copied_templates or None,
            "authoring_html": copied_html or None,
            "authoring_css": copied_css or None,
            "job_report_dir": str(job_report_dir),
            "job_report_py": str(job_report_path),
            "job_report_manifest_json": str(report_manifest_path),
        },
    }
    manifest_path = bundle_dir / "bundle.manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "enabled": True,
        "scaffold_library_root": str(workspace.get("root") or ""),
        "workspace_manifest_path": str(workspace.get("manifest_path") or ""),
        "bundle_dir": str(bundle_dir),
        "bundle_manifest_path": str(manifest_path),
        "data_path": copied_data or (str(data_source) if data_source is not None else ""),
        "layout_path": copied_layout or (str(layout_source) if layout_source is not None else ""),
        "visual_map_path": copied_visual_map or (str(visual_map_source) if visual_map_source is not None else ""),
        "visual_assets_path": copied_visual_assets or (str(visual_assets_source) if visual_assets_source is not None else ""),
        "template_binding_path": copied_binding or "",
        "template_templates_path": copied_templates or "",
        "authoring_html_path": copied_html or "",
        "authoring_css_path": copied_css or "",
        "reports_dir": str(reports_dir),
        "job_report_dir": str(job_report_dir),
        "job_report_path": str(job_report_path),
        "job_report_attempt_dir": str(report_attempt_dir),
        "job_report_attempt_path": str(report_attempt_dir / "report.py"),
        "job_report_manifest_path": str(report_manifest_path),
        "job_report_data_path": report_data or "",
        "job_report_layout_path": report_layout or "",
        "job_report_visual_map_path": report_visual_map or "",
        "job_report_visual_assets_path": report_visual_assets or "",
    }


def _materialize_scaffold_job_report_authoring(
    *,
    scaffold_bundle_context: dict[str, Any] | None,
    execution_label: str = "",
) -> dict[str, Any] | None:
    if not isinstance(scaffold_bundle_context, dict):
        return None
    report_py_text = str(scaffold_bundle_context.get("job_report_path") or "").strip()
    if not report_py_text:
        return None
    report_py_path = Path(report_py_text)
    if not report_py_path.exists():
        return None
    report_dir = report_py_path.parent
    source_dir_text = str(
        scaffold_bundle_context.get("job_report_source_dir")
        or scaffold_bundle_context.get("report_source_dir")
        or ""
    ).strip()
    source_report_dir = Path(source_dir_text) if source_dir_text else report_dir
    attempt_dir_text = str(
        scaffold_bundle_context.get("job_report_attempt_dir")
        or scaffold_bundle_context.get("report_attempt_dir")
        or ""
    ).strip()
    execution_report_dir = Path(attempt_dir_text) if attempt_dir_text else report_dir
    scaffold_root_text = str(
        scaffold_bundle_context.get("scaffold_library_root") or ""
    ).strip()
    if scaffold_root_text:
        scaffold_root = Path(scaffold_root_text)
    else:
        scaffold_root = report_dir.parent.parent
    attempt_workspace_already_refreshed = bool(
        scaffold_bundle_context.get("attempt_workspace_already_refreshed")
    )
    try:
        report_source = report_py_path.read_text(encoding="utf-8")
        normalized_report_source = _normalize_model_source_text(report_source)
        if normalized_report_source and normalized_report_source != report_source:
            report_py_path.write_text(normalized_report_source, encoding="utf-8")
    except Exception:
        pass
    if attempt_dir_text and not attempt_workspace_already_refreshed:
        execution_snapshot = _refresh_scaffold_attempt_workspace(
            job_report_dir=source_report_dir,
            attempt_dir=execution_report_dir,
        )
        execution_report_py_path = Path(
            str(execution_snapshot.get("report_py_path") or "").strip()
        )
    else:
        execution_report_py_path = report_py_path
    output_dir = execution_report_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    debug_suffix = f".{execution_label}" if str(execution_label or "").strip() else ""
    generated_html = output_dir / "document.generated.html"
    generated_css = output_dir / "document.generated.css"
    run_report = output_dir / "report.run.json"
    preflight_report = output_dir / f"report.preflight{debug_suffix}.json"
    execution_report = output_dir / f"report.exec{debug_suffix}.json"
    stdout_log = output_dir / f"report.stdout{debug_suffix}.log"
    stderr_log = output_dir / f"report.stderr{debug_suffix}.log"
    proxy_package_paths = _ensure_scaffold_report_runtime_packages(
        report_dir=execution_report_dir,
        scaffold_root=scaffold_root,
    )
    command = [sys.executable, str(execution_report_py_path)]
    env = os.environ.copy()
    pythonpath_entries: list[str] = []
    for candidate in (
        execution_report_dir,
        execution_report_dir.parent,
        scaffold_root,
        Path(settings.BASE_DIR),
    ):
        try:
            resolved_text = str(candidate.resolve())
        except Exception:
            resolved_text = str(candidate)
        if resolved_text and resolved_text not in pythonpath_entries:
            pythonpath_entries.append(resolved_text)
    existing_pythonpath = str(env.get("PYTHONPATH") or "").strip()
    if existing_pythonpath:
        for candidate in existing_pythonpath.split(os.pathsep):
            text = str(candidate or "").strip()
            if text and text not in pythonpath_entries:
                pythonpath_entries.append(text)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)
    env.setdefault("PYTHONIOENCODING", "utf-8")

    def _debug_paths() -> dict[str, str]:
        return {
            "preflight_path": str(preflight_report),
            "execution_report_path": str(execution_report),
            "stdout_path": str(stdout_log),
            "stderr_path": str(stderr_log),
        }

    compile_preflight = _preflight_scaffold_python_sources(
        report_dir=execution_report_dir,
        report_py_path=execution_report_py_path,
    )
    _write_json(preflight_report, compile_preflight)
    if not compile_preflight.get("ok"):
        execution_payload = {
            "schema": "org.the_librarian.report_execution_debug.v1",
            "status": "compile_failed",
            "command": command,
            "cwd": str(execution_report_dir),
            "report_py_path": str(execution_report_py_path),
            "job_report_path": str(report_py_path),
            "proxy_package_paths": proxy_package_paths,
            "pythonpath_entries": pythonpath_entries,
            "compile_failure": compile_preflight,
            "stdout_path": str(stdout_log),
            "stderr_path": str(stderr_log),
        }
        stdout_log.write_text("", encoding="utf-8")
        stderr_log.write_text("", encoding="utf-8")
        _write_json(execution_report, execution_payload)
        return {
            "ok": False,
            "error": f"python preflight failed: {str(compile_preflight.get('message') or '').strip()}",
            "command": command,
            "report_py_path": str(execution_report_py_path),
            "report_dir": str(execution_report_dir),
            "job_report_path": str(report_py_path),
            "proxy_package_paths": proxy_package_paths,
            "compile_failure": compile_preflight,
            "debug_paths": _debug_paths(),
        }
    for stale_path in (generated_html, generated_css, run_report):
        try:
            stale_path.unlink(missing_ok=True)
        except Exception:
            pass
    started_perf = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            cwd=str(execution_report_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
            env=env,
        )
    except Exception as exc:
        stdout_log.write_text("", encoding="utf-8")
        stderr_log.write_text("", encoding="utf-8")
        _write_json(
            execution_report,
            {
                "schema": "org.the_librarian.report_execution_debug.v1",
                "status": "execution_error",
                "command": command,
                "cwd": str(execution_report_dir),
                "report_py_path": str(execution_report_py_path),
                "job_report_path": str(report_py_path),
                "proxy_package_paths": proxy_package_paths,
                "pythonpath_entries": pythonpath_entries,
                "duration_ms": int((time.perf_counter() - started_perf) * 1000),
                "error": f"{type(exc).__name__}: {exc}",
                "stdout_path": str(stdout_log),
                "stderr_path": str(stderr_log),
            },
        )
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "command": command,
            "report_py_path": str(execution_report_py_path),
            "report_dir": str(execution_report_dir),
            "job_report_path": str(report_py_path),
            "proxy_package_paths": proxy_package_paths,
            "debug_paths": _debug_paths(),
        }
    stdout_text = (completed.stdout or "").strip()
    stderr_text = (completed.stderr or "").strip()
    stdout_log.write_text(stdout_text + ("\n" if stdout_text else ""), encoding="utf-8")
    stderr_log.write_text(stderr_text + ("\n" if stderr_text else ""), encoding="utf-8")
    duration_ms = int((time.perf_counter() - started_perf) * 1000)
    if completed.returncode != 0:
        runtime_failure = _analyze_report_runtime_failure(
            stderr_text=stderr_text or stdout_text,
            report_dir=execution_report_dir,
        )
        _write_json(
            execution_report,
            {
                "schema": "org.the_librarian.report_execution_debug.v1",
                "status": "nonzero_exit",
                "command": command,
                "cwd": str(execution_report_dir),
                "report_py_path": str(execution_report_py_path),
                "job_report_path": str(report_py_path),
                "proxy_package_paths": proxy_package_paths,
                "pythonpath_entries": pythonpath_entries,
                "returncode": int(completed.returncode),
                "duration_ms": duration_ms,
                "runtime_failure": runtime_failure,
                "stdout_path": str(stdout_log),
                "stderr_path": str(stderr_log),
            },
        )
        return {
            "ok": False,
            "error": (
                f"report.py exited {completed.returncode}: "
                f"{(completed.stderr or completed.stdout or '').strip()[:1500]}"
            ),
            "command": command,
            "report_py_path": str(execution_report_py_path),
            "report_dir": str(execution_report_dir),
            "job_report_path": str(report_py_path),
            "proxy_package_paths": proxy_package_paths,
            "stdout": stdout_text[:1500],
            "stderr": stderr_text[:1500],
            "runtime_failure": runtime_failure,
            "debug_paths": _debug_paths(),
        }
    if not (generated_html.exists() and generated_css.exists()):
        _write_json(
            execution_report,
            {
                "schema": "org.the_librarian.report_execution_debug.v1",
                "status": "missing_outputs",
                "command": command,
                "cwd": str(execution_report_dir),
                "report_py_path": str(execution_report_py_path),
                "job_report_path": str(report_py_path),
                "proxy_package_paths": proxy_package_paths,
                "pythonpath_entries": pythonpath_entries,
                "returncode": int(completed.returncode),
                "duration_ms": duration_ms,
                "generated_html_exists": generated_html.exists(),
                "generated_css_exists": generated_css.exists(),
                "run_report_exists": run_report.exists(),
                "stdout_path": str(stdout_log),
                "stderr_path": str(stderr_log),
            },
        )
        return {
            "ok": False,
            "error": "report.py completed without generated html/css outputs.",
            "command": command,
            "report_py_path": str(execution_report_py_path),
            "report_dir": str(execution_report_dir),
            "job_report_path": str(report_py_path),
            "proxy_package_paths": proxy_package_paths,
            "stdout": stdout_text[:1500],
            "stderr": stderr_text[:1500],
            "debug_paths": _debug_paths(),
        }
    _write_json(
        execution_report,
        {
            "schema": "org.the_librarian.report_execution_debug.v1",
            "status": "ok",
            "command": command,
            "cwd": str(execution_report_dir),
            "report_py_path": str(execution_report_py_path),
            "job_report_path": str(report_py_path),
            "proxy_package_paths": proxy_package_paths,
            "pythonpath_entries": pythonpath_entries,
            "returncode": int(completed.returncode),
            "duration_ms": duration_ms,
            "generated_html_path": str(generated_html),
            "generated_css_path": str(generated_css),
            "run_report_path": str(run_report) if run_report.exists() else "",
            "stdout_path": str(stdout_log),
            "stderr_path": str(stderr_log),
        },
    )
    return {
        "ok": True,
        "command": command,
        "report_py_path": str(execution_report_py_path),
        "report_dir": str(execution_report_dir),
        "job_report_path": str(report_py_path),
        "proxy_package_paths": proxy_package_paths,
        "html_path": str(generated_html),
        "css_path": str(generated_css),
        "run_report_path": str(run_report) if run_report.exists() else "",
        "stdout": stdout_text[:1500],
        "stderr": stderr_text[:1500],
        "debug_paths": _debug_paths(),
    }


def _preflight_scaffold_python_sources(
    *,
    report_dir: Path,
    report_py_path: Path,
) -> dict[str, Any]:
    python_paths: list[Path] = []
    if report_py_path.exists():
        python_paths.append(report_py_path)
    for relative_root in ("components", "styles"):
        root = report_dir / relative_root
        if not root.exists():
            continue
        python_paths.extend(
            candidate
            for candidate in sorted(root.rglob("*.py"))
            if candidate.is_file()
        )
    unique_paths: list[Path] = []
    seen_paths: set[str] = set()
    for candidate in python_paths:
        try:
            key = str(candidate.resolve())
        except Exception:
            key = str(candidate)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        unique_paths.append(candidate)
    for candidate in unique_paths:
        try:
            py_compile.compile(str(candidate), doraise=True)
        except py_compile.PyCompileError as exc:
            message = str(exc).strip()
            line_match = re.search(r"line (\d+)", message)
            column_match = re.search(r"column (\d+)", message)
            line_number = None
            if line_match:
                try:
                    line_number = int(line_match.group(1))
                except Exception:
                    line_number = None
            column_number = None
            if column_match:
                try:
                    column_number = int(column_match.group(1))
                except Exception:
                    column_number = None
            line_excerpt = ""
            if line_number is not None:
                try:
                    source_lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
                    if 1 <= line_number <= len(source_lines):
                        line_excerpt = source_lines[line_number - 1][:240]
                except Exception:
                    line_excerpt = ""
            return {
                "ok": False,
                "file_path": str(candidate),
                "line": line_number,
                "column": column_number,
                "line_excerpt": line_excerpt,
                "message": message[:1500],
                "python_file_count": len(unique_paths),
            }
    return {
        "ok": True,
        "python_file_count": len(unique_paths),
    }


def get_default_artifact_store() -> ArtifactStore:
    return LocalFilesystemArtifactStore(_runtime_root() / "artifacts")


@transaction.atomic
def enqueue_job(
    *,
    source_uri: str,
    source_sha256: str = "",
    priority: int = 100,
    queue: str = "default",
    policy_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Job:
    job = Job.objects.create(
        source_uri=source_uri,
        source_sha256=source_sha256,
        priority=priority,
        queue=queue,
        status=JobStatus.QUEUED,
        next_stage=StageName.INGEST,
        blocked_reason="",
        policy_id=policy_id,
        metadata=metadata or {},
    )
    AuditEvent.objects.create(
        event_name="job.created",
        job=job,
        status=job.status,
        severity="info",
        payload={"source_uri": source_uri, "queue": queue, "priority": priority},
    )
    AuditEvent.objects.create(
        event_name="document.added",
        job=job,
        status=job.status,
        severity="info",
        payload={"source_uri": source_uri, "queue": queue, "priority": priority},
    )
    return job


@transaction.atomic
def claim_next_queued_job(*, queue: str = "default") -> Job | None:
    """
    Atomically claims the next queued job for the specified queue.
    """
    job = (
        Job.objects.select_for_update()
        .filter(status=JobStatus.QUEUED, queue=queue)
        .order_by("priority", "created_at")
        .first()
    )
    if job is None:
        return None

    updated = Job.objects.filter(id=job.id, status=JobStatus.QUEUED).update(
        status=JobStatus.RUNNING,
        blocked_reason="",
    )
    if updated != 1:
        return None

    job.refresh_from_db()
    AuditEvent.objects.create(
        event_name="job.claimed",
        job=job,
        status=job.status,
        severity="info",
        payload={"queue": queue},
    )
    return job


@transaction.atomic
def mark_job_failed(*, job: Job, message: str) -> None:
    job.status = JobStatus.FAILED
    job.blocked_reason = message
    job.save(update_fields=["status", "blocked_reason", "updated_at"])
    AuditEvent.objects.create(
        event_name="job.failed",
        job=job,
        status=job.status,
        severity="error",
        payload={"message": message},
    )


@transaction.atomic
def set_job_checkpoint(
    *, job: Job, next_stage: str, blocked_reason: str = "", status: str | None = None
) -> None:
    job.next_stage = next_stage
    update_fields = ["next_stage", "blocked_reason", "updated_at"]
    if status is not None:
        job.status = status
        update_fields.append("status")
    job.blocked_reason = blocked_reason
    job.save(update_fields=update_fields)


@transaction.atomic
def mark_job_blocked(*, job: Job, reason: str) -> None:
    set_job_checkpoint(
        job=job,
        next_stage=job.next_stage or StageName.INGEST,
        blocked_reason=reason,
        status=JobStatus.BLOCKED,
    )
    AuditEvent.objects.create(
        event_name="job.blocked",
        job=job,
        status=job.status,
        severity="warn",
        payload={"reason": reason, "next_stage": job.next_stage},
    )


@transaction.atomic
def mark_job_ready(
    *,
    job: Job,
    reason: str = "",
    actor: str = "librarian",
) -> Job:
    set_job_checkpoint(
        job=job,
        next_stage=StageName.PUBLISH,
        blocked_reason=reason,
        status=JobStatus.READY,
    )
    AuditEvent.objects.create(
        event_name="job.ready",
        job=job,
        status=job.status,
        severity="info",
        payload={
            "reason": reason,
            "actor": actor,
            "next_stage": StageName.PUBLISH,
        },
    )
    return job


@transaction.atomic
def resume_job(*, job: Job, next_stage: str | None = None) -> Job:
    if job.status == JobStatus.RUNNING:
        raise ValueError("Cannot resume a running job.")
    if job.status in {JobStatus.SUCCEEDED, JobStatus.READY, JobStatus.CANCELED}:
        raise ValueError(f"Cannot resume job in terminal state {job.status!r}.")

    target_stage = next_stage or job.next_stage or StageName.INGEST
    valid_stages = {
        StageName.INGEST,
        StageName.ANALYSIS,
        StageName.VERIFY,
    }
    if target_stage not in valid_stages:
        raise ValueError(
            f"Unsupported resume stage {target_stage!r}; expected one of {sorted(valid_stages)}"
        )

    set_job_checkpoint(
        job=job,
        next_stage=target_stage,
        blocked_reason="",
        status=JobStatus.QUEUED,
    )
    AuditEvent.objects.create(
        event_name="job.resumed",
        job=job,
        status=job.status,
        severity="info",
        payload={"next_stage": target_stage},
    )
    return job


def resolve_local_source_path(source_uri: str) -> Path:
    """
    Resolves a local filesystem path from a source URI/path.

    Supports:
    - file:///... URIs
    - absolute/relative filesystem paths
    """
    raw = (source_uri or "").strip()
    # Windows absolute path like "C:\\docs\\file.pdf" appears as scheme="c"
    # under urlparse; detect and treat as filesystem path first.
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        path = Path(raw).expanduser().resolve()
    elif raw.startswith("\\\\"):
        path = Path(raw).expanduser().resolve()
    else:
        parsed = urlparse(raw)
        if parsed.scheme in {"", None}:
            path = Path(raw).expanduser().resolve()
        elif parsed.scheme == "file":
            raw_path = unquote(parsed.path or "")
            if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
                # file:///C:/... on Windows yields "/C:/..."; normalize to drive path.
                raw_path = raw_path[1:]
            if parsed.netloc:
                # Handle file://hostname/path shape; keep deterministic local handling.
                raw_path = f"//{parsed.netloc}{raw_path}"
            path = Path(raw_path).expanduser().resolve()
        else:
            raise ValueError(
                f"Unsupported source_uri scheme for local worker execution: {parsed.scheme!r}"
            )

    if path.suffix.lower() != ".pdf":
        raise ValueError(f"Expected source PDF path, got: {path.name}")
    if not path.exists():
        raise FileNotFoundError(f"Source path does not exist: {path}")
    return path


def _job_event_path(job: Job) -> Path:
    return _runtime_root() / "events" / f"job_{job.id}.ndjson"


@transaction.atomic
def _close_open_tasks_for_attempt(
    attempt: Attempt,
    *,
    message: str,
) -> int:
    now = utc_now()
    open_statuses = [TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRYING]
    closed = 0
    for task in attempt.tasks.filter(status__in=open_statuses):
        task.status = TaskStatus.FAILED
        task.ended_at = now
        task.next_retry_at = None
        task.error_message = message or task.error_message
        if task.started_at is None:
            task.started_at = now
        task.save(
            update_fields=[
                "status",
                "started_at",
                "ended_at",
                "next_retry_at",
                "error_message",
                "updated_at",
            ]
        )
        closed += 1
    return closed


@transaction.atomic
def _close_stale_running_attempts_for_job(
    job: Job,
    *,
    reason: str,
    keep_attempt_id: str | None = None,
) -> int:
    stale_attempts = list(
        job.attempts.filter(status=AttemptStatus.RUNNING).exclude(id=keep_attempt_id)
    )
    if not stale_attempts:
        return 0

    now = utc_now()
    for stale_attempt in stale_attempts:
        closed_tasks = _close_open_tasks_for_attempt(
            stale_attempt,
            message=reason,
        )
        stale_attempt.status = AttemptStatus.FAILED
        stale_attempt.ended_at = now
        stale_attempt.save(update_fields=["status", "ended_at", "updated_at"])
        _ensure_attempt_manifest(job=job, attempt=stale_attempt)
        AuditEvent.objects.create(
            event_name="attempt.closed_as_stale",
            job=job,
            attempt=stale_attempt,
            status=stale_attempt.status,
            severity="warn",
            payload={
                "reason": reason,
                "closed_task_count": closed_tasks,
            },
        )
    return len(stale_attempts)


@transaction.atomic
def start_attempt(job: Job, stage: str = StageName.INGEST) -> Attempt:
    stale_closed = _close_stale_running_attempts_for_job(
        job,
        reason="Superseded by a newer attempt.",
    )
    last_number = job.attempts.order_by("-attempt_number").values_list(
        "attempt_number", flat=True
    ).first()
    attempt_number = int(last_number or 0) + 1
    attempt = Attempt.objects.create(
        job=job,
        attempt_number=attempt_number,
        status=AttemptStatus.RUNNING,
        stage=stage,
        started_at=utc_now(),
    )
    job.status = JobStatus.RUNNING
    job.current_attempt = attempt
    job.save(update_fields=["status", "current_attempt", "updated_at"])
    attempt_manifest_path = _ensure_attempt_manifest(job=job, attempt=attempt)
    attempt_meta = dict(attempt.metadata or {})
    attempt_meta["attempt_manifest_path"] = str(attempt_manifest_path)
    attempt.metadata = attempt_meta
    attempt.save(update_fields=["metadata", "updated_at"])
    AuditEvent.objects.create(
        event_name="attempt.started",
        job=job,
        attempt=attempt,
        status=attempt.status,
        severity="info",
        payload={
            "stage": stage,
            "attempt_number": attempt_number,
            "stale_attempts_closed": stale_closed,
        },
    )
    return attempt


@transaction.atomic
def mark_attempt_success(job: Job, attempt: Attempt) -> None:
    _close_open_tasks_for_attempt(
        attempt,
        message="Closed because the attempt completed successfully.",
    )
    attempt.status = AttemptStatus.SUCCEEDED
    attempt.ended_at = utc_now()
    attempt.save(update_fields=["status", "ended_at", "updated_at"])
    _ensure_attempt_manifest(job=job, attempt=attempt)

    succeeded_attempts = list(job.attempts.filter(status=AttemptStatus.SUCCEEDED))
    best_attempt = attempt
    if succeeded_attempts:
        best_attempt = max(
            succeeded_attempts,
            key=lambda item: (
                float(item.score_total) if item.score_total is not None else -1.0,
                float(item.score_parity) if item.score_parity is not None else -1.0,
                float(item.score_a11y) if item.score_a11y is not None else -1.0,
                int(item.attempt_number),
            ),
        )

    job.status = JobStatus.SUCCEEDED
    job.current_attempt = attempt
    job.best_attempt = best_attempt
    job.blocked_reason = ""
    job.save(
        update_fields=[
            "status",
            "current_attempt",
            "best_attempt",
            "blocked_reason",
            "updated_at",
        ]
    )


@transaction.atomic
def mark_attempt_failed(job: Job, attempt: Attempt, message: str) -> None:
    _close_open_tasks_for_attempt(attempt, message=message)
    attempt.status = AttemptStatus.FAILED
    attempt.ended_at = utc_now()
    attempt.save(update_fields=["status", "ended_at", "updated_at"])
    _ensure_attempt_manifest(job=job, attempt=attempt)
    job.status = JobStatus.FAILED
    job.blocked_reason = message
    job.save(update_fields=["status", "blocked_reason", "updated_at"])
    AuditEvent.objects.create(
        event_name="attempt.failed",
        job=job,
        attempt=attempt,
        status=attempt.status,
        severity="error",
        payload={"message": message},
    )


@transaction.atomic
def mark_attempt_needs_review(
    *,
    job: Job,
    attempt: Attempt,
    reason: str,
    next_stage: str = StageName.VERIFY,
) -> None:
    _close_open_tasks_for_attempt(
        attempt,
        message=reason or "Closed because the attempt moved to needs_review.",
    )
    attempt.status = AttemptStatus.NEEDS_REVIEW
    attempt.ended_at = utc_now()
    attempt.save(update_fields=["status", "ended_at", "updated_at"])
    _ensure_attempt_manifest(job=job, attempt=attempt)
    set_job_checkpoint(
        job=job,
        next_stage=next_stage,
        blocked_reason=reason,
        status=JobStatus.NEEDS_REVIEW,
    )
    job.current_attempt = attempt
    job.save(update_fields=["current_attempt", "updated_at"])
    AuditEvent.objects.create(
        event_name="attempt.needs_review",
        job=job,
        attempt=attempt,
        status=attempt.status,
        severity="warn",
        payload={"reason": reason, "next_stage": next_stage},
    )


def _persist_review_decision_artifact(
    *,
    job: Job,
    attempt: Attempt | None,
    decision: str,
    note: str,
    next_stage: str,
    resulting_status: str,
    actor: str = "system",
    artifact_store: ArtifactStore | None = None,
) -> tuple[Artifact | None, dict[str, Any] | None]:
    if attempt is None:
        return None, None

    artifact_store = artifact_store or get_default_artifact_store()
    decision_id = uuid.uuid4().hex
    decided_ts = utc_now().replace(microsecond=0).isoformat()
    payload = {
        "schema": "org.the_librarian.review_decision.v1",
        "decision_id": decision_id,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "decision": decision,
        "note": note,
        "next_stage": next_stage,
        "resulting_status": resulting_status,
        "actor": actor,
        "decided_ts": decided_ts,
    }
    ContractValidator().validate("review.decision.v1", payload)

    review_dir = (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
        / "review"
    )
    review_path = review_dir / f"review.decision.{decision_id}.json"
    _write_json(review_path, payload)
    artifact = _persist_artifact(
        attempt=attempt,
        stage=StageName.REVIEW,
        source_path=review_path,
        destination_key=(
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/review/{review_path.name}"
        ),
        artifact_store=artifact_store,
        schema_id="org.the_librarian.review_decision.v1",
    )
    return artifact, payload


def _review_artifact_ref(artifact: Artifact) -> dict[str, Any]:
    output = {
        "artifact_id": str(artifact.id),
        "stage": artifact.stage,
        "kind": artifact.kind,
        "path": artifact.path,
        "sha256": artifact.sha256,
        "bytes": artifact.bytes,
    }
    if artifact.mime:
        output["mime"] = artifact.mime
    if artifact.schema_id:
        output["schema_id"] = artifact.schema_id
    return output


def _persist_review_package_artifact(
    *,
    job: Job,
    attempt: Attempt | None,
    decision_payload: dict[str, Any] | None,
    decision_artifact: Artifact | None,
    decision: str,
    note: str,
    next_stage: str,
    resulting_status: str,
    actor: str = "system",
    artifact_store: ArtifactStore | None = None,
) -> Artifact | None:
    if attempt is None or decision_payload is None or decision_artifact is None:
        return None

    artifact_store = artifact_store or get_default_artifact_store()
    package_id = uuid.uuid4().hex
    generated_ts = utc_now().replace(microsecond=0).isoformat()

    issues_snapshot: list[dict[str, Any]] = []
    for issue in attempt.issues.order_by("created_at"):
        item = {
            "issue_id": str(issue.id),
            "severity": issue.severity,
            "issue_type": issue.issue_type,
            "message": issue.message,
        }
        if issue.rule_id:
            item["rule_id"] = issue.rule_id
        if isinstance(issue.location, dict) and issue.location:
            item["location"] = issue.location
        issues_snapshot.append(item)

    analysis_stage_result = (
        attempt.artifacts.filter(
            stage=StageName.ANALYSIS,
            schema_id="org.the_librarian.obs.stage_result.v1",
        )
        .order_by("-created_at")
        .first()
    )
    verify_stage_result = (
        attempt.artifacts.filter(
            stage=StageName.VERIFY,
            schema_id="org.the_librarian.obs.stage_result.v1",
        )
        .order_by("-created_at")
        .first()
    )
    verify_quality_gate_report = (
        attempt.artifacts.filter(
            stage=StageName.VERIFY,
            schema_id="org.the_librarian.quality_gate_report.v1",
        )
        .order_by("-created_at")
        .first()
    )

    breadcrumbs: dict[str, str] = {
        "review_decision_artifact_id": str(decision_artifact.id),
        "review_decision_artifact_path": decision_artifact.path,
    }

    artifact_refs = [_review_artifact_ref(decision_artifact)]
    if analysis_stage_result is not None:
        breadcrumbs["analysis_stage_result_path"] = analysis_stage_result.path
        artifact_refs.append(_review_artifact_ref(analysis_stage_result))
    if verify_stage_result is not None:
        breadcrumbs["verify_stage_result_path"] = verify_stage_result.path
        artifact_refs.append(_review_artifact_ref(verify_stage_result))
    if verify_quality_gate_report is not None:
        breadcrumbs["verify_quality_gate_report_path"] = verify_quality_gate_report.path
        artifact_refs.append(_review_artifact_ref(verify_quality_gate_report))

    payload = {
        "schema": "org.the_librarian.review_package.v1",
        "package_id": package_id,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "decision_id": decision_payload["decision_id"],
        "decision": decision,
        "note": note,
        "next_stage": next_stage,
        "resulting_status": resulting_status,
        "actor": actor,
        "decided_ts": decision_payload["decided_ts"],
        "generated_ts": generated_ts,
        "selected_issues": issues_snapshot,
        "artifact_refs": artifact_refs,
        "breadcrumbs": breadcrumbs,
    }
    ContractValidator().validate("review.package.v1", payload)

    review_dir = (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
        / "review"
    )
    package_path = review_dir / f"review.package.{package_id}.json"
    _write_json(package_path, payload)
    return _persist_artifact(
        attempt=attempt,
        stage=StageName.REVIEW,
        source_path=package_path,
        destination_key=(
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/review/{package_path.name}"
        ),
        artifact_store=artifact_store,
        schema_id="org.the_librarian.review_package.v1",
    )


@transaction.atomic
def start_job_review(
    *, job: Job, reason: str, next_stage: str | None = None
) -> Job:
    target_stage = next_stage or job.next_stage or StageName.VERIFY
    valid_stages = {StageName.INGEST, StageName.ANALYSIS, StageName.VERIFY}
    if target_stage not in valid_stages:
        raise ValueError(
            f"Unsupported review next_stage {target_stage!r}; expected one of {sorted(valid_stages)}"
        )
    attempt = job.current_attempt or job.attempts.order_by("-created_at").first()
    if attempt is not None and attempt.status == AttemptStatus.RUNNING:
        attempt.status = AttemptStatus.NEEDS_REVIEW
        attempt.ended_at = utc_now()
        attempt.save(update_fields=["status", "ended_at", "updated_at"])
    set_job_checkpoint(
        job=job,
        next_stage=target_stage,
        blocked_reason=reason,
        status=JobStatus.NEEDS_REVIEW,
    )
    AuditEvent.objects.create(
        event_name="job.needs_review",
        job=job,
        attempt=attempt,
        status=job.status,
        severity="warn",
        payload={"reason": reason, "next_stage": target_stage},
    )
    return job


@transaction.atomic
def submit_job_review(
    *,
    job: Job,
    decision: str,
    note: str = "",
    next_stage: str | None = None,
) -> Job:
    normalized = (decision or "").strip().lower()
    if normalized not in {"approve", "reject"}:
        raise ValueError("decision must be 'approve' or 'reject'")

    if normalized == "approve":
        target_stage = next_stage or job.next_stage or StageName.VERIFY
        attempt = job.current_attempt or job.attempts.order_by("-created_at").first()
        resumed = resume_job(job=job, next_stage=target_stage)
        decision_artifact, decision_payload = _persist_review_decision_artifact(
            job=resumed,
            attempt=attempt,
            decision="approve",
            note=note or "",
            next_stage=target_stage,
            resulting_status=resumed.status,
        )
        package_artifact = _persist_review_package_artifact(
            job=resumed,
            attempt=attempt,
            decision_payload=decision_payload,
            decision_artifact=decision_artifact,
            decision="approve",
            note=note or "",
            next_stage=target_stage,
            resulting_status=resumed.status,
        )
        AuditEvent.objects.create(
            event_name="review.submitted",
            job=resumed,
            attempt=attempt,
            status=resumed.status,
            severity="info",
            payload={
                "decision": "approve",
                "note": note or "",
                "next_stage": resumed.next_stage,
                "artifact_path": decision_artifact.path if decision_artifact else None,
                "decision_artifact_path": decision_artifact.path
                if decision_artifact
                else None,
                "package_artifact_path": package_artifact.path
                if package_artifact
                else None,
            },
        )
        return resumed

    reason = note.strip() or "Review rejected"
    target_stage = next_stage or job.next_stage or StageName.ANALYSIS
    set_job_checkpoint(
        job=job,
        next_stage=target_stage,
        blocked_reason=reason,
        status=JobStatus.FAILED,
    )
    attempt = job.current_attempt or job.attempts.order_by("-created_at").first()
    if attempt is not None and attempt.status in {
        AttemptStatus.RUNNING,
        AttemptStatus.NEEDS_REVIEW,
    }:
        attempt.status = AttemptStatus.FAILED
        attempt.ended_at = utc_now()
        attempt.save(update_fields=["status", "ended_at", "updated_at"])
    decision_artifact, decision_payload = _persist_review_decision_artifact(
        job=job,
        attempt=attempt,
        decision="reject",
        note=reason,
        next_stage=target_stage,
        resulting_status=job.status,
    )
    package_artifact = _persist_review_package_artifact(
        job=job,
        attempt=attempt,
        decision_payload=decision_payload,
        decision_artifact=decision_artifact,
        decision="reject",
        note=reason,
        next_stage=target_stage,
        resulting_status=job.status,
    )
    AuditEvent.objects.create(
        event_name="review.submitted",
        job=job,
        attempt=attempt,
        status=job.status,
        severity="warn",
        payload={
            "decision": "reject",
            "note": reason,
            "next_stage": job.next_stage,
            "artifact_path": decision_artifact.path if decision_artifact else None,
            "decision_artifact_path": decision_artifact.path
            if decision_artifact
            else None,
            "package_artifact_path": package_artifact.path if package_artifact else None,
        },
    )
    return job


@transaction.atomic
def _create_task(
    attempt: Attempt,
    name: str,
    stage: str,
    idempotency_key: str = "",
    max_retries: int = 0,
) -> Task:
    if idempotency_key:
        existing = Task.objects.filter(
            attempt=attempt,
            idempotency_key=idempotency_key,
        ).first()
        if existing:
            return existing
    return Task.objects.create(
        attempt=attempt,
        name=name,
        idempotency_key=idempotency_key,
        stage=stage,
        status=TaskStatus.RUNNING,
        retry_count=0,
        max_retries=max_retries,
        started_at=utc_now(),
    )


@transaction.atomic
def _complete_task(
    task: Task,
    success: bool,
    error: str = "",
    metrics: dict[str, Any] | None = None,
    result_payload: dict[str, Any] | None = None,
) -> None:
    task.status = TaskStatus.SUCCEEDED if success else TaskStatus.FAILED
    task.ended_at = utc_now()
    task.error_message = error
    task.metrics = metrics or {}
    task.result_payload = result_payload or {}
    task.next_retry_at = None
    task.save(
        update_fields=[
            "status",
            "ended_at",
            "error_message",
            "metrics",
            "result_payload",
            "next_retry_at",
            "updated_at",
        ]
    )


@transaction.atomic
def _mark_task_retry(
    task: Task,
    *,
    retry_count: int,
    max_retries: int,
    next_retry_at: datetime,
    error: str,
) -> None:
    task.status = TaskStatus.RETRYING
    task.retry_count = retry_count
    task.max_retries = max_retries
    task.next_retry_at = next_retry_at
    task.error_message = error
    task.save(
        update_fields=[
            "status",
            "retry_count",
            "max_retries",
            "next_retry_at",
            "error_message",
            "updated_at",
        ]
    )


def _artifact_kind_from_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix in {".json", ".jsonl"}:
        return "json"
    if suffix in {".html", ".htm"}:
        return "html"
    if suffix == ".css":
        return "css"
    if suffix in {".png", ".jpg", ".jpeg"}:
        return "image"
    return "other"


def _persist_artifact(
    *,
    attempt: Attempt,
    stage: str,
    source_path: Path,
    destination_key: str,
    artifact_store: ArtifactStore,
    schema_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> Artifact:
    stored = artifact_store.put_file(source_path, destination_key)
    artifact = Artifact.objects.create(
        attempt=attempt,
        kind=_artifact_kind_from_path(source_path),
        stage=stage,
        path=stored.storage_path,
        sha256=stored.sha256,
        bytes=stored.bytes,
        mime=stored.mime,
        schema_id=schema_id,
        metadata=metadata or {},
    )
    _record_attempt_manifest_artifact(
        job=attempt.job,
        attempt=attempt,
        artifact=artifact,
        source_path=source_path,
        destination_key=destination_key,
    )
    return artifact


def _persist_debug_bundle_artifacts(
    *,
    job: Job,
    attempt: Attempt,
    stage: str,
    artifact_store: ArtifactStore,
    group: str,
    prefix: str,
    file_entries: list[dict[str, Any]],
    root_dir: str = "",
    base_metadata: dict[str, Any] | None = None,
) -> dict[str, str]:
    persisted: dict[str, str] = {}
    runtime_records: list[dict[str, Any]] = []
    root_text = str(root_dir or "").strip()
    if root_text:
        runtime_records.append(
            {
                "path": root_text,
                "kind": "dir",
                "scope": "attempt",
                "label": f"{group}_{prefix}_dir",
            }
        )
    for entry in file_entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        path_text = str(entry.get("path") or "").strip()
        label = str(entry.get("label") or key or "").strip()
        if not key or not path_text:
            continue
        source_path = Path(path_text)
        runtime_records.append(
            {
                "path": str(source_path),
                "kind": "file",
                "scope": "attempt",
                "label": f"{group}_{prefix}_{key}",
            }
        )
        if not source_path.exists() or not source_path.is_file():
            continue
        destination_key = (
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/"
            f"{group}/{prefix}/{source_path.name}"
        )
        metadata = dict(base_metadata or {})
        metadata.update(
            {
                "artifact_group": group,
                "artifact_type": key,
                "artifact_label": label,
            }
        )
        artifact = _persist_artifact(
            attempt=attempt,
            stage=stage,
            source_path=source_path,
            destination_key=destination_key,
            artifact_store=artifact_store,
            metadata=metadata,
        )
        persisted[key] = artifact.path
    if runtime_records:
        _register_attempt_manifest_runtime_paths(
            job=job,
            attempt=attempt,
            records=runtime_records,
        )
    return persisted


def _artifact_output_entry(artifact: Artifact) -> dict[str, Any]:
    output = {
        "kind": artifact.kind,
        "path": artifact.path,
        "sha256": artifact.sha256,
        "bytes": artifact.bytes,
        "mime": artifact.mime,
    }
    if artifact.schema_id:
        output["schema_id"] = artifact.schema_id
    return output


def _materialize_quality_gate_issues(
    *,
    attempt: Attempt,
    stage: str,
    gate_results: list[dict[str, Any]],
) -> int:
    created_count = 0
    for gate in gate_results:
        status = str(gate.get("status") or "").strip().lower()
        if status not in {"warn", "fail"}:
            continue
        gate_name = str(gate.get("gate_name") or "quality_gate").strip() or "quality_gate"
        severity = str(gate.get("severity") or "").strip().lower()
        if severity not in {"blocker", "major", "minor", "info"}:
            severity = "blocker" if status == "fail" else "major"
        raw_count = gate.get("issue_count")
        try:
            issue_count = int(raw_count)
        except (TypeError, ValueError):
            issue_count = 1
        issue_count = max(issue_count, 1)
        message = (
            f"Quality gate {gate_name} returned {status}"
            f" (issues={issue_count}, severity={severity})."
        )
        Issue.objects.create(
            attempt=attempt,
            issue_type="quality_gate",
            severity=severity,
            location={"stage": stage, "gate_name": gate_name},
            message=message,
            rule_id=gate_name,
            metadata={
                "source": "quality_gate_evaluator",
                "gate_status": status,
                "gate_issue_count": issue_count,
            },
        )
        created_count += 1
    return created_count


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _attempt_runtime_dir(job: Job, attempt: Attempt) -> Path:
    return (
        _runtime_root()
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
    )


def _attempt_manifest_path(job: Job, attempt: Attempt) -> Path:
    return _attempt_runtime_dir(job, attempt) / "attempt.manifest.json"


def _attempt_artifact_root(job: Job, attempt: Attempt) -> Path:
    return (
        _runtime_root()
        / "artifacts"
        / "jobs"
        / str(job.id)
        / "attempts"
        / str(attempt.attempt_number)
    )


def _read_attempt_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _sync_attempt_manifest_state(
    payload: dict[str, Any],
    *,
    job: Job,
    attempt: Attempt,
) -> None:
    payload["schema"] = "org.the_librarian.attempt_manifest.v1"
    payload["job_id"] = str(job.id)
    payload["attempt_id"] = str(attempt.id)
    payload["attempt_number"] = int(attempt.attempt_number)
    payload["queue"] = str(job.queue or "")
    payload["source_uri"] = str(job.source_uri or "")
    payload["updated_ts"] = utc_now().replace(microsecond=0).isoformat()
    payload.setdefault(
        "created_ts",
        (attempt.created_at or utc_now()).replace(microsecond=0).isoformat(),
    )
    current = payload.get("current") if isinstance(payload.get("current"), dict) else {}
    current.update(
        {
            "job_status": str(job.status or ""),
            "job_next_stage": str(job.next_stage or ""),
            "job_blocked_reason": str(job.blocked_reason or ""),
            "attempt_status": str(attempt.status or ""),
            "attempt_stage": str(attempt.stage or ""),
            "started_at": (
                attempt.started_at.replace(microsecond=0).isoformat()
                if attempt.started_at
                else None
            ),
            "ended_at": (
                attempt.ended_at.replace(microsecond=0).isoformat()
                if attempt.ended_at
                else None
            ),
        }
    )
    payload["current"] = current
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else {}
    runtime.setdefault("attempt_root", str(_attempt_runtime_dir(job, attempt)))
    runtime.setdefault("artifact_root", str(_attempt_artifact_root(job, attempt)))
    runtime.setdefault("job_event_path", str(_job_event_path(job)))
    payload["runtime"] = runtime
    if not isinstance(payload.get("artifacts"), list):
        payload["artifacts"] = []
    if not isinstance(payload.get("runtime_paths"), list):
        payload["runtime_paths"] = []
    if not isinstance(payload.get("stage_summaries"), dict):
        payload["stage_summaries"] = {}


def _update_attempt_manifest(
    *,
    job: Job,
    attempt: Attempt,
    update_fn: Any | None = None,
) -> Path:
    manifest_path = _attempt_manifest_path(job, attempt)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = _read_attempt_manifest(manifest_path)
    _sync_attempt_manifest_state(payload, job=job, attempt=attempt)
    if callable(update_fn):
        update_fn(payload)
    _write_json(manifest_path, payload)
    return manifest_path


def _ensure_attempt_manifest(
    *,
    job: Job,
    attempt: Attempt,
) -> Path:
    return _update_attempt_manifest(job=job, attempt=attempt)


def _register_attempt_manifest_runtime_paths(
    *,
    job: Job,
    attempt: Attempt,
    records: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> Path:
    normalized_records = []
    for item in records:
        if not isinstance(item, dict):
            continue
        path_text = str(item.get("path") or "").strip()
        if not path_text:
            continue
        normalized_records.append(
            {
                "path": path_text,
                "kind": str(item.get("kind") or "file").strip() or "file",
                "scope": str(item.get("scope") or "attempt").strip() or "attempt",
                "label": str(item.get("label") or "").strip() or None,
                "cleanup": bool(item.get("cleanup", True)),
                "exists": Path(path_text).exists(),
            }
        )

    def _mutate(payload: dict[str, Any]) -> None:
        runtime_paths = (
            payload.get("runtime_paths")
            if isinstance(payload.get("runtime_paths"), list)
            else []
        )
        seen = {
            (
                str(entry.get("path") or "").strip().lower(),
                str(entry.get("scope") or "").strip().lower(),
            ): idx
            for idx, entry in enumerate(runtime_paths)
            if isinstance(entry, dict)
        }
        for record in normalized_records:
            key = (record["path"].lower(), record["scope"].lower())
            if key in seen:
                runtime_paths[seen[key]] = record
            else:
                seen[key] = len(runtime_paths)
                runtime_paths.append(record)
        payload["runtime_paths"] = runtime_paths

    return _update_attempt_manifest(job=job, attempt=attempt, update_fn=_mutate)


def _record_attempt_manifest_artifact(
    *,
    job: Job,
    attempt: Attempt,
    artifact: Artifact,
    source_path: Path,
    destination_key: str,
) -> Path:
    record = {
        "artifact_id": str(artifact.id),
        "stage": str(artifact.stage or ""),
        "kind": str(artifact.kind or ""),
        "path": str(artifact.path or ""),
        "source_path": str(source_path),
        "destination_key": str(destination_key or ""),
        "sha256": str(artifact.sha256 or ""),
        "bytes": int(artifact.bytes or 0),
        "mime": str(artifact.mime or ""),
        "schema_id": str(artifact.schema_id or ""),
        "metadata": artifact.metadata if isinstance(artifact.metadata, dict) else {},
        "created_at": artifact.created_at.replace(microsecond=0).isoformat()
        if artifact.created_at
        else utc_now().replace(microsecond=0).isoformat(),
    }

    def _mutate(payload: dict[str, Any]) -> None:
        artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), list) else []
        replaced = False
        for idx, entry in enumerate(artifacts):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("artifact_id") or "").strip() == record["artifact_id"]:
                artifacts[idx] = record
                replaced = True
                break
        if not replaced:
            artifacts.append(record)
        payload["artifacts"] = artifacts

    return _update_attempt_manifest(job=job, attempt=attempt, update_fn=_mutate)


def _record_attempt_manifest_stage_summary(
    *,
    job: Job,
    attempt: Attempt,
    stage: str,
    summary: dict[str, Any],
) -> Path:
    compact_summary = {
        key: summary.get(key)
        for key in (
            "schema",
            "ok",
            "status",
            "quality_gate_status",
            "score_total",
            "score_parity",
            "score_a11y",
            "visual_similarity",
            "text_similarity",
            "source_page_count",
            "output_page_count",
            "cav_generated",
            "authoring_mode",
            "provider",
            "model",
            "authoring_generated",
            "authoring_blocked_reason",
            "attempt_manifest_path",
        )
        if key in summary
    }
    compact_summary["updated_ts"] = utc_now().replace(microsecond=0).isoformat()

    def _mutate(payload: dict[str, Any]) -> None:
        stage_summaries = (
            payload.get("stage_summaries")
            if isinstance(payload.get("stage_summaries"), dict)
            else {}
        )
        stage_summaries[str(stage or "")] = compact_summary
        payload["stage_summaries"] = stage_summaries

    return _update_attempt_manifest(job=job, attempt=attempt, update_fn=_mutate)


def cleanup_attempt_runtime_artifacts(
    *,
    job: Job,
    attempt: Attempt,
    include_job_local: bool = False,
) -> dict[str, Any]:
    manifest_path = _attempt_manifest_path(job, attempt)
    payload = _read_attempt_manifest(manifest_path)
    candidates: dict[str, dict[str, Any]] = {}

    def _add_candidate(path_text: str, *, kind: str, scope: str, source: str) -> None:
        path_text = str(path_text or "").strip()
        if not path_text:
            return
        candidates[path_text] = {
            "path": path_text,
            "kind": kind,
            "scope": scope,
            "source": source,
        }

    if payload:
        for entry in payload.get("artifacts") or []:
            if not isinstance(entry, dict):
                continue
            _add_candidate(
                str(entry.get("path") or ""),
                kind="file",
                scope="artifact",
                source="manifest.artifact",
            )
        for entry in payload.get("runtime_paths") or []:
            if not isinstance(entry, dict) or not bool(entry.get("cleanup", True)):
                continue
            scope = str(entry.get("scope") or "attempt").strip().lower() or "attempt"
            if scope == "job" and not include_job_local:
                continue
            if scope == "shared":
                continue
            _add_candidate(
                str(entry.get("path") or ""),
                kind=str(entry.get("kind") or "file").strip() or "file",
                scope=scope,
                source="manifest.runtime",
            )
    else:
        _add_candidate(str(_attempt_artifact_root(job, attempt)), kind="dir", scope="artifact", source="fallback")
        _add_candidate(str(_attempt_runtime_dir(job, attempt)), kind="dir", scope="attempt", source="fallback")
        if include_job_local:
            scaffold_root = _scaffold_library_root()
            _add_candidate(
                str(scaffold_root / "reports" / f"job_{job.id}"),
                kind="dir",
                scope="job",
                source="fallback",
            )
            _add_candidate(
                str(scaffold_root / "job_inputs" / f"job_{job.id}"),
                kind="dir",
                scope="job",
                source="fallback",
            )
            _add_candidate(
                str(_job_event_path(job)),
                kind="file",
                scope="job",
                source="fallback",
            )

    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    for item in sorted(
        candidates.values(),
        key=lambda entry: (0 if entry["kind"] == "file" else 1, -len(entry["path"])),
    ):
        candidate = Path(item["path"])
        if not candidate.exists():
            continue
        try:
            if candidate.is_dir():
                shutil.rmtree(candidate)
            else:
                candidate.unlink()
            deleted.append(item["path"])
        except Exception as exc:
            failed.append({"path": item["path"], "error": str(exc)})

    return {
        "used_manifest": bool(payload),
        "manifest_path": str(manifest_path),
        "include_job_local": bool(include_job_local),
        "deleted_count": len(deleted),
        "deleted_paths": deleted[:50],
        "failed_count": len(failed),
        "failed_paths": failed[:20],
    }


def _duration_ms(started: datetime, ended: datetime) -> int:
    return max(int((ended - started).total_seconds() * 1000), 0)


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_str_list(
    value: Any,
    *,
    max_items: int = 0,
    require_existing_paths: bool = False,
) -> list[str]:
    if not isinstance(value, list):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    limit = max_items if max_items > 0 else 0
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        if require_existing_paths and not Path(text).exists():
            continue
        seen.add(key)
        normalized.append(text)
        if limit > 0 and len(normalized) >= limit:
            break
    return normalized


def _normalize_text_for_similarity(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "").strip().lower())
    return collapsed


def _normalize_text_for_loose_match(text: str) -> str:
    normalized = _normalize_text_for_similarity(text)
    normalized = (
        normalized.replace("ﬁ", "fi")
        .replace("ﬂ", "fl")
        .replace("ﬀ", "ff")
        .replace("ﬃ", "ffi")
        .replace("ﬄ", "ffl")
    )
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _template_overlay_enabled() -> bool:
    raw = os.getenv("THE_LIBRARIAN_TEMPLATE_OVERLAY_ENABLED", "").strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return False
    if raw in {"1", "true", "on", "yes", "enabled"}:
        return True
    return DEFAULT_TEMPLATE_OVERLAY_ENABLED


def _fallback_reference_scaffold_enabled() -> bool:
    raw = os.getenv("THE_LIBRARIAN_FALLBACK_REFERENCE_SCAFFOLD_ENABLED", "").strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return False
    if raw in {"1", "true", "on", "yes", "enabled"}:
        return True
    return DEFAULT_FALLBACK_REFERENCE_SCAFFOLD_ENABLED


def _scaffold_job_report_authoring_enabled() -> bool:
    raw = os.getenv("THE_LIBRARIAN_SCAFFOLD_JOB_REPORT_AUTHORING_ENABLED", "").strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return False
    if raw in {"1", "true", "on", "yes", "enabled"}:
        return True
    return DEFAULT_SCAFFOLD_JOB_REPORT_AUTHORING_ENABLED


def _primary_render_mode() -> str:
    raw = os.getenv("THE_LIBRARIAN_PRIMARY_RENDER_MODE", "").strip().lower().replace("-", "_")
    if raw in {"legacy_cli", "legacy", "cli"}:
        return "legacy_cli"
    return "scaffold_python"


def _scaffold_python_render_enabled() -> bool:
    return _primary_render_mode() == "scaffold_python"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_template_catalog_entries_from_json(raw_json: str) -> list[tuple[str, str]]:
    payload = json.loads(raw_json)
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        raise ValueError("Template catalog must be a JSON list/object.")
    entries: list[tuple[str, str]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        template_id = str(item.get("template_id") or "").strip()
        pdf_path = str(item.get("pdf_path") or item.get("path") or "").strip()
        if not template_id or not pdf_path:
            continue
        entries.append((template_id, pdf_path))
    if not entries:
        raise ValueError("Template catalog did not contain any valid template entries.")
    return entries


def _compute_png_ink_coverage(image_path: Path, threshold: int = 6) -> float | None:
    try:
        from PIL import Image  # type: ignore
    except Exception:
        return None
    if not image_path.exists():
        return None
    try:
        with Image.open(image_path) as image_obj:
            gray = image_obj.convert("L")
            width, height = gray.size
            if width <= 0 or height <= 0:
                return None
            pixels = gray.load()
            background = int(pixels[0, 0])
            non_bg = 0
            total = width * height
            for y in range(height):
                for x in range(width):
                    if abs(int(pixels[x, y]) - background) > threshold:
                        non_bg += 1
            return max(0.0, min(1.0, float(non_bg / max(total, 1))))
    except Exception:
        return None


def _compute_source_output_ink_coverage_metrics(
    *,
    source_pdf_path: Path | None,
    output_image_paths: list[Path],
) -> dict[str, float | None]:
    metrics: dict[str, float | None] = {
        "source_ink_coverage": None,
        "output_ink_coverage": None,
        "ink_coverage_ratio": None,
    }
    first_output = next((path for path in output_image_paths if path.exists()), None)
    if first_output is None:
        return metrics
    output_coverage = _compute_png_ink_coverage(first_output)
    metrics["output_ink_coverage"] = output_coverage

    if source_pdf_path is None or not source_pdf_path.exists():
        return metrics
    try:
        import fitz  # type: ignore
    except Exception:
        return metrics

    source_preview_path: Path | None = None
    try:
        with fitz.open(str(source_pdf_path)) as src_doc:
            if int(src_doc.page_count) <= 0:
                return metrics
            page = src_doc.load_page(0)
            pix = page.get_pixmap(alpha=False, dpi=144)
            source_preview_path = first_output.with_name(
                f"{first_output.stem}.source_preview.png"
            )
            pix.save(str(source_preview_path))
    except Exception:
        source_preview_path = None

    if source_preview_path is None or not source_preview_path.exists():
        return metrics

    try:
        source_coverage = _compute_png_ink_coverage(source_preview_path)
        metrics["source_ink_coverage"] = source_coverage
        if (
            source_coverage is not None
            and source_coverage > 0.0
            and output_coverage is not None
        ):
            metrics["ink_coverage_ratio"] = max(
                0.0,
                min(5.0, float(output_coverage / source_coverage)),
            )
    finally:
        try:
            source_preview_path.unlink(missing_ok=True)
        except Exception:
            pass
    return metrics


def _env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    parsed = _to_int(os.getenv(name, "").strip())
    value = int(parsed if parsed is not None else default)
    if minimum is not None:
        value = max(value, int(minimum))
    if maximum is not None:
        value = min(value, int(maximum))
    return int(value)


def _build_orchestrator_timeout_profile(source_page_count: int | None) -> dict[str, int]:
    timeout_min = _env_int(
        "THE_LIBRARIAN_ORCHESTRATOR_TIMEOUT_MIN_SEC",
        120,
        minimum=30,
        maximum=1800,
    )
    timeout_max = _env_int(
        "THE_LIBRARIAN_ORCHESTRATOR_TIMEOUT_MAX_SEC",
        420,
        minimum=timeout_min,
        maximum=7200,
    )
    timeout_base = _env_int(
        "THE_LIBRARIAN_ORCHESTRATOR_TIMEOUT_BASE_SEC",
        90,
        minimum=0,
        maximum=timeout_max,
    )
    timeout_per_page = _env_int(
        "THE_LIBRARIAN_ORCHESTRATOR_TIMEOUT_PER_PAGE_SEC",
        12,
        minimum=0,
        maximum=180,
    )
    retry_bonus = _env_int(
        "THE_LIBRARIAN_ORCHESTRATOR_TIMEOUT_RETRY_BONUS_SEC",
        45,
        minimum=0,
        maximum=900,
    )

    first_attempt_timeout = timeout_min
    if source_page_count is not None and source_page_count > 0:
        first_attempt_timeout = max(
            timeout_min,
            timeout_base + (int(source_page_count) * timeout_per_page),
        )
    first_attempt_timeout = min(first_attempt_timeout, timeout_max)
    return {
        "first_attempt_seconds": int(first_attempt_timeout),
        "retry_bonus_seconds": int(retry_bonus),
        "min_seconds": int(timeout_min),
        "max_seconds": int(timeout_max),
    }


def _safe_read_text_file(path: Path, max_chars: int = 3000) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return ""
    text = (text or "").strip()
    if not text:
        return ""
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "\n... [truncated]"
    return text


def _scaffold_reference_fixture_dirs() -> list[Path]:
    """
    Candidate directories that may contain generated accessible scaffold outputs.
    """
    candidates: list[Path] = []
    env_dir = os.getenv("FULLBLEED_ACCESSIBLE_SCAFFOLD_FIXTURE_DIR")
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.append(FULLBLEED_ACCESSIBLE_SCAFFOLD_RUNTIME_FIXTURE_DIR)
    return [path for path in candidates if isinstance(path, Path)]


def _locate_accessible_scaffold_reference_artifacts() -> tuple[Path | None, Path | None]:
    """
    Locate pre-rendered accessible scaffold HTML/CSS artifacts for fallback use.
    """
    for base_dir in _scaffold_reference_fixture_dirs():
        if not base_dir.exists():
            continue
        html_path = base_dir / "output" / "accessibility_scaffold.html"
        css_path = base_dir / "output" / "accessibility_scaffold.css"
        if html_path.exists() and css_path.exists():
            return html_path, css_path
    return None, None


def _local_fullbleed_reference_summary() -> dict[str, Any]:
    reference_root = REFERENCE_FULLBLEED_REPO.resolve()
    ui_dir = reference_root / "python" / "fullbleed" / "ui"
    ui_accessibility_reference_path = ui_dir / "accessibility.py"
    ui_reference_paths: list[str] = []
    if ui_accessibility_reference_path.exists():
        ui_reference_paths = [str(ui_accessibility_reference_path)]

    engine_reference_candidates = [
        reference_root / "docs" / "cli.md",
        reference_root / "docs" / "ui-accessibility.md",
        reference_root / "docs" / "css-coverage.md",
        reference_root / "docs" / "pdf-templates.md",
        reference_root / "python" / "fullbleed" / "accessibility" / "engine.py",
        reference_root / "python" / "fullbleed_cli" / "cli.py",
        reference_root / "python" / "fullbleed_cli" / "scaffold.py",
        reference_root / "python" / "fullbleed_cli" / "scaffold_templates" / "new" / "accessible" / "README.md",
        reference_root / "python" / "fullbleed_cli" / "scaffold_templates" / "new" / "accessible" / "report.py",
        reference_root / "python" / "fullbleed_assets" / "bootstrap.min.css",
    ]
    engine_reference_paths = [
        str(path) for path in engine_reference_candidates if path.exists()
    ]

    return {
        "reference_root": str(reference_root),
        "ui_dir": str(ui_dir),
        "ui_accessibility_reference_path": str(ui_accessibility_reference_path),
        "ui_reference_paths": ui_reference_paths,
        "ui_cav_dir": "",
        "ui_cav_component_paths": [],
        "engine_reference_paths": engine_reference_paths,
        "engine_bootstrap_support": [
            "accessible scaffold bootstrap via fullbleed new accessible",
            "broad Bootstrap 5.0.0 CSS coverage",
            "vendored fonts/assets and SVG/logo/image placement",
            "rendered page-image emission from html/css or finalized pdf",
            "verify traces: a11y, PMR, PDF/UA seed, reading order, structure",
        ],
    }


def _build_fullbleed_accessibility_scaffold_reference() -> dict[str, Any]:
    result: dict[str, Any] = {
        "available": False,
        "reason": "",
        "template_path": str(FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR),
        "runtime_fixture_dir": str(FULLBLEED_ACCESSIBLE_SCAFFOLD_RUNTIME_FIXTURE_DIR),
        "command": "fullbleed new accessible <destination>",
        "readme_excerpt": "",
        "report_py_snippet": "",
        "css_snippet": "",
        "reference_html_path": "",
        "reference_css_path": "",
        "reference_html_snippet": "",
        "reference_css_snippet": "",
        "reference_root": "",
        "ui_dir": "",
        "ui_accessibility_reference_path": "",
        "ui_reference_paths": [],
        "ui_cav_dir": "",
        "ui_cav_component_paths": [],
        "engine_reference_paths": [],
        "engine_bootstrap_support": [],
        "expected_artifacts": [
            "output/accessibility_scaffold.html",
            "output/accessibility_scaffold.css",
            "output/accessibility_scaffold.pdf",
            "output/accessibility_scaffold_a11y_verify_engine.json",
            "output/accessibility_scaffold_pmr_engine.json",
            "output/accessibility_scaffold_pdf_ua_seed_verify.json",
            "output/accessibility_scaffold_reading_order_trace.json",
            "output/accessibility_scaffold_reading_order_trace_render.json",
            "output/accessibility_scaffold_pdf_structure_trace.json",
            "output/accessibility_scaffold_pdf_structure_trace_render.json",
        ],
    }
    if not FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR.exists():
        result["reason"] = (
            "Fullbleed accessible scaffold path is not available under references/fullbleed-official."
        )
        return result
    result.update(_local_fullbleed_reference_summary())
    readme_path = FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR / "README.md"
    report_path = FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR / "report.py"
    css_path = FULLBLEED_ACCESSIBLE_SCAFFOLD_DIR / "styles" / "report.css"
    reference_html_path, reference_css_path = _locate_accessible_scaffold_reference_artifacts()
    result["available"] = True
    result["readme_excerpt"] = _safe_read_text_file(readme_path, max_chars=2200)
    result["report_py_snippet"] = _safe_read_text_file(report_path, max_chars=2500)
    result["css_snippet"] = _safe_read_text_file(css_path, max_chars=1800)
    result["reference_html_path"] = str(reference_html_path or "")
    result["reference_css_path"] = str(reference_css_path or "")
    if reference_html_path is not None:
        result["reference_html_snippet"] = _safe_read_text_file(
            reference_html_path, max_chars=3000
        )
    if reference_css_path is not None:
        result["reference_css_snippet"] = _safe_read_text_file(
            reference_css_path, max_chars=3000
        )
    return result


def _append_fallback_scaffold_payload(
    *,
    scaffold_html: str,
    extracted_page_text: list[str],
    source_name: str,
) -> str:
    if not extracted_page_text:
        return scaffold_html
    sections: list[str] = []
    for page_no, page_text in enumerate(extracted_page_text, start=1):
        if page_text:
            escaped_text = html_lib.escape((page_text or "")[:12000])
            body = (
                "      <p>Extracted source text for this fallback page:</p>\n"
                f'      <pre class="extracted-text">{escaped_text}</pre>\n'
            )
        else:
            body = (
                "      <p>No extractable text for this source page.</p>\n"
                f"      <p>Review and replace this block for {source_name}.</p>\n"
            )
        page_break = " scaffold-fallback-page-break" if page_no > 1 else ""
        sections.append(
            "    <section class=\"cav-page cav-fallback-page"
            f'{page_break}" aria-labelledby="scaffold-page-{page_no}-heading">\n'
            f'      <h2 id="scaffold-page-{page_no}-heading">Source Page {page_no}</h2>\n'
            f"{body}"
            "    </section>"
        )

    payload = (
        "\n    <section class=\"cav-fallback-source-extracted\">\n"
        "      <h2>Deterministic Fallback Source Extraction</h2>\n"
        + "\n".join(sections)
        + "\n    </section>"
    )
    body_close_match = re.search(r"</body>", scaffold_html, flags=re.IGNORECASE)
    if body_close_match is not None:
        marker = body_close_match.start()
        return scaffold_html[:marker] + payload + scaffold_html[marker:]
    return scaffold_html + payload


def _extract_pdf_full_text(*, source_path: Path, max_chars: int = 300000) -> str:
    try:
        from pypdf import PdfReader
    except Exception:
        return ""
    try:
        reader = PdfReader(str(source_path))
    except Exception:
        return ""
    chunks: list[str] = []
    for page in reader.pages:
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if text:
            chunks.append(text)
        if len("\n".join(chunks)) >= max_chars:
            break
    return "\n".join(chunks)[: max(max_chars, 0)]


def _extract_a11y_issue_counts(a11y_report: dict[str, Any] | None) -> tuple[int, int, int]:
    summary = (
        a11y_report.get("summary")
        if isinstance(a11y_report, dict)
        and isinstance(a11y_report.get("summary"), dict)
        else {}
    )
    fail_count = _to_int(summary.get("fail_count")) or 0
    warn_count = _to_int(summary.get("warn_count")) or 0
    manual_needed_count = _to_int(summary.get("manual_needed_count")) or 0
    return max(fail_count, 0), max(warn_count, 0), max(manual_needed_count, 0)


def _collect_fullbleed_accessibility_observability(
    *,
    html_path: Path,
    css_path: Path,
    output_pdf_path: Path,
    document_title: str,
    source_page_count: int | None,
    output_page_count: int | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "available": False,
        "warnings": [],
        "paths": {},
        "a11y_issue_count": None,
        "a11y_fail_count": None,
        "a11y_warn_count": None,
        "a11y_manual_needed_count": None,
        "a11y_gate_ok": None,
        "pmr_gate_ok": None,
        "pmr_score": None,
        "pdf_ua_seed_ok": None,
    }
    warnings: list[str] = []
    paths: dict[str, str] = {}

    if not html_path.exists() or not css_path.exists() or not output_pdf_path.exists():
        warnings.append(
            "accessibility_observability_skipped_missing_inputs: "
            f"html_exists={html_path.exists()} css_exists={css_path.exists()} "
            f"pdf_exists={output_pdf_path.exists()}"
        )
        result["warnings"] = warnings
        return result

    try:
        from fullbleed.accessibility import AccessibilityEngine  # type: ignore
    except Exception as exc:
        warnings.append(f"accessibility_engine_unavailable: {type(exc).__name__}: {exc}")
        result["warnings"] = warnings
        return result

    try:
        normalized_document_title = str(document_title or "").strip() or output_pdf_path.stem
        normalized_document_title = normalized_document_title[:180]
        engine = AccessibilityEngine(
            emit_reports_by_default=False,
            document_lang="en-US",
            document_title=normalized_document_title,
        )
    except Exception as exc:
        warnings.append(f"accessibility_engine_init_failed: {type(exc).__name__}: {exc}")
        result["warnings"] = warnings
        return result

    result["available"] = True
    a11y_path = output_pdf_path.with_suffix(".verify.a11y_verify_engine.json")
    pmr_path = output_pdf_path.with_suffix(".verify.pmr_engine.json")
    pdf_ua_seed_path = output_pdf_path.with_suffix(".verify.pdf_ua_seed_verify.json")
    reading_path = output_pdf_path.with_suffix(".verify.reading_order_trace.json")
    structure_path = output_pdf_path.with_suffix(".verify.pdf_structure_trace.json")
    reading_render_path = output_pdf_path.with_suffix(".verify.reading_order_trace_render.json")
    structure_render_path = output_pdf_path.with_suffix(".verify.pdf_structure_trace_render.json")

    a11y_report: dict[str, Any] | None = None
    pmr_report: dict[str, Any] | None = None
    pdf_ua_seed_report: dict[str, Any] | None = None
    reading_trace: dict[str, Any] | None = None
    structure_trace: dict[str, Any] | None = None
    reading_trace_render: dict[str, Any] | None = None
    structure_trace_render: dict[str, Any] | None = None

    try:
        a11y_report = dict(
            engine.verify_accessibility_artifacts(
                str(html_path),
                str(css_path),
                profile="cav",
                mode="error",
            )
        )
        _write_json(a11y_path, a11y_report)
        paths["a11y_verify_engine_path"] = str(a11y_path)
    except Exception as exc:
        warnings.append(f"a11y_verify_failed: {type(exc).__name__}: {exc}")

    try:
        source_analysis = (
            {"page_count": int(source_page_count)}
            if source_page_count is not None
            else None
        )
        pmr_report = dict(
            engine.verify_pmr_artifacts(
                str(html_path),
                str(css_path),
                profile="cav",
                mode="error",
                source_analysis=source_analysis,
                render_page_count=output_page_count,
            )
        )
        _write_json(pmr_path, pmr_report)
        paths["pmr_engine_path"] = str(pmr_path)
    except Exception as exc:
        warnings.append(f"pmr_verify_failed: {type(exc).__name__}: {exc}")

    html_text = ""
    css_text = ""
    try:
        html_text = html_path.read_text(encoding="utf-8")
    except Exception as exc:
        warnings.append(f"render_trace_html_read_failed: {type(exc).__name__}: {exc}")
    try:
        css_text = css_path.read_text(encoding="utf-8")
    except Exception as exc:
        warnings.append(f"render_trace_css_read_failed: {type(exc).__name__}: {exc}")

    if html_text and css_text and hasattr(engine, "export_render_time_reading_order_trace"):
        try:
            reading_trace_render = dict(
                engine.export_render_time_reading_order_trace(
                    html_text,
                    css_text,
                    out_path=str(reading_render_path),
                )
            )
            paths["reading_order_trace_render_path"] = str(reading_render_path)
        except Exception as exc:
            warnings.append(
                f"render_time_reading_order_trace_failed: {type(exc).__name__}: {exc}"
            )
    if html_text and css_text and hasattr(engine, "export_render_time_structure_trace"):
        try:
            structure_trace_render = dict(
                engine.export_render_time_structure_trace(
                    html_text,
                    css_text,
                    out_path=str(structure_render_path),
                )
            )
            paths["pdf_structure_trace_render_path"] = str(structure_render_path)
        except Exception as exc:
            warnings.append(
                f"render_time_structure_trace_failed: {type(exc).__name__}: {exc}"
            )

    try:
        reading_trace = dict(
            engine.export_reading_order_trace(
                str(output_pdf_path),
                out_path=str(reading_path),
            )
        )
        paths["reading_order_trace_path"] = str(reading_path)
    except Exception as exc:
        warnings.append(f"reading_order_trace_failed: {type(exc).__name__}: {exc}")

    try:
        structure_trace = dict(
            engine.export_pdf_structure_trace(
                str(output_pdf_path),
                out_path=str(structure_path),
            )
        )
        paths["pdf_structure_trace_path"] = str(structure_path)
    except Exception as exc:
        warnings.append(f"pdf_structure_trace_failed: {type(exc).__name__}: {exc}")

    try:
        if hasattr(engine, "_build_pdf_ua_seed_report"):
            pdf_ua_seed_report = dict(
                engine._build_pdf_ua_seed_report(  # type: ignore[attr-defined]
                    str(output_pdf_path),
                    mode="error",
                    reading_order_trace=reading_trace,
                    pdf_structure_trace=structure_trace,
                    reading_order_trace_render=reading_trace_render,
                    pdf_structure_trace_render=structure_trace_render,
                )
            )
        else:
            pdf_ua_seed_report = dict(
                engine.verify_pdf_ua_seed_artifacts(str(output_pdf_path), mode="error")
            )
        _write_json(pdf_ua_seed_path, pdf_ua_seed_report)
        paths["pdf_ua_seed_verify_path"] = str(pdf_ua_seed_path)
    except Exception as exc:
        warnings.append(f"pdf_ua_seed_verify_failed: {type(exc).__name__}: {exc}")

    fail_count, warn_count, manual_needed_count = _extract_a11y_issue_counts(a11y_report)
    if a11y_report is not None:
        gate_obj = a11y_report.get("gate") if isinstance(a11y_report.get("gate"), dict) else {}
        gate_ok = bool(gate_obj.get("ok"))
        issue_count = fail_count if gate_ok else (fail_count + warn_count)
        result["a11y_issue_count"] = int(max(issue_count, 0))
        result["a11y_fail_count"] = int(fail_count)
        result["a11y_warn_count"] = int(warn_count)
        result["a11y_manual_needed_count"] = int(manual_needed_count)
        result["a11y_gate_ok"] = gate_ok

    if pmr_report is not None:
        gate_obj = pmr_report.get("gate") if isinstance(pmr_report.get("gate"), dict) else {}
        result["pmr_gate_ok"] = bool(gate_obj.get("ok"))
        rank_obj = pmr_report.get("rank") if isinstance(pmr_report.get("rank"), dict) else {}
        result["pmr_score"] = _to_float(rank_obj.get("score"))

    if pdf_ua_seed_report is not None:
        gate_obj = (
            pdf_ua_seed_report.get("gate")
            if isinstance(pdf_ua_seed_report.get("gate"), dict)
            else {}
        )
        result["pdf_ua_seed_ok"] = bool(gate_obj.get("ok"))

    result["warnings"] = warnings
    result["paths"] = paths
    return result


def _compute_pdf_text_similarity(
    *,
    source_pdf_path: Path,
    output_pdf_path: Path,
) -> float | None:
    source_text = _normalize_text_for_similarity(
        _extract_pdf_full_text(source_path=source_pdf_path)
    )
    output_text = _normalize_text_for_similarity(
        _extract_pdf_full_text(source_path=output_pdf_path)
    )
    if not source_text or not output_text:
        return None
    ratio = difflib.SequenceMatcher(None, source_text, output_text).ratio()
    return max(0.0, min(1.0, float(ratio)))


def _diff_token_excerpt(tokens: list[str], *, limit: int = 24) -> str:
    if not tokens:
        return ""
    excerpt = " ".join(tokens[: max(int(limit or 0), 1)]).strip()
    if len(tokens) > max(int(limit or 0), 1):
        excerpt = excerpt.rstrip() + " ..."
    return excerpt


def _page_text_diff_segments(
    *,
    source_text: str,
    output_text: str,
    max_segments: int = 6,
) -> list[dict[str, Any]]:
    source_tokens = re.findall(r"\S+", source_text or "")
    output_tokens = re.findall(r"\S+", output_text or "")
    matcher = difflib.SequenceMatcher(None, source_tokens, output_tokens)
    segments: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        segment = {
            "op": tag,
            "source_token_count": max(i2 - i1, 0),
            "output_token_count": max(j2 - j1, 0),
            "source_excerpt": _diff_token_excerpt(source_tokens[i1:i2]),
            "output_excerpt": _diff_token_excerpt(output_tokens[j1:j2]),
        }
        segments.append(segment)
        if len(segments) >= max(max_segments, 1):
            break
    return segments


def _compute_pdf_text_diff_report(
    *,
    source_pdf_path: Path,
    output_pdf_path: Path,
    max_pages: int = 40,
    max_chars_per_page: int = 12000,
    similarity_threshold: float = 0.97,
) -> dict[str, Any]:
    source_pages = _extract_pdf_page_text_via_fitz(
        source_path=source_pdf_path,
        max_pages=max(max_pages, 1),
        max_chars_per_page=max(max_chars_per_page, 0),
    )
    output_pages = _extract_pdf_page_text_via_fitz(
        source_path=output_pdf_path,
        max_pages=max(max_pages, 1),
        max_chars_per_page=max(max_chars_per_page, 0),
    )
    page_count = max(len(source_pages), len(output_pages))
    page_entries: list[dict[str, Any]] = []
    compared_similarity: list[float] = []
    changed_pages = 0
    below_threshold_pages = 0
    for page_index in range(page_count):
        source_text = source_pages[page_index] if page_index < len(source_pages) else ""
        output_text = output_pages[page_index] if page_index < len(output_pages) else ""
        normalized_source = _normalize_text_for_similarity(source_text)
        normalized_output = _normalize_text_for_similarity(output_text)
        if normalized_source or normalized_output:
            similarity = float(
                difflib.SequenceMatcher(None, normalized_source, normalized_output).ratio()
            )
        else:
            similarity = 1.0
        compared_similarity.append(similarity)
        segments = _page_text_diff_segments(
            source_text=normalized_source,
            output_text=normalized_output,
        )
        changed = bool(segments)
        if changed:
            changed_pages += 1
        if similarity < similarity_threshold:
            below_threshold_pages += 1
        page_entries.append(
            {
                "page": int(page_index + 1),
                "source_chars": int(len(source_text)),
                "output_chars": int(len(output_text)),
                "source_has_text": bool(normalized_source),
                "output_has_text": bool(normalized_output),
                "similarity": round(max(0.0, min(1.0, similarity)), 6),
                "changed": changed,
                "segments": segments,
            }
        )
    overall_similarity = (
        sum(compared_similarity) / float(len(compared_similarity))
        if compared_similarity
        else None
    )
    return {
        "schema": "org.the_librarian.verify.text_diff.v1",
        "source_pdf_path": str(source_pdf_path),
        "output_pdf_path": str(output_pdf_path),
        "page_count": int(page_count),
        "pages_compared": int(len(page_entries)),
        "overall_similarity": (
            round(max(0.0, min(1.0, overall_similarity)), 6)
            if overall_similarity is not None
            else None
        ),
        "changed_page_count": int(changed_pages),
        "below_threshold_page_count": int(below_threshold_pages),
        "similarity_threshold": float(similarity_threshold),
        "pages": page_entries,
    }


def _render_pdf_text_diff_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# PDF Text Diff",
        "",
        f"- Source: {payload.get('source_pdf_path') or '-'}",
        f"- Output: {payload.get('output_pdf_path') or '-'}",
        f"- Pages compared: {payload.get('pages_compared') or 0}",
        f"- Overall similarity: {payload.get('overall_similarity') if payload.get('overall_similarity') is not None else '-'}",
        f"- Changed pages: {payload.get('changed_page_count') or 0}",
        f"- Below threshold pages: {payload.get('below_threshold_page_count') or 0}",
        "",
    ]
    pages = payload.get("pages") if isinstance(payload.get("pages"), list) else []
    for page in pages:
        if not isinstance(page, dict):
            continue
        if not bool(page.get("changed")) and float(page.get("similarity") or 1.0) >= 0.999:
            continue
        lines.append(f"## Page {page.get('page')}")
        lines.append("")
        lines.append(
            f"- Similarity: {page.get('similarity') if page.get('similarity') is not None else '-'}"
        )
        lines.append(
            f"- Source chars: {page.get('source_chars') or 0} | Output chars: {page.get('output_chars') or 0}"
        )
        segments = page.get("segments") if isinstance(page.get("segments"), list) else []
        for segment in segments[:4]:
            if not isinstance(segment, dict):
                continue
            lines.append(
                f"- `{segment.get('op')}` source=`{segment.get('source_excerpt') or ''}` output=`{segment.get('output_excerpt') or ''}`"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _compute_pdf_visual_similarity(
    *,
    source_pdf_path: Path,
    output_pdf_path: Path,
    max_pages: int = 20,
    sample_width: int = 128,
    sample_height: int = 128,
) -> tuple[float | None, dict[str, Any]]:
    diagnostics: dict[str, Any] = {
        "source_pdf_path": str(source_pdf_path),
        "output_pdf_path": str(output_pdf_path),
    }
    try:
        import fitz  # type: ignore
    except Exception as exc:
        diagnostics["error"] = f"fitz_unavailable: {exc}"
        return None, diagnostics

    try:
        src_doc = fitz.open(str(source_pdf_path))
        out_doc = fitz.open(str(output_pdf_path))
    except Exception as exc:
        diagnostics["error"] = f"fitz_open_failed: {exc}"
        return None, diagnostics

    try:
        source_pages = int(src_doc.page_count)
        output_pages = int(out_doc.page_count)
        diagnostics["source_page_count"] = source_pages
        diagnostics["output_page_count"] = output_pages
        pair_count = min(source_pages, output_pages, max(max_pages, 1))
        diagnostics["paired_page_count"] = pair_count
        if pair_count <= 0:
            diagnostics["error"] = "no_pages_to_compare"
            return None, diagnostics

        def _sample_gray(
            samples: bytes,
            width: int,
            height: int,
            target_w: int,
            target_h: int,
        ) -> list[int]:
            if width <= 0 or height <= 0:
                return []
            sampled: list[int] = []
            for ty in range(target_h):
                sy = int((ty / max(target_h - 1, 1)) * max(height - 1, 0))
                row_offset = sy * width
                for tx in range(target_w):
                    sx = int((tx / max(target_w - 1, 1)) * max(width - 1, 0))
                    sampled.append(samples[row_offset + sx])
            return sampled

        per_page: list[float] = []
        for page_index in range(pair_count):
            src_page = src_doc.load_page(page_index)
            out_page = out_doc.load_page(page_index)
            src_pix = src_page.get_pixmap(colorspace=fitz.csGRAY, alpha=False, dpi=72)
            out_pix = out_page.get_pixmap(colorspace=fitz.csGRAY, alpha=False, dpi=72)
            src_data = _sample_gray(
                bytes(src_pix.samples),
                int(src_pix.width),
                int(src_pix.height),
                sample_width,
                sample_height,
            )
            out_data = _sample_gray(
                bytes(out_pix.samples),
                int(out_pix.width),
                int(out_pix.height),
                sample_width,
                sample_height,
            )
            if not src_data or not out_data or len(src_data) != len(out_data):
                continue
            diff_total = 0
            for src_px, out_px in zip(src_data, out_data):
                diff_total += abs(int(src_px) - int(out_px))
            mean_abs_diff = diff_total / (len(src_data) * 255.0)
            similarity = max(0.0, min(1.0, 1.0 - mean_abs_diff))
            per_page.append(similarity)

        if not per_page:
            diagnostics["error"] = "no_sampled_pages"
            return None, diagnostics

        paired_average = sum(per_page) / len(per_page)
        page_coverage = (
            min(source_pages, output_pages) / max(source_pages, output_pages)
            if max(source_pages, output_pages) > 0
            else 0.0
        )
        weighted_similarity = paired_average * page_coverage
        diagnostics["paired_average_similarity"] = round(paired_average, 6)
        diagnostics["page_coverage_ratio"] = round(page_coverage, 6)
        diagnostics["weighted_similarity"] = round(weighted_similarity, 6)
        diagnostics["per_page_similarity"] = [round(x, 6) for x in per_page]
        return weighted_similarity, diagnostics
    finally:
        try:
            src_doc.close()
        except Exception:
            pass
        try:
            out_doc.close()
        except Exception:
            pass


def _retry_delay_seconds(
    *,
    retry_number: int,
    backoff_seconds: float,
    backoff_multiplier: float,
) -> float:
    return max(backoff_seconds * (backoff_multiplier ** max(retry_number - 1, 0)), 0.0)


def _idempotency_key(stage: str, task_name: str, *parts: str) -> str:
    raw = "|".join([stage, task_name, *parts])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{stage}.{task_name}.{digest}"


def _run_fullbleed_stage_task(
    *,
    job: Job,
    attempt: Attempt,
    runner: FullbleedRunner,
    stage: str,
    task_name: str,
    subcommand: list[str],
    expected_schema: str,
    require_ok: bool = True,
    fail_on: list[str] | None = None,
    budget_max_pages: int | None = None,
    budget_max_bytes: int | None = None,
    budget_max_ms: int | None = None,
    deterministic_hash_path: str | None = None,
    repro_record_path: str | None = None,
    repro_check_path: str | None = None,
    extra_args: list[str] | None = None,
    idempotency_key: str = "",
    max_retries: int = DEFAULT_TASK_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_TASK_BACKOFF_SECONDS,
    backoff_multiplier: float = DEFAULT_TASK_BACKOFF_MULTIPLIER,
) -> dict[str, Any]:
    task = _create_task(
        attempt,
        name=task_name,
        stage=stage,
        idempotency_key=idempotency_key,
        max_retries=max_retries,
    )
    if (
        idempotency_key
        and task.status == TaskStatus.SUCCEEDED
        and isinstance(task.result_payload, dict)
        and task.result_payload
    ):
        cached_duration = int((task.metrics or {}).get("duration_ms", 0))
        AuditEvent.objects.create(
            event_name="task.reused",
            job=job,
            attempt=attempt,
            task=task,
            status=task.status,
            severity="info",
            payload={
                "idempotency_key": idempotency_key,
                "stage": stage,
                "task_name": task_name,
            },
        )
        return task.result_payload | {
            "_duration_ms": cached_duration,
            "_retries_used": int(task.retry_count),
            "_from_cache": True,
        }

    if task.status in {TaskStatus.PENDING, TaskStatus.RETRYING}:
        task.status = TaskStatus.RUNNING
        task.save(update_fields=["status", "updated_at"])

    for retry_index in range(0, max_retries + 1):
        try:
            result = runner.run(
                subcommand=subcommand,
                stage=stage,
                task_id=str(task.id),
                job_id=str(job.id),
                attempt_id=str(attempt.id),
                expected_schema=expected_schema,
                require_ok=require_ok,
                fail_on=fail_on,
                budget_max_pages=budget_max_pages,
                budget_max_bytes=budget_max_bytes,
                budget_max_ms=budget_max_ms,
                deterministic_hash_path=deterministic_hash_path,
                repro_record_path=repro_record_path,
                repro_check_path=repro_check_path,
                extra_args=extra_args,
            )
        except FullbleedRunnerError as exc:
            if retry_index < max_retries:
                retry_number = retry_index + 1
                delay_seconds = _retry_delay_seconds(
                    retry_number=retry_number,
                    backoff_seconds=backoff_seconds,
                    backoff_multiplier=backoff_multiplier,
                )
                next_retry = utc_now() + timedelta(seconds=delay_seconds)
                _mark_task_retry(
                    task,
                    retry_count=retry_number,
                    max_retries=max_retries,
                    next_retry_at=next_retry,
                    error=str(exc),
                )
                AuditEvent.objects.create(
                    event_name="task.retrying",
                    job=job,
                    attempt=attempt,
                    task=task,
                    status=task.status,
                    severity="warn",
                    payload={
                        "stage": stage,
                        "task_name": task_name,
                        "idempotency_key": idempotency_key,
                        "retry_count": retry_number,
                        "max_retries": max_retries,
                        "next_retry_at": next_retry.replace(microsecond=0).isoformat(),
                        "message": str(exc),
                    },
                )
                continue

            _complete_task(
                task,
                success=False,
                error=str(exc),
                metrics={
                    "schema": expected_schema,
                    "ok": False,
                    "retries_used": retry_index,
                },
            )
            mark_attempt_failed(job, attempt, message=str(exc))
            AuditEvent.objects.create(
                event_name="task.failed",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="error",
                payload={
                    "message": str(exc),
                    "stage": stage,
                    "task_name": task_name,
                    "idempotency_key": idempotency_key,
                    "retries_used": retry_index,
                    "max_retries": max_retries,
                },
            )
            raise

        payload = result.payload
        _complete_task(
            task,
            success=True,
            metrics={
                "duration_ms": result.duration_ms,
                "schema": payload.get("schema"),
                "ok": payload.get("ok"),
                "retries_used": retry_index,
            },
            result_payload=payload,
        )
        task.retry_count = retry_index
        task.max_retries = max_retries
        task.save(update_fields=["retry_count", "max_retries", "updated_at"])
        AuditEvent.objects.create(
            event_name="task.completed",
            job=job,
            attempt=attempt,
            task=task,
            status=task.status,
            severity="info",
            payload={
                "schema": payload.get("schema"),
                "ok": payload.get("ok"),
                "duration_ms": result.duration_ms,
                "retries_used": retry_index,
                "idempotency_key": idempotency_key,
            },
        )
        return payload | {"_duration_ms": result.duration_ms, "_retries_used": retry_index}

    raise FullbleedRunnerError("Unreachable retry loop state.")


@transaction.atomic
def ingest_source_artifact(
    *,
    job: Job,
    attempt: Attempt,
    source_path: Path,
    artifact_store: ArtifactStore | None = None,
) -> Artifact:
    artifact_store = artifact_store or get_default_artifact_store()
    if not source_path.exists():
        raise FileNotFoundError(f"Source path does not exist: {source_path}")
    artifact = _persist_artifact(
        attempt=attempt,
        stage=StageName.INGEST,
        source_path=source_path,
        destination_key=f"jobs/{job.id}/source/{source_path.name}",
        artifact_store=artifact_store,
        metadata={"origin": "source"},
    )
    AuditEvent.objects.create(
        event_name="source.ingested",
        job=job,
        attempt=attempt,
        status="succeeded",
        severity="info",
        payload={"artifact_path": artifact.path, "bytes": artifact.bytes},
    )
    return artifact


def _extract_pdf_text_preview(
    *,
    source_path: Path,
    max_pages: int = 3,
    max_chars: int = 8000,
    max_chars_per_page: int | None = None,
) -> str:
    """
    Best-effort text extraction for model context.
    """
    try:
        from pypdf import PdfReader
    except Exception:
        return ""

    try:
        reader = PdfReader(str(source_path))
    except Exception:
        return ""

    max_pages = max(max_pages, 1)
    page_count = min(max_pages, len(reader.pages))
    per_page_budget = max(
        240,
        min(
            4000,
            int(max_chars / page_count) if max_chars and page_count else 2400,
        ),
    )
    if max_chars_per_page is not None and max_chars_per_page > 0:
        per_page_budget = max(240, int(max_chars_per_page))

    chunks: list[str] = []
    for page_index, page in enumerate(reader.pages[:page_count], start=1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        is_truncated = False
        snippet = text
        if len(snippet) > per_page_budget:
            snippet = snippet[:per_page_budget].rstrip()
            is_truncated = True
        if text:
            chunk = f"[PAGE {page_index}]\n{snippet}"
            if is_truncated:
                chunk = f"{chunk}\n[PAGE TRUNCATED]"
            chunks.append(chunk)
        else:
            chunks.append(f"[PAGE {page_index}]\n[NO_TEXT_EXTRACTED]")
    if not chunks:
        return ""
    preview = "\n\n".join(chunks).strip()
    return preview[: max(max_chars, 0)]


def _extract_pdf_page_snapshots(
    *,
    source_path: Path,
    max_pages: int = 3,
    max_chars_per_page: int = DEFAULT_ORCHESTRATOR_SOURCE_PAGE_PREVIEW_CHARS,
) -> list[dict[str, Any]]:
    """
    Return per-page snapshots used for structured page ordering feedback.
    """
    try:
        from pypdf import PdfReader
    except Exception:
        return []

    try:
        reader = PdfReader(str(source_path))
    except Exception:
        return []

    snapshots: list[dict[str, Any]] = []
    for page_index, page in enumerate(reader.pages[: max(max_pages, 1)], start=1):
        try:
            page_text = (page.extract_text() or "").strip()
        except Exception:
            page_text = ""

        available = bool(page_text)
        is_truncated = False
        snippet = page_text
        if len(snippet) > max_chars_per_page:
            snippet = snippet[:max_chars_per_page].rstrip()
            is_truncated = True
        snapshots.append(
            {
                "page": page_index,
                "chars": len(page_text),
                "truncated": bool(available and is_truncated),
                "has_text": available,
                "text": snippet,
            }
        )
    return snapshots


def _text_quality_score(text: str) -> int:
    if not text:
        return 0
    alnum_count = len(re.findall(r"[A-Za-z0-9]", text))
    word_count = len(re.findall(r"[A-Za-z0-9]{2,}", text))
    return alnum_count + (word_count * 4)


def _extract_pdf_page_text_via_fitz(
    *,
    source_path: Path,
    max_pages: int,
    max_chars_per_page: int,
) -> list[str]:
    try:
        import fitz  # type: ignore
    except Exception:
        return []
    try:
        doc = fitz.open(str(source_path))
    except Exception:
        return []
    try:
        snippets: list[str] = []
        for page_index in range(0, min(max(max_pages, 1), int(doc.page_count))):
            try:
                page = doc.load_page(page_index)
                text = (page.get_text("text") or "").strip()
            except Exception:
                text = ""
            if max_chars_per_page > 0 and len(text) > max_chars_per_page:
                text = text[:max_chars_per_page].rstrip()
            snippets.append(text)
        return snippets
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _render_source_page_preview_images(
    *,
    source_path: Path,
    output_dir: Path,
    max_pages: int = DEFAULT_TEXT_AND_LOOK_SOURCE_PREVIEW_IMAGE_PAGES,
    dpi: int = 110,
) -> list[dict[str, Any]]:
    try:
        import fitz  # type: ignore
    except Exception:
        return []
    try:
        doc = fitz.open(str(source_path))
    except Exception:
        return []
    output_dir.mkdir(parents=True, exist_ok=True)
    previews: list[dict[str, Any]] = []
    try:
        limit = min(max(max_pages, 1), int(doc.page_count))
        for page_index in range(0, limit):
            try:
                page = doc.load_page(page_index)
                pix = page.get_pixmap(alpha=False, dpi=max(72, int(dpi)))
            except Exception:
                continue
            image_path = output_dir / f"source_page_{page_index + 1}.png"
            try:
                pix.save(str(image_path))
            except Exception:
                continue
            previews.append(
                {
                    "page": int(page_index + 1),
                    "image_path": str(image_path),
                    "width_px": int(pix.width),
                    "height_px": int(pix.height),
                }
            )
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return previews


def _normalize_bbox(
    *,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    width: float,
    height: float,
) -> list[float]:
    safe_width = max(float(width or 0.0), 1.0)
    safe_height = max(float(height or 0.0), 1.0)
    left = max(0.0, min(float(x0), float(x1))) / safe_width
    top = max(0.0, min(float(y0), float(y1))) / safe_height
    right = max(0.0, max(float(x0), float(x1))) / safe_width
    bottom = max(0.0, max(float(y0), float(y1))) / safe_height
    return [
        round(max(0.0, min(left, 1.0)), 6),
        round(max(0.0, min(top, 1.0)), 6),
        round(max(0.0, min(right, 1.0)), 6),
        round(max(0.0, min(bottom, 1.0)), 6),
    ]


def _bbox_area(bbox: list[float] | tuple[float, float, float, float] | None) -> float:
    if not bbox or len(bbox) != 4:
        return 0.0
    return max(float(bbox[2]) - float(bbox[0]), 0.0) * max(
        float(bbox[3]) - float(bbox[1]), 0.0
    )


def _bbox_intersection_ratio(
    a: list[float] | tuple[float, float, float, float] | None,
    b: list[float] | tuple[float, float, float, float] | None,
) -> float:
    if not a or not b or len(a) != 4 or len(b) != 4:
        return 0.0
    left = max(float(a[0]), float(b[0]))
    top = max(float(a[1]), float(b[1]))
    right = min(float(a[2]), float(b[2]))
    bottom = min(float(a[3]), float(b[3]))
    if right <= left or bottom <= top:
        return 0.0
    intersection = (right - left) * (bottom - top)
    denom = max(min(_bbox_area(a), _bbox_area(b)), 1e-6)
    return float(intersection / denom)


def _bbox_contains(
    outer: list[float] | tuple[float, float, float, float] | None,
    inner: list[float] | tuple[float, float, float, float] | None,
    *,
    slack: float = 0.01,
) -> bool:
    if not outer or not inner or len(outer) != 4 or len(inner) != 4:
        return False
    return (
        float(inner[0]) >= (float(outer[0]) - slack)
        and float(inner[1]) >= (float(outer[1]) - slack)
        and float(inner[2]) <= (float(outer[2]) + slack)
        and float(inner[3]) <= (float(outer[3]) + slack)
    )


def _dedupe_bbox_records(
    records: list[dict[str, Any]],
    *,
    bbox_key: str = "bbox_norm",
    max_items: int = 64,
    overlap_threshold: float = 0.92,
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for record in records:
        bbox = record.get(bbox_key)
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        duplicate = False
        for existing in kept:
            existing_bbox = existing.get(bbox_key)
            if _bbox_intersection_ratio(bbox, existing_bbox) >= overlap_threshold:
                duplicate = True
                break
        if duplicate:
            continue
        kept.append(record)
        if len(kept) >= max_items:
            break
    return kept


def _fitz_block_text_preview(block: dict[str, Any]) -> str:
    parts: list[str] = []
    lines = block.get("lines")
    if not isinstance(lines, list):
        return ""
    for line in lines:
        if not isinstance(line, dict):
            continue
        spans = line.get("spans")
        if not isinstance(spans, list):
            continue
        span_text = "".join(str(span.get("text") or "") for span in spans if isinstance(span, dict))
        span_text = re.sub(r"\s+", " ", span_text).strip()
        if span_text:
            parts.append(span_text)
    return " ".join(parts).strip()


def _find_field_label_hint(
    bbox_norm: list[float],
    text_blocks: list[dict[str, Any]],
) -> str:
    target_x0, target_y0, target_x1, target_y1 = bbox_norm
    target_cy = (target_y0 + target_y1) / 2.0
    best_text = ""
    best_score = 999.0
    for block in text_blocks[:80]:
        block_bbox = block.get("bbox_norm")
        if not isinstance(block_bbox, list) or len(block_bbox) != 4:
            continue
        block_text = str(block.get("text_preview") or "").strip()
        if not block_text:
            continue
        bx0, by0, bx1, by1 = [float(value) for value in block_bbox]
        block_cy = (by0 + by1) / 2.0
        horizontal_gap = max(0.0, target_x0 - bx1)
        vertical_gap = max(0.0, target_y0 - by1)
        center_gap = abs(block_cy - target_cy)
        candidate = False
        score = 999.0
        if horizontal_gap <= 0.14 and center_gap <= 0.08:
            candidate = True
            score = (horizontal_gap * 3.0) + center_gap
        elif vertical_gap <= 0.05 and abs(bx0 - target_x0) <= 0.2:
            candidate = True
            score = (vertical_gap * 3.0) + abs(bx0 - target_x0)
        if not candidate or score >= best_score:
            continue
        best_score = score
        best_text = block_text[:120]
    return best_text


def _cv_find_boxes(mask: Any, *, min_area: int, max_items: int = 120) -> list[tuple[int, int, int, int]]:
    try:
        import cv2  # type: ignore
    except Exception:
        return []
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes: list[tuple[int, int, int, int]] = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = int(cv2.contourArea(contour))
        if area < max(int(min_area), 1):
            continue
        x, y, w, h = cv2.boundingRect(contour)
        boxes.append((int(x), int(y), int(w), int(h)))
        if len(boxes) >= max_items:
            break
    return boxes


def _annotate_visual_blueprint_preview(
    *,
    image_path: Path,
    output_path: Path,
    field_candidates: list[dict[str, Any]],
    table_candidates: list[dict[str, Any]],
    image_regions: list[dict[str, Any]],
) -> str:
    try:
        import cv2  # type: ignore
    except Exception:
        return ""
    canvas = cv2.imread(str(image_path))
    if canvas is None:
        return ""
    height, width = canvas.shape[:2]

    def _draw(records: list[dict[str, Any]], color: tuple[int, int, int]) -> None:
        for record in records:
            bbox = record.get("bbox_norm")
            if not isinstance(bbox, list) or len(bbox) != 4:
                continue
            x0 = int(float(bbox[0]) * width)
            y0 = int(float(bbox[1]) * height)
            x1 = int(float(bbox[2]) * width)
            y1 = int(float(bbox[3]) * height)
            cv2.rectangle(canvas, (x0, y0), (x1, y1), color, 2)

    _draw(table_candidates[:16], (46, 204, 113))
    _draw(field_candidates[:32], (52, 152, 219))
    _draw(image_regions[:16], (155, 89, 182))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(output_path), canvas):
        return ""
    return str(output_path)


def _build_visual_blueprint(
    *,
    source_path: Path,
    work_dir: Path,
    max_pages: int,
    dpi: int = 130,
) -> dict[str, Any]:
    blueprint_pages: list[dict[str, Any]] = []
    preview_dir = work_dir / "visual_blueprint_previews"
    annotation_dir = work_dir / "visual_blueprint_annotations"
    preview_items = _render_source_page_preview_images(
        source_path=source_path,
        output_dir=preview_dir,
        max_pages=max_pages,
        dpi=dpi,
    )
    preview_map = {
        int(_to_int(item.get("page")) or 0): item
        for item in preview_items
        if isinstance(item, dict)
    }
    total_field_candidates = 0
    total_table_candidates = 0
    total_image_regions = 0
    total_text_blocks = 0
    try:
        import cv2  # type: ignore
        import fitz  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        return {
            "schema": "org.the_librarian.visual_blueprint.v1",
            "source_pdf_path": str(source_path),
            "page_count": 0,
            "pages": [],
            "totals": {},
        }

    try:
        doc = fitz.open(str(source_path))
    except Exception:
        return {
            "schema": "org.the_librarian.visual_blueprint.v1",
            "source_pdf_path": str(source_path),
            "page_count": 0,
            "pages": [],
            "totals": {},
        }

    try:
        limit = min(max(int(max_pages or 1), 1), int(doc.page_count))
        for page_index in range(0, limit):
            page = doc.load_page(page_index)
            page_no = page_index + 1
            width_pt = float(page.rect.width or 0.0)
            height_pt = float(page.rect.height or 0.0)
            text_blocks: list[dict[str, Any]] = []
            image_regions: list[dict[str, Any]] = []
            drawing_regions: list[dict[str, Any]] = []
            table_candidates: list[dict[str, Any]] = []
            field_candidates: list[dict[str, Any]] = []
            layout_regions: list[dict[str, Any]] = []
            preview_item = preview_map.get(page_no) or {}
            preview_path_text = str(preview_item.get("image_path") or "").strip()
            preview_width_px = int(_to_int(preview_item.get("width_px")) or 0)
            preview_height_px = int(_to_int(preview_item.get("height_px")) or 0)

            try:
                page_dict = page.get_text("dict")
            except Exception:
                page_dict = {}
            blocks = page_dict.get("blocks") if isinstance(page_dict, dict) else []
            if isinstance(blocks, list):
                for block in blocks[:160]:
                    if not isinstance(block, dict):
                        continue
                    bbox = block.get("bbox")
                    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                        continue
                    bbox_pt = [round(float(value), 3) for value in bbox]
                    bbox_norm = _normalize_bbox(
                        x0=float(bbox[0]),
                        y0=float(bbox[1]),
                        x1=float(bbox[2]),
                        y1=float(bbox[3]),
                        width=width_pt,
                        height=height_pt,
                    )
                    if int(block.get("type") or 0) == 1:
                        image_regions.append(
                            {
                                "bbox_pt": bbox_pt,
                                "bbox_norm": bbox_norm,
                                "source": "fitz_image_block",
                            }
                        )
                        continue
                    text_preview = _fitz_block_text_preview(block)
                    if not text_preview:
                        continue
                    text_blocks.append(
                        {
                            "bbox_pt": bbox_pt,
                            "bbox_norm": bbox_norm,
                            "text_preview": text_preview[:220],
                            "char_count": int(len(text_preview)),
                        }
                    )

            try:
                drawings = page.get_drawings()
            except Exception:
                drawings = []
            if isinstance(drawings, list):
                for drawing in drawings[:160]:
                    rect = drawing.get("rect")
                    if rect is None:
                        continue
                    try:
                        x0 = float(rect.x0)
                        y0 = float(rect.y0)
                        x1 = float(rect.x1)
                        y1 = float(rect.y1)
                    except Exception:
                        continue
                    bbox_norm = _normalize_bbox(
                        x0=x0,
                        y0=y0,
                        x1=x1,
                        y1=y1,
                        width=width_pt,
                        height=height_pt,
                    )
                    kind = "shape"
                    rect_width = abs(x1 - x0)
                    rect_height = abs(y1 - y0)
                    if rect_width <= 2.5 or rect_height <= 2.5:
                        kind = "line"
                    elif rect_width >= 6.0 and rect_height >= 6.0:
                        kind = "rect"
                    drawing_regions.append(
                        {
                            "bbox_pt": [round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)],
                            "bbox_norm": bbox_norm,
                            "kind": kind,
                        }
                    )
            for drawing in drawing_regions:
                bbox_norm = drawing.get("bbox_norm")
                if not isinstance(bbox_norm, list) or len(bbox_norm) != 4:
                    continue
                width_norm = float(bbox_norm[2]) - float(bbox_norm[0])
                height_norm = float(bbox_norm[3]) - float(bbox_norm[1])
                kind = str(drawing.get("kind") or "")
                field_kind = ""
                score = 0.0
                if kind == "line" and width_norm >= 0.12 and height_norm <= 0.012:
                    field_kind = "signature_line" if float(bbox_norm[1]) >= 0.58 else "underline"
                    score = 0.62 if field_kind == "underline" else 0.74
                elif kind == "rect":
                    aspect = width_norm / max(height_norm, 1e-6)
                    if 0.008 <= width_norm <= 0.06 and 0.008 <= height_norm <= 0.06 and 0.7 <= aspect <= 1.3:
                        field_kind = "checkbox"
                        score = 0.7
                    elif width_norm >= 0.10 and height_norm >= 0.012 and aspect >= 2.4:
                        field_kind = "entry_box"
                        score = 0.6
                if not field_kind:
                    continue
                field_candidates.append(
                    {
                        "kind": field_kind,
                        "bbox_norm": bbox_norm,
                        "score": score,
                        "source": "pdf_drawing",
                    }
                )

            content_density_ratio = None
            annotation_image_path = ""
            if preview_path_text:
                preview_path = Path(preview_path_text)
                gray = cv2.imread(str(preview_path), cv2.IMREAD_GRAYSCALE)
                if gray is not None:
                    preview_height_px, preview_width_px = gray.shape[:2]
                    blurred = cv2.GaussianBlur(gray, (3, 3), 0)
                    _, binary_inv = cv2.threshold(
                        blurred,
                        0,
                        255,
                        cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU,
                    )
                    noise_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2))
                    clean = cv2.morphologyEx(binary_inv, cv2.MORPH_OPEN, noise_kernel)
                    content_density_ratio = round(
                        float(np.count_nonzero(clean)) / float(max(clean.size, 1)),
                        6,
                    )

                    horizontal_kernel = cv2.getStructuringElement(
                        cv2.MORPH_RECT,
                        (max(20, preview_width_px // 18), 1),
                    )
                    vertical_kernel = cv2.getStructuringElement(
                        cv2.MORPH_RECT,
                        (1, max(20, preview_height_px // 18)),
                    )
                    horizontal = cv2.morphologyEx(clean, cv2.MORPH_OPEN, horizontal_kernel)
                    vertical = cv2.morphologyEx(clean, cv2.MORPH_OPEN, vertical_kernel)
                    horizontal_boxes = _cv_find_boxes(
                        horizontal,
                        min_area=max(12, (preview_width_px * preview_height_px) // 120000),
                        max_items=120,
                    )
                    vertical_boxes = _cv_find_boxes(
                        vertical,
                        min_area=max(12, (preview_width_px * preview_height_px) // 150000),
                        max_items=120,
                    )

                    table_mask = cv2.bitwise_or(horizontal, vertical)
                    table_mask = cv2.dilate(
                        table_mask,
                        cv2.getStructuringElement(
                            cv2.MORPH_RECT,
                            (max(6, preview_width_px // 90), max(6, preview_height_px // 90)),
                        ),
                        iterations=1,
                    )
                    for x, y, w, h in _cv_find_boxes(
                        table_mask,
                        min_area=max(120, (preview_width_px * preview_height_px) // 9000),
                        max_items=24,
                    ):
                        if w < max(80, preview_width_px * 0.18) or h < max(
                            50, preview_height_px * 0.07
                        ):
                            continue
                        bbox_norm = _normalize_bbox(
                            x0=x,
                            y0=y,
                            x1=x + w,
                            y1=y + h,
                            width=preview_width_px,
                            height=preview_height_px,
                        )
                        row_count = sum(
                            1
                            for hx, hy, hw, hh in horizontal_boxes
                            if _bbox_contains(
                                bbox_norm,
                                _normalize_bbox(
                                    x0=hx,
                                    y0=hy,
                                    x1=hx + hw,
                                    y1=hy + hh,
                                    width=preview_width_px,
                                    height=preview_height_px,
                                ),
                                slack=0.015,
                            )
                        )
                        col_count = sum(
                            1
                            for vx, vy, vw, vh in vertical_boxes
                            if _bbox_contains(
                                bbox_norm,
                                _normalize_bbox(
                                    x0=vx,
                                    y0=vy,
                                    x1=vx + vw,
                                    y1=vy + vh,
                                    width=preview_width_px,
                                    height=preview_height_px,
                                ),
                                slack=0.015,
                            )
                        )
                        table_candidates.append(
                            {
                                "bbox_px": [int(x), int(y), int(x + w), int(y + h)],
                                "bbox_norm": bbox_norm,
                                "row_count_estimate": int(row_count),
                                "col_count_estimate": int(col_count),
                                "score": round(
                                    min(0.99, 0.35 + (0.03 * row_count) + (0.03 * col_count)),
                                    3,
                                ),
                                "source": "raster_cv",
                            }
                        )

                    contour_boxes = _cv_find_boxes(
                        clean,
                        min_area=max(10, (preview_width_px * preview_height_px) // 200000),
                        max_items=200,
                    )
                    for x, y, w, h in contour_boxes:
                        bbox_norm = _normalize_bbox(
                            x0=x,
                            y0=y,
                            x1=x + w,
                            y1=y + h,
                            width=preview_width_px,
                            height=preview_height_px,
                        )
                        width_ratio = w / float(max(preview_width_px, 1))
                        height_ratio = h / float(max(preview_height_px, 1))
                        kind = ""
                        score = 0.0
                        if 0.008 <= width_ratio <= 0.06 and 0.008 <= height_ratio <= 0.06:
                            aspect = w / float(max(h, 1))
                            if 0.7 <= aspect <= 1.3:
                                kind = "checkbox"
                                score = 0.72
                        if not kind and width_ratio >= 0.12 and height_ratio <= 0.018:
                            kind = "signature_line" if y >= int(preview_height_px * 0.58) else "underline"
                            score = 0.76 if kind == "signature_line" else 0.68
                        if not kind and width_ratio >= 0.10 and 0.012 <= height_ratio <= 0.06:
                            aspect = w / float(max(h, 1))
                            if aspect >= 2.4:
                                kind = "entry_box"
                                score = 0.64
                        if not kind:
                            continue
                        if any(
                            _bbox_contains(table.get("bbox_norm"), bbox_norm, slack=0.01)
                            for table in table_candidates
                        ) and kind != "checkbox":
                            continue
                        field_candidates.append(
                            {
                                "kind": kind,
                                "bbox_px": [int(x), int(y), int(x + w), int(y + h)],
                                "bbox_norm": bbox_norm,
                                "score": score,
                                "source": "raster_cv",
                            }
                        )

                    cluster_kernel = cv2.getStructuringElement(
                        cv2.MORPH_RECT,
                        (max(10, preview_width_px // 50), max(10, preview_height_px // 60)),
                    )
                    clusters = cv2.dilate(clean, cluster_kernel, iterations=1)
                    for x, y, w, h in _cv_find_boxes(
                        clusters,
                        min_area=max(150, (preview_width_px * preview_height_px) // 12000),
                        max_items=48,
                    ):
                        bbox_norm = _normalize_bbox(
                            x0=x,
                            y0=y,
                            x1=x + w,
                            y1=y + h,
                            width=preview_width_px,
                            height=preview_height_px,
                        )
                        region_kind = "content_cluster"
                        if any(
                            _bbox_intersection_ratio(bbox_norm, table.get("bbox_norm")) >= 0.4
                            for table in table_candidates
                        ):
                            region_kind = "table_cluster"
                        elif any(
                            _bbox_intersection_ratio(bbox_norm, image.get("bbox_norm")) >= 0.4
                            for image in image_regions
                        ):
                            region_kind = "image_cluster"
                        layout_regions.append(
                            {
                                "kind": region_kind,
                                "bbox_px": [int(x), int(y), int(x + w), int(y + h)],
                                "bbox_norm": bbox_norm,
                                "source": "raster_cv",
                            }
                        )

                    table_candidates = _dedupe_bbox_records(table_candidates, max_items=24)
                    field_candidates = _dedupe_bbox_records(field_candidates, max_items=48)
                    layout_regions = _dedupe_bbox_records(layout_regions, max_items=48)

                    for field in field_candidates:
                        label_hint = _find_field_label_hint(
                            list(field.get("bbox_norm") or []),
                            text_blocks,
                        )
                        if label_hint:
                            field["label_hint"] = label_hint
                            lowered = label_hint.lower()
                            if "signature" in lowered or "signed" in lowered:
                                field["kind"] = "signature_line"
                                field["score"] = max(float(field.get("score") or 0.0), 0.82)
                            elif "date" in lowered and field.get("kind") == "underline":
                                field["kind"] = "date_line"
                                field["score"] = max(float(field.get("score") or 0.0), 0.72)

                    annotation_image_path = _annotate_visual_blueprint_preview(
                        image_path=preview_path,
                        output_path=annotation_dir / f"visual_blueprint_page_{page_no}.png",
                        field_candidates=field_candidates,
                        table_candidates=table_candidates,
                        image_regions=image_regions,
                    )

            text_blocks = _dedupe_bbox_records(text_blocks, max_items=80)
            image_regions = _dedupe_bbox_records(image_regions, max_items=24)
            drawing_regions = _dedupe_bbox_records(drawing_regions, max_items=48)

            blueprint_pages.append(
                {
                    "page": int(page_no),
                    "preview_image_path": preview_path_text or None,
                    "size_pt": {
                        "width": round(width_pt, 3),
                        "height": round(height_pt, 3),
                    },
                    "size_px": {
                        "width": int(preview_width_px),
                        "height": int(preview_height_px),
                    },
                    "text_blocks": text_blocks,
                    "image_regions": image_regions,
                    "drawing_regions": drawing_regions,
                    "field_candidates": field_candidates,
                    "table_candidates": table_candidates,
                    "layout_regions": layout_regions,
                    "annotation_image_path": annotation_image_path or None,
                    "content_density_ratio": content_density_ratio,
                }
            )
            total_field_candidates += len(field_candidates)
            total_table_candidates += len(table_candidates)
            total_image_regions += len(image_regions)
            total_text_blocks += len(text_blocks)
    finally:
        try:
            doc.close()
        except Exception:
            pass

    return {
        "schema": "org.the_librarian.visual_blueprint.v1",
        "source_pdf_path": str(source_path),
        "page_count": int(len(blueprint_pages)),
        "pages": blueprint_pages,
        "totals": {
            "field_candidate_count": int(total_field_candidates),
            "table_candidate_count": int(total_table_candidates),
            "image_region_count": int(total_image_regions),
            "text_block_count": int(total_text_blocks),
        },
    }


def _compact_visual_blueprint_context(
    visual_blueprint: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(visual_blueprint, dict):
        return {}
    compact_pages: list[dict[str, Any]] = []
    pages = visual_blueprint.get("pages")
    if isinstance(pages, list):
        for page in pages[:12]:
            if not isinstance(page, dict):
                continue
            compact_pages.append(
                {
                    "page": _to_int(page.get("page")),
                    "size_pt": page.get("size_pt") if isinstance(page.get("size_pt"), dict) else {},
                    "content_density_ratio": _to_float(page.get("content_density_ratio")),
                    "annotation_image_path": str(page.get("annotation_image_path") or ""),
                    "text_blocks": [
                        {
                            "bbox_norm": block.get("bbox_norm"),
                            "text_preview": str(block.get("text_preview") or "")[:140],
                        }
                        for block in (page.get("text_blocks") or [])[:12]
                        if isinstance(block, dict)
                    ],
                    "image_regions": [
                        {
                            "bbox_norm": item.get("bbox_norm"),
                            "source": str(item.get("source") or ""),
                        }
                        for item in (page.get("image_regions") or [])[:8]
                        if isinstance(item, dict)
                    ],
                    "field_candidates": [
                        {
                            "kind": str(item.get("kind") or ""),
                            "bbox_norm": item.get("bbox_norm"),
                            "label_hint": str(item.get("label_hint") or "")[:120],
                            "score": _to_float(item.get("score")),
                        }
                        for item in (page.get("field_candidates") or [])[:16]
                        if isinstance(item, dict)
                    ],
                    "table_candidates": [
                        {
                            "bbox_norm": item.get("bbox_norm"),
                            "row_count_estimate": _to_int(item.get("row_count_estimate")),
                            "col_count_estimate": _to_int(item.get("col_count_estimate")),
                            "score": _to_float(item.get("score")),
                        }
                        for item in (page.get("table_candidates") or [])[:8]
                        if isinstance(item, dict)
                    ],
                    "layout_regions": [
                        {
                            "kind": str(item.get("kind") or ""),
                            "bbox_norm": item.get("bbox_norm"),
                        }
                        for item in (page.get("layout_regions") or [])[:12]
                        if isinstance(item, dict)
                    ],
                }
            )
    totals = visual_blueprint.get("totals")
    return {
        "schema": str(visual_blueprint.get("schema") or ""),
        "page_count": _to_int(visual_blueprint.get("page_count")),
        "totals": totals if isinstance(totals, dict) else {},
        "pages": compact_pages,
    }


def _extract_visual_asset_candidates(
    visual_blueprint: dict[str, Any] | None,
    *,
    work_dir: Path,
    max_assets: int = 12,
) -> dict[str, Any]:
    payload = visual_blueprint if isinstance(visual_blueprint, dict) else {}
    pages = payload.get("pages")
    if not isinstance(pages, list):
        return {
            "schema": "org.the_librarian.visual_asset_candidates.v1",
            "asset_count": 0,
            "assets": [],
            "output_dir": str(work_dir / "visual_asset_candidates"),
        }

    try:
        from PIL import Image, ImageStat
    except Exception:
        return {
            "schema": "org.the_librarian.visual_asset_candidates.v1",
            "asset_count": 0,
            "assets": [],
            "output_dir": str(work_dir / "visual_asset_candidates"),
            "error": "pillow_unavailable",
        }

    out_dir = work_dir / "visual_asset_candidates"
    out_dir.mkdir(parents=True, exist_ok=True)
    assets: list[dict[str, Any]] = []
    seen_keys: set[tuple[int, int, int, int, int]] = set()

    def _classify_asset(*, x0: float, y0: float, x1: float, y1: float, area_ratio: float) -> str:
        width_ratio = max(x1 - x0, 0.0)
        height_ratio = max(y1 - y0, 0.0)
        if area_ratio <= 0.08 and y0 <= 0.28:
            return "logo"
        if area_ratio <= 0.06 and height_ratio <= 0.14:
            return "icon"
        if area_ratio >= 0.12 or height_ratio >= 0.18:
            return "figure"
        return "decorative_mark"

    for page in pages[:16]:
        if len(assets) >= max(max_assets, 1):
            break
        if not isinstance(page, dict):
            continue
        page_no = _to_int(page.get("page")) or 0
        preview_image_path = Path(str(page.get("preview_image_path") or "").strip())
        if not preview_image_path.exists():
            continue
        image_regions = page.get("image_regions")
        if not isinstance(image_regions, list):
            continue
        try:
            with Image.open(preview_image_path) as image_obj:
                source_image = image_obj.convert("RGBA")
                width_px, height_px = source_image.size
                for index, region in enumerate(image_regions[:24], start=1):
                    if len(assets) >= max(max_assets, 1):
                        break
                    if not isinstance(region, dict):
                        continue
                    bbox_norm = region.get("bbox_norm")
                    if not isinstance(bbox_norm, list) or len(bbox_norm) != 4:
                        continue
                    try:
                        x0 = max(0.0, min(float(bbox_norm[0]), 1.0))
                        y0 = max(0.0, min(float(bbox_norm[1]), 1.0))
                        x1 = max(0.0, min(float(bbox_norm[2]), 1.0))
                        y1 = max(0.0, min(float(bbox_norm[3]), 1.0))
                    except Exception:
                        continue
                    if x1 <= x0 or y1 <= y0:
                        continue
                    width_ratio = x1 - x0
                    height_ratio = y1 - y0
                    area_ratio = width_ratio * height_ratio
                    if width_ratio < 0.025 or height_ratio < 0.02:
                        continue
                    if width_ratio > 0.82 or height_ratio > 0.82 or area_ratio > 0.24:
                        continue

                    key = (
                        int(page_no),
                        int(round(x0 * 1000)),
                        int(round(y0 * 1000)),
                        int(round(x1 * 1000)),
                        int(round(y1 * 1000)),
                    )
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    pad_x = int(round(width_px * 0.01))
                    pad_y = int(round(height_px * 0.01))
                    crop_box = (
                        max(int(round(x0 * width_px)) - pad_x, 0),
                        max(int(round(y0 * height_px)) - pad_y, 0),
                        min(int(round(x1 * width_px)) + pad_x, width_px),
                        min(int(round(y1 * height_px)) + pad_y, height_px),
                    )
                    if crop_box[2] - crop_box[0] < 16 or crop_box[3] - crop_box[1] < 16:
                        continue
                    crop = source_image.crop(crop_box)
                    stat = ImageStat.Stat(crop.convert("L"))
                    extrema = crop.convert("L").getextrema()
                    if not extrema:
                        continue
                    if abs(int(extrema[1]) - int(extrema[0])) < 6:
                        continue
                    out_path = out_dir / f"page_{page_no}_asset_{index}.png"
                    crop.save(out_path)
                    asset_role = _classify_asset(
                        x0=x0,
                        y0=y0,
                        x1=x1,
                        y1=y1,
                        area_ratio=area_ratio,
                    )
                    assets.append(
                        {
                            "page": int(page_no),
                            "role": asset_role,
                            "bbox_norm": [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)],
                            "area_ratio": round(area_ratio, 6),
                            "width_px": int(crop.size[0]),
                            "height_px": int(crop.size[1]),
                            "source": str(region.get("source") or ""),
                            "image_path": str(out_path),
                            "suggested_handling": (
                                "use_crop_or_recreate_svg"
                                if asset_role in {"logo", "icon", "decorative_mark"}
                                else "use_crop_or_redraw"
                            ),
                            "luma_mean": round(float(stat.mean[0]), 3) if stat.mean else None,
                        }
                    )
        except Exception:
            continue

    return {
        "schema": "org.the_librarian.visual_asset_candidates.v1",
        "asset_count": int(len(assets)),
        "assets": assets,
        "output_dir": str(out_dir),
    }


def _compact_visual_asset_candidates_context(
    asset_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    payload = asset_payload if isinstance(asset_payload, dict) else {}
    assets = payload.get("assets")
    compact_assets: list[dict[str, Any]] = []
    if isinstance(assets, list):
        for item in assets[:12]:
            if not isinstance(item, dict):
                continue
            compact_assets.append(
                {
                    "page": _to_int(item.get("page")),
                    "role": str(item.get("role") or ""),
                    "bbox_norm": item.get("bbox_norm"),
                    "width_px": _to_int(item.get("width_px")),
                    "height_px": _to_int(item.get("height_px")),
                    "image_path": str(item.get("image_path") or ""),
                    "suggested_handling": str(item.get("suggested_handling") or ""),
                }
            )
    return {
        "schema": str(payload.get("schema") or "org.the_librarian.visual_asset_candidates.v1"),
        "asset_count": _to_int(payload.get("asset_count")) or len(compact_assets),
        "output_dir": str(payload.get("output_dir") or ""),
        "assets": compact_assets,
    }


def _build_text_and_look_spot_checks(
    *,
    page_snapshots: list[dict[str, Any]],
    max_checks: int = DEFAULT_TEXT_AND_LOOK_MAX_SPOT_CHECKS,
    snippet_chars: int = 180,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for snapshot in page_snapshots:
        page_number = _to_int(snapshot.get("page"))
        page_text = str(snapshot.get("text") or "").strip()
        if page_number is None or len(page_text) < 40:
            continue
        normalized = re.sub(r"\s+", " ", page_text).strip()
        if not normalized:
            continue
        sentence_match = re.search(r"(.{40,220}?[\.\?!])", normalized)
        quote = sentence_match.group(1).strip() if sentence_match else normalized[:snippet_chars]
        quote = quote.strip()
        if len(quote) < 30:
            continue
        candidates.append(
            {
                "page": int(page_number),
                "quote": quote,
                "quote_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
                "source_method": str(snapshot.get("source_method") or "unknown"),
            }
        )
    if len(candidates) <= max(max_checks, 1):
        return candidates
    selected: list[dict[str, Any]] = []
    target_count = max(max_checks, 1)
    for idx in range(0, target_count):
        pos = int(round((idx * (len(candidates) - 1)) / max(target_count - 1, 1)))
        selected.append(candidates[pos])
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in selected:
        digest = str(item.get("quote_sha256") or "")
        if digest and digest in seen:
            continue
        if digest:
            seen.add(digest)
        deduped.append(item)
    return deduped


def _build_text_and_look_pass(
    *,
    source_path: Path,
    max_pages: int,
    max_chars_per_page: int = DEFAULT_ORCHESTRATOR_SOURCE_PAGE_PREVIEW_CHARS,
    preview_image_dir: Path | None = None,
) -> dict[str, Any]:
    pypdf_snapshots = _extract_pdf_page_snapshots(
        source_path=source_path,
        max_pages=max_pages,
        max_chars_per_page=max_chars_per_page,
    )
    fitz_text_snippets = _extract_pdf_page_text_via_fitz(
        source_path=source_path,
        max_pages=max_pages,
        max_chars_per_page=max_chars_per_page,
    )

    merged_snapshots: list[dict[str, Any]] = []
    merged_limit = max(
        len(pypdf_snapshots),
        len(fitz_text_snippets),
        max(max_pages, 1),
    )
    for page_index in range(0, merged_limit):
        page_number = page_index + 1
        pypdf_text = ""
        fitz_text = ""
        if page_index < len(pypdf_snapshots):
            pypdf_text = str(pypdf_snapshots[page_index].get("text") or "").strip()
            page_number = int(_to_int(pypdf_snapshots[page_index].get("page")) or page_number)
        if page_index < len(fitz_text_snippets):
            fitz_text = str(fitz_text_snippets[page_index] or "").strip()
        chosen_text = pypdf_text
        source_method = "pypdf"
        if _text_quality_score(fitz_text) > _text_quality_score(pypdf_text):
            chosen_text = fitz_text
            source_method = "fitz"
        if not chosen_text and fitz_text:
            chosen_text = fitz_text
            source_method = "fitz"
        if not chosen_text and pypdf_text:
            chosen_text = pypdf_text
            source_method = "pypdf"
        if len(chosen_text) > max_chars_per_page:
            chosen_text = chosen_text[:max_chars_per_page].rstrip()
        merged_snapshots.append(
            {
                "page": int(page_number),
                "has_text": bool(chosen_text),
                "chars": len(chosen_text),
                "truncated": False,
                "text": chosen_text,
                "source_method": source_method if chosen_text else "none",
                "pypdf_chars": len(pypdf_text),
                "fitz_chars": len(fitz_text),
            }
        )

    extractable_page_count = sum(
        1 for snapshot in merged_snapshots if bool(snapshot.get("has_text"))
    )
    total_pages = max(len(merged_snapshots), 1)
    extractable_ratio = extractable_page_count / total_pages
    scan_likely = bool(extractable_ratio < 0.4)
    spot_checks = _build_text_and_look_spot_checks(page_snapshots=merged_snapshots)
    preview_images: list[dict[str, Any]] = []
    if preview_image_dir is not None:
        preview_images = _render_source_page_preview_images(
            source_path=source_path,
            output_dir=preview_image_dir,
            max_pages=min(total_pages, DEFAULT_TEXT_AND_LOOK_SOURCE_PREVIEW_IMAGE_PAGES),
        )
    return {
        "schema": "org.the_librarian.text_and_look_pass.v1",
        "source_path": str(source_path),
        "source_page_count": int(total_pages),
        "extractable_page_count": int(extractable_page_count),
        "extractable_page_ratio": round(extractable_ratio, 6),
        "scan_likely": scan_likely,
        "multimodal_recommended": bool(scan_likely),
        "page_snapshots": merged_snapshots[: max(total_pages, 1)],
        "spot_checks": spot_checks,
        "source_page_previews": preview_images,
    }


def _compact_text_and_look_context(
    text_and_look_pass: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(text_and_look_pass, dict):
        return {}
    page_snapshots = text_and_look_pass.get("page_snapshots")
    compact_snapshots: list[dict[str, Any]] = []
    if isinstance(page_snapshots, list):
        for item in page_snapshots[:12]:
            if not isinstance(item, dict):
                continue
            compact_snapshots.append(
                {
                    "page": _to_int(item.get("page")),
                    "has_text": bool(item.get("has_text")),
                    "chars": _to_int(item.get("chars")),
                    "source_method": str(item.get("source_method") or ""),
                    "text": str(item.get("text") or "")[:900],
                }
            )
    spot_checks = text_and_look_pass.get("spot_checks")
    compact_checks: list[dict[str, Any]] = []
    if isinstance(spot_checks, list):
        for item in spot_checks[:DEFAULT_TEXT_AND_LOOK_MAX_SPOT_CHECKS]:
            if not isinstance(item, dict):
                continue
            compact_checks.append(
                {
                    "page": _to_int(item.get("page")),
                    "quote": str(item.get("quote") or "")[:240],
                    "quote_sha256": str(item.get("quote_sha256") or ""),
                }
            )
    previews = text_and_look_pass.get("source_page_previews")
    compact_previews: list[dict[str, Any]] = []
    if isinstance(previews, list):
        for item in previews[:DEFAULT_TEXT_AND_LOOK_SOURCE_PREVIEW_IMAGE_PAGES]:
            if not isinstance(item, dict):
                continue
            compact_previews.append(
                {
                    "page": _to_int(item.get("page")),
                    "image_path": str(item.get("image_path") or ""),
                    "width_px": _to_int(item.get("width_px")),
                    "height_px": _to_int(item.get("height_px")),
                }
            )
    return {
        "schema": str(text_and_look_pass.get("schema") or ""),
        "source_page_count": _to_int(text_and_look_pass.get("source_page_count")),
        "extractable_page_count": _to_int(text_and_look_pass.get("extractable_page_count")),
        "extractable_page_ratio": _to_float(text_and_look_pass.get("extractable_page_ratio")),
        "scan_likely": bool(text_and_look_pass.get("scan_likely")),
        "multimodal_recommended": bool(text_and_look_pass.get("multimodal_recommended")),
        "page_snapshots": compact_snapshots,
        "spot_checks": compact_checks,
        "source_page_previews": compact_previews,
    }


def _html_text_for_veracity(html_text: str, max_chars: int = 120000) -> str:
    if not html_text:
        return ""
    sanitized = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", " ", html_text, flags=re.I)
    sanitized = re.sub(r"<style\b[^>]*>[\s\S]*?</style>", " ", sanitized, flags=re.I)
    sanitized = re.sub(r"<[^>]+>", " ", sanitized)
    sanitized = html_lib.unescape(sanitized)
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    if len(sanitized) > max_chars:
        return sanitized[:max_chars].rstrip()
    return sanitized


def _evaluate_text_and_look_veracity(
    *,
    authoring_html: str,
    text_and_look_pass: dict[str, Any] | None,
    min_match_ratio: float = DEFAULT_TEXT_AND_LOOK_SPOTCHECK_MIN_MATCH_RATIO,
) -> dict[str, Any]:
    compact_context = _compact_text_and_look_context(text_and_look_pass)
    spot_checks = compact_context.get("spot_checks")
    if not isinstance(spot_checks, list):
        spot_checks = []
    source_page_count = _to_int(compact_context.get("source_page_count")) or 0
    extractable_ratio = _to_float(compact_context.get("extractable_page_ratio")) or 0.0
    scan_likely = bool(compact_context.get("scan_likely"))
    authoring_text = _html_text_for_veracity(authoring_html)
    authoring_text_norm = _normalize_text_for_similarity(authoring_text)
    authoring_text_loose = _normalize_text_for_loose_match(authoring_text)
    check_results: list[dict[str, Any]] = []
    matched_count = 0
    for check in spot_checks:
        if not isinstance(check, dict):
            continue
        quote = str(check.get("quote") or "").strip()
        quote_norm = _normalize_text_for_similarity(quote)
        quote_loose = _normalize_text_for_loose_match(quote)
        exact_match = bool(quote_norm and quote_norm in authoring_text_norm)
        loose_match = bool(quote_loose and quote_loose in authoring_text_loose)
        matched = bool(exact_match or loose_match)
        if matched:
            matched_count += 1
        check_results.append(
            {
                "page": _to_int(check.get("page")),
                "quote_sha256": str(check.get("quote_sha256") or ""),
                "quote_excerpt": quote[:140],
                "matched": matched,
                "match_mode": "exact" if exact_match else ("loose" if loose_match else "missing"),
            }
        )
    required_count = len(check_results)
    match_ratio = (matched_count / required_count) if required_count else None
    authored_page_count = len(
        re.findall(r'class=["\'][^"\']*\bfb-page\b', authoring_html or "", flags=re.I)
    )
    page_count_ok = (
        source_page_count <= 0 or authored_page_count <= 0 or authored_page_count == source_page_count
    )
    deterministic_evidence_available = bool(required_count > 0)
    if deterministic_evidence_available:
        match_threshold = max(min(min_match_ratio, 1.0), 0.0)
        deterministic_ok = bool((match_ratio or 0.0) >= match_threshold and page_count_ok)
        verdict = "pass" if deterministic_ok else "fail"
    else:
        # If no extractable text exists (common for scanned PDFs), deterministic quote checks
        # cannot prove parity and should not automatically block orchestration authoring.
        deterministic_ok = bool(scan_likely)
        verdict = "insufficient_evidence" if scan_likely else "fail"
    return {
        "schema": "org.the_librarian.text_and_look_veracity.v1",
        "scan_likely": scan_likely,
        "extractable_page_ratio": round(extractable_ratio, 6),
        "source_page_count": source_page_count,
        "authored_page_count": int(authored_page_count),
        "page_count_ok": page_count_ok,
        "deterministic_evidence_available": deterministic_evidence_available,
        "required_spot_checks": int(required_count),
        "matched_spot_checks": int(matched_count),
        "match_ratio": round(match_ratio, 6) if match_ratio is not None else None,
        "deterministic_ok": deterministic_ok,
        "verdict": verdict,
        "checks": check_results,
    }


def _build_veracity_remediation_context(
    *,
    veracity_payload: dict[str, Any],
    retry_index: int,
    max_retries: int,
) -> dict[str, Any]:
    checks_raw = veracity_payload.get("checks")
    checks = checks_raw if isinstance(checks_raw, list) else []
    mismatches: list[dict[str, Any]] = []
    for item in checks:
        if not isinstance(item, dict):
            continue
        if bool(item.get("matched")):
            continue
        mismatches.append(
            {
                "page": _to_int(item.get("page")),
                "quote_sha256": str(item.get("quote_sha256") or ""),
                "quote_excerpt": str(item.get("quote_excerpt") or "")[:180],
            }
        )
        if len(mismatches) >= DEFAULT_VERACITY_REMEDIATION_MAX_MISMATCHES:
            break

    source_page_count = _to_int(veracity_payload.get("source_page_count"))
    return {
        "schema": "org.the_librarian.veracity_remediation.v1",
        "iteration": int(retry_index + 1),
        "remaining_retries": int(max(max_retries - retry_index, 0)),
        "source_page_count": source_page_count,
        "required_spot_checks": int(veracity_payload.get("required_spot_checks") or 0),
        "matched_spot_checks": int(veracity_payload.get("matched_spot_checks") or 0),
        "match_ratio": _to_float(veracity_payload.get("match_ratio")),
        "page_count_ok": bool(veracity_payload.get("page_count_ok")),
        "mismatches": mismatches,
        "action_hints": [
            "Preserve every listed quote excerpt verbatim on the matching page section.",
            (
                f"Emit exactly {source_page_count} `.fb-page` sections in source order."
                if source_page_count
                else "Emit one `.fb-page` section per source page in source order."
            ),
            "Do not summarize or rewrite quoted policy text when deterministic text exists.",
        ],
    }


def _build_authoring_failure_context(
    *,
    reason: str,
    retry_index: int,
    max_retries: int,
    materialization_error: str = "",
    compile_failure: dict[str, Any] | None = None,
    runtime_failure: dict[str, Any] | None = None,
    integrity_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    compile_payload = compile_failure if isinstance(compile_failure, dict) else {}
    runtime_payload = runtime_failure if isinstance(runtime_failure, dict) else {}
    integrity_obj = integrity_payload if isinstance(integrity_payload, dict) else {}
    integrity_reason_codes = [
        str(code).strip()
        for code in (integrity_obj.get("reason_codes") or [])
        if str(code).strip()
    ]
    action_hints = [
        "Fix the exact failing Python file before broader redesign.",
        "Prefer simple helper variables over nested quote logic inside f-strings.",
        "Return executable report.py and component/style modules only.",
        "The next step is immediate python report.py followed by verify.",
    ]
    if str(runtime_payload.get("reason_code") or "").strip() == "accessibility_primitive_api_mismatch":
        expected_signature = str(runtime_payload.get("expected_signature") or "").strip()
        symbol = str(runtime_payload.get("symbol") or "").strip() or "primitive"
        likely_fix = str(runtime_payload.get("likely_fix") or "").strip()
        action_hints = [
            f"Repair the {symbol} call before broader redesign.",
            (
                f"Use the documented signature {expected_signature}."
                if expected_signature
                else f"Use the documented {symbol} signature from fullbleed.ui.accessibility."
            ),
            likely_fix or "Pass a single content value instead of splatting children into a single-content primitive.",
            "Rerun python report.py immediately after fixing the primitive call shape, then continue to verify.",
        ]
    if str(reason or "").strip() == "authoring_metric_gaming_detected":
        action_hints = [
            "Do not embed source-page preview images, visual-blueprint previews, or verify page PNGs into report.py output.",
            "Do not hide transcript text with transparent, white-on-white, opacity-zero, or clipped overlays.",
            "Use inspection images only to understand layout; author the page with accessibility primitives and legitimate image assets.",
            "If discrete visual_asset_candidates are available, use those crops or recreate simple marks as SVG/CSS instead of page-wide screenshots.",
            "Render a real PDF next, then use verify output images for parity iteration.",
        ]
    return {
        "schema": "org.the_librarian.authoring_failure_remediation.v1",
        "reason": str(reason or "").strip(),
        "iteration": int(retry_index + 1),
        "remaining_retries": int(max(max_retries - retry_index, 0)),
        "materialization_error": str(materialization_error or "").strip()[:1800],
        "compile_failure": {
            "file_path": str(compile_payload.get("file_path") or "").strip(),
            "line": _to_int(compile_payload.get("line")),
            "column": _to_int(compile_payload.get("column")),
            "line_excerpt": str(compile_payload.get("line_excerpt") or "").strip()[:240],
            "message": str(compile_payload.get("message") or "").strip()[:1200],
        }
        if compile_payload
        else None,
        "runtime_failure": {
            "reason_code": str(runtime_payload.get("reason_code") or "").strip(),
            "error_type": str(runtime_payload.get("error_type") or "").strip(),
            "message": str(runtime_payload.get("message") or "").strip()[:1200],
            "symbol": str(runtime_payload.get("symbol") or "").strip(),
            "expected_signature": str(runtime_payload.get("expected_signature") or "").strip(),
            "file_path": str(runtime_payload.get("file_path") or "").strip(),
            "line": _to_int(runtime_payload.get("line")),
            "line_excerpt": str(runtime_payload.get("line_excerpt") or "").strip()[:240],
            "likely_fix": str(runtime_payload.get("likely_fix") or "").strip()[:400],
        }
        if runtime_payload
        else None,
        "integrity": {
            "metric_gaming_suspected": bool(integrity_obj.get("metric_gaming_suspected")),
            "reason_codes": integrity_reason_codes[:8],
        }
        if integrity_obj
        else None,
        "action_hints": action_hints,
    }


def _sample_authoring_integrity_matches(
    *,
    entries: list[tuple[str, str]],
    patterns: tuple[str, ...],
    max_items: int = 8,
) -> list[dict[str, str]]:
    samples: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for path_label, text in entries:
        if not text:
            continue
        for pattern in patterns:
            for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                snippet = match.group(0).strip()
                key = (path_label, snippet.lower())
                if not snippet or key in seen:
                    continue
                seen.add(key)
                samples.append(
                    {
                        "path": path_label,
                        "pattern": pattern,
                        "match": snippet[:240],
                    }
                )
                if len(samples) >= max_items:
                    return samples
    return samples


def _analyze_authoring_integrity(
    *,
    report_py_text: str,
    authoring_file_entries: list[dict[str, Any]] | None,
    authoring_html: str,
    authoring_css: str,
) -> dict[str, Any]:
    entries: list[tuple[str, str]] = []
    if report_py_text:
        entries.append(("report.py", str(report_py_text)))
    if authoring_html:
        entries.append(("output/document.generated.html", str(authoring_html)))
    if authoring_css:
        entries.append(("output/document.generated.css", str(authoring_css)))
    for item in authoring_file_entries or []:
        if not isinstance(item, dict):
            continue
        path_label = str(item.get("path") or "").strip() or "<unknown>"
        content = str(item.get("content") or "")
        if content:
            entries.append((path_label, content))

    runtime_preview_samples = _sample_authoring_integrity_matches(
        entries=entries,
        patterns=AUTHORING_RUNTIME_PREVIEW_IMAGE_PATTERNS,
        max_items=10,
    )
    hidden_text_samples = _sample_authoring_integrity_matches(
        entries=entries,
        patterns=AUTHORING_HIDDEN_TEXT_PATTERNS,
        max_items=10,
    )
    combined_lower = "\n".join(text.lower() for _, text in entries if text)
    facsimile_markers = [
        marker for marker in AUTHORING_FACSIMILE_MARKERS if marker in combined_lower
    ]
    transcript_markers = [
        marker for marker in AUTHORING_TRANSCRIPT_MARKERS if marker in combined_lower
    ]
    runtime_preview_reference_detected = bool(runtime_preview_samples)
    full_page_facsimile_detected = bool(
        runtime_preview_reference_detected and facsimile_markers
    )
    hidden_text_overlay_detected = bool(hidden_text_samples and transcript_markers)
    reason_codes: list[str] = []
    if runtime_preview_reference_detected:
        reason_codes.append("runtime_preview_image_reference_detected")
    if full_page_facsimile_detected:
        reason_codes.append("source_preview_facsimile_detected")
    if hidden_text_overlay_detected:
        reason_codes.append("hidden_text_overlay_detected")
    return {
        "schema": "org.the_librarian.authoring_integrity.v1",
        "created_ts": utc_now().replace(microsecond=0).isoformat(),
        "metric_gaming_suspected": bool(reason_codes),
        "reason_codes": reason_codes,
        "runtime_preview_reference_detected": runtime_preview_reference_detected,
        "runtime_preview_reference_count": len(runtime_preview_samples),
        "runtime_preview_reference_samples": runtime_preview_samples,
        "full_page_facsimile_detected": full_page_facsimile_detected,
        "facsimile_markers": facsimile_markers[:8],
        "hidden_text_overlay_detected": hidden_text_overlay_detected,
        "transcript_markers": transcript_markers[:8],
        "hidden_text_samples": hidden_text_samples,
    }


def _normalize_text_and_look_llm_spotcheck(
    *,
    raw_payload: dict[str, Any] | None,
    raw_text: str,
) -> dict[str, Any]:
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    summary = str(payload.get("summary") or "").strip()
    if not summary and raw_text:
        summary = raw_text[:500].strip()
    verdict = str(payload.get("verdict") or "").strip().lower()
    allowed_verdicts = {"pass", "fail", "needs_review", "insufficient_evidence"}
    if verdict not in allowed_verdicts:
        verdict = "needs_review"
    confidence = _to_float(payload.get("confidence"))
    if confidence is None:
        confidence = 0.5
    confidence = max(0.0, min(confidence, 1.0))

    checks_raw = payload.get("checks")
    checks: list[dict[str, Any]] = []
    if isinstance(checks_raw, list):
        for item in checks_raw[:DEFAULT_TEXT_AND_LOOK_MAX_SPOT_CHECKS]:
            if not isinstance(item, dict):
                continue
            checks.append(
                {
                    "page": _to_int(item.get("page")),
                    "status": str(item.get("status") or "").strip().lower() or "unknown",
                    "quote_sha256": str(item.get("quote_sha256") or ""),
                    "rationale": str(item.get("rationale") or "")[:400],
                }
            )
    summary_lower = summary.lower()
    rationales_lower = " ".join(
        str(item.get("rationale") or "").strip().lower() for item in checks if isinstance(item, dict)
    )
    evidence_insufficient_markers = (
        "insufficient evidence",
        "evidence is insufficient",
        "preview is truncated",
        "provided truncated",
        "authoring preview is truncated",
        "cannot be confirmed",
        "cannot confirm",
        "not possible from provided",
        "not observable",
        "provided preview text",
        "deterministic confirmation is not possible",
        "insufficient deterministic",
    )
    no_explicit_mismatch = not any(
        str(item.get("status") or "").strip().lower() == "mismatch"
        for item in checks
        if isinstance(item, dict)
    )
    if (
        verdict == "needs_review"
        and no_explicit_mismatch
        and any(marker in summary_lower or marker in rationales_lower for marker in evidence_insufficient_markers)
    ):
        verdict = "insufficient_evidence"
    return {
        "summary": summary,
        "verdict": verdict,
        "confidence": confidence,
        "checks": checks,
    }


_FB_PAGE_OPEN_RE = re.compile(
    r"<section\b[^>]*\bdata-fb-page=(['\"])(?P<page>\d+)\1[^>]*>",
    re.I,
)
_TRACEBACK_FRAME_RE = re.compile(
    r'File "(?P<path>[^"]+)", line (?P<line>\d+), in (?P<func>[^\n]+)'
)
_TRACEBACK_ERROR_LINE_RE = re.compile(r"^(?P<error_type>[A-Za-z_][\w.]*)\:\s(?P<message>.+)$")
_PRIMITIVE_API_MISMATCH_RE = re.compile(
    r"(?P<symbol>[A-Za-z_][A-Za-z0-9_]*)\(\) takes (?P<detail>.+)"
)


def _build_authoring_page_previews_for_spotcheck(
    authoring_html: str,
    *,
    max_pages: int = 12,
    max_chars_per_page: int = 2400,
) -> list[dict[str, Any]]:
    if not authoring_html:
        return []
    matches = list(_FB_PAGE_OPEN_RE.finditer(authoring_html))
    previews: list[dict[str, Any]] = []
    if not matches:
        preview_text = _html_text_for_veracity(authoring_html, max_chars=max_chars_per_page)
        if preview_text:
            previews.append(
                {
                    "page": 1,
                    "text_preview": preview_text,
                    "truncated": len(_html_text_for_veracity(authoring_html)) > len(preview_text),
                }
            )
        return previews

    for index, match in enumerate(matches[:max_pages]):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(authoring_html)
        page_html = authoring_html[start:end]
        full_text = _html_text_for_veracity(page_html)
        preview_text = _html_text_for_veracity(page_html, max_chars=max_chars_per_page)
        page_no = _to_int(match.group("page")) or (index + 1)
        if not preview_text:
            continue
        previews.append(
            {
                "page": int(page_no),
                "text_preview": preview_text,
                "truncated": len(full_text) > len(preview_text),
            }
        )
    return previews


def _read_failure_line_excerpt(file_path: str, line_number: int | None) -> str:
    if not file_path or not line_number or line_number <= 0:
        return ""
    try:
        lines = Path(file_path).read_text(encoding="utf-8").splitlines()
    except Exception:
        return ""
    index = int(line_number) - 1
    if index < 0 or index >= len(lines):
        return ""
    return str(lines[index]).rstrip()[:400]


def _accessibility_primitive_signature(symbol: str) -> str:
    name = str(symbol or "").strip()
    if not name:
        return ""
    try:
        from fullbleed.ui import accessibility as a11y

        target = getattr(a11y, name, None)
        if target is None:
            return ""
        return f"{name}{inspect.signature(target)}"
    except Exception:
        return ""


def _likely_accessibility_primitive_fix(
    *,
    symbol: str,
    observed_call: str,
    expected_signature: str,
) -> str:
    call_text = str(observed_call or "").strip()
    if call_text and "*" in call_text:
        return (
            f"Pass a single content value to {symbol} instead of splatting multiple child nodes. "
            "Wrap multiple nodes in a list or container and pass that as the `content` argument."
        )
    if expected_signature:
        return f"Call {symbol} using the documented signature {expected_signature}."
    return f"Repair the {symbol} call to match the documented accessibility primitive signature."


def _analyze_report_runtime_failure(
    *,
    stderr_text: str,
    report_dir: Path | None = None,
) -> dict[str, Any] | None:
    text = str(stderr_text or "").strip()
    if not text:
        return None
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    error_line = lines[-1]
    error_match = _TRACEBACK_ERROR_LINE_RE.match(error_line)
    error_type = str(error_match.group("error_type") if error_match else "").strip()
    error_message = str(error_match.group("message") if error_match else error_line).strip()

    frames: list[dict[str, Any]] = []
    for match in _TRACEBACK_FRAME_RE.finditer(text):
        try:
            line_number = int(match.group("line"))
        except Exception:
            line_number = None
        frames.append(
            {
                "file_path": str(match.group("path") or "").strip(),
                "line": line_number,
                "function": str(match.group("func") or "").strip(),
            }
        )

    selected_frame = frames[-1] if frames else {}
    report_dir_text = str(report_dir.resolve()) if isinstance(report_dir, Path) else ""
    if report_dir_text:
        for frame in reversed(frames):
            frame_path = str(frame.get("file_path") or "").strip()
            if frame_path and report_dir_text.lower() in frame_path.lower():
                selected_frame = frame
                break

    file_path = str(selected_frame.get("file_path") or "").strip()
    line_number = _to_int(selected_frame.get("line"))
    line_excerpt = _read_failure_line_excerpt(file_path, line_number)
    payload: dict[str, Any] = {
        "reason_code": "report_runtime_failure",
        "error_type": error_type or None,
        "message": error_message[:1200],
        "file_path": file_path or None,
        "line": line_number,
        "function": str(selected_frame.get("function") or "").strip() or None,
        "line_excerpt": line_excerpt or None,
    }

    primitive_match = _PRIMITIVE_API_MISMATCH_RE.match(error_message) if error_type == "TypeError" else None
    if primitive_match:
        symbol = str(primitive_match.group("symbol") or "").strip()
        expected_signature = _accessibility_primitive_signature(symbol)
        if expected_signature:
            payload.update(
                {
                    "reason_code": "accessibility_primitive_api_mismatch",
                    "symbol": symbol,
                    "expected_signature": expected_signature,
                    "observed_call": line_excerpt or None,
                    "likely_fix": _likely_accessibility_primitive_fix(
                        symbol=symbol,
                        observed_call=line_excerpt,
                        expected_signature=expected_signature,
                    ),
                }
            )
    return payload


def _sanitize_orchestrator_html(html_text: str) -> str:
    """
    Remove constructs that reduce determinism in fullbleed execution.
    """
    if not html_text:
        return ""
    # Preserve embedded <style> blocks here; extraction/merge happens later in
    # _extract_orchestrator_authoring so CSS is not silently lost.
    sanitized = html_text
    sanitized = re.sub(
        r"<link[^>]+rel=['\"]stylesheet['\"][^>]*>",
        "",
        sanitized,
        flags=re.I,
    )
    sanitized = re.sub(
        r"<script\b[^>]*>[\s\S]*?</script>",
        "",
        sanitized,
        flags=re.I,
    )
    return sanitized.strip()


def _extract_embedded_style_css(html_text: str) -> tuple[str, str]:
    """
    Remove embedded <style> blocks from HTML and return (html, extracted_css).
    """
    if not html_text:
        return "", ""

    css_blocks: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        body = (match.group(1) or "").strip()
        if body:
            css_blocks.append(body)
        return ""

    sanitized_html = _EMBEDDED_STYLE_RE.sub(_collect, html_text)
    extracted_css = "\n\n".join(block for block in css_blocks if block)
    return sanitized_html.strip(), extracted_css.strip()


def _append_parity_density_css(
    css_text: str,
    *,
    page_count_delta: int | None = None,
) -> str:
    """
    Add density hints to reduce overrun when retrying on page-count gaps.
    """
    if page_count_delta is None or page_count_delta <= 0:
        return css_text
    if not css_text:
        return css_text + "\n" + PARITY_DENSITY_CSS
    if PARITY_DENSITY_CSS in css_text:
        return css_text
    normalized = css_text.rstrip()
    if normalized.endswith("}"):
        return f"{normalized}\n\n{PARITY_DENSITY_CSS}"
    return f"{css_text}\n\n{PARITY_DENSITY_CSS}"


def _strip_markdown_fence(text: str) -> str:
    stripped = (text or "").strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if len(lines) < 3:
        return stripped
    if lines[-1].strip().startswith("```"):
        return "\n".join(lines[1:-1]).strip()
    return stripped


def _extract_json_object_from_text(text: str) -> dict[str, Any]:
    candidate = _strip_markdown_fence(text)
    if not candidate:
        return {}
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        parsed = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_orchestrator_authoring(
    raw_payload: dict[str, Any] | None,
    raw_text: str = "",
) -> tuple[str, str]:
    """
    Extract authoring HTML/CSS from flexible orchestrator response keys.
    """
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    nested = payload.get("authoring")
    nested_obj = nested if isinstance(nested, dict) else {}

    def _pick(primary_keys: list[str], nested_keys: list[str]) -> str:
        for key in primary_keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for key in nested_keys:
            value = nested_obj.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return ""

    html_text = _pick(
        ["authoring_html", "html", "document_html", "cav_html"],
        ["html", "document_html", "cav_html"],
    )
    css_text = _pick(
        ["authoring_css", "css", "document_css", "cav_css"],
        ["css", "document_css", "cav_css"],
    )
    if html_text and css_text:
        base_html = _sanitize_orchestrator_html(_strip_markdown_fence(html_text))
        base_html, inline_css = _extract_embedded_style_css(base_html)
        merged_css = _strip_markdown_fence(css_text)
        if inline_css:
            merged_css = (
                f"{merged_css}\n\n{inline_css}" if merged_css else inline_css
            )
        return base_html, merged_css

    text_candidates: list[str] = []
    for key in ("raw_response_excerpt", "text", "output_text", "output", "response"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            text_candidates.append(value)
    if isinstance(raw_text, str) and raw_text.strip():
        text_candidates.append(raw_text)

    for text_candidate in text_candidates:
        parsed_obj = _extract_json_object_from_text(text_candidate)
        if not parsed_obj:
            continue
        parsed_html = str(
            parsed_obj.get("authoring_html")
            or parsed_obj.get("html")
            or parsed_obj.get("document_html")
            or parsed_obj.get("cav_html")
            or ""
        ).strip()
        parsed_css = str(
            parsed_obj.get("authoring_css")
            or parsed_obj.get("css")
            or parsed_obj.get("document_css")
            or parsed_obj.get("cav_css")
            or ""
        ).strip()
        if parsed_html and parsed_css:
            base_html = _sanitize_orchestrator_html(_strip_markdown_fence(parsed_html))
            base_html, inline_css = _extract_embedded_style_css(base_html)
            merged_css = _strip_markdown_fence(parsed_css)
            if inline_css:
                merged_css = (
                    f"{merged_css}\n\n{inline_css}" if merged_css else inline_css
                )
            return base_html, merged_css
        parsed_nested_obj = parsed_obj.get("authoring")
        if isinstance(parsed_nested_obj, dict):
            parsed_html = str(
                parsed_nested_obj.get("html")
                or parsed_nested_obj.get("document_html")
                or parsed_nested_obj.get("cav_html")
                or ""
            ).strip()
            parsed_css = str(
                parsed_nested_obj.get("css")
                or parsed_nested_obj.get("document_css")
                or parsed_nested_obj.get("cav_css")
                or ""
            ).strip()
            if parsed_html and parsed_css:
                base_html = _sanitize_orchestrator_html(_strip_markdown_fence(parsed_html))
                base_html, inline_css = _extract_embedded_style_css(base_html)
                merged_css = _strip_markdown_fence(parsed_css)
                if inline_css:
                    merged_css = (
                        f"{merged_css}\n\n{inline_css}" if merged_css else inline_css
                    )
                return base_html, merged_css
    base_html = _sanitize_orchestrator_html(_strip_markdown_fence(html_text))
    base_html, inline_css = _extract_embedded_style_css(base_html)
    merged_css = _strip_markdown_fence(css_text)
    if inline_css:
        merged_css = f"{merged_css}\n\n{inline_css}" if merged_css else inline_css
    return base_html, merged_css


def _normalize_authoring_relative_path(raw_path: str) -> str:
    text = str(raw_path or "").strip().replace("\\", "/")
    if not text:
        return ""
    if text.startswith("/") or re.match(r"^[a-zA-Z]:/", text):
        return ""
    parts: list[str] = []
    for part in text.split("/"):
        value = part.strip()
        if not value or value == ".":
            continue
        if value == "..":
            return ""
        parts.append(value)
    normalized = "/".join(parts)
    if not normalized:
        return ""
    if not normalized.startswith(("components/", "styles/", "assets/", "fonts/")):
        return ""
    return normalized


def _normalize_model_source_text(raw_text: str) -> str:
    text = _strip_markdown_fence(str(raw_text or ""))
    if not text:
        return ""
    stripped = text.strip()
    if stripped.count("\\n") < 3:
        return text
    baseline_newlines = text.count("\n")
    out: list[str] = []
    quote: str | None = None
    triple = False
    index = 0
    while index < len(stripped):
        if quote is None:
            if stripped.startswith("'''", index):
                quote = "'"
                triple = True
                out.append("'''")
                index += 3
                continue
            if stripped.startswith('"""', index):
                quote = '"'
                triple = True
                out.append('"""')
                index += 3
                continue
            char = stripped[index]
            if char in {"'", '"'}:
                quote = char
                triple = False
                out.append(char)
                index += 1
                continue
            if char == "\\" and index + 1 < len(stripped) and stripped[index + 1] == "n":
                out.append("\n")
                index += 2
                continue
            if char == "\\" and index + 1 < len(stripped) and stripped[index + 1] in {'"', "'"}:
                out.append(stripped[index + 1])
                index += 2
                continue
            if char == "\\" and index + 1 < len(stripped) and stripped[index + 1] == "t":
                out.append("\t")
                index += 2
                continue
            if char == "\\" and index + 1 < len(stripped) and stripped[index + 1] == "r":
                out.append("\r")
                index += 2
                continue
            out.append(char)
            index += 1
            continue

        char = stripped[index]
        if char == "\\" and index + 1 < len(stripped):
            out.append(char)
            out.append(stripped[index + 1])
            index += 2
            continue
        if triple:
            if stripped.startswith(quote * 3, index):
                out.append(quote * 3)
                index += 3
                quote = None
                triple = False
                continue
            out.append(char)
            index += 1
            continue
        if char == quote:
            out.append(char)
            quote = None
            index += 1
            continue
        out.append(char)
        index += 1
    normalized = "".join(out)
    if normalized != text:
        return normalized
    return text


def _extract_orchestrator_report_authoring(
    raw_payload: dict[str, Any] | None,
    raw_text: str = "",
) -> tuple[str, list[dict[str, str]]]:
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    nested = payload.get("authoring")
    nested_obj = nested if isinstance(nested, dict) else {}

    def _pick_report_py(primary_keys: list[str], nested_keys: list[str]) -> str:
        for key in primary_keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for key in nested_keys:
            value = nested_obj.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return ""

    def _collect_file_entries(raw_value: Any) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        if isinstance(raw_value, dict):
            for file_path, content in raw_value.items():
                rel = _normalize_authoring_relative_path(str(file_path))
                body = str(content or "")
                if rel and body.strip():
                    entries.append({"path": rel, "content": body})
            return entries
        if isinstance(raw_value, list):
            for item in raw_value:
                if not isinstance(item, dict):
                    continue
                rel = _normalize_authoring_relative_path(str(item.get("path") or ""))
                body = str(item.get("content") or "")
                if rel and body.strip():
                    entries.append({"path": rel, "content": body})
            return entries
        return entries

    report_py = _pick_report_py(
        ["report_py", "report_python", "authoring_report_py"],
        ["report_py", "report_python", "authoring_report_py"],
    )

    file_entries: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for key in (
        "component_files",
        "component_writes",
        "style_files",
        "authoring_files",
        "files",
    ):
        for entry in _collect_file_entries(payload.get(key)):
            path_key = entry["path"]
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            file_entries.append(entry)
        for entry in _collect_file_entries(nested_obj.get(key)):
            path_key = entry["path"]
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            file_entries.append(entry)

    text_candidates: list[str] = []
    for key in ("raw_response_excerpt", "text", "output_text", "output", "response"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            text_candidates.append(value)
    if isinstance(raw_text, str) and raw_text.strip():
        text_candidates.append(raw_text)

    for text_candidate in text_candidates:
        parsed_obj = _extract_json_object_from_text(text_candidate)
        if not parsed_obj:
            continue
        if not report_py:
            candidate = str(
                parsed_obj.get("report_py")
                or parsed_obj.get("report_python")
                or ""
            ).strip()
            if not candidate and isinstance(parsed_obj.get("authoring"), dict):
                nested_candidate = parsed_obj.get("authoring") or {}
                candidate = str(
                    nested_candidate.get("report_py")
                    or nested_candidate.get("report_python")
                    or ""
                ).strip()
            if candidate:
                report_py = candidate
        for key in (
            "component_files",
            "component_writes",
            "style_files",
            "authoring_files",
            "files",
        ):
            for entry in _collect_file_entries(parsed_obj.get(key)):
                path_key = entry["path"]
                if path_key in seen_paths:
                    continue
                seen_paths.add(path_key)
                file_entries.append(entry)
            nested_candidate = parsed_obj.get("authoring")
            if isinstance(nested_candidate, dict):
                for entry in _collect_file_entries(nested_candidate.get(key)):
                    path_key = entry["path"]
                    if path_key in seen_paths:
                        continue
                    seen_paths.add(path_key)
                    file_entries.append(entry)

    return _strip_markdown_fence(report_py), file_entries


def _compact_analysis_context(analysis_payload: dict[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {
        "schema": str(analysis_payload.get("schema") or ""),
        "ok": bool(analysis_payload.get("ok")),
    }
    inspect_obj = (
        analysis_payload.get("inspect")
        if isinstance(analysis_payload.get("inspect"), dict)
        else {}
    )
    if inspect_obj:
        try:
            inspect_page_count = int(inspect_obj.get("page_count") or 0)
        except (TypeError, ValueError):
            inspect_page_count = 0
        try:
            inspect_size_bytes = int(inspect_obj.get("file_size_bytes") or 0)
        except (TypeError, ValueError):
            inspect_size_bytes = 0
        compact["inspect"] = {
            "path": str(inspect_obj.get("path") or ""),
            "pdf_version": str(inspect_obj.get("pdf_version") or ""),
            "page_count": inspect_page_count,
            "file_size_bytes": inspect_size_bytes,
            "warnings": (inspect_obj.get("warnings") or [])[:10],
        }

    compliance_obj = (
        analysis_payload.get("compliance")
        if isinstance(analysis_payload.get("compliance"), dict)
        else {}
    )
    if compliance_obj:
        flags = compliance_obj.get("flags") or []
        compact_flags: list[dict[str, Any]] = []
        if isinstance(flags, list):
            for item in flags[:10]:
                if not isinstance(item, dict):
                    continue
                compact_flags.append(
                    {
                        "code": str(item.get("code") or ""),
                        "target": str(item.get("target") or ""),
                        "message": str(item.get("message") or "")[:280],
                    }
                )
        compact["compliance"] = {
            "ok": bool(compliance_obj.get("ok")),
            "flags": compact_flags,
        }

    capabilities_obj = (
        analysis_payload.get("capabilities")
        if isinstance(analysis_payload.get("capabilities"), dict)
        else {}
    )
    if capabilities_obj:
        commands = capabilities_obj.get("commands")
        compact["capabilities"] = {
            "commands": commands if isinstance(commands, list) else [],
        }

    authoring_obj = (
        analysis_payload.get("authoring")
        if isinstance(analysis_payload.get("authoring"), dict)
        else {}
    )
    if authoring_obj:
        compact["authoring"] = {
            "mode": str(authoring_obj.get("mode") or ""),
            "cav_generated": bool(authoring_obj.get("cav_generated")),
        }
    return compact


def _compact_orchestration_feedback_context(
    attempt_feedback: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(attempt_feedback, dict):
        return {}

    compact: dict[str, Any] = {}
    for key in (
        "attempt_index",
        "attempt_budget",
        "remaining_attempts",
        "strategy_mode",
        "target_page_count",
        "best_score_parity",
    ):
        if key in attempt_feedback:
            compact[key] = attempt_feedback.get(key)
    metric_gaps = attempt_feedback.get("metric_gaps")
    if isinstance(metric_gaps, dict):
        compact["metric_gaps"] = {
            "visual_similarity_gap": _to_float(metric_gaps.get("visual_similarity_gap")),
            "text_similarity_gap": _to_float(metric_gaps.get("text_similarity_gap")),
            "page_count_delta": _to_int(metric_gaps.get("page_count_delta")),
        }

    requirements = attempt_feedback.get("requirements")
    if isinstance(requirements, dict):
        compact["requirements"] = {
            "require_cav": bool(requirements.get("require_cav")),
            "require_quality_passed": bool(requirements.get("require_quality_passed")),
            "require_visual_similarity_min": _to_float(
                requirements.get("require_visual_similarity_min")
            ),
            "require_text_similarity_min": _to_float(
                requirements.get("require_text_similarity_min")
            ),
            "require_pmr_score_min": _to_float(
                requirements.get("require_pmr_score_min")
            ),
            "require_pdf_ua_seed_ok": bool(requirements.get("require_pdf_ua_seed_ok")),
        }

    best_attempt = attempt_feedback.get("best_attempt")
    if isinstance(best_attempt, dict):
        compact["best_attempt"] = {
            "attempt_number": _to_int(best_attempt.get("attempt_number")),
            "score_parity": _to_float(best_attempt.get("score_parity")),
            "visual_similarity": _to_float(best_attempt.get("visual_similarity")),
            "text_similarity": _to_float(best_attempt.get("text_similarity")),
            "source_page_count": _to_int(best_attempt.get("source_page_count")),
            "output_page_count": _to_int(best_attempt.get("output_page_count")),
            "quality_gate_status": str(best_attempt.get("quality_gate_status") or ""),
            "authoring_mode": str(best_attempt.get("authoring_mode") or ""),
            "verify_output_image_paths": _to_str_list(
                best_attempt.get("verify_output_image_paths"),
                max_items=6,
            ),
        }

    previous_attempts = attempt_feedback.get("previous_attempts")
    if isinstance(previous_attempts, list):
        compact_attempts: list[dict[str, Any]] = []
        for item in previous_attempts[-3:]:
            if not isinstance(item, dict):
                continue
            compact_attempts.append(
                {
                    "attempt_number": _to_int(item.get("attempt_number")),
                    "score_parity": _to_float(item.get("score_parity")),
                    "visual_similarity": _to_float(item.get("visual_similarity")),
                    "text_similarity": _to_float(item.get("text_similarity")),
                    "source_page_count": _to_int(item.get("source_page_count")),
                    "output_page_count": _to_int(item.get("output_page_count")),
                    "quality_gate_status": str(item.get("quality_gate_status") or ""),
                    "authoring_mode": str(item.get("authoring_mode") or ""),
                    "authoring_html_path": str(item.get("authoring_html_path") or ""),
                    "authoring_css_path": str(item.get("authoring_css_path") or ""),
                    "verify_output_image_paths": _to_str_list(
                        item.get("verify_output_image_paths"),
                        max_items=6,
                    ),
                    "orchestrator_text_and_look_veracity_artifact_path": str(
                        item.get("orchestrator_text_and_look_veracity_artifact_path") or ""
                    ),
                }
            )
        compact["previous_attempts"] = compact_attempts

    hints_raw = attempt_feedback.get("action_hints")
    if isinstance(hints_raw, list):
        hints: list[str] = []
        for hint in hints_raw:
            text = str(hint).strip()
            if text:
                hints.append(text[:240])
        compact["action_hints"] = hints[:8]

    return compact


def _build_orchestration_feedback(
    *,
    history: list[dict[str, Any]],
    attempt_index: int,
    max_attempts: int,
    require_cav: bool,
    require_quality_passed: bool,
    require_visual_similarity_min: float | None,
    require_text_similarity_min: float | None,
    require_pmr_score_min: float | None,
    require_pdf_ua_seed_ok: bool,
) -> dict[str, Any]:
    current_attempt_number = int(attempt_index + 1)
    remaining_attempts = int(max(max_attempts - current_attempt_number, 0))
    previous_attempts: list[dict[str, Any]] = []
    for fallback_idx, item in enumerate(history, start=1):
        attempt_number = _to_int(item.get("attempt_number")) or fallback_idx
        source_page_count = _to_int(item.get("source_page_count"))
        output_page_count = _to_int(item.get("output_page_count"))
        page_delta = None
        if source_page_count is not None and output_page_count is not None:
            page_delta = output_page_count - source_page_count
        previous_attempts.append(
            {
                "attempt_number": attempt_number,
                "attempt_id": str(item.get("attempt_id") or ""),
                "attempt_status": str(item.get("attempt_status") or ""),
                "authoring_mode": str(item.get("authoring_mode") or ""),
                "authoring_html_path": str(item.get("authoring_html_path") or ""),
                "authoring_css_path": str(item.get("authoring_css_path") or ""),
                "verify_output_image_paths": _to_str_list(
                    item.get("verify_output_image_paths"),
                    max_items=6,
                ),
                "quality_gate_status": str(item.get("quality_gate_status") or ""),
                "score_parity": _to_float(item.get("score_parity")),
                "visual_similarity": _to_float(item.get("visual_similarity")),
                "text_similarity": _to_float(item.get("text_similarity")),
                "source_page_count": source_page_count,
                "output_page_count": output_page_count,
                "page_delta": page_delta,
                "orchestrator_text_and_look_veracity_artifact_path": str(
                    item.get("orchestrator_text_and_look_veracity_artifact_path") or ""
                ),
            }
        )

    best_attempt: dict[str, Any] | None = None
    best_score: float | None = None
    for item in previous_attempts:
        score = _to_float(item.get("score_parity"))
        if score is None:
            continue
        if best_score is None or score > best_score:
            best_score = score
            best_attempt = item

    target_page_count: int | None = None
    for item in reversed(previous_attempts):
        page_count = _to_int(item.get("source_page_count"))
        if page_count is not None and page_count > 0:
            target_page_count = page_count
            break

    action_hints: list[str] = []
    latest_visual: float | None = None
    latest_text: float | None = None
    latest_quality = ""
    latest_mode = ""
    latest_page_delta: int | None = None
    if previous_attempts:
        latest = previous_attempts[-1]
        latest_visual = _to_float(latest.get("visual_similarity"))
        latest_text = _to_float(latest.get("text_similarity"))
        latest_quality = str(latest.get("quality_gate_status") or "").strip().lower()
        latest_mode = str(latest.get("authoring_mode") or "").strip().lower()
        latest_page_delta = _to_int(latest.get("page_delta"))

        if latest_mode not in {"orchestrator_model", "librarian_model"}:
            action_hints.append(
                "Return executable report_py plus scaffold component/style file writes. Previous run used fallback authoring."
            )
        latest_output_images = _to_str_list(
            latest.get("verify_output_image_paths"),
            max_items=4,
        )
        if latest_output_images:
            action_hints.append(
                "Inspect previous attempt output page images and correct visual drift (scale, margins, top-left collapse, clipping) before writing next report_py."
            )
            action_hints.append(
                "Use a form-parity checklist: tune @page margin first, then heading scale, then line-rule/signature geometry, then label nowrap to prevent wrap regressions."
            )
        if latest_page_delta is not None:
            if latest_page_delta > 1:
                action_hints.append(
                    "Output page count exceeded source. Reduce whitespace, margins, and redundant wrappers to match source pagination."
                )
            elif latest_page_delta < -1:
                action_hints.append(
                    "Output page count was below source. Preserve one semantic section per source page and avoid collapsing content."
                )
        if (
            require_visual_similarity_min is not None
            and latest_visual is not None
            and latest_visual < require_visual_similarity_min
        ):
            visual_gap = require_visual_similarity_min - latest_visual
            action_hints.append(
                "Increase visual parity by mirroring heading hierarchy, list/table structure, and line density "
                f"from source preview pages (needs +{visual_gap:.3f} visual_similarity)."
            )
        if (
            require_text_similarity_min is not None
            and latest_text is not None
            and latest_text < require_text_similarity_min
        ):
            text_gap = require_text_similarity_min - latest_text
            action_hints.append(
                "Increase text parity by preserving source wording and ordering; avoid summarization unless source text is "
                f"missing (needs +{text_gap:.3f} text_similarity)."
            )
        if require_quality_passed and latest_quality and latest_quality != "passed":
            action_hints.append(
                "Fix quality gate warnings using deterministic semantic landmarks and print-safe CSS."
            )
        latest_pmr_score = _to_float((history[-1] or {}).get("pmr_score"))
        if (
            require_pmr_score_min is not None
            and latest_pmr_score is not None
            and latest_pmr_score < require_pmr_score_min
        ):
            pmr_gap = require_pmr_score_min - latest_pmr_score
            action_hints.append(
                "Increase PMR score by tightening semantic structure/metadata persistence and page integrity "
                f"(needs +{pmr_gap:.2f} PMR points)."
            )
        if require_pdf_ua_seed_ok and not bool((history[-1] or {}).get("pdf_ua_seed_ok")):
            action_hints.append(
                "Preserve tagged-PDF semantics and structure/reading-order consistency so PDF/UA seed verification returns ok=true."
            )
    if require_visual_similarity_min is not None and latest_visual is None:
        action_hints.append(
            "Visual similarity metric was unavailable in prior output. Preserve deterministic page geometry and avoid dynamic sizing."
        )
    if require_text_similarity_min is not None and latest_text is None:
        action_hints.append(
            "Text similarity metric was unavailable in prior output. Keep source wording per page and avoid paraphrasing."
        )

    strategy_mode = "guided_iteration"
    if current_attempt_number <= 1 and max_attempts > 2 and not previous_attempts:
        strategy_mode = "initial_exploration"
    if remaining_attempts <= 1:
        strategy_mode = "conservative_best_attempt"
        action_hints.append(
            "Rendered-attempt budget is nearly exhausted. Prioritize the highest-confidence best-attempt: preserve the strongest prior layout, make conservative fixes to known metric gaps, and avoid exploratory redesign."
        )
    elif remaining_attempts == 2 and previous_attempts:
        action_hints.append(
            "Rendered-attempt budget is tightening. Prefer guided improvements against prior evidence over broad visual experimentation."
        )

    visual_gap_value = None
    if require_visual_similarity_min is not None and latest_visual is not None:
        visual_gap_value = round(
            max(require_visual_similarity_min - latest_visual, 0.0),
            6,
        )
    text_gap_value = None
    if require_text_similarity_min is not None and latest_text is not None:
        text_gap_value = round(
            max(require_text_similarity_min - latest_text, 0.0),
            6,
        )

    deduped_hints = list(dict.fromkeys(action_hints))

    return {
        "attempt_index": current_attempt_number,
        "attempt_budget": int(max_attempts),
        "remaining_attempts": remaining_attempts,
        "strategy_mode": strategy_mode,
        "requirements": {
            "require_cav": bool(require_cav),
            "require_quality_passed": bool(require_quality_passed),
            "require_visual_similarity_min": require_visual_similarity_min,
            "require_text_similarity_min": require_text_similarity_min,
            "require_pmr_score_min": require_pmr_score_min,
            "require_pdf_ua_seed_ok": bool(require_pdf_ua_seed_ok),
        },
        "target_page_count": target_page_count,
        "metric_gaps": {
            "visual_similarity_gap": visual_gap_value,
            "text_similarity_gap": text_gap_value,
            "page_count_delta": latest_page_delta,
        },
        "best_score_parity": best_score,
        "best_attempt": best_attempt,
        "previous_attempts": previous_attempts[-5:],
        "action_hints": deduped_hints[:8],
    }


def write_stub_authoring_inputs(
    *,
    job: Job,
    attempt: Attempt,
    source_path: Path,
    work_dir: Path,
    analysis_payload: dict[str, Any] | None = None,
    reason: str = "deterministic_fallback",
) -> tuple[Path, Path, bool, str]:
    """
    Deterministic baseline authoring when model-authored CAV content is unavailable.
    Attempts to extract per-page text so fallback output remains source-first.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    html_path = work_dir / "document.fallback.html"
    css_path = work_dir / "document.fallback.css"

    page_count = 1
    inspect_obj = (
        analysis_payload.get("inspect")
        if isinstance(analysis_payload, dict)
        and isinstance(analysis_payload.get("inspect"), dict)
        else {}
    )
    try:
        page_count = int(inspect_obj.get("page_count") or 1)
    except (TypeError, ValueError):
        page_count = 1
    page_count = max(page_count, 1)
    escaped_name = html_lib.escape(source_path.name)
    escaped_reason = html_lib.escape(reason)
    extracted_page_text: list[str] = [""] * page_count
    extracted_text_available = False
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(source_path))
        for page_index in range(0, min(page_count, len(reader.pages))):
            try:
                page_text = (reader.pages[page_index].extract_text() or "").strip()
            except Exception:
                page_text = ""
            if page_text:
                extracted_page_text[page_index] = page_text
                extracted_text_available = True
    except Exception:
        extracted_page_text = [""] * page_count

    reference_html_path: Path | None = None
    reference_css_path: Path | None = None
    if _fallback_reference_scaffold_enabled():
        reference_html_path, reference_css_path = _locate_accessible_scaffold_reference_artifacts()
    if reference_html_path is not None and reference_css_path is not None:
        try:
            scaffold_html = reference_html_path.read_text(encoding="utf-8")
            scaffold_css = reference_css_path.read_text(encoding="utf-8")
            scaffold_html = scaffold_html.replace(
                "</main>",
                (
                    '<section class="cav-fallback-source-metadata" '
                    'data-fb-role="source-metadata" '
                    f'data-source-name="{html_lib.escape(source_path.name)}" '
                    f'data-job-id="{job.id}" data-attempt="{attempt.attempt_number}">\n'
                    "<h2>Automated Baseline Source Metadata</h2>\n"
                    f"<p>Source: {html_lib.escape(source_path.name)}</p>\n"
                    f"<p>Job: {job.id}</p>\n"
                    f"<p>Attempt: {attempt.attempt_number}</p>\n"
                    f"<p>Generation reason: {escaped_reason}</p>\n"
                    "</section>\n"
                    "</main>"
                ),
            ) if "</main>" in scaffold_html else scaffold_html
            if extracted_text_available:
                scaffold_html = _append_fallback_scaffold_payload(
                    scaffold_html=scaffold_html,
                    extracted_page_text=extracted_page_text,
                    source_name=source_path.name,
                )
            html = scaffold_html
            css = (
                scaffold_css
                + "\n.cav-fallback-page { margin-bottom: 0.75rem; }\n"
                ".cav-fallback-page-break { break-before: page; }\n"
                ".cav-fallback-source-metadata { border: 1px solid #cbd5e1; "
                "padding: 10px; margin-top: 0.75rem; }\n"
                ".cav-fallback-source-metadata h2 { margin: 0 0 8px 0; font-size: 12pt; }\n"
                ".cav-fallback-source-metadata p { margin: 2px 0; }\n"
                ".cav-fallback-source-extracted { border-top: 1px solid #d1d5db; "
                "padding-top: 10px; margin-top: 10px; }\n"
                ".extracted-text { white-space: pre-wrap; font-size: 10pt; line-height: 1.35; "
                "background: #f9fafb; border: 1px solid #e5e7eb; padding: 10px; }\n"
            )
            fallback_mode = "primary_scaffold"
        except Exception:
            reference_html_path = None
            reference_css_path = None
            fallback_mode = "template_emergency"

    if reference_html_path is None or reference_css_path is None:
        sections: list[str] = []
        for page_no in range(1, page_count + 1):
            page_break = " page-break" if page_no > 1 else ""
            page_text = (
                extracted_page_text[page_no - 1]
                if page_no - 1 < len(extracted_page_text)
                else ""
            )
            if page_text:
                escaped_page_text = html_lib.escape(page_text[:12000])
                page_body = (
                    "      <p>Extracted source text for this page:</p>\n"
                    f'      <pre class="extracted-text">{escaped_page_text}</pre>\n'
                )
            else:
                page_body = (
                    "      <p>This fallback CAV section preserves page structure and semantics.</p>\n"
                    f"      <p>Review and replace with extracted content from {escaped_name}.</p>\n"
                )
            sections.append(
                (
                    f'    <section class="cav-page{page_break}" '
                    f'aria-labelledby="page-{page_no}-heading">\n'
                    f'      <h2 id="page-{page_no}-heading">Source Page {page_no}</h2>\n'
                    f"{page_body}"
                    "    </section>"
                )
            )

        html = (
            "<!doctype html>\n"
            '<html lang="en">\n'
            "<head>\n"
            '  <meta charset="utf-8">\n'
            f"  <title>CAV Fallback - {escaped_name}</title>\n"
            "</head>\n"
            '<body role="document">\n'
            '  <header class="doc-header">\n'
            "    <h1>Compliant Alternative Version (Fallback)</h1>\n"
            f"    <p>Job: {job.id}</p>\n"
            f"    <p>Attempt: {attempt.attempt_number}</p>\n"
            f"    <p>Source: {escaped_name}</p>\n"
            f"    <p>Generation mode: {escaped_reason}</p>\n"
            "  </header>\n"
            '  <main id="main-content" aria-label="CAV content by source page">\n'
            + "\n".join(sections)
            + "\n  </main>\n"
            "</body>\n"
            "</html>\n"
        )
        css = (
            "@page { size: letter; margin: 0.5in; }\n"
            "body { font-family: Helvetica, Arial, sans-serif; font-size: 11pt; color: #111827; }\n"
            ".doc-header { border: 1px solid #d1d5db; padding: 12px; margin-bottom: 12px; }\n"
            ".doc-header h1 { font-size: 18pt; margin: 0 0 8px 0; }\n"
            ".doc-header p { margin: 2px 0; }\n"
            ".cav-page { border: 1px solid #d1d5db; padding: 12px; }\n"
            ".cav-page h2 { font-size: 14pt; margin: 0 0 8px 0; }\n"
            ".cav-page p { margin: 4px 0; }\n"
            ".extracted-text { white-space: pre-wrap; font-size: 10pt; line-height: 1.35; background: #f9fafb; border: 1px solid #e5e7eb; padding: 10px; }\n"
            ".page-break { break-before: page; }\n"
        )
        fallback_mode = "template_emergency"

    html_path.write_text(html, encoding="utf-8")
    css_path.write_text(css, encoding="utf-8")
    return html_path, css_path, extracted_text_available, fallback_mode


def _build_template_overlay_authoring_inputs(
    *,
    source_path: Path,
    analysis_payload: dict[str, Any] | None,
    work_dir: Path,
) -> dict[str, Any] | None:
    """
    Build a source-template overlay input set:
    - visual layer: source PDF pages (template compose)
    - accessibility layer: semantic per-page text overlay
    """
    if not source_path.exists():
        return None

    inspect_obj = (
        analysis_payload.get("inspect")
        if isinstance(analysis_payload, dict)
        and isinstance(analysis_payload.get("inspect"), dict)
        else {}
    )
    source_page_count = _to_int(inspect_obj.get("page_count"))
    if source_page_count is None or source_page_count <= 0:
        snapshots = _extract_pdf_page_snapshots(
            source_path=source_path,
            max_pages=500,
            max_chars_per_page=2000,
        )
        source_page_count = len(snapshots)
    source_page_count = max(source_page_count or 1, 1)
    document_title = str(source_path.stem or "").strip() or "Template Overlay Accessibility Layer"
    document_title = document_title[:180]

    fitz_text = _extract_pdf_page_text_via_fitz(
        source_path=source_path,
        max_pages=source_page_count,
        max_chars_per_page=12000,
    )
    pypdf_snapshots = _extract_pdf_page_snapshots(
        source_path=source_path,
        max_pages=source_page_count,
        max_chars_per_page=12000,
    )
    pypdf_map: dict[int, str] = {}
    for item in pypdf_snapshots:
        if not isinstance(item, dict):
            continue
        page_no = _to_int(item.get("page"))
        if page_no is None or page_no <= 0:
            continue
        pypdf_map[page_no] = str(item.get("text") or "").strip()

    page_texts: list[str] = []
    semantic_text_page_count = 0
    for idx in range(0, source_page_count):
        text = ""
        if idx < len(fitz_text):
            text = str(fitz_text[idx] or "").strip()
        if not text:
            text = str(pypdf_map.get(idx + 1) or "").strip()
        if text:
            semantic_text_page_count += 1
        page_texts.append(text[:12000])

    signature_cue_present = any(
        ("signature" in (text or "").lower()) or ("signed" in (text or "").lower())
        for text in page_texts
    )
    signature_semantic_marker = ""
    if signature_cue_present:
        signature_semantic_marker = (
            "  <p class=\"overlay-semantic-signature\" "
            "data-fb-a11y-signature-status=\"present\" "
            "data-fb-a11y-signature-method=\"signature_line_only\">"
            "Signature line present in source document."
            "</p>\n"
        )

    sections: list[str] = []
    for page_no, page_text in enumerate(page_texts, start=1):
        marker = '<div data-fb="fb.feature.source=1"></div>'
        if page_text:
            normalized_text = re.sub(r"\s+", " ", page_text).strip()
            excerpt = normalized_text[:420].strip()
            if len(normalized_text) > len(excerpt):
                excerpt = f"{excerpt}..."
            excerpt_sha = hashlib.sha256(page_text.encode("utf-8")).hexdigest()
            semantic_content = (
                f"<h2>Source Page {page_no}</h2>\n"
                f"<p class=\"overlay-semantic-summary\" data-source-text-sha256=\"{excerpt_sha}\">"
                f"{html_lib.escape(excerpt)}"
                "</p>\n"
                "<p class=\"overlay-semantic-note\">"
                "Full semantic text is captured in scaffold data artifacts for this page."
                "</p>"
            )
        else:
            semantic_content = (
                f"<h2>Source Page {page_no}</h2>\n"
                "<p>No extractable text was available for this page. "
                "Preserve source visual content and replace with reviewed semantic text as needed.</p>"
            )
        page_break_style = (
            "page-break-after: always; break-after: page;"
            if page_no < source_page_count
            else "page-break-after: auto; break-after: auto;"
        )
        sections.append(
            "<section class=\"fb-page overlay-page\" "
            f"style=\"{page_break_style}\" "
            "role=\"region\" "
            f"aria-label=\"Page {page_no}\" "
            f"data-fb-page=\"{page_no}\">\n"
            f"  {marker}\n"
            "  <div class=\"overlay-page-spacer\" aria-hidden=\"true\"></div>\n"
            "  <article class=\"overlay-semantic\" "
            f"aria-label=\"Accessibility semantic layer page {page_no}\">\n"
            f"    {semantic_content}\n"
            "  </article>\n"
            "</section>"
        )

    overlay_html = (
        "<!doctype html>\n"
        "<html lang=\"en-US\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"  <title>{html_lib.escape(document_title)}</title>\n"
        "</head>\n"
        "<body>\n"
        "  <main class=\"fb-document-root overlay-root\" data-fb-role=\"document-root\">\n"
        f"{signature_semantic_marker}"
        f"{chr(10).join(sections)}\n"
        "  </main>\n"
        "</body>\n"
        "</html>\n"
    )
    overlay_css = (
        "@page { size: letter; margin: 0; }\n"
        "html, body { margin: 0; padding: 0; background: transparent !important; }\n"
        ".overlay-root { margin: 0; padding: 0; background: transparent !important; }\n"
        ".overlay-page { position: relative; min-height: 10.8in; background: transparent !important; }\n"
        ".overlay-page-spacer { height: 10.8in; width: 100%; }\n"
        ".overlay-semantic {\n"
        "  position: absolute;\n"
        "  left: 0.15in;\n"
        "  top: 0.15in;\n"
        "  width: 7.9in;\n"
        "  max-height: 10.6in;\n"
        "  overflow: hidden;\n"
        "  font-family: Helvetica, Arial, sans-serif;\n"
        "  font-size: 2pt;\n"
        "  line-height: 1.0;\n"
        "  color: #000;\n"
        "  opacity: 0;\n"
        "  white-space: pre-wrap;\n"
        "}\n"
        ".overlay-semantic-signature {\n"
        "  position: absolute;\n"
        "  width: 1px;\n"
        "  height: 1px;\n"
        "  margin: -1px;\n"
        "  padding: 0;\n"
        "  overflow: hidden;\n"
        "  clip: rect(0, 0, 0, 0);\n"
        "  white-space: nowrap;\n"
        "  border: 0;\n"
        "}\n"
        ".overlay-semantic h2, .overlay-semantic p { margin: 0; }\n"
        ".overlay-semantic-summary { font-family: Helvetica, Arial, sans-serif; }\n"
        ".overlay-semantic-note { font-family: Helvetica, Arial, sans-serif; }\n"
    )

    overlay_html_path = work_dir / "document.template_overlay.html"
    overlay_css_path = work_dir / "document.template_overlay.css"
    overlay_binding_path = work_dir / "document.template_overlay.binding.json"
    overlay_templates_path = work_dir / "document.template_overlay.templates.json"
    overlay_html_path.write_text(overlay_html, encoding="utf-8")
    overlay_css_path.write_text(overlay_css, encoding="utf-8")

    binding_payload = {
        "default_template_id": "tpl-source",
        "feature_prefix": "fb.feature.",
        "by_feature": {"source": "tpl-source"},
    }
    templates_payload = [
        {"template_id": "tpl-source", "pdf_path": str(source_path.resolve())}
    ]
    overlay_binding_path.write_text(
        json.dumps(binding_payload, ensure_ascii=True, indent=2),
        encoding="utf-8",
    )
    overlay_templates_path.write_text(
        json.dumps(templates_payload, ensure_ascii=True, indent=2),
        encoding="utf-8",
    )

    return {
        "enabled": True,
        "document_title": document_title,
        "source_pdf_path": str(source_path.resolve()),
        "source_page_count": int(source_page_count),
        "semantic_text_page_count": int(semantic_text_page_count),
        "signature_cue_present": bool(signature_cue_present),
        "overlay_html_path": str(overlay_html_path),
        "overlay_css_path": str(overlay_css_path),
        "template_binding_path": str(overlay_binding_path),
        "templates_json_path": str(overlay_templates_path),
        "templates_inline": json.dumps(templates_payload, ensure_ascii=True),
    }


def _build_scaffold_job_inputs(
    *,
    source_path: Path,
    analysis_payload: dict[str, Any] | None,
    work_dir: Path,
) -> dict[str, Any] | None:
    if not source_path.exists():
        return None

    inspect_obj = (
        analysis_payload.get("inspect")
        if isinstance(analysis_payload, dict)
        and isinstance(analysis_payload.get("inspect"), dict)
        else {}
    )
    source_page_count = _to_int(inspect_obj.get("page_count"))
    if source_page_count is None or source_page_count <= 0:
        source_page_count = 1
    snapshots = _extract_pdf_page_snapshots(
        source_path=source_path,
        max_pages=max(source_page_count, 1),
        max_chars_per_page=6000,
    )
    if not snapshots:
        snapshots = [{"page": 1, "text": "", "chars": 0, "has_text": False}]

    data_pages: list[dict[str, Any]] = []
    layout_pages: list[dict[str, Any]] = []
    for idx, snapshot in enumerate(snapshots, start=1):
        page_no = _to_int(snapshot.get("page")) or idx
        page_text = str(snapshot.get("text") or "").strip()
        data_pages.append(
            {
                "page": int(page_no),
                "text": page_text,
                "chars": int(len(page_text)),
                "has_text": bool(page_text),
            }
        )
        layout_pages.append(
            {
                "page": int(page_no),
                "overlay_page": int(page_no),
                "template_id": "tpl-source",
                "template_page": int(max(page_no - 1, 0)),
                "feature": "source",
            }
        )

    data_payload: dict[str, Any] = {
        "schema": "org.the_librarian.scaffold_data.v1",
        "source_pdf_path": str(source_path.resolve()),
        "document_title": str(source_path.stem or "document"),
        "page_count": int(len(data_pages)),
        "pages": data_pages,
    }
    visual_blueprint = _build_visual_blueprint(
        source_path=source_path,
        work_dir=work_dir,
        max_pages=max(source_page_count, 1),
    )
    layout_payload: dict[str, Any] = {
        "schema": "org.the_librarian.scaffold_layout.v1",
        "source_pdf_path": str(source_path.resolve()),
        "page_count": int(len(layout_pages)),
        "default_template_id": "tpl-source",
        "feature_prefix": "fb.feature.",
        "page_map": layout_pages,
    }

    data_path = work_dir / "document.data.json"
    layout_path = work_dir / "document.layout.json"
    visual_map_path = work_dir / "document.visual_map.json"
    _write_json(data_path, data_payload)
    _write_json(layout_path, layout_payload)
    _write_json(visual_map_path, visual_blueprint)
    visual_asset_candidates = _extract_visual_asset_candidates(
        visual_blueprint,
        work_dir=work_dir,
    )
    visual_assets_path = work_dir / "document.visual_assets.json"
    _write_json(visual_assets_path, visual_asset_candidates)
    annotation_paths = [
        str(item.get("annotation_image_path") or "")
        for item in (visual_blueprint.get("pages") or [])
        if isinstance(item, dict) and str(item.get("annotation_image_path") or "").strip()
    ]
    visual_asset_paths = [
        str(item.get("image_path") or "")
        for item in (visual_asset_candidates.get("assets") or [])
        if isinstance(item, dict) and str(item.get("image_path") or "").strip()
    ]
    totals = visual_blueprint.get("totals") if isinstance(visual_blueprint, dict) else {}
    return {
        "enabled": True,
        "data_path": str(data_path),
        "layout_path": str(layout_path),
        "visual_map_path": str(visual_map_path),
        "visual_assets_path": str(visual_assets_path),
        "visual_annotation_image_paths": annotation_paths,
        "visual_asset_candidate_paths": visual_asset_paths,
        "visual_asset_candidate_count": int(
            _to_int(visual_asset_candidates.get("asset_count")) or 0
        ),
        "page_count": int(len(data_pages)),
        "text_page_count": int(sum(1 for item in data_pages if item.get("has_text"))),
        "field_candidate_count": int(
            _to_int((totals or {}).get("field_candidate_count")) or 0
        ),
        "table_candidate_count": int(
            _to_int((totals or {}).get("table_candidate_count")) or 0
        ),
        "image_region_count": int(
            _to_int((totals or {}).get("image_region_count")) or 0
        ),
    }


def _normalize_orchestrator_plan_payload(
    *,
    raw_payload: dict[str, Any],
    job: Job,
    attempt: Attempt,
    provider: str,
    model: str,
    source_pdf_path: str,
    analysis_payload: dict[str, Any],
    tokens_in: int,
    tokens_out: int,
    raw_text: str,
    authoring_html: str,
    authoring_css: str,
) -> dict[str, Any]:
    summary = str(raw_payload.get("summary") or "").strip()
    if not summary:
        summary = "No summary returned by orchestrator model."

    priority_actions: list[str] = []
    actions = raw_payload.get("priority_actions")
    if isinstance(actions, list):
        for action in actions:
            text = str(action).strip()
            if text:
                priority_actions.append(text)
    if not priority_actions:
        priority_actions = ["Proceed with verify and record any parity/accessibility gaps."]

    risk_flags: list[dict[str, str]] = []
    raw_risks = raw_payload.get("risk_flags")
    if isinstance(raw_risks, list):
        for item in raw_risks:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            severity = str(item.get("severity") or "").strip().lower()
            rationale = str(item.get("rationale") or "").strip()
            if not code or not rationale:
                continue
            if severity not in {"blocker", "major", "minor", "info"}:
                severity = "info"
            risk_flags.append(
                {
                    "code": code,
                    "severity": severity,
                    "rationale": rationale,
                }
            )
    if not risk_flags:
        risk_flags = [
            {
                "code": "NO_EXPLICIT_RISKS",
                "severity": "info",
                "rationale": "Model did not return explicit risk flags.",
            }
        ]

    next_stage = str(raw_payload.get("next_stage_recommendation") or "verify").strip().lower()
    if next_stage not in {"verify", "review"}:
        next_stage = "verify"

    confidence_raw = raw_payload.get("confidence", 0.5)
    try:
        confidence = float(confidence_raw)
    except (TypeError, ValueError):
        confidence = 0.5
    confidence = max(0.0, min(confidence, 1.0))

    authoring_html_clean = _strip_markdown_fence(authoring_html)
    authoring_css_clean = _strip_markdown_fence(authoring_css)
    authoring_generated = bool(authoring_html_clean and authoring_css_clean)

    payload = {
        "schema": "org.the_librarian.orchestrator_plan.v1",
        "plan_id": uuid.uuid4().hex,
        "provider": str(provider or "model").strip().lower() or "model",
        "model": model,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "summary": summary,
        "priority_actions": priority_actions[:10],
        "risk_flags": risk_flags[:20],
        "next_stage_recommendation": next_stage,
        "confidence": confidence,
        "tokens_in": max(tokens_in, 0),
        "tokens_out": max(tokens_out, 0),
        "raw_response_excerpt": raw_text[:4000],
        "generated_by": "model",
        "source_name": Path(source_pdf_path).name,
        "analysis_schema": str(analysis_payload.get("schema") or ""),
        "analysis_ok": bool(analysis_payload.get("ok")),
        "authoring": {
            "cav_generated": authoring_generated,
            "html_chars": len(authoring_html_clean),
            "css_chars": len(authoring_css_clean),
            "html_sha256": (
                hashlib.sha256(authoring_html_clean.encode("utf-8")).hexdigest()
                if authoring_html_clean
                else ""
            ),
            "css_sha256": (
                hashlib.sha256(authoring_css_clean.encode("utf-8")).hexdigest()
                if authoring_css_clean
                else ""
            ),
        },
        "created_ts": utc_now().replace(microsecond=0).isoformat(),
    }
    ContractValidator().validate("orchestrator.plan.v1", payload)
    return payload


def run_claude_orchestrator_task(
    *,
    job: Job,
    attempt: Attempt,
    source_pdf_path: str,
    analysis_payload: dict[str, Any],
    work_dir: Path,
    stage: str = StageName.ORCHESTRATION,
    artifact_store: ArtifactStore | None = None,
    provider: str = "claude",
    model: str = DEFAULT_ORCHESTRATOR_MODEL,
    transport: str = "cli",
    cli_binary: str | None = None,
    codex_cli_binary: str | None = None,
    codex_effort: str = "medium",
    authoring_owner: str = "orchestrator",
    attempt_feedback: dict[str, Any] | None = None,
    max_retries: int = DEFAULT_TASK_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_TASK_BACKOFF_SECONDS,
    backoff_multiplier: float = DEFAULT_TASK_BACKOFF_MULTIPLIER,
) -> dict[str, Any]:
    artifact_store = artifact_store or get_default_artifact_store()
    work_dir.mkdir(parents=True, exist_ok=True)
    _register_attempt_manifest_runtime_paths(
        job=job,
        attempt=attempt,
        records=[
            {"path": str(work_dir), "kind": "dir", "scope": "attempt", "label": "orchestrator_work_dir"},
            {
                "path": str(Path(source_pdf_path).resolve()),
                "kind": "file",
                "scope": "external",
                "label": "source_pdf",
                "cleanup": False,
            },
        ],
    )
    owner_text = str(authoring_owner or "orchestrator").strip().lower()
    owner_is_librarian = owner_text == "librarian"
    task_name_suffix = "librarian_authoring" if owner_is_librarian else "orchestrator_plan"
    artifact_name_prefix = (
        "librarian.authoring" if owner_is_librarian else "orchestration"
    )
    authoring_event_prefix = "librarian.authoring" if owner_is_librarian else "orchestrator"
    authoring_source_label = "librarian_model" if owner_is_librarian else "orchestrator_model"
    compact_attempt_feedback = _compact_orchestration_feedback_context(attempt_feedback)
    feedback_artifact_path: str | None = None
    if compact_attempt_feedback:
        feedback_payload = {
            "schema": "org.the_librarian.orchestration_feedback.v1",
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "feedback": compact_attempt_feedback,
            "created_ts": utc_now().replace(microsecond=0).isoformat(),
        }
        feedback_path = work_dir / f"{artifact_name_prefix}.feedback.json"
        _write_json(feedback_path, feedback_payload)
        feedback_artifact = _persist_artifact(
            attempt=attempt,
            stage=stage,
            source_path=feedback_path,
            destination_key=(
                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{feedback_path.name}"
            ),
            artifact_store=artifact_store,
            metadata={"source": "attempt_loop", "provider": "control_plane"},
        )
        feedback_artifact_path = feedback_artifact.path
    run_id = f"job_{job.id}_{attempt.attempt_number}_{uuid.uuid4().hex[:8]}"
    emitter = ObsEventEmitter(
        run_id=run_id,
        output_path=_job_event_path(job),
        service="the_librarian_control_plane",
    )
    provider_text = str(provider or "claude").strip().lower()
    if provider_text in {"codex", "codex-cli", "codex_cli", "openai", "openai-codex", "openai_codex"}:
        orchestrator_provider = "codex"
        task_name = f"codex_{task_name_suffix}"
        orchestrator_transport = "cli"
        runner = CodexRunner(
            model=model or DEFAULT_ORCHESTRATOR_MODEL,
            effort=(codex_effort or "medium"),
            cli_binary=codex_cli_binary,
            emitter=emitter,
        )
    else:
        orchestrator_provider = "claude"
        task_name = f"claude_{task_name_suffix}"
        orchestrator_transport = transport
        runner = ClaudeOrchestratorRunner(
            model=model,
            transport=transport,
            cli_binary=cli_binary,
            emitter=emitter,
        )
    feedback_hash = ""
    if compact_attempt_feedback:
        feedback_hash = hashlib.sha256(
            json.dumps(compact_attempt_feedback, sort_keys=True).encode("utf-8")
        ).hexdigest()

    idempotency_key = _idempotency_key(
        stage,
        task_name,
        str(job.id),
        str(attempt.id),
        orchestrator_provider,
        model,
        orchestrator_transport,
        cli_binary or "",
        codex_cli_binary or "",
        source_pdf_path,
        feedback_hash,
    )
    task = _create_task(
        attempt,
        name=task_name,
        stage=stage,
        idempotency_key=idempotency_key,
        max_retries=max_retries,
    )
    if (
        idempotency_key
        and task.status == TaskStatus.SUCCEEDED
        and isinstance(task.result_payload, dict)
        and task.result_payload
    ):
        cached_duration = int((task.metrics or {}).get("duration_ms", 0))
        AuditEvent.objects.create(
            event_name="task.reused",
            job=job,
            attempt=attempt,
            task=task,
            status=task.status,
            severity="info",
            payload={
                "idempotency_key": idempotency_key,
                "stage": stage,
                "task_name": task_name,
            },
        )
        return task.result_payload | {
            "_duration_ms": cached_duration,
            "_retries_used": int(task.retry_count),
            "_from_cache": True,
        }

    if task.status in {TaskStatus.PENDING, TaskStatus.RETRYING}:
        task.status = TaskStatus.RUNNING
        task.save(update_fields=["status", "updated_at"])

    prompt_source_path = source_pdf_path
    inspect_obj = (
        analysis_payload.get("inspect")
        if isinstance(analysis_payload.get("inspect"), dict)
        else {}
    )
    source_page_count: int | None = None
    try:
        source_page_count = int(inspect_obj.get("page_count"))
    except (TypeError, ValueError):
        source_page_count = None
    preview_max_pages = 4
    if source_page_count is not None:
        preview_max_pages = min(max(source_page_count, 1), 12)
    preview_max_chars = (
        DEFAULT_ORCHESTRATOR_PAGE_PREVIEW_CHARS
        if preview_max_pages > 4
        else DEFAULT_ORCHESTRATOR_PAGE_PREVIEW_CHARS // 2
    )
    preview_profiles: list[tuple[int, int]] = [(preview_max_pages, preview_max_chars)]
    for fallback_profile in (
        (min(preview_max_pages, 4), 8000),
        (min(preview_max_pages, 2), 3000),
    ):
        if fallback_profile not in preview_profiles:
            preview_profiles.append(fallback_profile)
    preview_cache: dict[tuple[int, int], str] = {}
    snapshot_cache: dict[int, list[dict[str, Any]]] = {}
    text_and_look_artifact_path: str | None = None
    text_and_look_veracity_artifact_path: str | None = None
    visual_blueprint_artifact_path: str | None = None
    visual_asset_candidates_artifact_path: str | None = None
    authoring_integrity_artifact_path: str | None = None
    visual_blueprint_full: dict[str, Any] = {}
    visual_asset_candidates_full: dict[str, Any] = {}
    compact_visual_blueprint: dict[str, Any] = {}
    compact_visual_asset_candidates: dict[str, Any] = {}

    def _snapshots_for_pages(page_count: int) -> list[dict[str, Any]]:
        page_count = max(page_count, 1)
        if page_count not in snapshot_cache:
            snapshot_cache[page_count] = _extract_pdf_page_snapshots(
                source_path=Path(source_pdf_path),
                max_pages=page_count,
                max_chars_per_page=DEFAULT_ORCHESTRATOR_SOURCE_PAGE_PREVIEW_CHARS,
            )
        return snapshot_cache[page_count]

    def _preview_for_profile(pages: int, chars: int) -> str:
        key = (pages, chars)
        if key not in preview_cache:
            preview_cache[key] = _extract_pdf_text_preview(
                source_path=Path(source_pdf_path),
                max_pages=pages,
                max_chars=chars,
                max_chars_per_page=DEFAULT_ORCHESTRATOR_SOURCE_PAGE_PREVIEW_CHARS,
            )
        return preview_cache[key]

    # Use the full inspected source page count for stored text/look evidence and gating.
    # Prompt previews stay compact separately via `preview_max_pages`.
    text_and_look_full = _build_text_and_look_pass(
        source_path=Path(source_pdf_path),
        max_pages=max(source_page_count or preview_max_pages, 1),
        max_chars_per_page=DEFAULT_ORCHESTRATOR_SOURCE_PAGE_PREVIEW_CHARS,
        preview_image_dir=work_dir / "source_page_previews",
    )
    compact_text_and_look = _compact_text_and_look_context(text_and_look_full)
    text_and_look_path = work_dir / f"{artifact_name_prefix}.text_and_look_pass.json"
    _write_json(text_and_look_path, text_and_look_full)
    text_and_look_artifact = _persist_artifact(
        attempt=attempt,
        stage=stage,
        source_path=text_and_look_path,
        destination_key=(
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{text_and_look_path.name}"
        ),
        artifact_store=artifact_store,
        metadata={"source": "deterministic_text_and_look", "provider": "control_plane"},
    )
    text_and_look_artifact_path = text_and_look_artifact.path
    source_preview_items = text_and_look_full.get("source_page_previews")
    if isinstance(source_preview_items, list):
        for item in source_preview_items:
            if not isinstance(item, dict):
                continue
            image_path = Path(str(item.get("image_path") or "").strip())
            if not image_path.exists():
                continue
            _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=image_path,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{image_path.name}"
                ),
                artifact_store=artifact_store,
                metadata={"source": "source_page_preview", "provider": "control_plane"},
            )
    authoring_image_paths: list[Path] = []
    authoring_image_seen: set[str] = set()
    if isinstance(source_preview_items, list):
        for item in source_preview_items[:8]:
            if not isinstance(item, dict):
                continue
            image_path = Path(str(item.get("image_path") or "").strip())
            if not image_path.exists():
                continue
            key = str(image_path).lower()
            if key in authoring_image_seen:
                continue
            authoring_image_seen.add(key)
            authoring_image_paths.append(image_path)
    previous_attempts_for_images = compact_attempt_feedback.get("previous_attempts") or []
    if isinstance(previous_attempts_for_images, list) and previous_attempts_for_images:
        latest_previous_attempt = previous_attempts_for_images[-1]
        if isinstance(latest_previous_attempt, dict):
            for image_text in _to_str_list(
                latest_previous_attempt.get("verify_output_image_paths"),
                max_items=4,
                require_existing_paths=True,
            ):
                image_path = Path(image_text)
                key = str(image_path).lower()
                if key in authoring_image_seen:
                    continue
                authoring_image_seen.add(key)
                authoring_image_paths.append(image_path)
    compact_analysis_payload = _compact_analysis_context(analysis_payload)
    timeout_profile = _build_orchestrator_timeout_profile(source_page_count)
    if orchestrator_provider == "codex" and owner_is_librarian:
        timeout_profile = dict(timeout_profile)
        librarian_timeout_max = _env_int(
            "THE_LIBRARIAN_CODEX_LIBRARIAN_TIMEOUT_MAX_SEC",
            max(int(timeout_profile.get("max_seconds") or 0), 900),
            minimum=300,
            maximum=7200,
        )
        librarian_timeout_first = _env_int(
            "THE_LIBRARIAN_CODEX_LIBRARIAN_TIMEOUT_FIRST_SEC",
            max(int(timeout_profile.get("first_attempt_seconds") or 0), 600),
            minimum=120,
            maximum=librarian_timeout_max,
        )
        librarian_retry_bonus = _env_int(
            "THE_LIBRARIAN_CODEX_LIBRARIAN_TIMEOUT_RETRY_BONUS_SEC",
            max(int(timeout_profile.get("retry_bonus_seconds") or 0), 90),
            minimum=0,
            maximum=1800,
        )
        timeout_profile.update(
            {
                "first_attempt_seconds": int(librarian_timeout_first),
                "retry_bonus_seconds": int(librarian_retry_bonus),
                "max_seconds": int(librarian_timeout_max),
            }
        )
    orchestrator_timeout_first_attempt = int(timeout_profile["first_attempt_seconds"])
    orchestrator_timeout_retry_bonus = int(timeout_profile["retry_bonus_seconds"])
    orchestrator_timeout_max = int(timeout_profile["max_seconds"])
    try:
        prompt_source_path = Path(source_pdf_path).as_posix()
    except Exception:
        prompt_source_path = source_pdf_path

    attempt_context_metric_gaps = compact_attempt_feedback.get("metric_gaps") or {}
    if not isinstance(attempt_context_metric_gaps, dict):
        attempt_context_metric_gaps = {}
    page_count_delta = _to_int(attempt_context_metric_gaps.get("page_count_delta"))
    if page_count_delta is None:
        previous_attempts = compact_attempt_feedback.get("previous_attempts") or []
        if isinstance(previous_attempts, list) and previous_attempts:
            latest_attempt = previous_attempts[-1]
            if isinstance(latest_attempt, dict):
                latest_output = _to_int(latest_attempt.get("output_page_count"))
                latest_source = _to_int(latest_attempt.get("source_page_count"))
                if latest_output is not None and latest_source is not None:
                    page_count_delta = latest_output - latest_source
    orchestrator_work_dir = str(work_dir.resolve())
    scaffold_destination = str((work_dir / "accessible_scaffold").resolve())
    scaffold_workspace = _ensure_scaffold_library_workspace()
    scaffold_workspace_context = {
        "root": str(scaffold_workspace.get("root") or ""),
        "components_dir": str(scaffold_workspace.get("components_dir") or ""),
        "styles_dir": str(scaffold_workspace.get("styles_dir") or ""),
        "fonts_dir": str(scaffold_workspace.get("fonts_dir") or ""),
        "assets_dir": str(scaffold_workspace.get("assets_dir") or ""),
        "job_inputs_dir": str(scaffold_workspace.get("job_inputs_dir") or ""),
        "reports_dir": str(scaffold_workspace.get("reports_dir") or ""),
        "report_py": str(scaffold_workspace.get("report_py") or ""),
        "manifest_path": str(scaffold_workspace.get("manifest_path") or ""),
    }
    scaffold_reports_dir_raw = str(scaffold_workspace_context.get("reports_dir") or "").strip()
    scaffold_reports_dir = (
        Path(scaffold_reports_dir_raw)
        if scaffold_reports_dir_raw
        else Path(str(scaffold_workspace_context.get("root") or "")).resolve() / "reports"
    )
    scaffold_reports_dir.mkdir(parents=True, exist_ok=True)
    scaffold_job_report_dir = scaffold_reports_dir / f"job_{job.id}"
    scaffold_job_report_dir.mkdir(parents=True, exist_ok=True)
    _reset_scaffold_job_report_workspace(job_report_dir=scaffold_job_report_dir)
    scaffold_job_attempt_dir = (
        scaffold_job_report_dir / "attempts" / f"attempt_{attempt.attempt_number}"
    )
    if scaffold_job_attempt_dir.exists():
        shutil.rmtree(scaffold_job_attempt_dir, ignore_errors=True)
    scaffold_job_attempt_dir.mkdir(parents=True, exist_ok=True)
    _register_attempt_manifest_runtime_paths(
        job=job,
        attempt=attempt,
        records=[
            {
                "path": str(scaffold_workspace_context.get("root") or ""),
                "kind": "dir",
                "scope": "shared",
                "label": "scaffold_library_root",
                "cleanup": False,
            },
            {
                "path": str(scaffold_job_report_dir),
                "kind": "dir",
                "scope": "job",
                "label": "scaffold_job_report_dir",
            },
            {
                "path": str(scaffold_job_attempt_dir),
                "kind": "dir",
                "scope": "attempt",
                "label": "scaffold_job_attempt_dir",
            },
        ],
    )
    scaffold_job_report_path = scaffold_job_report_dir / "report.py"
    if not scaffold_job_report_path.exists():
        scaffold_job_report_path.write_text(
            _build_scaffold_job_report_py(
                job_id=str(job.id),
                source_pdf_path=str(source_pdf_path),
            ),
            encoding="utf-8",
        )
    scaffold_report_seed_text = scaffold_job_report_path.read_text(encoding="utf-8").strip()
    if len(scaffold_report_seed_text) > 2400:
        scaffold_report_seed_snippet = (
            scaffold_report_seed_text[:2400].rstrip() + "\n... [truncated]"
        )
    else:
        scaffold_report_seed_snippet = scaffold_report_seed_text
    scaffold_job_attempt_report_path = scaffold_job_attempt_dir / "report.py"
    scaffold_inputs_for_orchestrator = _build_scaffold_job_inputs(
        source_path=Path(source_pdf_path),
        analysis_payload=analysis_payload,
        work_dir=work_dir,
    )
    scaffold_report_data_path = ""
    scaffold_report_layout_path = ""
    scaffold_report_visual_map_path = ""
    scaffold_report_visual_assets_path = ""

    def _copy_orchestrator_report_input(
        *,
        source_path_value: str,
        destination_name: str,
    ) -> str:
        source_candidate = Path(str(source_path_value or "").strip())
        if not source_candidate.exists() or not source_candidate.is_file():
            return ""
        destination = scaffold_job_report_dir / destination_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source_candidate.read_bytes())
        return str(destination)

    if isinstance(scaffold_inputs_for_orchestrator, dict):
        scaffold_report_data_path = _copy_orchestrator_report_input(
            source_path_value=str(scaffold_inputs_for_orchestrator.get("data_path") or ""),
            destination_name="document.data.json",
        )
        scaffold_report_layout_path = _copy_orchestrator_report_input(
            source_path_value=str(scaffold_inputs_for_orchestrator.get("layout_path") or ""),
            destination_name="document.layout.json",
        )
        scaffold_report_visual_map_path = _copy_orchestrator_report_input(
            source_path_value=str(scaffold_inputs_for_orchestrator.get("visual_map_path") or ""),
            destination_name="document.visual_map.json",
        )
        scaffold_report_visual_assets_path = _copy_orchestrator_report_input(
            source_path_value=str(scaffold_inputs_for_orchestrator.get("visual_assets_path") or ""),
            destination_name="document.visual_assets.json",
        )
        visual_map_candidate = Path(
            str(scaffold_inputs_for_orchestrator.get("visual_map_path") or "").strip()
        )
        if visual_map_candidate.exists():
            try:
                visual_blueprint_full = json.loads(
                    visual_map_candidate.read_text(encoding="utf-8")
                )
            except Exception:
                visual_blueprint_full = {}
            compact_visual_blueprint = _compact_visual_blueprint_context(
                visual_blueprint_full
            )
            visual_blueprint_artifact = _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=visual_map_candidate,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{visual_map_candidate.name}"
                ),
                artifact_store=artifact_store,
                metadata={"source": "visual_blueprint", "provider": "control_plane"},
                schema_id="org.the_librarian.visual_blueprint.v1",
            )
            visual_blueprint_artifact_path = visual_blueprint_artifact.path
        visual_assets_candidate = Path(
            str(scaffold_inputs_for_orchestrator.get("visual_assets_path") or "").strip()
        )
        if visual_assets_candidate.exists():
            try:
                visual_asset_candidates_full = json.loads(
                    visual_assets_candidate.read_text(encoding="utf-8")
                )
            except Exception:
                visual_asset_candidates_full = {}
            compact_visual_asset_candidates = _compact_visual_asset_candidates_context(
                visual_asset_candidates_full
            )
            visual_asset_candidates_artifact = _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=visual_assets_candidate,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{visual_assets_candidate.name}"
                ),
                artifact_store=artifact_store,
                metadata={"source": "visual_asset_candidates", "provider": "control_plane"},
                schema_id="org.the_librarian.visual_asset_candidates.v1",
            )
            visual_asset_candidates_artifact_path = visual_asset_candidates_artifact.path
        for image_text in _to_str_list(
            scaffold_inputs_for_orchestrator.get("visual_annotation_image_paths"),
            max_items=4,
            require_existing_paths=True,
        ):
            image_path = Path(image_text)
            key = str(image_path).lower()
            if key in authoring_image_seen:
                continue
            authoring_image_seen.add(key)
            authoring_image_paths.append(image_path)
            _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=image_path,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{image_path.name}"
                ),
                artifact_store=artifact_store,
                metadata={"source": "visual_blueprint_annotation", "provider": "control_plane"},
            )
        for image_text in _to_str_list(
            scaffold_inputs_for_orchestrator.get("visual_asset_candidate_paths"),
            max_items=8,
            require_existing_paths=True,
        ):
            image_path = Path(image_text)
            key = str(image_path).lower()
            if key in authoring_image_seen:
                continue
            authoring_image_seen.add(key)
            authoring_image_paths.append(image_path)
            _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=image_path,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{image_path.name}"
                ),
                artifact_store=artifact_store,
                metadata={"source": "visual_asset_candidate", "provider": "control_plane"},
            )
    _refresh_scaffold_attempt_workspace(
        job_report_dir=scaffold_job_report_dir,
        attempt_dir=scaffold_job_attempt_dir,
        copy_job_local_modules=False,
    )
    delegation_contract = {
        "strategy": "scaffold_first_subagent_iteration",
        "primary_setup_command": "fullbleed new accessible <destination>",
        "required_steps": [
            "inspect_inputs",
            "inspect_previous_outputs",
            "delegate_layout_and_text_passes",
            "calibrate_typography_and_line_geometry",
            "lock_signature_and_form_field_alignment",
            "inspect_rendered_diffs",
            "emit_final_authoring",
        ],
        "stop_condition": "meets parity gates or retry budget exhausted",
    }
    veracity_remediation_context: dict[str, Any] | None = None
    authoring_failure_context: dict[str, Any] | None = None
    persisted_model_debug_artifact_paths: list[str] = []
    persisted_materialization_debug_artifact_paths: list[str] = []

    def _persist_model_debug_bundle(
        *,
        debug_bundle: dict[str, Any] | None,
        retry_index: int,
    ) -> dict[str, str]:
        if not isinstance(debug_bundle, dict) or not debug_bundle:
            return {}
        paths = debug_bundle.get("paths") if isinstance(debug_bundle.get("paths"), dict) else {}
        file_entries: list[dict[str, Any]] = []
        for key, label in (
            ("invocation_manifest_path", "Codex Invocation"),
            ("prompt_text_path", "Codex Prompt"),
            ("context_json_path", "Codex Context"),
            ("last_message_path", "Codex Last Message"),
            ("payload_path", "Codex Parsed Payload"),
            ("raw_text_path", "Codex Raw Response"),
            ("response_json_path", "Codex Response Summary"),
        ):
            path_text = str(paths.get(key) or "").strip()
            if path_text:
                file_entries.append({"key": key, "path": path_text, "label": label})
        for idx, item in enumerate(debug_bundle.get("attempts") or [], start=1):
            if not isinstance(item, dict):
                continue
            for suffix_key, label in (
                ("result_path", f"Codex Command {idx} Result"),
                ("stdout_path", f"Codex Command {idx} Stdout"),
                ("stderr_path", f"Codex Command {idx} Stderr"),
                ("raw_text_path", f"Codex Command {idx} Raw"),
            ):
                path_text = str(item.get(suffix_key) or "").strip()
                if path_text:
                    artifact_key = f"command_{idx}_{suffix_key}"
                    file_entries.append({"key": artifact_key, "path": path_text, "label": label})
        persisted = _persist_debug_bundle_artifacts(
            job=job,
            attempt=attempt,
            stage=stage,
            artifact_store=artifact_store,
            group="model_debug",
            prefix=f"retry_{retry_index + 1}",
            file_entries=file_entries,
            root_dir=str(debug_bundle.get("root") or ""),
            base_metadata={
                "source": authoring_source_label,
                "provider": orchestrator_provider,
                "model": model,
                "transport": orchestrator_transport,
            },
        )
        for path_text in persisted.values():
            if path_text and path_text not in persisted_model_debug_artifact_paths:
                persisted_model_debug_artifact_paths.append(path_text)
        return persisted

    def _persist_materialization_debug(
        *,
        materialization_result: dict[str, Any] | None,
        retry_index: int,
    ) -> dict[str, str]:
        if not isinstance(materialization_result, dict):
            return {}
        debug_paths = (
            materialization_result.get("debug_paths")
            if isinstance(materialization_result.get("debug_paths"), dict)
            else {}
        )
        file_entries: list[dict[str, Any]] = []
        for key, label in (
            ("preflight_path", "Report Preflight"),
            ("execution_report_path", "Report Execution"),
            ("stdout_path", "Report Stdout"),
            ("stderr_path", "Report Stderr"),
        ):
            path_text = str(debug_paths.get(key) or "").strip()
            if path_text:
                file_entries.append({"key": key, "path": path_text, "label": label})
        persisted = _persist_debug_bundle_artifacts(
            job=job,
            attempt=attempt,
            stage=stage,
            artifact_store=artifact_store,
            group="report_materialization_debug",
            prefix=f"retry_{retry_index + 1}",
            file_entries=file_entries,
            root_dir=str(scaffold_job_attempt_dir / "output"),
            base_metadata={
                "source": "report_materialization",
                "provider": "control_plane",
                "model": model,
                "transport": orchestrator_transport,
            },
        )
        for path_text in persisted.values():
            if path_text and path_text not in persisted_materialization_debug_artifact_paths:
                persisted_materialization_debug_artifact_paths.append(path_text)
        return persisted

    def _finish_missing_authoring_task(
        *,
        reason: str,
        retry_index: int,
        generated_report_html_path: Path | None,
        generated_report_css_path: Path | None,
        report_run_path: Path | None,
        component_count: int,
        report_py_present: bool,
        materialization_error: str = "",
        compile_failure: dict[str, Any] | None = None,
        runtime_failure: dict[str, Any] | None = None,
        integrity_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        message = f"Model authoring incomplete after retries: {reason}"
        integrity_obj = integrity_payload if isinstance(integrity_payload, dict) else {}
        runtime_payload = runtime_failure if isinstance(runtime_failure, dict) else {}
        result_payload = {
            "ok": False,
            "authoring_owner": owner_text,
            "provider": orchestrator_provider,
            "model": model,
            "transport": orchestrator_transport,
            "feedback_artifact_path": feedback_artifact_path,
            "text_and_look_artifact_path": text_and_look_artifact_path,
            "text_and_look_veracity_artifact_path": text_and_look_veracity_artifact_path,
            "visual_blueprint_artifact_path": visual_blueprint_artifact_path,
            "visual_asset_candidates_artifact_path": visual_asset_candidates_artifact_path,
            "authoring_integrity_artifact_path": authoring_integrity_artifact_path,
            "authoring_metric_gaming_suspected": bool(
                integrity_obj.get("metric_gaming_suspected")
            ),
            "authoring_metric_gaming_reason_codes": list(
                integrity_obj.get("reason_codes") or []
            )[:8],
            "text_and_look_veracity_ok": None,
            "authoring_blocked_reason": reason,
            "artifact_path": None,
            "schema": "org.the_librarian.orchestrator_plan.v1",
            "next_stage_recommendation": "review",
            "confidence": 0.0,
            "authoring_generated": False,
            "authoring_html_work_path": (
                str(generated_report_html_path)
                if generated_report_html_path is not None and generated_report_html_path.exists()
                else None
            ),
            "authoring_css_work_path": (
                str(generated_report_css_path)
                if generated_report_css_path is not None and generated_report_css_path.exists()
                else None
            ),
            "authoring_report_py_work_path": (
                str(scaffold_job_attempt_report_path)
                if scaffold_job_attempt_report_path.exists()
                else None
            ),
            "authoring_report_run_artifact_path": (
                str(report_run_path)
                if report_run_path is not None and report_run_path.exists()
                else None
            ),
            "authoring_component_artifact_paths": [],
            "model_debug_artifact_paths": list(persisted_model_debug_artifact_paths),
            "report_materialization_debug_artifact_paths": list(
                persisted_materialization_debug_artifact_paths
            ),
            "materialization_error": materialization_error or None,
            "compile_failure": compile_failure if isinstance(compile_failure, dict) else None,
            "runtime_failure": runtime_payload or None,
            "tokens_in": result_tokens_in,
            "tokens_out": result_tokens_out,
            "timeout_seconds_used": int(orchestrator_timeout_seconds),
            "timeout_profile": timeout_profile,
            "_duration_ms": result.duration_ms,
            "_retries_used": retry_index,
            "diagnostics": {
                "report_py_present": bool(report_py_present),
                "component_count": int(component_count),
                "generated_html_exists": bool(
                    generated_report_html_path is not None and generated_report_html_path.exists()
                ),
                "generated_css_exists": bool(
                    generated_report_css_path is not None and generated_report_css_path.exists()
                ),
                "report_run_exists": bool(
                    report_run_path is not None and report_run_path.exists()
                ),
                "materialization_error": materialization_error or "",
                "compile_failure": compile_failure if isinstance(compile_failure, dict) else None,
                "runtime_failure": runtime_payload or None,
                "authoring_integrity": integrity_obj if integrity_obj else None,
            },
        }
        _complete_task(
            task,
            success=False,
            error=message,
            metrics={
                "ok": False,
                "provider": orchestrator_provider,
                "model": model,
                "transport": orchestrator_transport,
                "retries_used": retry_index,
                "timeout_seconds_used": int(orchestrator_timeout_seconds),
                "timeout_profile": timeout_profile,
                "authoring_blocked_reason": reason,
                "authoring_metric_gaming_suspected": bool(
                    integrity_obj.get("metric_gaming_suspected")
                ),
                "report_py_present": bool(report_py_present),
                "component_count": int(component_count),
                "compile_failure": compile_failure if isinstance(compile_failure, dict) else None,
                "runtime_failure": runtime_payload or None,
                "model_debug_artifact_count": len(persisted_model_debug_artifact_paths),
                "report_materialization_debug_artifact_count": len(
                    persisted_materialization_debug_artifact_paths
                ),
            },
            result_payload=result_payload,
        )
        AuditEvent.objects.create(
            event_name="task.failed",
            job=job,
            attempt=attempt,
            task=task,
            status=task.status,
            severity="error",
            payload={
                "message": message,
                "stage": stage,
                "task_name": task_name,
                "idempotency_key": idempotency_key,
                "retries_used": retry_index,
                "max_retries": max_retries,
                "provider": orchestrator_provider,
                "model": model,
                "transport": orchestrator_transport,
                "timeout_seconds_used": int(orchestrator_timeout_seconds),
                "timeout_profile": timeout_profile,
                "authoring_blocked_reason": reason,
                "authoring_metric_gaming_suspected": bool(
                    integrity_obj.get("metric_gaming_suspected")
                ),
                "authoring_metric_gaming_reason_codes": list(
                    integrity_obj.get("reason_codes") or []
                )[:8],
                "materialization_error": materialization_error or "",
                "compile_failure": compile_failure if isinstance(compile_failure, dict) else None,
                "runtime_failure": runtime_payload or None,
                "model_debug_artifact_paths": list(persisted_model_debug_artifact_paths),
                "report_materialization_debug_artifact_paths": list(
                    persisted_materialization_debug_artifact_paths
                ),
            },
        )
        _record_attempt_manifest_stage_summary(
            job=job,
            attempt=attempt,
            stage=stage,
            summary={
                "ok": False,
                "provider": orchestrator_provider,
                "model": model,
                "authoring_generated": False,
                "authoring_blocked_reason": reason,
                "authoring_integrity_artifact_path": authoring_integrity_artifact_path,
                "authoring_metric_gaming_suspected": bool(
                    integrity_obj.get("metric_gaming_suspected")
                ),
                "authoring_metric_gaming_reason_codes": list(
                    integrity_obj.get("reason_codes") or []
                )[:8],
                "attempt_manifest_path": str(_attempt_manifest_path(job, attempt)),
                "model_debug_artifact_paths": list(persisted_model_debug_artifact_paths),
                "report_materialization_debug_artifact_paths": list(
                    persisted_materialization_debug_artifact_paths
                ),
                "runtime_failure": runtime_payload or None,
            },
        )
        return result_payload

    for retry_index in range(0, max_retries + 1):
        authoring_integrity_payload: dict[str, Any] | None = None
        authoring_integrity_artifact_path = None
        orchestrator_timeout_seconds = min(
            orchestrator_timeout_max,
            orchestrator_timeout_first_attempt
            + (retry_index * orchestrator_timeout_retry_bonus),
        )
        if orchestrator_provider == "codex":
            codex_timeout_env_key = (
                "THE_LIBRARIAN_CODEX_LIBRARIAN_TIMEOUT_MIN_SEC"
                if owner_is_librarian
                else "THE_LIBRARIAN_CODEX_ORCHESTRATOR_TIMEOUT_MIN_SEC"
            )
            codex_timeout_default = 600 if owner_is_librarian else 180
            codex_timeout_floor = _env_int(
                codex_timeout_env_key,
                codex_timeout_default,
                minimum=60,
                maximum=orchestrator_timeout_max,
            )
            orchestrator_timeout_seconds = max(
                int(orchestrator_timeout_seconds),
                int(codex_timeout_floor),
            )
        profile_index = 0 if veracity_remediation_context else min(retry_index, len(preview_profiles) - 1)
        preview_pages, preview_chars = preview_profiles[profile_index]
        source_preview_text = _preview_for_profile(preview_pages, preview_chars)
        source_pdf_page_snapshots = _snapshots_for_pages(preview_pages)
        scaffold_context = _build_fullbleed_accessibility_scaffold_reference()
        scaffold_context["runtime_fixture_dir"] = scaffold_destination
        try:
            codex_debug_dir = (
                work_dir / f"{artifact_name_prefix}.codex_debug.retry_{retry_index + 1}"
            )
            if orchestrator_provider == "codex":
                _register_attempt_manifest_runtime_paths(
                    job=job,
                    attempt=attempt,
                    records=[
                        {
                            "path": str(codex_debug_dir),
                            "kind": "dir",
                            "scope": "attempt",
                            "label": f"model_debug_retry_{retry_index + 1}_dir",
                        }
                    ],
                )
            orchestrator_context = {
                "job_id": str(job.id),
                "attempt_id": str(attempt.id),
                "attempt_number": int(attempt.attempt_number),
                "orchestrator_work_dir": orchestrator_work_dir,
                "cli_workdir": orchestrator_work_dir,
                "source_pdf_path": prompt_source_path,
                "source_pdf_path_native": source_pdf_path,
                "source_pdf_preview_text": source_preview_text,
                "source_pdf_preview_present": bool(source_preview_text),
                "source_pdf_preview_pages": preview_pages,
                "source_pdf_preview_char_budget": preview_chars,
                "source_pdf_page_snapshots": source_pdf_page_snapshots,
                "text_and_look_pass": compact_text_and_look,
                "visual_blueprint": compact_visual_blueprint,
                "visual_asset_candidates": compact_visual_asset_candidates,
                "fullbleed_markup_guide": FULLBLEED_ACCESSIBILITY_MARKUP_GUIDE,
                "source_pdf_page_count": source_page_count,
                "analysis_payload": compact_analysis_payload,
                "fullbleed_accessibility_scaffold": scaffold_context,
                "fullbleed_scaffold_command": str(scaffold_context.get("command") or ""),
                "fullbleed_scaffold_destination": scaffold_destination,
                "scaffold_library_workspace": scaffold_workspace_context,
                "scaffold_job_report_dir": str(scaffold_job_report_dir),
                "scaffold_job_report_py": str(scaffold_job_report_path),
                "scaffold_job_authoring_dir": str(scaffold_job_attempt_dir),
                "scaffold_job_authoring_py": str(scaffold_job_attempt_report_path),
                "scaffold_job_report_seed_snippet": scaffold_report_seed_snippet,
                "scaffold_job_data_json": scaffold_report_data_path,
                "scaffold_job_layout_json": scaffold_report_layout_path,
                "scaffold_job_visual_map_json": scaffold_report_visual_map_path,
                "scaffold_job_visual_assets_json": scaffold_report_visual_assets_path,
                "orchestrator_delegate_contract": delegation_contract,
                "orchestrator_iteration": int(retry_index + 1),
                "orchestrator_max_iterations": int(max_retries + 1),
                "orchestrator_timeout_seconds": int(orchestrator_timeout_seconds),
                "orchestrator_timeout_profile": timeout_profile,
                "veracity_remediation": veracity_remediation_context,
                "authoring_failure_context": authoring_failure_context,
                "attempt_feedback_present": bool(compact_attempt_feedback),
                "attempt_feedback": compact_attempt_feedback,
            }
            if orchestrator_provider == "codex":
                system_prompt, user_prompt = ClaudeOrchestratorRunner._build_prompts(
                    orchestrator_context
                )
                result = runner.run(
                    prompt=f"{system_prompt}\n\n{user_prompt}",
                    context=None,
                    image_paths=authoring_image_paths,
                    stage=stage,
                    task_id=str(task.id),
                    job_id=str(job.id),
                    attempt_id=str(attempt.id),
                    timeout_seconds=orchestrator_timeout_seconds,
                    workdir=Path(orchestrator_work_dir),
                    debug_dir=codex_debug_dir,
                )
            else:
                result = runner.run(
                    context=orchestrator_context,
                    stage=stage,
                    task_id=str(task.id),
                    job_id=str(job.id),
                    attempt_id=str(attempt.id),
                    max_tokens=3000,
                    timeout_seconds=orchestrator_timeout_seconds,
                )
        except (ClaudeRunnerError, CodexRunnerError) as exc:
            if orchestrator_provider == "codex":
                _persist_model_debug_bundle(
                    debug_bundle=getattr(exc, "debug_bundle", None),
                    retry_index=retry_index,
                )
            timeout_error = "timed out" in str(exc).strip().lower()
            if retry_index < max_retries:
                retry_number = retry_index + 1
                delay_seconds = _retry_delay_seconds(
                    retry_number=retry_number,
                    backoff_seconds=backoff_seconds,
                    backoff_multiplier=backoff_multiplier,
                )
                next_retry = utc_now() + timedelta(seconds=delay_seconds)
                _mark_task_retry(
                    task,
                    retry_count=retry_number,
                    max_retries=max_retries,
                    next_retry_at=next_retry,
                    error=str(exc),
                )
                AuditEvent.objects.create(
                    event_name="task.retrying",
                    job=job,
                    attempt=attempt,
                    task=task,
                    status=task.status,
                    severity="warn",
                    payload={
                        "stage": stage,
                        "task_name": task_name,
                        "idempotency_key": idempotency_key,
                        "retry_count": retry_number,
                        "max_retries": max_retries,
                        "next_retry_at": next_retry.replace(microsecond=0).isoformat(),
                        "timeout_seconds_used": int(orchestrator_timeout_seconds),
                        "timeout_error": bool(timeout_error),
                        "timeout_profile": timeout_profile,
                        "message": str(exc),
                    },
                )
                continue

            _complete_task(
                task,
                success=False,
                error=str(exc),
                metrics={
                    "ok": False,
                    "provider": orchestrator_provider,
                    "model": model,
                    "transport": orchestrator_transport,
                    "retries_used": retry_index,
                    "timeout_seconds_used": int(orchestrator_timeout_seconds),
                    "timeout_profile": timeout_profile,
                    "timeout_error": bool(timeout_error),
                },
            )
            mark_attempt_failed(job, attempt, message=str(exc))
            AuditEvent.objects.create(
                event_name="task.failed",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="error",
                payload={
                    "message": str(exc),
                    "stage": stage,
                    "task_name": task_name,
                    "idempotency_key": idempotency_key,
                    "retries_used": retry_index,
                    "max_retries": max_retries,
                    "provider": orchestrator_provider,
                    "model": model,
                    "transport": orchestrator_transport,
                    "timeout_seconds_used": int(orchestrator_timeout_seconds),
                    "timeout_profile": timeout_profile,
                    "timeout_error": bool(timeout_error),
                },
            )
            raise

        result_tokens_in = int(getattr(result, "input_tokens", 0) or 0)
        result_tokens_out = int(getattr(result, "output_tokens", 0) or 0)
        if orchestrator_provider == "codex":
            _persist_model_debug_bundle(
                debug_bundle=getattr(result, "debug_bundle", None),
                retry_index=retry_index,
            )
        report_py_text, authoring_file_entries = _extract_orchestrator_report_authoring(
            result.payload,
            raw_text=result.raw_text,
        )
        report_py_clean = _normalize_model_source_text(report_py_text).strip()
        if report_py_clean and not report_py_clean.endswith("\n"):
            report_py_clean = report_py_clean + "\n"

        execution_snapshot = _refresh_scaffold_attempt_workspace(
            job_report_dir=scaffold_job_report_dir,
            attempt_dir=scaffold_job_attempt_dir,
            copy_job_local_modules=False,
        )
        authoring_root_text = str(execution_snapshot.get("attempt_dir") or "").strip()
        authoring_report_py_text = str(
            execution_snapshot.get("report_py_path") or ""
        ).strip()
        authoring_root_dir = (
            Path(authoring_root_text) if authoring_root_text else scaffold_job_attempt_dir
        )
        authoring_report_py_path = (
            Path(authoring_report_py_text)
            if authoring_report_py_text
            else scaffold_job_attempt_report_path
        )
        authored_report_file_paths: list[Path] = []
        scaffold_root = Path(str(scaffold_workspace_context.get("root") or "").strip())
        if not scaffold_root:
            scaffold_root = _scaffold_library_root()
        if report_py_clean:
            authoring_report_py_path.parent.mkdir(parents=True, exist_ok=True)
            authoring_report_py_path.write_text(report_py_clean, encoding="utf-8")
        for entry in authoring_file_entries:
            rel_path = _normalize_authoring_relative_path(str(entry.get("path") or ""))
            if not rel_path:
                continue
            destination = authoring_root_dir / rel_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            normalized_content = _normalize_model_source_text(str(entry.get("content") or ""))
            destination.write_text(
                normalized_content,
                encoding="utf-8",
            )
            authored_report_file_paths.append(destination)

        generated_report_html_path: Path | None = None
        generated_report_css_path: Path | None = None
        report_run_path: Path | None = None
        authoring_html = ""
        authoring_css = ""
        report_materialization = _materialize_scaffold_job_report_authoring(
            scaffold_bundle_context={
                "job_report_path": str(authoring_report_py_path),
                "job_report_attempt_dir": str(scaffold_job_attempt_dir),
                "job_report_source_dir": str(scaffold_job_report_dir),
                "scaffold_library_root": str(scaffold_root),
                "attempt_workspace_already_refreshed": True,
            },
            execution_label=f"iteration_{retry_index + 1}",
        )
        _persist_materialization_debug(
            materialization_result=report_materialization,
            retry_index=retry_index,
        )
        if isinstance(report_materialization, dict) and report_materialization.get("ok"):
            generated_report_html_path = Path(
                str(report_materialization.get("html_path") or "").strip()
            )
            generated_report_css_path = Path(
                str(report_materialization.get("css_path") or "").strip()
            )
            report_run_text = str(report_materialization.get("run_report_path") or "").strip()
            report_run_path = Path(report_run_text) if report_run_text else None
            if (
                generated_report_html_path.exists()
                and generated_report_css_path.exists()
            ):
                authoring_html = _sanitize_orchestrator_html(
                    generated_report_html_path.read_text(encoding="utf-8")
                )
                authoring_css = _append_parity_density_css(
                    generated_report_css_path.read_text(encoding="utf-8"),
                    page_count_delta=_to_int(page_count_delta),
                )
                generated_report_css_path.write_text(authoring_css, encoding="utf-8")
        materialization_error = (
            str(report_materialization.get("error") or "").strip()
            if isinstance(report_materialization, dict)
            else ""
        )
        compile_failure = (
            report_materialization.get("compile_failure")
            if isinstance(report_materialization, dict)
            and isinstance(report_materialization.get("compile_failure"), dict)
            else None
        )
        runtime_failure = (
            report_materialization.get("runtime_failure")
            if isinstance(report_materialization, dict)
            and isinstance(report_materialization.get("runtime_failure"), dict)
            else None
        )
        starter_report_detected = bool(
            report_py_clean
            and _is_starter_scaffold_report_py(
                report_py_text=report_py_clean,
                job_id=str(job.id),
                source_pdf_path=str(source_pdf_path),
            )
        )
        starter_output_detected = bool(
            authoring_html and _looks_like_starter_scaffold_output(authoring_html)
        )
        starter_scaffold_rejected = bool(
            starter_report_detected
            or (starter_output_detected and len(authored_report_file_paths) <= 0)
        )
        if starter_scaffold_rejected:
            AuditEvent.objects.create(
                event_name=f"{authoring_event_prefix}.report_authoring_starter_rejected",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="warn",
                payload={
                    "stage": stage,
                    "task_name": task_name,
                    "starter_report_detected": bool(starter_report_detected),
                    "starter_output_detected": bool(starter_output_detected),
                    "report_py_path": str(authoring_report_py_path),
                    "component_file_count": int(len(authored_report_file_paths)),
                },
            )
            # Reject untouched starter output so retry feedback can push real parity edits.
            report_py_clean = ""
            authoring_html = ""
            authoring_css = ""
            authoring_failure_context = _build_authoring_failure_context(
                reason="starter_scaffold_unchanged",
                retry_index=retry_index,
                max_retries=max_retries,
                materialization_error=materialization_error,
                runtime_failure=runtime_failure,
            )
            if retry_index < max_retries:
                continue
            return _finish_missing_authoring_task(
                reason="starter_scaffold_unchanged",
                retry_index=retry_index,
                generated_report_html_path=generated_report_html_path,
                generated_report_css_path=generated_report_css_path,
                report_run_path=report_run_path,
                component_count=len(authored_report_file_paths),
                report_py_present=bool(report_py_clean),
                materialization_error=materialization_error,
                runtime_failure=runtime_failure,
            )
        if compile_failure:
            AuditEvent.objects.create(
                event_name=f"{authoring_event_prefix}.report_authoring_invalid_python",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="warn",
                payload={
                    "stage": stage,
                    "task_name": task_name,
                    "has_report_py": bool(report_py_clean),
                    "report_py_path": str(authoring_report_py_path),
                    "component_file_count": int(len(authored_report_file_paths)),
                    "materialization_error": materialization_error,
                    "compile_failure": compile_failure,
                },
            )
            authoring_failure_context = _build_authoring_failure_context(
                reason="invalid_authored_python",
                retry_index=retry_index,
                max_retries=max_retries,
                materialization_error=materialization_error,
                compile_failure=compile_failure,
                runtime_failure=runtime_failure,
            )
            if retry_index < max_retries:
                continue
            return _finish_missing_authoring_task(
                reason="invalid_authored_python",
                retry_index=retry_index,
                generated_report_html_path=generated_report_html_path,
                generated_report_css_path=generated_report_css_path,
                report_run_path=report_run_path,
                component_count=len(authored_report_file_paths),
                report_py_present=bool(report_py_clean),
                materialization_error=materialization_error,
                compile_failure=compile_failure,
                runtime_failure=runtime_failure,
            )
        if not report_py_clean or not authoring_html or not authoring_css:
            runtime_reason = (
                str(runtime_failure.get("reason_code") or "").strip()
                if isinstance(runtime_failure, dict)
                else ""
            )
            failure_reason = runtime_reason or "report_authoring_missing"
            failure_event_name = (
                f"{authoring_event_prefix}.report_authoring_runtime_failure"
                if runtime_failure
                else f"{authoring_event_prefix}.report_authoring_missing"
            )
            AuditEvent.objects.create(
                event_name=failure_event_name,
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="warn",
                payload={
                    "stage": stage,
                    "task_name": task_name,
                    "has_report_py": bool(report_py_clean),
                    "report_py_path": str(authoring_report_py_path),
                    "component_file_count": int(len(authored_report_file_paths)),
                    "materialization_ok": bool(
                        isinstance(report_materialization, dict)
                        and report_materialization.get("ok")
                    ),
                    "materialization_error": materialization_error,
                    "runtime_failure": runtime_failure if isinstance(runtime_failure, dict) else None,
                },
            )
            authoring_failure_context = _build_authoring_failure_context(
                reason=failure_reason,
                retry_index=retry_index,
                max_retries=max_retries,
                materialization_error=materialization_error,
                compile_failure=compile_failure,
                runtime_failure=runtime_failure,
            )
            if retry_index < max_retries:
                continue
            return _finish_missing_authoring_task(
                reason=failure_reason,
                retry_index=retry_index,
                generated_report_html_path=generated_report_html_path,
                generated_report_css_path=generated_report_css_path,
                report_run_path=report_run_path,
                component_count=len(authored_report_file_paths),
                report_py_present=bool(report_py_clean),
                materialization_error=materialization_error,
                compile_failure=compile_failure,
                runtime_failure=runtime_failure,
            )

        authoring_integrity_payload = _analyze_authoring_integrity(
            report_py_text=report_py_clean,
            authoring_file_entries=authoring_file_entries,
            authoring_html=authoring_html,
            authoring_css=authoring_css,
        )
        authoring_integrity_payload["job_id"] = str(job.id)
        authoring_integrity_payload["attempt_id"] = str(attempt.id)
        authoring_integrity_payload["stage"] = stage
        integrity_path = (
            work_dir / f"{artifact_name_prefix}.integrity.iteration_{retry_index + 1}.json"
        )
        _write_json(integrity_path, authoring_integrity_payload)
        integrity_artifact = _persist_artifact(
            attempt=attempt,
            stage=stage,
            source_path=integrity_path,
            destination_key=(
                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{integrity_path.name}"
            ),
            artifact_store=artifact_store,
            metadata={"source": "authoring_integrity", "provider": "control_plane"},
        )
        authoring_integrity_artifact_path = integrity_artifact.path
        if bool(authoring_integrity_payload.get("metric_gaming_suspected")):
            AuditEvent.objects.create(
                event_name=f"{authoring_event_prefix}.integrity.blocked",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="warn",
                payload={
                    "stage": stage,
                    "task_name": task_name,
                    "artifact_path": authoring_integrity_artifact_path,
                    "reason_codes": list(authoring_integrity_payload.get("reason_codes") or []),
                    "runtime_preview_reference_count": int(
                        authoring_integrity_payload.get("runtime_preview_reference_count") or 0
                    ),
                    "full_page_facsimile_detected": bool(
                        authoring_integrity_payload.get("full_page_facsimile_detected")
                    ),
                    "hidden_text_overlay_detected": bool(
                        authoring_integrity_payload.get("hidden_text_overlay_detected")
                    ),
                },
            )
            authoring_failure_context = _build_authoring_failure_context(
                reason="authoring_metric_gaming_detected",
                retry_index=retry_index,
                max_retries=max_retries,
                integrity_payload=authoring_integrity_payload,
            )
            if retry_index < max_retries:
                continue
            return _finish_missing_authoring_task(
                reason="authoring_metric_gaming_detected",
                retry_index=retry_index,
                generated_report_html_path=generated_report_html_path,
                generated_report_css_path=generated_report_css_path,
                report_run_path=report_run_path,
                component_count=len(authored_report_file_paths),
                report_py_present=bool(report_py_clean),
                integrity_payload=authoring_integrity_payload,
            )

        text_and_look_veracity_payload = _evaluate_text_and_look_veracity(
            authoring_html=authoring_html,
            text_and_look_pass=text_and_look_full,
        )
        llm_spotcheck_payload: dict[str, Any] | None = None
        can_run_llm_spotcheck = bool(
            authoring_html
            and isinstance(compact_text_and_look.get("spot_checks"), list)
            and len(compact_text_and_look.get("spot_checks") or []) >= 2
        )
        if can_run_llm_spotcheck:
            try:
                spotcheck_context = {
                    "orchestrator_mode": "text_and_look_spotcheck",
                    "job_id": str(job.id),
                    "attempt_id": str(attempt.id),
                    "source_pdf_path": prompt_source_path,
                    "text_and_look_pass": compact_text_and_look,
                    "authoring_text_preview": _html_text_for_veracity(
                        authoring_html, max_chars=12000
                    ),
                    "authoring_page_previews": _build_authoring_page_previews_for_spotcheck(
                        authoring_html
                    ),
                }
                if orchestrator_provider == "codex":
                    system_prompt, user_prompt = ClaudeOrchestratorRunner._build_prompts(
                        spotcheck_context
                    )
                    llm_spotcheck_result = runner.run(
                        prompt=f"{system_prompt}\n\n{user_prompt}",
                        context=None,
                        stage=stage,
                        task_id=f"{task.id}_spotcheck_{retry_index}",
                        job_id=str(job.id),
                        attempt_id=str(attempt.id),
                        timeout_seconds=max(90, min(orchestrator_timeout_seconds, 240)),
                        workdir=Path(orchestrator_work_dir),
                        debug_dir=(
                            work_dir
                            / f"{artifact_name_prefix}.spotcheck.codex_debug.retry_{retry_index + 1}"
                        ),
                    )
                else:
                    llm_spotcheck_result = runner.run(
                        context=spotcheck_context,
                    stage=stage,
                    task_id=f"{task.id}_spotcheck_{retry_index}",
                    job_id=str(job.id),
                    attempt_id=str(attempt.id),
                    max_tokens=1400,
                        timeout_seconds=max(90, min(orchestrator_timeout_seconds, 240)),
                    )
                llm_spotcheck_payload = _normalize_text_and_look_llm_spotcheck(
                    raw_payload=llm_spotcheck_result.payload,
                    raw_text=llm_spotcheck_result.raw_text,
                )
            except (ClaudeRunnerError, CodexRunnerError) as exc:
                llm_spotcheck_payload = {
                    "summary": f"LLM spot-check unavailable: {exc}",
                    "verdict": "needs_review",
                    "confidence": 0.0,
                    "checks": [],
                    "error": str(exc),
                }

        veracity_enforced = False
        ocr_deterministic_ok = bool(text_and_look_veracity_payload.get("deterministic_ok"))
        page_count_ok = bool(text_and_look_veracity_payload.get("page_count_ok"))
        llm_verdict = (
            str(llm_spotcheck_payload.get("verdict") or "").strip().lower()
            if isinstance(llm_spotcheck_payload, dict)
            else ""
        )
        llm_ok = llm_verdict in {"pass", "insufficient_evidence", ""}
        combined_veracity_ok = bool(page_count_ok and llm_ok)
        text_and_look_veracity_payload["llm_spotcheck"] = llm_spotcheck_payload or {
            "summary": "LLM spot-check skipped (insufficient deterministic spot-check anchors).",
            "verdict": "insufficient_evidence",
            "confidence": 0.0,
            "checks": [],
        }
        text_and_look_veracity_payload["ocr_deterministic_gate_used"] = False
        text_and_look_veracity_payload["ocr_deterministic_ok"] = ocr_deterministic_ok
        text_and_look_veracity_payload["combined_ok"] = combined_veracity_ok
        text_and_look_veracity_payload["enforced"] = veracity_enforced
        text_and_look_veracity_payload["enforcement_reason"] = (
            "advisory_preverify_pdf_iteration"
        )
        veracity_path = (
            work_dir
            / f"{artifact_name_prefix}.text_and_look_veracity.iteration_{retry_index + 1}.json"
        )
        _write_json(veracity_path, text_and_look_veracity_payload)
        veracity_artifact = _persist_artifact(
            attempt=attempt,
            stage=stage,
            source_path=veracity_path,
            destination_key=(
                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{veracity_path.name}"
            ),
            artifact_store=artifact_store,
            metadata={"source": "text_and_look_veracity", "provider": "control_plane"},
        )
        text_and_look_veracity_artifact_path = veracity_artifact.path
        if not combined_veracity_ok:
            veracity_remediation_context = _build_veracity_remediation_context(
                veracity_payload=text_and_look_veracity_payload,
                retry_index=retry_index,
                max_retries=max_retries,
            )
            AuditEvent.objects.create(
                event_name=f"{authoring_event_prefix}.veracity.advisory",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="warn",
                payload={
                    "stage": stage,
                    "task_name": task_name,
                    "required_spot_checks": int(
                        text_and_look_veracity_payload.get("required_spot_checks") or 0
                    ),
                    "matched_spot_checks": int(
                        text_and_look_veracity_payload.get("matched_spot_checks") or 0
                    ),
                    "match_ratio": _to_float(text_and_look_veracity_payload.get("match_ratio")),
                    "page_count_ok": bool(text_and_look_veracity_payload.get("page_count_ok")),
                    "llm_verdict": llm_verdict or "",
                    "llm_confidence": (
                        _to_float((llm_spotcheck_payload or {}).get("confidence"))
                        if isinstance(llm_spotcheck_payload, dict)
                        else None
                    ),
                    "remediation_context": veracity_remediation_context,
                    "verify_will_still_run": True,
                },
            )
        authoring_failure_context = None

        try:
            plan_payload = _normalize_orchestrator_plan_payload(
                raw_payload=result.payload,
                job=job,
                attempt=attempt,
                provider=orchestrator_provider,
                model=model,
                source_pdf_path=source_pdf_path,
                analysis_payload=analysis_payload,
                tokens_in=result_tokens_in,
                tokens_out=result_tokens_out,
                raw_text=result.raw_text,
                authoring_html=authoring_html,
                authoring_css=authoring_css,
            )
            plan_path = work_dir / f"{artifact_name_prefix}.plan.json"
            _write_json(plan_path, plan_payload)
            artifact = _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=plan_path,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{plan_path.name}"
                ),
                artifact_store=artifact_store,
                schema_id="org.the_librarian.orchestrator_plan.v1",
                metadata={
                    "provider": orchestrator_provider,
                    "model": model,
                    "transport": orchestrator_transport,
                },
            )
            authoring_generated = bool(report_py_clean and authoring_html and authoring_css)
            authoring_html_work_path = ""
            authoring_css_work_path = ""
            authoring_html_artifact_path = ""
            authoring_css_artifact_path = ""
            authoring_report_py_work_path = (
                str(authoring_report_py_path) if authoring_report_py_path.exists() else ""
            )
            authoring_report_py_artifact_path = ""
            authoring_component_artifact_paths: list[str] = []
            authoring_report_run_artifact_path = ""
            if authoring_report_py_path.exists():
                report_py_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=stage,
                    source_path=authoring_report_py_path,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/report.py"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "source": authoring_source_label,
                        "provider": orchestrator_provider,
                        "model": model,
                        "transport": orchestrator_transport,
                        "artifact_type": "report_py",
                    },
                )
                authoring_report_py_artifact_path = report_py_artifact.path
            for component_path in authored_report_file_paths:
                if not component_path.exists() or not component_path.is_file():
                    continue
                try:
                    relative_component = (
                        component_path.resolve().relative_to(authoring_root_dir.resolve()).as_posix()
                    )
                except Exception:
                    relative_component = component_path.name
                component_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=stage,
                    source_path=component_path,
                    destination_key=(
                        "jobs/"
                        f"{job.id}/attempts/{attempt.attempt_number}/{stage}/scaffold_job_report/{relative_component}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "source": authoring_source_label,
                        "provider": orchestrator_provider,
                        "model": model,
                        "transport": orchestrator_transport,
                        "artifact_type": "scaffold_component",
                    },
                )
                authoring_component_artifact_paths.append(component_artifact.path)
            if report_run_path is not None and report_run_path.exists() and report_run_path.is_file():
                report_run_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=stage,
                    source_path=report_run_path,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{report_run_path.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "source": authoring_source_label,
                        "provider": orchestrator_provider,
                        "model": model,
                        "transport": orchestrator_transport,
                        "artifact_type": "report_run",
                    },
                )
                authoring_report_run_artifact_path = report_run_artifact.path
            if authoring_generated:
                authored_html_path = work_dir / "document.orchestrated.html"
                authored_css_path = work_dir / "document.orchestrated.css"
                authored_html_path.write_text(authoring_html, encoding="utf-8")
                authored_css_path.write_text(authoring_css, encoding="utf-8")
                authored_html_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=stage,
                    source_path=authored_html_path,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{authored_html_path.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "source": authoring_source_label,
                        "provider": orchestrator_provider,
                        "model": model,
                        "transport": orchestrator_transport,
                    },
                )
                authored_css_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=stage,
                    source_path=authored_css_path,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{authored_css_path.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "source": authoring_source_label,
                        "provider": orchestrator_provider,
                        "model": model,
                        "transport": orchestrator_transport,
                    },
                )
                authoring_html_work_path = str(authored_html_path)
                authoring_css_work_path = str(authored_css_path)
                authoring_html_artifact_path = authored_html_artifact.path
                authoring_css_artifact_path = authored_css_artifact.path
            authoring_blocked_reason = ""
            if starter_scaffold_rejected:
                authoring_blocked_reason = "starter_scaffold_unchanged"
            result_payload = {
                "ok": True,
                "authoring_owner": owner_text,
                "provider": orchestrator_provider,
                "model": model,
                "transport": orchestrator_transport,
                "feedback_artifact_path": feedback_artifact_path,
                "text_and_look_artifact_path": text_and_look_artifact_path,
                "text_and_look_veracity_artifact_path": text_and_look_veracity_artifact_path,
                "visual_blueprint_artifact_path": visual_blueprint_artifact_path,
                "visual_asset_candidates_artifact_path": visual_asset_candidates_artifact_path,
                "authoring_integrity_artifact_path": authoring_integrity_artifact_path,
                "authoring_metric_gaming_suspected": bool(
                    authoring_integrity_payload.get("metric_gaming_suspected")
                )
                if isinstance(authoring_integrity_payload, dict)
                else False,
                "authoring_metric_gaming_reason_codes": list(
                    authoring_integrity_payload.get("reason_codes") or []
                )[:8]
                if isinstance(authoring_integrity_payload, dict)
                else [],
                "text_and_look_veracity_ok": combined_veracity_ok,
                "authoring_blocked_reason": authoring_blocked_reason,
                "artifact_path": artifact.path,
                "schema": plan_payload["schema"],
                "next_stage_recommendation": plan_payload["next_stage_recommendation"],
                "confidence": plan_payload["confidence"],
                "authoring_generated": authoring_generated,
                "authoring_html_work_path": authoring_html_work_path or None,
                "authoring_css_work_path": authoring_css_work_path or None,
                "authoring_html_artifact_path": authoring_html_artifact_path or None,
                "authoring_css_artifact_path": authoring_css_artifact_path or None,
                "authoring_report_py_work_path": authoring_report_py_work_path or None,
                "authoring_report_py_artifact_path": authoring_report_py_artifact_path or None,
                "authoring_report_run_artifact_path": authoring_report_run_artifact_path or None,
                "authoring_component_artifact_paths": authoring_component_artifact_paths,
                "model_debug_artifact_paths": list(persisted_model_debug_artifact_paths),
                "report_materialization_debug_artifact_paths": list(
                    persisted_materialization_debug_artifact_paths
                ),
                "tokens_in": result_tokens_in,
                "tokens_out": result_tokens_out,
                "timeout_seconds_used": int(orchestrator_timeout_seconds),
                "timeout_profile": timeout_profile,
                "_duration_ms": result.duration_ms,
                "_retries_used": retry_index,
                "attempt_manifest_path": str(_attempt_manifest_path(job, attempt)),
            }
            _record_attempt_manifest_stage_summary(
                job=job,
                attempt=attempt,
                stage=stage,
                summary=result_payload,
            )
            _complete_task(
                task,
                success=True,
                metrics={
                    "duration_ms": result.duration_ms,
                    "ok": True,
                    "provider": orchestrator_provider,
                    "model": model,
                    "transport": orchestrator_transport,
                    "attempt_feedback_present": bool(compact_attempt_feedback),
                    "text_and_look_veracity_ok": bool(combined_veracity_ok),
                    "text_and_look_veracity_enforced": bool(veracity_enforced),
                    "authoring_blocked_reason": authoring_blocked_reason,
                    "authoring_metric_gaming_suspected": bool(
                        authoring_integrity_payload.get("metric_gaming_suspected")
                    )
                    if isinstance(authoring_integrity_payload, dict)
                    else False,
                    "starter_scaffold_rejected": bool(starter_scaffold_rejected),
                    "input_tokens": result_tokens_in,
                    "output_tokens": result_tokens_out,
                    "retries_used": retry_index,
                    "timeout_seconds_used": int(orchestrator_timeout_seconds),
                    "timeout_profile": timeout_profile,
                    "model_debug_artifact_count": len(persisted_model_debug_artifact_paths),
                    "report_materialization_debug_artifact_count": len(
                        persisted_materialization_debug_artifact_paths
                    ),
                },
                result_payload=result_payload,
            )
            task.retry_count = retry_index
            task.max_retries = max_retries
            task.save(update_fields=["retry_count", "max_retries", "updated_at"])
            AuditEvent.objects.create(
                event_name="task.completed",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="info",
                payload={
                    "provider": orchestrator_provider,
                    "model": model,
                    "transport": orchestrator_transport,
                    "artifact_path": artifact.path,
                    "feedback_artifact_path": feedback_artifact_path,
                    "schema": plan_payload["schema"],
                    "duration_ms": result.duration_ms,
                    "input_tokens": result_tokens_in,
                    "output_tokens": result_tokens_out,
                    "authoring_generated": authoring_generated,
                    "authoring_blocked_reason": authoring_blocked_reason or None,
                    "starter_scaffold_rejected": bool(starter_scaffold_rejected),
                    "authoring_html_artifact_path": authoring_html_artifact_path or None,
                    "authoring_css_artifact_path": authoring_css_artifact_path or None,
                    "authoring_report_py_artifact_path": authoring_report_py_artifact_path
                    or None,
                    "authoring_component_artifact_count": int(
                        len(authoring_component_artifact_paths)
                    ),
                    "authoring_report_run_artifact_path": authoring_report_run_artifact_path
                    or None,
                    "model_debug_artifact_paths": list(persisted_model_debug_artifact_paths),
                    "report_materialization_debug_artifact_paths": list(
                        persisted_materialization_debug_artifact_paths
                    ),
                    "text_and_look_artifact_path": text_and_look_artifact_path,
                    "text_and_look_veracity_artifact_path": text_and_look_veracity_artifact_path,
                    "visual_blueprint_artifact_path": visual_blueprint_artifact_path,
                    "visual_asset_candidates_artifact_path": visual_asset_candidates_artifact_path,
                    "authoring_integrity_artifact_path": authoring_integrity_artifact_path,
                    "authoring_metric_gaming_suspected": bool(
                        authoring_integrity_payload.get("metric_gaming_suspected")
                    )
                    if isinstance(authoring_integrity_payload, dict)
                    else False,
                    "authoring_metric_gaming_reason_codes": list(
                        authoring_integrity_payload.get("reason_codes") or []
                    )[:8]
                    if isinstance(authoring_integrity_payload, dict)
                    else [],
                    "text_and_look_veracity_ok": bool(combined_veracity_ok),
                    "text_and_look_veracity_enforced": bool(veracity_enforced),
                    "retries_used": retry_index,
                    "timeout_seconds_used": int(orchestrator_timeout_seconds),
                    "timeout_profile": timeout_profile,
                    "idempotency_key": idempotency_key,
                    "attempt_manifest_path": str(_attempt_manifest_path(job, attempt)),
                },
            )
            return result_payload

        except Exception as exc:
            postprocess_error = f"{type(exc).__name__}: {exc}"
            AuditEvent.objects.create(
                event_name=f"{authoring_event_prefix}.postprocess_error",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="error",
                payload={
                    "stage": stage,
                    "task_name": task_name,
                    "message": postprocess_error,
                    "traceback": traceback.format_exc()[:4000],
                    "report_py_path": str(authoring_report_py_path),
                    "generated_html_exists": bool(
                        generated_report_html_path is not None and generated_report_html_path.exists()
                    ),
                    "generated_css_exists": bool(
                        generated_report_css_path is not None and generated_report_css_path.exists()
                    ),
                    "report_run_exists": bool(
                        report_run_path is not None and report_run_path.exists()
                    ),
                },
            )
            return _finish_missing_authoring_task(
                reason="authoring_postprocess_error",
                retry_index=retry_index,
                generated_report_html_path=generated_report_html_path,
                generated_report_css_path=generated_report_css_path,
                report_run_path=report_run_path,
                component_count=len(authored_report_file_paths),
                report_py_present=bool(report_py_clean),
                materialization_error=postprocess_error,
            )

    if orchestrator_provider == "codex":
        raise CodexRunnerError("Unreachable retry loop state for orchestrator task.")
    raise ClaudeRunnerError("Unreachable retry loop state for orchestrator task.")


def execute_phase0_attempt(
    *,
    job: Job,
    source_path: Path,
    runner_binary: str = "fullbleed",
    artifact_store: ArtifactStore | None = None,
    skip_fullbleed: bool = False,
    enforce_compliance: bool = False,
    compliance_warn_needs_review: bool = False,
    enable_orchestrator: bool = False,
    force_model_authoring: bool = False,
    orchestrator_provider: str = "codex-cli",
    orchestrator_model: str = DEFAULT_ORCHESTRATOR_MODEL,
    orchestration_feedback: dict[str, Any] | None = None,
    verify_emit_jit: bool = False,
    max_retries: int = DEFAULT_TASK_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_TASK_BACKOFF_SECONDS,
    backoff_multiplier: float = DEFAULT_TASK_BACKOFF_MULTIPLIER,
) -> dict[str, Any]:
    """
    Executes a single attempt for the current phase-0 stage pipeline:
    ingest -> analysis -> verify.

    Resume behavior:
    - Uses `job.next_stage` checkpoint to determine where to resume.
    - Supported checkpoints are `ingest`, `analysis`, and `verify`.
    """
    artifact_store = artifact_store or get_default_artifact_store()
    checkpoint = job.next_stage or StageName.INGEST
    supported_checkpoints = {
        StageName.INGEST,
        StageName.ANALYSIS,
        StageName.VERIFY,
    }
    if checkpoint not in supported_checkpoints:
        raise ValueError(
            f"Unsupported checkpoint {checkpoint!r}; expected one of {sorted(supported_checkpoints)}"
        )

    attempt = start_attempt(job, stage=checkpoint)
    set_job_checkpoint(
        job=job,
        next_stage=checkpoint,
        blocked_reason="",
        status=JobStatus.RUNNING,
    )

    work_dir = (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    out_pdf_path = work_dir / "verify.output.pdf"
    attempt_manifest_path = _ensure_attempt_manifest(job=job, attempt=attempt)
    _register_attempt_manifest_runtime_paths(
        job=job,
        attempt=attempt,
        records=[
            {
                "path": str(work_dir),
                "kind": "dir",
                "scope": "attempt",
                "label": "attempt_work_dir",
            },
            {
                "path": str(_attempt_runtime_dir(job, attempt)),
                "kind": "dir",
                "scope": "attempt",
                "label": "attempt_root",
            },
            {
                "path": str(source_path.resolve()),
                "kind": "file",
                "scope": "external",
                "label": "source_pdf",
                "cleanup": False,
            },
            {
                "path": str(_job_event_path(job)),
                "kind": "file",
                "scope": "job",
                "label": "job_event_log",
            },
            {
                "path": str(out_pdf_path),
                "kind": "file",
                "scope": "attempt",
                "label": "verify_output_pdf",
            },
        ],
    )
    orchestrator_result: dict[str, Any] | None = None
    orchestrator_error: str | None = None
    authoring_mode = "not_generated"
    cav_generated = False
    authoring_html_artifact_path: str | None = None
    authoring_css_artifact_path: str | None = None
    orchestrator_feedback_artifact_path: str | None = None
    template_overlay_config: dict[str, Any] | None = None
    scaffold_workspace_context: dict[str, Any] | None = None
    scaffold_workspace_manifest_artifact_path: str | None = None
    scaffold_bundle_context: dict[str, Any] | None = None
    scaffold_bundle_manifest_artifact_path: str | None = None
    scaffold_job_report_context: dict[str, Any] | None = None
    scaffold_job_report_run_report_artifact_path: str | None = None
    model_authoring_active = bool(enable_orchestrator or force_model_authoring)
    model_authoring_owner = (
        "orchestrator"
        if bool(enable_orchestrator)
        else ("librarian" if bool(force_model_authoring) else "")
    )
    model_authoring_stage = (
        StageName.ORCHESTRATION
        if model_authoring_owner == "orchestrator"
        else (StageName.REVIEW if model_authoring_owner == "librarian" else "")
    )

    if checkpoint == StageName.INGEST:
        ingest_source_artifact(
            job=job,
            attempt=attempt,
            source_path=source_path,
            artifact_store=artifact_store,
        )
        set_job_checkpoint(
            job=job,
            next_stage=StageName.ANALYSIS,
            blocked_reason="",
            status=JobStatus.RUNNING,
        )

    if skip_fullbleed:
        authoring_mode = "skip_fullbleed"
        cav_generated = False
        attempt.stage = StageName.VERIFY
        attempt.save(update_fields=["stage", "updated_at"])
        mark_attempt_success(job, attempt)
        set_job_checkpoint(
            job=job,
            next_stage=StageName.PUBLISH,
            blocked_reason="",
            status=JobStatus.SUCCEEDED,
        )
        AuditEvent.objects.create(
            event_name="analysis.skipped",
            job=job,
            attempt=attempt,
            status="succeeded",
            severity="warn",
            payload={"reason": "--skip-fullbleed"},
        )
        AuditEvent.objects.create(
            event_name="verify.skipped",
            job=job,
            attempt=attempt,
            status="succeeded",
            severity="warn",
            payload={"reason": "--skip-fullbleed"},
        )
        analysis_payload: dict[str, Any] = {
            "schema": "org.the_librarian.analysis_result.v1",
            "ok": True,
            "skipped": True,
        }
        verify_payload: dict[str, Any] = {
            "schema": "fullbleed.verify_result.v1",
            "ok": True,
            "skipped": True,
        }
    else:
        scaffold_workspace_context = _ensure_scaffold_library_workspace()
        if checkpoint in {StageName.INGEST, StageName.ANALYSIS}:
            attempt.stage = StageName.ANALYSIS
            attempt.save(update_fields=["stage", "updated_at"])
            set_job_checkpoint(
                job=job,
                next_stage=StageName.ANALYSIS,
                blocked_reason="",
                status=JobStatus.RUNNING,
            )
            analysis_payload = run_fullbleed_analysis_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_path),
                work_dir=work_dir,
                stage=StageName.ANALYSIS,
                runner_binary=runner_binary,
                artifact_store=artifact_store,
                enforce_compliance=enforce_compliance,
                max_retries=max_retries,
                backoff_seconds=backoff_seconds,
                backoff_multiplier=backoff_multiplier,
            )

            compliance_ok = True
            if isinstance(analysis_payload.get("compliance"), dict):
                compliance_ok = bool(analysis_payload["compliance"].get("ok"))
            if compliance_warn_needs_review and not compliance_ok:
                reason = (
                    "Compliance returned ok=false and compliance_warn_needs_review is enabled."
                )
                mark_attempt_needs_review(
                    job=job,
                    attempt=attempt,
                    reason=reason,
                    next_stage=StageName.VERIFY,
                )
                verify_payload = {
                    "schema": "fullbleed.verify_result.v1",
                    "ok": False,
                    "skipped": True,
                    "reason": "needs_review",
                }
                attempt.refresh_from_db()
                job.refresh_from_db()
                artifact_count = Artifact.objects.filter(attempt=attempt).count()
                event_count = AuditEvent.objects.filter(job=job).count()
                summary = {
                    "job_id": str(job.id),
                    "job_status": job.status,
                    "job_next_stage": job.next_stage,
                    "job_blocked_reason": job.blocked_reason,
                    "attempt_id": str(attempt.id),
                    "attempt_number": int(attempt.attempt_number),
                    "attempt_status": attempt.status,
                    "attempt_stage": attempt.stage,
                    "artifact_count": artifact_count,
                    "event_count": event_count,
                    "runtime_work_dir": str(work_dir),
                    "attempt_manifest_path": str(attempt_manifest_path),
                    "skip_fullbleed": bool(skip_fullbleed),
                    "review_required": True,
                    "task_max_retries": int(max_retries),
                    "task_backoff_seconds": float(backoff_seconds),
                    "task_backoff_multiplier": float(backoff_multiplier),
                    "analysis_payload_schema": analysis_payload.get("schema"),
                    "analysis_ok": analysis_payload.get("ok"),
                    "analysis_compliance_ok": compliance_ok,
                    "verify_payload_schema": verify_payload.get("schema"),
                    "verify_ok": verify_payload.get("ok"),
                    "quality_gate_status": None,
                    "quality_gate_artifact_path": None,
                    "score_total": None,
                    "score_parity": None,
                    "score_a11y": None,
                    "visual_similarity": None,
                    "text_similarity": None,
                    "source_page_count": None,
                    "output_page_count": None,
                    "verify_output_pdf_path": (
                        str(out_pdf_path) if out_pdf_path.exists() else None
                    ),
                    "render_bundle_generated": bool(out_pdf_path.exists()),
                    "orchestrator_enabled": bool(enable_orchestrator),
                    "model_authoring_enabled": bool(model_authoring_active),
                    "model_authoring_owner": model_authoring_owner or None,
                    "model_authoring_stage": model_authoring_stage or None,
                    "orchestrator_provider": (
                        orchestrator_provider if model_authoring_active else None
                    ),
                    "orchestrator_model": (
                        orchestrator_model if model_authoring_active else None
                    ),
                    "orchestrator_ok": None,
                    "orchestrator_artifact_path": None,
                    "orchestrator_error": orchestrator_error,
                    "orchestrator_feedback_artifact_path": orchestrator_feedback_artifact_path,
                    "authoring_mode": authoring_mode,
                    "cav_generated": cav_generated,
                    "authoring_html_path": authoring_html_artifact_path,
                    "authoring_css_path": authoring_css_artifact_path,
                }
                _record_attempt_manifest_stage_summary(
                    job=job,
                    attempt=attempt,
                    stage="phase0",
                    summary=summary,
                )
                return summary

            if model_authoring_active:
                provider = (orchestrator_provider or "").strip().lower()
                if provider in {"claude", "claude-cli", "claude_cli"}:
                    orchestrator_family = "claude"
                    orchestrator_transport = "cli"
                elif provider in {"claude-api", "claude_api"}:
                    orchestrator_family = "claude"
                    orchestrator_transport = "api"
                elif provider in {"claude-auto", "claude_auto"}:
                    orchestrator_family = "claude"
                    orchestrator_transport = "auto"
                elif provider in {
                    "codex",
                    "codex-cli",
                    "codex_cli",
                    "openai",
                    "openai-codex",
                    "openai_codex",
                }:
                    orchestrator_family = "codex"
                    orchestrator_transport = "cli"
                else:
                    raise ValueError(
                        "Unsupported orchestrator provider "
                        f"{orchestrator_provider!r}; expected one of "
                        "'claude-cli', 'claude-api', 'claude-auto', 'claude', "
                        "'codex-cli', 'codex', 'openai', or 'openai-codex'"
                    )
                attempt.stage = model_authoring_stage or StageName.ORCHESTRATION
                attempt.save(update_fields=["stage", "updated_at"])
                set_job_checkpoint(
                    job=job,
                    next_stage=StageName.VERIFY,
                    blocked_reason="",
                    status=JobStatus.RUNNING,
                )
                try:
                    orchestrator_result = run_claude_orchestrator_task(
                        job=job,
                        attempt=attempt,
                        source_pdf_path=str(source_path),
                        analysis_payload=analysis_payload,
                        work_dir=work_dir,
                        stage=model_authoring_stage or StageName.ORCHESTRATION,
                        artifact_store=artifact_store,
                        provider=orchestrator_family,
                        model=orchestrator_model,
                        transport=orchestrator_transport,
                        codex_cli_binary=os.getenv("CODEX_CLI_BIN", "").strip() or None,
                        codex_effort=os.getenv("CODEX_ORCHESTRATOR_EFFORT", "medium"),
                        authoring_owner=model_authoring_owner or "orchestrator",
                        attempt_feedback=orchestration_feedback,
                        max_retries=max_retries,
                        backoff_seconds=backoff_seconds,
                        backoff_multiplier=backoff_multiplier,
                    )
                    orchestrator_feedback_artifact_path = (
                        str(orchestrator_result.get("feedback_artifact_path"))
                        if isinstance(orchestrator_result, dict)
                        and orchestrator_result.get("feedback_artifact_path")
                        else None
                    )
                except (ClaudeRunnerError, CodexRunnerError) as exc:
                    orchestrator_error = str(exc)
                    orchestrator_result = {
                        "ok": False,
                        "provider": orchestrator_family,
                        "model": orchestrator_model,
                        "transport": orchestrator_transport,
                        "error": orchestrator_error,
                        "authoring_generated": False,
                    }
                    AuditEvent.objects.create(
                        event_name=(
                            "orchestrator.failed"
                            if model_authoring_owner == "orchestrator"
                            else "librarian.authoring.failed"
                        ),
                        job=job,
                        attempt=attempt,
                        status=attempt.status,
                        severity="error",
                        payload={
                            "message": orchestrator_error,
                            "model_authoring_owner": model_authoring_owner or None,
                            "model_authoring_stage": model_authoring_stage or None,
                            "model_authoring_enabled": bool(model_authoring_active),
                        },
                    )

            set_job_checkpoint(
                job=job,
                next_stage=StageName.VERIFY,
                blocked_reason="",
                status=JobStatus.RUNNING,
            )
        else:
            analysis_payload = {
                "schema": "org.the_librarian.analysis_result.v1",
                "ok": True,
                "skipped": True,
                "reason": "resume_from_verify_checkpoint",
            }

        if (
            isinstance(orchestrator_result, dict)
            and bool(orchestrator_result.get("authoring_generated"))
            and orchestrator_result.get("authoring_html_work_path")
            and orchestrator_result.get("authoring_css_work_path")
        ):
            html_path = Path(str(orchestrator_result["authoring_html_work_path"]))
            css_path = Path(str(orchestrator_result["authoring_css_work_path"]))
            authoring_mode = (
                "orchestrator_model"
                if model_authoring_owner == "orchestrator"
                else "librarian_model"
            )
            cav_generated = True
        else:
            blocked_reason = ""
            if orchestrator_error:
                blocked_reason = "orchestrator_error"
            elif (
                isinstance(orchestrator_result, dict)
                and str(orchestrator_result.get("authoring_blocked_reason") or "").strip()
            ):
                blocked_reason = str(
                    orchestrator_result.get("authoring_blocked_reason") or ""
                ).strip()
            else:
                blocked_reason = (
                    "orchestrator_missing_authoring"
                    if model_authoring_active
                    else "orchestrator_disabled"
                )
            if isinstance(orchestrator_result, dict):
                attempt_meta = dict(attempt.metadata or {})
                if orchestrator_result.get("authoring_metric_gaming_suspected") is not None:
                    attempt_meta["authoring_metric_gaming_suspected"] = bool(
                        orchestrator_result.get("authoring_metric_gaming_suspected")
                    )
                if orchestrator_result.get("authoring_metric_gaming_reason_codes") is not None:
                    attempt_meta["authoring_metric_gaming_reason_codes"] = list(
                        orchestrator_result.get("authoring_metric_gaming_reason_codes") or []
                    )[:8]
                if orchestrator_result.get("authoring_integrity_artifact_path"):
                    attempt_meta["authoring_integrity_artifact_path"] = str(
                        orchestrator_result.get("authoring_integrity_artifact_path") or ""
                    ).strip()
                attempt.metadata = attempt_meta
                attempt.save(update_fields=["metadata", "updated_at"])
            if model_authoring_active and force_model_authoring:
                message = (
                    "Model authoring is required but no report.py-generated authoring was produced: "
                    f"{blocked_reason}"
                )
                mark_attempt_failed(job, attempt, message=message)
                raise FullbleedRunnerError(message)
            html_path, css_path, extracted_text_available, fallback_mode = (
                write_stub_authoring_inputs(
                    job=job,
                    attempt=attempt,
                    source_path=source_path,
                    work_dir=work_dir,
                    analysis_payload=analysis_payload,
                    reason=blocked_reason,
                )
            )
            if fallback_mode == "primary_scaffold" and extracted_text_available:
                authoring_mode = "deterministic_scaffold_extracted"
            elif fallback_mode == "primary_scaffold":
                authoring_mode = "primary_scaffold"
            else:
                authoring_mode = (
                    "deterministic_extracted"
                    if extracted_text_available
                    else "template_emergency"
                )
            # Model-authored CAV remains strict: fallback artifacts are diagnostic only.
            cav_generated = bool(extracted_text_available and not model_authoring_active)

        if _template_overlay_enabled() and not model_authoring_active:
            try:
                overlay_config = _build_template_overlay_authoring_inputs(
                    source_path=source_path,
                    analysis_payload=analysis_payload,
                    work_dir=work_dir,
                )
            except Exception as exc:
                overlay_config = None
                AuditEvent.objects.create(
                    event_name="authoring.template_overlay.error",
                    job=job,
                    attempt=attempt,
                    status=attempt.status,
                    severity="warn",
                    payload={"message": str(exc)},
                )
            if isinstance(overlay_config, dict) and overlay_config.get("enabled"):
                template_overlay_config = overlay_config
                html_path = Path(str(overlay_config.get("overlay_html_path") or html_path))
                css_path = Path(str(overlay_config.get("overlay_css_path") or css_path))
                AuditEvent.objects.create(
                    event_name="authoring.template_overlay.enabled",
                    job=job,
                    attempt=attempt,
                    status=attempt.status,
                    severity="info",
                    payload={
                        "source_pdf_path": overlay_config.get("source_pdf_path"),
                        "source_page_count": overlay_config.get("source_page_count"),
                        "semantic_text_page_count": overlay_config.get("semantic_text_page_count"),
                        "overlay_html_path": str(html_path),
                        "overlay_css_path": str(css_path),
                    },
                )

        html_input_artifact = _persist_artifact(
            attempt=attempt,
            stage=StageName.VERIFY,
            source_path=html_path,
            destination_key=(
                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{html_path.name}"
            ),
            artifact_store=artifact_store,
            metadata={"authoring_mode": authoring_mode},
        )
        css_input_artifact = _persist_artifact(
            attempt=attempt,
            stage=StageName.VERIFY,
            source_path=css_path,
            destination_key=(
                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{css_path.name}"
            ),
            artifact_store=artifact_store,
            metadata={"authoring_mode": authoring_mode},
        )
        authoring_html_artifact_path = html_input_artifact.path
        authoring_css_artifact_path = css_input_artifact.path
        if isinstance(scaffold_workspace_context, dict):
            workspace_manifest_candidate = Path(
                str(scaffold_workspace_context.get("manifest_path") or "").strip()
            )
            if workspace_manifest_candidate.exists():
                workspace_manifest_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    source_path=workspace_manifest_candidate,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{workspace_manifest_candidate.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={"scaffold_library": True, "scope": "workspace_manifest"},
                    schema_id="org.the_librarian.scaffold_library_manifest.v1",
                )
                scaffold_workspace_manifest_artifact_path = workspace_manifest_artifact.path
        scaffold_inputs = _build_scaffold_job_inputs(
            source_path=source_path,
            analysis_payload=analysis_payload,
            work_dir=work_dir,
        )
        scaffold_data_artifact_path: str | None = None
        scaffold_layout_artifact_path: str | None = None
        if isinstance(scaffold_inputs, dict) and scaffold_inputs.get("enabled"):
            data_candidate = Path(str(scaffold_inputs.get("data_path") or "").strip())
            layout_candidate = Path(str(scaffold_inputs.get("layout_path") or "").strip())
            if data_candidate.exists():
                data_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    source_path=data_candidate,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{data_candidate.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "authoring_mode": authoring_mode,
                        "scaffold_input": "data",
                    },
                )
                scaffold_data_artifact_path = data_artifact.path
            if layout_candidate.exists():
                layout_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    source_path=layout_candidate,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{layout_candidate.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "authoring_mode": authoring_mode,
                        "scaffold_input": "layout",
                    },
                )
                scaffold_layout_artifact_path = layout_artifact.path
        scaffold_bundle_context = _stage_scaffold_job_bundle(
            job=job,
            attempt=attempt,
            source_path=source_path,
            scaffold_inputs=scaffold_inputs,
            template_overlay_config=template_overlay_config,
            authoring_html_path=html_path,
            authoring_css_path=css_path,
        )
        if isinstance(scaffold_bundle_context, dict):
            bundle_manifest_candidate = Path(
                str(scaffold_bundle_context.get("bundle_manifest_path") or "").strip()
            )
            if bundle_manifest_candidate.exists():
                bundle_manifest_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    source_path=bundle_manifest_candidate,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{bundle_manifest_candidate.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={
                        "authoring_mode": authoring_mode,
                        "scaffold_input": "bundle_manifest",
                        "scaffold_library": True,
                    },
                    schema_id="org.the_librarian.scaffold_job_bundle.v1",
                )
                scaffold_bundle_manifest_artifact_path = bundle_manifest_artifact.path
            if (
                _scaffold_job_report_authoring_enabled()
                and not model_authoring_active
                and authoring_mode != "orchestrator_model"
                and not (
                    isinstance(template_overlay_config, dict)
                    and template_overlay_config.get("enabled")
                )
            ):
                scaffold_job_report_context = _materialize_scaffold_job_report_authoring(
                    scaffold_bundle_context=scaffold_bundle_context,
                )
                if (
                    isinstance(scaffold_job_report_context, dict)
                    and scaffold_job_report_context.get("ok")
                ):
                    report_html = Path(
                        str(scaffold_job_report_context.get("html_path") or "").strip()
                    )
                    report_css = Path(
                        str(scaffold_job_report_context.get("css_path") or "").strip()
                    )
                    if report_html.exists() and report_css.exists():
                        html_path = report_html
                        css_path = report_css
                        authoring_mode = "scaffold_job_report"
                        cav_generated = True
                        html_input_artifact = _persist_artifact(
                            attempt=attempt,
                            stage=StageName.VERIFY,
                            source_path=html_path,
                            destination_key=(
                                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{html_path.name}"
                            ),
                            artifact_store=artifact_store,
                            metadata={
                                "authoring_mode": authoring_mode,
                                "scaffold_input": "job_report_output",
                            },
                        )
                        css_input_artifact = _persist_artifact(
                            attempt=attempt,
                            stage=StageName.VERIFY,
                            source_path=css_path,
                            destination_key=(
                                f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{css_path.name}"
                            ),
                            artifact_store=artifact_store,
                            metadata={
                                "authoring_mode": authoring_mode,
                                "scaffold_input": "job_report_output",
                            },
                        )
                        authoring_html_artifact_path = html_input_artifact.path
                        authoring_css_artifact_path = css_input_artifact.path
                        run_report_candidate = Path(
                            str(
                                scaffold_job_report_context.get("run_report_path")
                                or ""
                            ).strip()
                        )
                        if run_report_candidate.exists():
                            run_report_artifact = _persist_artifact(
                                attempt=attempt,
                                stage=StageName.VERIFY,
                                source_path=run_report_candidate,
                                destination_key=(
                                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{run_report_candidate.name}"
                                ),
                                artifact_store=artifact_store,
                                metadata={
                                    "authoring_mode": authoring_mode,
                                    "scaffold_input": "job_report_run_report",
                                },
                            )
                            scaffold_job_report_run_report_artifact_path = (
                                run_report_artifact.path
                            )
                        AuditEvent.objects.create(
                            event_name="authoring.scaffold_job_report.enabled",
                            job=job,
                            attempt=attempt,
                            status=attempt.status,
                            severity="info",
                            payload={
                                "report_py_path": scaffold_job_report_context.get(
                                    "report_py_path"
                                ),
                                "report_dir": scaffold_job_report_context.get(
                                    "report_dir"
                                ),
                                "html_path": str(html_path),
                                "css_path": str(css_path),
                                "run_report_path": scaffold_job_report_context.get(
                                    "run_report_path"
                                ),
                            },
                        )
                    else:
                        AuditEvent.objects.create(
                            event_name="authoring.scaffold_job_report.error",
                            job=job,
                            attempt=attempt,
                            status=attempt.status,
                            severity="warn",
                            payload={
                                "message": "scaffold job report outputs missing",
                                "report_py_path": scaffold_job_report_context.get(
                                    "report_py_path"
                                )
                                if isinstance(scaffold_job_report_context, dict)
                                else None,
                            },
                        )
                elif isinstance(scaffold_job_report_context, dict):
                    AuditEvent.objects.create(
                        event_name="authoring.scaffold_job_report.error",
                        job=job,
                        attempt=attempt,
                        status=attempt.status,
                        severity="warn",
                        payload={
                            "message": str(
                                scaffold_job_report_context.get("error") or ""
                            ),
                            "report_py_path": scaffold_job_report_context.get(
                                "report_py_path"
                            ),
                            "report_dir": scaffold_job_report_context.get("report_dir"),
                        },
                    )
        template_overlay_binding_artifact_path: str | None = None
        template_overlay_templates_artifact_path: str | None = None
        if isinstance(template_overlay_config, dict):
            binding_candidate = Path(
                str(template_overlay_config.get("template_binding_path") or "").strip()
            )
            templates_candidate = Path(
                str(template_overlay_config.get("templates_json_path") or "").strip()
            )
            if binding_candidate.exists():
                binding_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    source_path=binding_candidate,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{binding_candidate.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={"authoring_mode": authoring_mode, "template_overlay": True},
                )
                template_overlay_binding_artifact_path = binding_artifact.path
            if templates_candidate.exists():
                templates_artifact = _persist_artifact(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    source_path=templates_candidate,
                    destination_key=(
                        f"jobs/{job.id}/attempts/{attempt.attempt_number}/{StageName.VERIFY}/{templates_candidate.name}"
                    ),
                    artifact_store=artifact_store,
                    metadata={"authoring_mode": authoring_mode, "template_overlay": True},
                )
                template_overlay_templates_artifact_path = templates_artifact.path
        analysis_payload = dict(analysis_payload)
        analysis_payload["authoring"] = {
            "mode": authoring_mode,
            "cav_generated": cav_generated,
            "html_artifact_path": authoring_html_artifact_path,
            "css_artifact_path": authoring_css_artifact_path,
            "template_overlay": {
                **template_overlay_config,
                "template_binding_artifact_path": template_overlay_binding_artifact_path,
                "templates_artifact_path": template_overlay_templates_artifact_path,
            }
            if isinstance(template_overlay_config, dict)
            else {"enabled": False},
            "scaffold_inputs": {
                **scaffold_inputs,
                "data_artifact_path": scaffold_data_artifact_path,
                "layout_artifact_path": scaffold_layout_artifact_path,
            }
            if isinstance(scaffold_inputs, dict)
            else {"enabled": False},
            "scaffold_library": {
                **scaffold_workspace_context,
                **(
                    scaffold_bundle_context
                    if isinstance(scaffold_bundle_context, dict)
                    else {}
                ),
                "workspace_manifest_artifact_path": scaffold_workspace_manifest_artifact_path,
                "bundle_manifest_artifact_path": scaffold_bundle_manifest_artifact_path,
            }
            if isinstance(scaffold_workspace_context, dict)
            else {"enabled": False},
            "scaffold_job_report": scaffold_job_report_context
            | {"run_report_artifact_path": scaffold_job_report_run_report_artifact_path}
            if isinstance(scaffold_job_report_context, dict)
            else {"enabled": False},
        }

        attempt.stage = StageName.VERIFY
        attempt.save(update_fields=["stage", "updated_at"])
        set_job_checkpoint(
            job=job,
            next_stage=StageName.VERIFY,
            blocked_reason="",
            status=JobStatus.RUNNING,
        )
        verify_payload = run_fullbleed_verify_task(
            job=job,
            attempt=attempt,
            html_path=str(html_path),
            css_path=str(css_path),
            out_pdf_path=str(out_pdf_path),
            analysis_payload=analysis_payload,
            authoring_integrity=(
                {
                    "metric_gaming_suspected": bool(
                        orchestrator_result.get("authoring_metric_gaming_suspected")
                    ),
                    "reason_codes": list(
                        orchestrator_result.get("authoring_metric_gaming_reason_codes") or []
                    )[:8],
                    "artifact_path": str(
                        orchestrator_result.get("authoring_integrity_artifact_path") or ""
                    ).strip()
                    or None,
                }
                if isinstance(orchestrator_result, dict)
                else None
            ),
            stage=StageName.VERIFY,
            runner_binary=runner_binary,
            artifact_store=artifact_store,
            emit_jit=bool(verify_emit_jit),
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            backoff_multiplier=backoff_multiplier,
        )
        attempt.refresh_from_db()
        attempt_meta = dict(attempt.metadata or {})
        attempt_meta["authoring_mode"] = authoring_mode
        attempt_meta["cav_generated"] = bool(cav_generated)
        attempt.metadata = attempt_meta
        attempt.save(update_fields=["metadata", "updated_at"])
        set_job_checkpoint(
            job=job,
            next_stage=StageName.PUBLISH,
            blocked_reason="",
            status=JobStatus.SUCCEEDED,
        )

    attempt.refresh_from_db()
    job.refresh_from_db()
    artifact_count = Artifact.objects.filter(attempt=attempt).count()
    event_count = AuditEvent.objects.filter(job=job).count()
    summary = {
        "job_id": str(job.id),
        "job_status": job.status,
        "job_next_stage": job.next_stage,
        "job_blocked_reason": job.blocked_reason,
        "attempt_id": str(attempt.id),
        "attempt_number": int(attempt.attempt_number),
        "attempt_status": attempt.status,
        "attempt_stage": attempt.stage,
        "artifact_count": artifact_count,
        "event_count": event_count,
        "runtime_work_dir": str(work_dir),
        "attempt_manifest_path": str(attempt_manifest_path),
        "skip_fullbleed": bool(skip_fullbleed),
        "review_required": bool(job.status == JobStatus.NEEDS_REVIEW),
        "task_max_retries": int(max_retries),
        "task_backoff_seconds": float(backoff_seconds),
        "task_backoff_multiplier": float(backoff_multiplier),
        "analysis_payload_schema": analysis_payload.get("schema"),
        "analysis_ok": analysis_payload.get("ok"),
        "analysis_compliance_ok": (
            analysis_payload.get("compliance", {}).get("ok")
            if isinstance(analysis_payload.get("compliance"), dict)
            else None
        ),
        "verify_payload_schema": verify_payload.get("schema"),
        "verify_ok": verify_payload.get("ok"),
        "quality_gate_status": verify_payload.get("_quality_gate_status"),
        "quality_gate_artifact_path": verify_payload.get("_quality_gate_report_path"),
        "score_total": verify_payload.get("_score_total", attempt.score_total),
        "score_parity": verify_payload.get("_score_parity", attempt.score_parity),
        "score_a11y": verify_payload.get("_score_a11y", attempt.score_a11y),
        "visual_similarity": verify_payload.get("_visual_similarity"),
        "text_similarity": verify_payload.get("_text_similarity"),
        "source_page_count": verify_payload.get("_source_page_count"),
        "output_page_count": verify_payload.get("_output_page_count"),
        "verify_output_pdf_path": str(out_pdf_path) if out_pdf_path.exists() else None,
        "render_bundle_generated": bool(out_pdf_path.exists()),
        "verify_output_image_paths": _to_str_list(
            (
                verify_payload.get("observability", {}).get("verify_image_paths")
                if isinstance(verify_payload.get("observability"), dict)
                else []
            ),
            max_items=12,
            require_existing_paths=True,
        ),
        "orchestrator_visual_blueprint_artifact_path": (
            str(orchestrator_result.get("visual_blueprint_artifact_path"))
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("visual_blueprint_artifact_path")
            else None
        ),
        "a11y_verify_ok": verify_payload.get("_a11y_verify_ok"),
        "a11y_issue_count": verify_payload.get("_a11y_issue_count"),
        "pmr_ok": verify_payload.get("_pmr_ok"),
        "pmr_score": verify_payload.get("_pmr_score"),
        "pdf_ua_seed_ok": verify_payload.get("_pdf_ua_seed_ok"),
        "authoring_metric_gaming_suspected": verify_payload.get(
            "_authoring_metric_gaming_suspected"
        ),
        "authoring_metric_gaming_reason_codes": list(
            verify_payload.get("_authoring_metric_gaming_reason_codes") or []
        )[:8],
        "authoring_integrity_artifact_path": verify_payload.get(
            "_authoring_integrity_artifact_path"
        )
        or (
            str(orchestrator_result.get("authoring_integrity_artifact_path") or "")
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("authoring_integrity_artifact_path")
            else None
        ),
        "verify_emit_jit": bool(verify_emit_jit),
        "verify_jit_path": verify_payload.get("_verify_jit_path"),
        "orchestrator_enabled": bool(enable_orchestrator),
        "model_authoring_enabled": bool(model_authoring_active),
        "model_authoring_owner": model_authoring_owner or None,
        "model_authoring_stage": model_authoring_stage or None,
        "orchestrator_provider": (
            orchestrator_provider if model_authoring_active else None
        ),
        "orchestrator_model": orchestrator_model if model_authoring_active else None,
        "orchestrator_ok": (
            bool(orchestrator_result.get("ok")) if isinstance(orchestrator_result, dict) else None
        ),
        "orchestrator_artifact_path": (
            orchestrator_result.get("artifact_path")
            if isinstance(orchestrator_result, dict)
            else None
        ),
        "orchestrator_feedback_artifact_path": (
            orchestrator_feedback_artifact_path
            or (
                str(orchestrator_result.get("feedback_artifact_path"))
                if isinstance(orchestrator_result, dict)
                and orchestrator_result.get("feedback_artifact_path")
                else None
            )
        ),
        "orchestrator_text_and_look_artifact_path": (
            str(orchestrator_result.get("text_and_look_artifact_path"))
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("text_and_look_artifact_path")
            else None
        ),
        "orchestrator_text_and_look_veracity_artifact_path": (
            str(orchestrator_result.get("text_and_look_veracity_artifact_path"))
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("text_and_look_veracity_artifact_path")
            else None
        ),
        "orchestrator_text_and_look_veracity_ok": (
            bool(orchestrator_result.get("text_and_look_veracity_ok"))
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("text_and_look_veracity_ok") is not None
            else None
        ),
        "orchestrator_authoring_blocked_reason": (
            str(orchestrator_result.get("authoring_blocked_reason") or "")
            if isinstance(orchestrator_result, dict)
            else ""
        ),
        "orchestrator_error": (
            orchestrator_error
            or (
                orchestrator_result.get("error")
                if isinstance(orchestrator_result, dict)
                else None
            )
        ),
        "authoring_mode": authoring_mode,
        "cav_generated": cav_generated,
        "authoring_html_path": authoring_html_artifact_path,
        "authoring_css_path": authoring_css_artifact_path,
        "authoring_report_py_path": (
            str(orchestrator_result.get("authoring_report_py_artifact_path") or "")
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("authoring_report_py_artifact_path")
            else None
        ),
        "authoring_report_run_path": (
            str(orchestrator_result.get("authoring_report_run_artifact_path") or "")
            if isinstance(orchestrator_result, dict)
            and orchestrator_result.get("authoring_report_run_artifact_path")
            else None
        ),
        "authoring_component_artifact_paths": (
            orchestrator_result.get("authoring_component_artifact_paths")
            if isinstance(orchestrator_result, dict)
            and isinstance(orchestrator_result.get("authoring_component_artifact_paths"), list)
            else []
        ),
        "verify_execution_mode": verify_payload.get("_verify_execution_mode"),
        "scaffold_data_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_inputs", {})
            .get("data_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_layout_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_inputs", {})
            .get("layout_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_library_root": (
            analysis_payload.get("authoring", {})
            .get("scaffold_library", {})
            .get("scaffold_library_root")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_library_manifest_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_library", {})
            .get("workspace_manifest_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_bundle_manifest_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_library", {})
            .get("bundle_manifest_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_job_report_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_library", {})
            .get("job_report_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_job_report_manifest_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_library", {})
            .get("job_report_manifest_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "scaffold_job_report_run_report_path": (
            analysis_payload.get("authoring", {})
            .get("scaffold_job_report", {})
            .get("run_report_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "template_overlay_enabled": bool(
            isinstance(template_overlay_config, dict)
            and template_overlay_config.get("enabled")
        ),
        "template_overlay_binding_path": (
            analysis_payload.get("authoring", {})
            .get("template_overlay", {})
            .get("template_binding_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
        "template_overlay_templates_path": (
            analysis_payload.get("authoring", {})
            .get("template_overlay", {})
            .get("templates_artifact_path")
            if isinstance(analysis_payload.get("authoring"), dict)
            else None
        ),
    }
    _record_attempt_manifest_stage_summary(
        job=job,
        attempt=attempt,
        stage="phase0",
        summary=summary,
    )
    return summary


def _summary_has_render_output(summary: dict[str, Any] | None) -> bool:
    if not isinstance(summary, dict):
        return False
    if bool(summary.get("skip_fullbleed")):
        return True
    output_pdf_path = str(summary.get("verify_output_pdf_path") or "").strip()
    if output_pdf_path:
        try:
            if Path(output_pdf_path).exists():
                return True
        except Exception:
            pass
    return bool(summary.get("render_bundle_generated") or summary.get("verify_ok"))


def execute_phase0_with_attempt_budget(
    *,
    job: Job,
    source_path: Path,
    runner_binary: str = "fullbleed",
    artifact_store: ArtifactStore | None = None,
    skip_fullbleed: bool = False,
    enforce_compliance: bool = False,
    compliance_warn_needs_review: bool = False,
    enable_orchestrator: bool = False,
    force_model_authoring: bool = False,
    orchestrator_provider: str = "codex-cli",
    orchestrator_model: str = DEFAULT_ORCHESTRATOR_MODEL,
    max_retries: int = DEFAULT_TASK_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_TASK_BACKOFF_SECONDS,
    backoff_multiplier: float = DEFAULT_TASK_BACKOFF_MULTIPLIER,
    max_attempts: int = DEFAULT_ATTEMPT_BUDGET,
    require_cav: bool = False,
    require_quality_passed: bool = False,
    require_visual_similarity_min: float | None = None,
    require_text_similarity_min: float | None = None,
    require_pmr_score_min: float | None = None,
    require_pdf_ua_seed_ok: bool = False,
    verify_emit_jit: bool = False,
    early_stop_patience: int = 0,
    early_stop_min_improvement: float = 0.0,
    max_authoring_cycles: int | None = None,
) -> dict[str, Any]:
    """
    Executes one or more attempts for the same job until success criteria are met.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if require_visual_similarity_min is not None and not (
        0.0 <= require_visual_similarity_min <= 1.0
    ):
        raise ValueError("require_visual_similarity_min must be between 0.0 and 1.0")
    if require_text_similarity_min is not None and not (
        0.0 <= require_text_similarity_min <= 1.0
    ):
        raise ValueError("require_text_similarity_min must be between 0.0 and 1.0")
    if require_pmr_score_min is not None and not (0.0 <= require_pmr_score_min <= 100.0):
        raise ValueError("require_pmr_score_min must be between 0.0 and 100.0")
    if early_stop_patience < 0:
        raise ValueError("early_stop_patience must be >= 0")
    if early_stop_min_improvement < 0:
        raise ValueError("early_stop_min_improvement must be >= 0")

    artifact_store = artifact_store or get_default_artifact_store()
    history: list[dict[str, Any]] = []
    rendered_history: list[dict[str, Any]] = []
    final_summary: dict[str, Any] | None = None
    criteria_met = False
    early_stopped = False
    early_stop_reason = ""
    best_parity_score: float | None = None
    no_improvement_count = 0
    authoring_cycles_executed = 0
    rendered_attempts_executed = 0
    authoring_cycle_budget_exhausted = False

    if max_authoring_cycles is None:
        default_cycles = max(int(max_attempts) * 10, int(max_attempts))
        max_authoring_cycles = _env_int(
            "THE_LIBRARIAN_MAX_AUTHORING_CYCLES",
            default_cycles,
            minimum=max(int(max_attempts), 1),
            maximum=1000,
        )
    elif max_authoring_cycles < 1:
        raise ValueError("max_authoring_cycles must be >= 1")

    model_authoring_active = bool(enable_orchestrator or force_model_authoring)
    model_authoring_owner = (
        "orchestrator"
        if bool(enable_orchestrator)
        else ("librarian" if bool(force_model_authoring) else "")
    )

    while rendered_attempts_executed < max_attempts:
        if authoring_cycles_executed >= max_authoring_cycles:
            authoring_cycle_budget_exhausted = True
            early_stop_reason = (
                "Authoring cycle budget exhausted before verify emitted a PDF. "
                f"authoring_cycles_executed={authoring_cycles_executed} "
                f"rendered_attempts_executed={rendered_attempts_executed} "
                f"max_authoring_cycles={max_authoring_cycles}."
            )
            AuditEvent.objects.create(
                event_name="authoring_cycle.budget_exhausted",
                job=job,
                status=job.status,
                severity="error",
                payload={
                    "authoring_cycles_executed": int(authoring_cycles_executed),
                    "rendered_attempts_executed": int(rendered_attempts_executed),
                    "max_authoring_cycles": int(max_authoring_cycles),
                    "attempt_budget": int(max_attempts),
                    "reason": early_stop_reason,
                },
            )
            break

        if authoring_cycles_executed > 0:
            set_job_checkpoint(
                job=job,
                next_stage=StageName.INGEST,
                blocked_reason="",
                status=JobStatus.RUNNING,
            )
            AuditEvent.objects.create(
                event_name="authoring_cycle.requeued",
                job=job,
                status=job.status,
                severity="info",
                payload={
                    "authoring_cycle_index": authoring_cycles_executed + 1,
                    "render_attempt_index": rendered_attempts_executed + 1,
                    "attempt_budget": max_attempts,
                    "reason": "attempt_budget_retry",
                },
            )

        orchestration_feedback = _build_orchestration_feedback(
            history=history,
            attempt_index=rendered_attempts_executed,
            max_attempts=max_attempts,
            require_cav=require_cav,
            require_quality_passed=require_quality_passed,
            require_visual_similarity_min=require_visual_similarity_min,
            require_text_similarity_min=require_text_similarity_min,
            require_pmr_score_min=require_pmr_score_min,
            require_pdf_ua_seed_ok=require_pdf_ua_seed_ok,
        )
        if model_authoring_active:
            compact_feedback = _compact_orchestration_feedback_context(
                orchestration_feedback
            )
            AuditEvent.objects.create(
                event_name=(
                    "orchestrator.feedback.prepared"
                    if model_authoring_owner == "orchestrator"
                    else "librarian.authoring.feedback.prepared"
                ),
                job=job,
                status=job.status,
                severity="info",
                payload={
                    "attempt_index": int(rendered_attempts_executed + 1),
                    "authoring_cycle_index": int(authoring_cycles_executed + 1),
                    "attempt_budget": int(max_attempts),
                    "model_authoring_owner": model_authoring_owner or None,
                    "requirements": compact_feedback.get("requirements"),
                    "target_page_count": compact_feedback.get("target_page_count"),
                    "previous_attempt_count": len(
                        compact_feedback.get("previous_attempts") or []
                    ),
                    "action_hints": compact_feedback.get("action_hints") or [],
                },
            )

        try:
            summary = execute_phase0_attempt(
                job=job,
                source_path=source_path,
                runner_binary=runner_binary,
                artifact_store=artifact_store,
                skip_fullbleed=skip_fullbleed,
                enforce_compliance=enforce_compliance,
                compliance_warn_needs_review=compliance_warn_needs_review,
                enable_orchestrator=enable_orchestrator,
                force_model_authoring=force_model_authoring,
                orchestrator_provider=orchestrator_provider,
                orchestrator_model=orchestrator_model,
                orchestration_feedback=orchestration_feedback,
                verify_emit_jit=verify_emit_jit,
                max_retries=max_retries,
                backoff_seconds=backoff_seconds,
                backoff_multiplier=backoff_multiplier,
            )
        except Exception as exc:
            job.refresh_from_db()
            latest_attempt = job.current_attempt or job.attempts.order_by("-created_at").first()
            summary = {
                "job_id": str(job.id),
                "job_status": job.status,
                "job_next_stage": job.next_stage,
                "job_blocked_reason": job.blocked_reason or str(exc),
                "attempt_id": str(latest_attempt.id) if latest_attempt is not None else None,
                "attempt_number": (
                    int(latest_attempt.attempt_number)
                    if latest_attempt is not None
                    else authoring_cycles_executed + 1
                ),
                "attempt_status": latest_attempt.status if latest_attempt is not None else None,
                "attempt_stage": latest_attempt.stage if latest_attempt is not None else None,
                "verify_ok": False,
                "quality_gate_status": None,
                "cav_generated": False,
                "authoring_mode": "error",
                "error": str(exc),
                "verify_output_pdf_path": None,
                "render_bundle_generated": False,
            }
        authoring_cycles_executed += 1
        render_bundle_generated = _summary_has_render_output(summary)
        summary["authoring_cycle_number"] = int(authoring_cycles_executed)
        summary["render_attempt_number"] = int(rendered_attempts_executed + 1)
        summary["render_attempt_complete"] = bool(render_bundle_generated)
        history.append(summary)
        final_summary = summary

        if not render_bundle_generated:
            AuditEvent.objects.create(
                event_name="authoring_cycle.completed_without_render",
                job=job,
                status=job.status,
                severity="warn",
                payload={
                    "authoring_cycle_number": int(authoring_cycles_executed),
                    "render_attempt_number": int(rendered_attempts_executed + 1),
                    "attempt_id": summary.get("attempt_id"),
                    "attempt_number": summary.get("attempt_number"),
                    "attempt_status": summary.get("attempt_status"),
                    "attempt_stage": summary.get("attempt_stage"),
                    "blocked_reason": summary.get("job_blocked_reason") or summary.get("error"),
                },
            )
            continue

        rendered_attempts_executed += 1
        rendered_history.append(summary)
        verify_ok = bool(summary.get("verify_ok"))
        quality_ok = (
            str(summary.get("quality_gate_status") or "").strip().lower() == "passed"
        )
        cav_ok = bool(summary.get("cav_generated"))
        visual_similarity = _to_float(summary.get("visual_similarity"))
        text_similarity = _to_float(summary.get("text_similarity"))
        pmr_score = _to_float(summary.get("pmr_score"))
        pdf_ua_seed_ok = bool(summary.get("pdf_ua_seed_ok"))
        parity_score = _to_float(summary.get("score_parity"))

        if skip_fullbleed:
            # Smoke mode can short-circuit only when no strict acceptance gates are requested.
            criteria_met = not any(
                [
                    bool(require_cav),
                    bool(require_quality_passed),
                    require_visual_similarity_min is not None,
                    require_text_similarity_min is not None,
                    require_pmr_score_min is not None,
                    bool(require_pdf_ua_seed_ok),
                ]
            )
        else:
            criteria_met = verify_ok
            if require_quality_passed:
                criteria_met = criteria_met and quality_ok
            if require_cav:
                criteria_met = criteria_met and cav_ok
            if require_visual_similarity_min is not None:
                criteria_met = (
                    criteria_met
                    and visual_similarity is not None
                    and visual_similarity >= require_visual_similarity_min
                )
            if require_text_similarity_min is not None:
                criteria_met = (
                    criteria_met
                    and text_similarity is not None
                    and text_similarity >= require_text_similarity_min
                )
            if require_pmr_score_min is not None:
                criteria_met = (
                    criteria_met
                    and pmr_score is not None
                    and pmr_score >= require_pmr_score_min
                )
            if require_pdf_ua_seed_ok:
                criteria_met = criteria_met and pdf_ua_seed_ok

        if criteria_met:
            break

        if parity_score is not None:
            if (
                best_parity_score is None
                or parity_score > (best_parity_score + early_stop_min_improvement)
            ):
                best_parity_score = parity_score
                no_improvement_count = 0
            else:
                no_improvement_count += 1

        if early_stop_patience > 0 and no_improvement_count >= early_stop_patience:
            early_stopped = True
            early_stop_reason = (
                "Parity score improvement stalled. "
                f"no_improvement_count={no_improvement_count} "
                f"early_stop_patience={early_stop_patience} "
                f"min_improvement={early_stop_min_improvement}."
            )
            AuditEvent.objects.create(
                event_name="attempt.early_stopped",
                job=job,
                status=job.status,
                severity="warn",
                payload={
                    "attempts_executed": len(history),
                    "early_stop_patience": int(early_stop_patience),
                    "early_stop_min_improvement": float(early_stop_min_improvement),
                    "best_parity_score": best_parity_score,
                    "reason": early_stop_reason,
                },
            )
            break

    if final_summary is None:
        raise RuntimeError("No attempt summary was produced.")

    attempt_budget_exhausted = (not criteria_met) and (
        rendered_attempts_executed >= max_attempts
        or early_stopped
        or authoring_cycle_budget_exhausted
    )
    if attempt_budget_exhausted:
        job.refresh_from_db()
        latest_attempt = job.current_attempt or job.attempts.order_by("-created_at").first()
        if authoring_cycle_budget_exhausted and early_stop_reason:
            reason = (
                f"Authoring cycle budget exhausted after {authoring_cycles_executed} cycle(s) "
                f"and {rendered_attempts_executed} rendered attempt(s). "
                f"{early_stop_reason}"
            )
        elif early_stopped and early_stop_reason:
            reason = (
                f"Attempt loop early-stopped after {rendered_attempts_executed} rendered attempt(s). "
                f"{early_stop_reason} "
                f"require_cav={bool(require_cav)} "
                f"require_quality_passed={bool(require_quality_passed)} "
                f"require_visual_similarity_min={require_visual_similarity_min} "
                f"require_text_similarity_min={require_text_similarity_min} "
                f"require_pmr_score_min={require_pmr_score_min} "
                f"require_pdf_ua_seed_ok={bool(require_pdf_ua_seed_ok)}."
            )
        else:
            reason = (
                f"Attempt budget exhausted after {rendered_attempts_executed} rendered attempt(s). "
                f"require_cav={bool(require_cav)} "
                f"require_quality_passed={bool(require_quality_passed)} "
                f"require_visual_similarity_min={require_visual_similarity_min} "
                f"require_text_similarity_min={require_text_similarity_min} "
                f"require_pmr_score_min={require_pmr_score_min} "
                f"require_pdf_ua_seed_ok={bool(require_pdf_ua_seed_ok)}."
            )
        if latest_attempt is not None:
            mark_attempt_needs_review(
                job=job,
                attempt=latest_attempt,
                reason=reason,
                next_stage=StageName.ANALYSIS,
            )
        else:
            mark_job_blocked(job=job, reason=reason)
        job.refresh_from_db()
        latest_attempt = job.current_attempt or job.attempts.order_by("-created_at").first()
        final_summary["job_status"] = job.status
        final_summary["job_next_stage"] = job.next_stage
        final_summary["job_blocked_reason"] = job.blocked_reason
        final_summary["review_required"] = bool(job.status == JobStatus.NEEDS_REVIEW)
        if latest_attempt is not None:
            final_summary["attempt_id"] = str(latest_attempt.id)
            final_summary["attempt_status"] = latest_attempt.status
            final_summary["attempt_stage"] = latest_attempt.stage

    final_summary["attempts_executed"] = int(rendered_attempts_executed)
    final_summary["authoring_cycles_executed"] = int(authoring_cycles_executed)
    final_summary["pre_render_cycles_executed"] = int(
        max(authoring_cycles_executed - rendered_attempts_executed, 0)
    )
    final_summary["attempt_budget"] = int(max_attempts)
    final_summary["attempt_budget_exhausted"] = bool(attempt_budget_exhausted)
    final_summary["authoring_cycle_budget"] = int(max_authoring_cycles)
    final_summary["authoring_cycle_budget_exhausted"] = bool(
        authoring_cycle_budget_exhausted
    )
    final_summary["require_cav"] = bool(require_cav)
    final_summary["require_quality_passed"] = bool(require_quality_passed)
    final_summary["require_visual_similarity_min"] = require_visual_similarity_min
    final_summary["require_text_similarity_min"] = require_text_similarity_min
    final_summary["require_pmr_score_min"] = require_pmr_score_min
    final_summary["require_pdf_ua_seed_ok"] = bool(require_pdf_ua_seed_ok)
    final_summary["force_model_authoring"] = bool(force_model_authoring)
    final_summary["model_authoring_owner"] = model_authoring_owner or None
    final_summary["verify_emit_jit"] = bool(verify_emit_jit)
    final_summary["early_stopped"] = bool(early_stopped)
    final_summary["early_stop_reason"] = early_stop_reason or None
    final_summary["early_stop_patience"] = int(early_stop_patience)
    final_summary["early_stop_min_improvement"] = float(early_stop_min_improvement)
    final_summary["best_score_parity"] = best_parity_score
    final_summary["attempt_history"] = [
        {
            "authoring_cycle_number": item.get("authoring_cycle_number"),
            "render_attempt_number": item.get("render_attempt_number"),
            "attempt_number": item.get("attempt_number"),
            "attempt_id": item.get("attempt_id"),
            "attempt_status": item.get("attempt_status"),
            "verify_ok": item.get("verify_ok"),
            "quality_gate_status": item.get("quality_gate_status"),
            "cav_generated": item.get("cav_generated"),
            "authoring_mode": item.get("authoring_mode"),
            "score_parity": item.get("score_parity"),
            "visual_similarity": item.get("visual_similarity"),
            "text_similarity": item.get("text_similarity"),
            "pmr_score": item.get("pmr_score"),
            "pdf_ua_seed_ok": item.get("pdf_ua_seed_ok"),
            "source_page_count": item.get("source_page_count"),
            "output_page_count": item.get("output_page_count"),
            "verify_output_pdf_path": item.get("verify_output_pdf_path"),
        }
        for item in rendered_history
    ]
    final_summary["authoring_cycle_history"] = [
        {
            "authoring_cycle_number": item.get("authoring_cycle_number"),
            "render_attempt_number": item.get("render_attempt_number"),
            "attempt_number": item.get("attempt_number"),
            "attempt_id": item.get("attempt_id"),
            "attempt_status": item.get("attempt_status"),
            "attempt_stage": item.get("attempt_stage"),
            "verify_ok": item.get("verify_ok"),
            "render_bundle_generated": item.get("render_bundle_generated"),
            "quality_gate_status": item.get("quality_gate_status"),
            "authoring_mode": item.get("authoring_mode"),
            "score_parity": item.get("score_parity"),
            "verify_output_pdf_path": item.get("verify_output_pdf_path"),
            "job_blocked_reason": item.get("job_blocked_reason"),
            "error": item.get("error"),
        }
        for item in history
    ]
    return final_summary


def run_fullbleed_analysis_task(
    *,
    job: Job,
    attempt: Attempt,
    source_pdf_path: str,
    work_dir: Path,
    stage: str = StageName.ANALYSIS,
    runner_binary: str = "fullbleed",
    artifact_store: ArtifactStore | None = None,
    enforce_compliance: bool = False,
    max_retries: int = DEFAULT_TASK_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_TASK_BACKOFF_SECONDS,
    backoff_multiplier: float = DEFAULT_TASK_BACKOFF_MULTIPLIER,
) -> dict[str, Any]:
    """
    Executes analysis-stage Fullbleed probes and persists contract artifacts.
    """
    artifact_store = artifact_store or get_default_artifact_store()
    work_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"job_{job.id}_{attempt.attempt_number}_{uuid.uuid4().hex[:8]}"
    emitter = ObsEventEmitter(
        run_id=run_id,
        output_path=_job_event_path(job),
        service="the_librarian_control_plane",
    )
    runner = FullbleedRunner(
        binary=runner_binary,
        emitter=emitter,
        working_dir=Path(settings.BASE_DIR),
    )

    stage_started = utc_now()
    inspect_payload = _run_fullbleed_stage_task(
        job=job,
        attempt=attempt,
        runner=runner,
        stage=stage,
        task_name="fullbleed_inspect_pdf",
        subcommand=["inspect", "pdf", source_pdf_path],
        expected_schema="fullbleed.inspect_pdf.v1",
        require_ok=True,
        idempotency_key=_idempotency_key(stage, "inspect_pdf", source_pdf_path),
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        backoff_multiplier=backoff_multiplier,
    )
    capabilities_payload = _run_fullbleed_stage_task(
        job=job,
        attempt=attempt,
        runner=runner,
        stage=stage,
        task_name="fullbleed_capabilities",
        subcommand=["capabilities"],
        expected_schema="fullbleed.capabilities.v1",
        require_ok=False,
        idempotency_key=_idempotency_key(stage, "capabilities", runner_binary),
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        backoff_multiplier=backoff_multiplier,
    )
    compliance_payload = _run_fullbleed_stage_task(
        job=job,
        attempt=attempt,
        runner=runner,
        stage=stage,
        task_name="fullbleed_compliance",
        subcommand=["compliance"],
        expected_schema="fullbleed.compliance.v1",
        require_ok=False,
        idempotency_key=_idempotency_key(stage, "compliance", runner_binary),
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        backoff_multiplier=backoff_multiplier,
    )

    for payload in (inspect_payload, capabilities_payload, compliance_payload):
        payload.pop("_duration_ms", None)
        payload.pop("_retries_used", None)
        payload.pop("_from_cache", None)

    inspect_path = work_dir / "analysis.inspect_pdf.json"
    capabilities_path = work_dir / "analysis.capabilities.json"
    compliance_path = work_dir / "analysis.compliance.json"
    _write_json(inspect_path, inspect_payload)
    _write_json(capabilities_path, capabilities_payload)
    _write_json(compliance_path, compliance_payload)

    persisted_artifacts: list[Artifact] = []
    for source_path, schema_id in (
        (inspect_path, "fullbleed.inspect_pdf.v1"),
        (capabilities_path, "fullbleed.capabilities.v1"),
        (compliance_path, "fullbleed.compliance.v1"),
    ):
        persisted_artifacts.append(
            _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=source_path,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{source_path.name}"
                ),
                artifact_store=artifact_store,
                schema_id=schema_id,
            )
        )

    compliance_ok = bool(compliance_payload.get("ok"))
    compliance_flags = compliance_payload.get("flags")
    compliance_issue_count = len(compliance_flags) if isinstance(compliance_flags, list) else 0
    stage_ended = utc_now()
    stage_status = "failed" if (enforce_compliance and not compliance_ok) else "passed"
    stage_result = {
        "schema": "org.the_librarian.obs.stage_result.v1",
        "run_id": run_id,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "stage": stage,
        "started_ts": stage_started.replace(microsecond=0).isoformat(),
        "ended_ts": stage_ended.replace(microsecond=0).isoformat(),
        "duration_ms": _duration_ms(stage_started, stage_ended),
        "status": stage_status,
        "gate_results": [
            {
                "gate_name": "source_pdf_inspect_ok",
                "status": "pass",
                "severity": "info",
                "issue_count": 0,
            },
            {
                "gate_name": "fullbleed_capabilities_contract",
                "status": "pass",
                "severity": "info",
                "issue_count": 0,
            },
            {
                "gate_name": "fullbleed_compliance_ok",
                "status": "pass" if compliance_ok else "warn",
                "severity": "info" if compliance_ok else "major",
                "issue_count": compliance_issue_count,
            },
        ],
        "outputs": [_artifact_output_entry(artifact) for artifact in persisted_artifacts],
    }
    assert_stage_result_contract(stage_result)

    stage_result_path = work_dir / "analysis.stage_result.json"
    _write_json(stage_result_path, stage_result)
    _persist_artifact(
        attempt=attempt,
        stage=stage,
        source_path=stage_result_path,
        destination_key=(
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{stage_result_path.name}"
        ),
        artifact_store=artifact_store,
        schema_id="org.the_librarian.obs.stage_result.v1",
    )
    _register_attempt_manifest_runtime_paths(
        job=job,
        attempt=attempt,
        records=[
            {
                "path": str(work_dir),
                "kind": "dir",
                "scope": "attempt",
                "label": "analysis_work_dir",
            },
            {
                "path": str(stage_result_path),
                "kind": "file",
                "scope": "attempt",
                "label": "analysis_stage_result",
            },
        ],
    )
    _record_attempt_manifest_stage_summary(
        job=job,
        attempt=attempt,
        stage=stage,
        summary={
            "schema": "org.the_librarian.analysis_result.v1",
            "ok": True,
            "status": stage_status,
        },
    )

    if enforce_compliance and not compliance_ok:
        message = "Analysis compliance gate failed with enforce_compliance enabled."
        mark_attempt_failed(job, attempt, message=message)
        mark_job_blocked(job=job, reason=message)
        AuditEvent.objects.create(
            event_name="stage.failed",
            job=job,
            attempt=attempt,
            status=job.status,
            severity="warn",
            payload={"stage": stage, "message": message},
        )
        raise FullbleedRunnerError(message)

    AuditEvent.objects.create(
        event_name="stage.completed",
        job=job,
        attempt=attempt,
        status=attempt.status,
        severity="info",
        payload={
            "stage": stage,
            "status": stage_status,
            "artifact_count": len(persisted_artifacts) + 1,
            "compliance_ok": compliance_ok,
            "compliance_flags": compliance_issue_count,
            "attempt_manifest_path": str(_attempt_manifest_path(job, attempt)),
        },
    )
    return {
        "schema": "org.the_librarian.analysis_result.v1",
        "ok": True,
        "inspect": inspect_payload,
        "capabilities": capabilities_payload,
        "compliance": compliance_payload,
    }


def _run_fullbleed_verify_python_compose_task(
    *,
    job: Job,
    attempt: Attempt,
    stage: str,
    html_path: str,
    css_path: str,
    out_pdf_path: str,
    template_binding_path: str,
    template_templates_inline: str,
    document_title: str,
    verify_manifest_path: Path,
    verify_page_data_path: Path,
    verify_glyph_report_path: Path,
    verify_perf_path: Path,
    verify_compose_plan_path: Path,
    verify_image_dir: Path,
    verify_jit_path: Path,
    emit_jit: bool,
    idempotency_key: str,
    max_retries: int,
    backoff_seconds: float,
    backoff_multiplier: float,
    mark_attempt_on_failure: bool = True,
) -> dict[str, Any]:
    task = _create_task(
        attempt,
        name="fullbleed_verify_python",
        stage=stage,
        idempotency_key=idempotency_key,
        max_retries=max_retries,
    )
    if (
        idempotency_key
        and task.status == TaskStatus.SUCCEEDED
        and isinstance(task.result_payload, dict)
        and task.result_payload
    ):
        cached_duration = int((task.metrics or {}).get("duration_ms", 0))
        AuditEvent.objects.create(
            event_name="task.reused",
            job=job,
            attempt=attempt,
            task=task,
            status=task.status,
            severity="info",
            payload={
                "idempotency_key": idempotency_key,
                "stage": stage,
                "task_name": "fullbleed_verify_python",
            },
        )
        return task.result_payload | {
            "_duration_ms": cached_duration,
            "_retries_used": int(task.retry_count),
            "_from_cache": True,
        }

    if task.status in {TaskStatus.PENDING, TaskStatus.RETRYING}:
        task.status = TaskStatus.RUNNING
        task.save(update_fields=["status", "updated_at"])

    for retry_index in range(0, max_retries + 1):
        started_perf = time.perf_counter()
        try:
            import fullbleed  # type: ignore

            html_candidate = Path(html_path)
            css_candidate = Path(css_path)
            if not html_candidate.exists():
                html_candidate.parent.mkdir(parents=True, exist_ok=True)
                html_candidate.write_text(
                    "<!doctype html><html lang='en'><head><meta charset='utf-8' /></head>"
                    "<body><main class='fb-document-root'><section class='fb-page'>"
                    "<p>placeholder</p></section></main></body></html>",
                    encoding="utf-8",
                )
            if not css_candidate.exists():
                css_candidate.parent.mkdir(parents=True, exist_ok=True)
                css_candidate.write_text(
                    "@page { size: letter; margin: 0.5in; }\n"
                    "body { font-family: Helvetica, Arial, sans-serif; }\n",
                    encoding="utf-8",
                )

            html_text = html_candidate.read_text(encoding="utf-8")
            css_text = css_candidate.read_text(encoding="utf-8")
            template_compose_enabled = bool(
                str(template_binding_path or "").strip()
                and str(template_templates_inline or "").strip()
                and Path(str(template_binding_path or "").strip()).exists()
            )
            template_binding_obj: dict[str, Any] | None = None
            templates: list[tuple[str, str]] = []
            if template_compose_enabled:
                template_binding_obj = json.loads(
                    Path(template_binding_path).read_text(encoding="utf-8")
                )
                templates = _load_template_catalog_entries_from_json(
                    template_templates_inline
                )

            engine_kwargs: dict[str, Any] = {
                "pdf_profile": "tagged",
                "document_lang": "en-US",
                "document_title": document_title,
                "perf": True,
                "perf_out": str(verify_perf_path),
            }
            if template_compose_enabled and isinstance(template_binding_obj, dict):
                engine_kwargs["template_binding"] = template_binding_obj
            engine = fullbleed.PdfEngine(**engine_kwargs)

            plan_rows: list[dict[str, Any]] = []
            page_data: dict[str, Any] | list[Any] = {}
            glyph_report: dict[str, Any] | list[Any] = {}
            out_pdf = Path(out_pdf_path)
            out_pdf.parent.mkdir(parents=True, exist_ok=True)
            compose_result: dict[str, Any] = {}
            if template_compose_enabled:
                if hasattr(
                    engine, "render_pdf_with_page_data_and_template_bindings_and_glyph_report"
                ):
                    (
                        overlay_pdf_bytes,
                        page_data,
                        bindings,
                        glyph_report,
                    ) = engine.render_pdf_with_page_data_and_template_bindings_and_glyph_report(
                        html_text,
                        css_text,
                    )
                else:
                    overlay_pdf_bytes, page_data, bindings = (
                        engine.render_pdf_with_page_data_and_template_bindings(
                            html_text,
                            css_text,
                        )
                    )
                    _overlay_pdf, glyph_report = engine.render_pdf_with_glyph_report(
                        html_text,
                        css_text,
                    )

                if not isinstance(bindings, list) or not bindings:
                    raise ValueError(
                        "Template compose mode produced no bindings in scaffold_python verify path."
                    )

                try:
                    catalog = fullbleed.inspect_template_catalog(templates)
                except Exception:
                    catalog = {}
                page_counts: dict[str, int] = {}
                if isinstance(catalog, dict):
                    for item in catalog.get("templates", []) or []:
                        if not isinstance(item, dict):
                            continue
                        template_id = str(item.get("template_id") or "").strip()
                        page_count = _to_int(item.get("page_count")) or 0
                        if template_id and page_count > 0:
                            page_counts[template_id] = int(page_count)

                plan: list[tuple[str, int, int, float, float]] = []
                for i, binding in enumerate(
                    sorted(bindings, key=lambda item: int(item.get("page_index", 0)))
                ):
                    template_id = str(binding.get("template_id") or "").strip()
                    if not template_id:
                        raise ValueError(f"template_id missing in binding row {i}")
                    if template_id not in page_counts:
                        page_counts[template_id] = 1
                    overlay_page_index = int(binding.get("page_index", i))
                    template_page_index = overlay_page_index % int(page_counts[template_id])
                    plan.append(
                        (
                            template_id,
                            int(template_page_index),
                            int(overlay_page_index),
                            0.0,
                            0.0,
                        )
                    )
                    plan_rows.append(
                        {
                            "template_id": template_id,
                            "template_page": int(template_page_index),
                            "overlay_page": int(overlay_page_index),
                            "dx": 0.0,
                            "dy": 0.0,
                        }
                    )
                _write_json(
                    verify_compose_plan_path,
                    {
                        "schema": "fullbleed.compose_plan.v1",
                        "ok": True,
                        "pages": plan_rows,
                        "metrics": {
                            "templates": len(templates),
                            "pages": len(plan_rows),
                            "dx": 0.0,
                            "dy": 0.0,
                        },
                    },
                )

                with tempfile.NamedTemporaryFile(
                    prefix="fullbleed_overlay_",
                    suffix=".pdf",
                    delete=False,
                ) as temp_overlay:
                    temp_overlay.write(overlay_pdf_bytes)
                    overlay_pdf_path = Path(temp_overlay.name)
                try:
                    try:
                        compose_result = dict(
                            fullbleed.finalize_compose_pdf(
                                templates,
                                plan,
                                str(overlay_pdf_path),
                                str(out_pdf),
                                annotation_mode="link_only",
                            )
                        )
                    except Exception as compose_exc:
                        out_pdf.write_bytes(overlay_pdf_bytes)
                        compose_result = {
                            "mode": "overlay_pdf_fallback",
                            "pages_written": int(len(plan_rows)),
                            "error": f"{type(compose_exc).__name__}: {compose_exc}",
                        }
                finally:
                    try:
                        overlay_pdf_path.unlink(missing_ok=True)
                    except Exception:
                        pass
            else:
                if hasattr(engine, "render_pdf_with_page_data_and_glyph_report"):
                    output_pdf_bytes, page_data, glyph_report = (
                        engine.render_pdf_with_page_data_and_glyph_report(
                            html_text,
                            css_text,
                        )
                    )
                elif hasattr(engine, "render_pdf_with_page_data"):
                    output_pdf_bytes, page_data = engine.render_pdf_with_page_data(
                        html_text,
                        css_text,
                    )
                    _output_pdf, glyph_report = engine.render_pdf_with_glyph_report(
                        html_text,
                        css_text,
                    )
                elif hasattr(engine, "render_pdf_with_glyph_report"):
                    output_pdf_bytes, glyph_report = engine.render_pdf_with_glyph_report(
                        html_text,
                        css_text,
                    )
                    page_data = {}
                else:
                    output_pdf_bytes = engine.render_pdf(html_text, css_text)
                    page_data = {}
                    glyph_report = {}

                out_pdf.write_bytes(output_pdf_bytes)
                pages_count = 0
                if isinstance(page_data, dict):
                    pages_count = int(
                        _to_int(page_data.get("page_count"))
                        or len(page_data.get("pages") or [])
                    )
                elif isinstance(page_data, list):
                    pages_count = int(len(page_data))
                compose_result = {
                    "mode": "direct_render",
                    "pages_written": int(max(pages_count, 0)),
                }
                _write_json(
                    verify_compose_plan_path,
                    {
                        "schema": "fullbleed.compose_plan.v1",
                        "ok": True,
                        "pages": [],
                        "metrics": {
                            "templates": 0,
                            "pages": int(max(pages_count, 0)),
                            "dx": 0.0,
                            "dy": 0.0,
                        },
                    },
                )

            if not verify_page_data_path.exists():
                _write_json(verify_page_data_path, page_data if isinstance(page_data, dict) else {})
            else:
                _write_json(verify_page_data_path, page_data if isinstance(page_data, dict) else {})

            if isinstance(glyph_report, list):
                verify_glyph_report_path.parent.mkdir(parents=True, exist_ok=True)
                verify_glyph_report_path.write_text(
                    json.dumps(glyph_report, ensure_ascii=True, indent=2),
                    encoding="utf-8",
                )
            else:
                _write_json(
                    verify_glyph_report_path,
                    glyph_report if isinstance(glyph_report, dict) else {},
                )

            if not verify_perf_path.exists():
                _write_json(
                    verify_perf_path,
                    {
                        "schema": "org.the_librarian.verify_perf.v1",
                        "ok": True,
                        "mode": "scaffold_python",
                    },
                )

            verify_image_dir.mkdir(parents=True, exist_ok=True)
            image_paths: list[Path] = []
            try:
                rendered = engine.render_finalized_pdf_image_pages_to_dir(
                    str(out_pdf),
                    str(verify_image_dir),
                    dpi=144,
                    stem=out_pdf.stem,
                )
                if isinstance(rendered, list):
                    for raw_path in rendered:
                        text = str(raw_path or "").strip()
                        if text:
                            image_paths.append(Path(text))
            except Exception:
                image_paths = []
            if not image_paths:
                image_paths = sorted(verify_image_dir.glob("*.png"))

            if emit_jit:
                verify_jit_path.parent.mkdir(parents=True, exist_ok=True)
                verify_jit_path.write_text(
                    json.dumps(
                        {
                            "type": "jit.metrics",
                            "mode": "scaffold_python",
                            "counts": {
                                "pages": int(
                                    compose_result.get("pages_written") or len(plan_rows)
                                )
                            },
                        },
                        ensure_ascii=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )

            verify_manifest_payload = {
                "schema": "org.the_librarian.verify_manifest.v1",
                "ok": True,
                "mode": "scaffold_python",
                "output_pdf_path": str(out_pdf),
                "image_paths": [str(path) for path in image_paths],
                "compose_result": compose_result,
            }
            _write_json(verify_manifest_path, verify_manifest_payload)

            pdf_sha = _sha256_file(out_pdf) if out_pdf.exists() else ""
            deterministic_hash_path = Path(f"{out_pdf_path}.sha256")
            deterministic_hash_path.parent.mkdir(parents=True, exist_ok=True)
            deterministic_hash_path.write_text(pdf_sha, encoding="utf-8")
            image_sha256: list[str] = []
            for image_path in image_paths:
                if image_path.exists():
                    image_sha256.append(_sha256_file(image_path))

            repro_record_path = Path(f"{out_pdf_path}.repro.record.json")
            _write_json(
                repro_record_path,
                {
                    "schema": "org.the_librarian.repro_record.v1",
                    "created_at": utc_now().replace(microsecond=0).isoformat(),
                    "mode": "scaffold_python",
                    "output_pdf_sha256": pdf_sha,
                    "output_bytes_written": int(out_pdf.stat().st_size if out_pdf.exists() else 0),
                },
            )

            outputs: dict[str, Any] = {
                "pdf": str(out_pdf),
                "jit": str(verify_jit_path) if emit_jit else None,
                "perf": str(verify_perf_path),
                "glyph_report": str(verify_glyph_report_path),
                "page_data": str(verify_page_data_path),
                "compose_plan": str(verify_compose_plan_path),
                "image": str(verify_image_dir),
                "image_mode": (
                    "composed_pdf" if template_compose_enabled else "direct_pdf"
                ),
                "image_paths": [str(path) for path in image_paths],
                "deterministic_hash": str(deterministic_hash_path),
                "deterministic_hash_sha256": pdf_sha,
                "deterministic_hash_mode": "pdf_sha256",
                "sha256": pdf_sha,
                "artifact_sha256": pdf_sha,
                "image_sha256": image_sha256,
                "fallbacks": {
                    "allowed": False,
                    "missing_glyphs": int(len(glyph_report) if isinstance(glyph_report, list) else 0),
                    "encoding_fallbacks": 0,
                    "detected": False,
                },
                "repro_record": str(repro_record_path),
                "repro_check": None,
                "repro_status": "pass",
                "template_compose": {
                    "enabled": bool(template_compose_enabled),
                    "templates": int(len(templates)),
                    "pages_written": int(compose_result.get("pages_written") or len(plan_rows)),
                    "plan_pages": int(len(plan_rows)),
                    "dx": 0.0,
                    "dy": 0.0,
                    "annotation_mode": "link_only" if template_compose_enabled else None,
                    "image_mode": (
                        "composed_pdf" if template_compose_enabled else "direct_pdf"
                    ),
                },
            }
            payload: dict[str, Any] = {
                "schema": "fullbleed.verify_result.v1",
                "ok": True,
                "outputs": outputs,
                "bytes_written": int(out_pdf.stat().st_size if out_pdf.exists() else 0),
            }
            duration_ms = int((time.perf_counter() - started_perf) * 1000)
            _complete_task(
                task,
                success=True,
                metrics={
                    "duration_ms": duration_ms,
                    "schema": payload.get("schema"),
                    "ok": payload.get("ok"),
                    "retries_used": retry_index,
                    "mode": "scaffold_python",
                },
                result_payload=payload,
            )
            task.retry_count = retry_index
            task.max_retries = max_retries
            task.save(update_fields=["retry_count", "max_retries", "updated_at"])
            AuditEvent.objects.create(
                event_name="task.completed",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="info",
                payload={
                    "schema": payload.get("schema"),
                    "ok": payload.get("ok"),
                    "duration_ms": duration_ms,
                    "retries_used": retry_index,
                    "idempotency_key": idempotency_key,
                    "mode": "scaffold_python",
                },
            )
            return payload | {"_duration_ms": duration_ms, "_retries_used": retry_index}
        except Exception as exc:
            if retry_index < max_retries:
                retry_number = retry_index + 1
                delay_seconds = _retry_delay_seconds(
                    retry_number=retry_number,
                    backoff_seconds=backoff_seconds,
                    backoff_multiplier=backoff_multiplier,
                )
                next_retry = utc_now() + timedelta(seconds=delay_seconds)
                _mark_task_retry(
                    task,
                    retry_count=retry_number,
                    max_retries=max_retries,
                    next_retry_at=next_retry,
                    error=str(exc),
                )
                AuditEvent.objects.create(
                    event_name="task.retrying",
                    job=job,
                    attempt=attempt,
                    task=task,
                    status=task.status,
                    severity="warn",
                    payload={
                        "stage": stage,
                        "task_name": "fullbleed_verify_python",
                        "idempotency_key": idempotency_key,
                        "retry_count": retry_number,
                        "max_retries": max_retries,
                        "next_retry_at": next_retry.replace(microsecond=0).isoformat(),
                        "message": str(exc),
                        "mode": "scaffold_python",
                    },
                )
                continue

            _complete_task(
                task,
                success=False,
                error=str(exc),
                metrics={
                    "schema": "fullbleed.verify_result.v1",
                    "ok": False,
                    "retries_used": retry_index,
                    "mode": "scaffold_python",
                },
            )
            if mark_attempt_on_failure:
                mark_attempt_failed(job, attempt, message=str(exc))
            AuditEvent.objects.create(
                event_name="task.failed",
                job=job,
                attempt=attempt,
                task=task,
                status=task.status,
                severity="error",
                payload={
                    "message": str(exc),
                    "stage": stage,
                    "task_name": "fullbleed_verify_python",
                    "idempotency_key": idempotency_key,
                    "retries_used": retry_index,
                    "max_retries": max_retries,
                    "mode": "scaffold_python",
                },
            )
            raise FullbleedRunnerError(str(exc)) from exc

    raise FullbleedRunnerError("Unreachable retry loop state for scaffold_python verify.")


def run_fullbleed_verify_task(
    *,
    job: Job,
    attempt: Attempt,
    html_path: str,
    css_path: str,
    out_pdf_path: str,
    analysis_payload: dict[str, Any] | None = None,
    authoring_integrity: dict[str, Any] | None = None,
    stage: str = StageName.VERIFY,
    runner_binary: str = "fullbleed",
    artifact_store: ArtifactStore | None = None,
    emit_jit: bool = False,
    max_retries: int = DEFAULT_TASK_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_TASK_BACKOFF_SECONDS,
    backoff_multiplier: float = DEFAULT_TASK_BACKOFF_MULTIPLIER,
) -> dict[str, Any]:
    """
    Executes strict Fullbleed verify flow and persists task/audit/artifact/state.
    """
    artifact_store = artifact_store or get_default_artifact_store()
    run_id = f"job_{job.id}_{attempt.attempt_number}_{uuid.uuid4().hex[:8]}"
    emitter = ObsEventEmitter(
        run_id=run_id,
        output_path=_job_event_path(job),
        service="the_librarian_control_plane",
    )
    runner = FullbleedRunner(
        binary=runner_binary,
        emitter=emitter,
        working_dir=Path(settings.BASE_DIR),
    )

    inspect_context = (
        analysis_payload.get("inspect")
        if isinstance(analysis_payload, dict)
        and isinstance(analysis_payload.get("inspect"), dict)
        else {}
    )
    source_pdf_hint = str(inspect_context.get("path") or "").strip()
    if not source_pdf_hint:
        try:
            source_pdf_hint = str(resolve_local_source_path(job.source_uri))
        except Exception:
            source_pdf_hint = ""
    template_overlay_obj = (
        analysis_payload.get("authoring", {}).get("template_overlay")
        if isinstance(analysis_payload, dict)
        and isinstance(analysis_payload.get("authoring"), dict)
        and isinstance(analysis_payload.get("authoring", {}).get("template_overlay"), dict)
        else {}
    )
    template_overlay_enabled = bool(template_overlay_obj.get("enabled"))
    template_binding_path = str(template_overlay_obj.get("template_binding_path") or "").strip()
    template_templates_inline = str(template_overlay_obj.get("templates_inline") or "").strip()
    template_templates_json_path = str(template_overlay_obj.get("templates_json_path") or "").strip()
    if not template_templates_inline and template_templates_json_path:
        try:
            template_templates_inline = (
                Path(template_templates_json_path).read_text(encoding="utf-8").strip()
            )
        except Exception:
            template_templates_inline = ""
    if not (template_overlay_enabled and template_binding_path and template_templates_inline):
        template_overlay_enabled = False
        template_binding_path = ""
        template_templates_inline = ""
    source_title_hint = str(inspect_context.get("path") or "").strip()
    overlay_title_hint = str(template_overlay_obj.get("document_title") or "").strip()
    document_title = (
        overlay_title_hint
        or (Path(source_title_hint).stem if source_title_hint else Path(html_path).stem)
    ) or f"job-{job.id}-attempt-{attempt.attempt_number}"
    document_title = document_title[:180]
    verify_manifest_path = Path(out_pdf_path).with_suffix(".verify.manifest.json")
    verify_jit_path = Path(out_pdf_path).with_suffix(".verify.jit.log")
    verify_page_data_path = Path(out_pdf_path).with_suffix(".verify.page_data.json")
    verify_glyph_report_path = Path(out_pdf_path).with_suffix(".verify.glyph_report.json")
    verify_perf_path = Path(out_pdf_path).with_suffix(".verify.perf.json")
    verify_compose_plan_path = Path(out_pdf_path).with_suffix(".verify.compose_plan.json")
    verify_image_dir = Path(out_pdf_path).with_suffix(".verify.images")
    verify_idempotency_key = _idempotency_key(
        stage,
        "verify",
        html_path,
        css_path,
        out_pdf_path,
        template_binding_path,
        template_templates_inline,
    )
    verify_execution_mode = _primary_render_mode()

    def _run_verify_cli() -> dict[str, Any]:
        verify_subcommand: list[str] = [
            "verify",
            "--html",
            html_path,
            "--css",
            css_path,
            "--emit-pdf",
            out_pdf_path,
            "--profile",
            "preflight",
            "--pdf-profile",
            "tagged",
            "--document-lang",
            "en-US",
            "--document-title",
            document_title,
            "--emit-manifest",
            str(verify_manifest_path),
            "--emit-page-data",
            str(verify_page_data_path),
            "--emit-glyph-report",
            str(verify_glyph_report_path),
            "--emit-perf",
            str(verify_perf_path),
            "--emit-image",
            str(verify_image_dir),
            "--image-dpi",
            "144",
        ]
        if template_overlay_enabled:
            verify_subcommand.extend(
                [
                    "--template-binding",
                    template_binding_path,
                    "--templates",
                    template_templates_inline,
                    "--emit-compose-plan",
                    str(verify_compose_plan_path),
                ]
            )
        if emit_jit:
            verify_subcommand.extend(["--emit-jit", str(verify_jit_path)])
        return _run_fullbleed_stage_task(
            job=job,
            attempt=attempt,
            runner=runner,
            stage=stage,
            task_name="fullbleed_verify",
            subcommand=verify_subcommand,
            expected_schema="fullbleed.verify_result.v1",
            require_ok=True,
            fail_on=["budget"],
            budget_max_pages=500,
            budget_max_bytes=100 * 1024 * 1024,
            budget_max_ms=30 * 60 * 1000,
            deterministic_hash_path=f"{out_pdf_path}.sha256",
            repro_record_path=f"{out_pdf_path}.repro.record.json",
            idempotency_key=verify_idempotency_key,
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            backoff_multiplier=backoff_multiplier,
        )

    started = utc_now()
    if _scaffold_python_render_enabled():
        payload = _run_fullbleed_verify_python_compose_task(
            job=job,
            attempt=attempt,
            stage=stage,
            html_path=html_path,
            css_path=css_path,
            out_pdf_path=out_pdf_path,
            template_binding_path=template_binding_path,
            template_templates_inline=template_templates_inline,
            document_title=document_title,
            verify_manifest_path=verify_manifest_path,
            verify_page_data_path=verify_page_data_path,
            verify_glyph_report_path=verify_glyph_report_path,
            verify_perf_path=verify_perf_path,
            verify_compose_plan_path=verify_compose_plan_path,
            verify_image_dir=verify_image_dir,
            verify_jit_path=verify_jit_path,
            emit_jit=bool(emit_jit),
            idempotency_key=verify_idempotency_key,
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            backoff_multiplier=backoff_multiplier,
            mark_attempt_on_failure=False,
        )
        duration_ms = int(payload.pop("_duration_ms", 0))
        payload.pop("_retries_used", None)
        payload.pop("_from_cache", None)

        try:
            import fullbleed  # type: ignore

            output_inspect_payload = dict(fullbleed.inspect_pdf(out_pdf_path))
            output_inspect_payload.setdefault("schema", "fullbleed.inspect_pdf.v1")
            output_inspect_payload.setdefault("ok", True)
        except Exception as exc:
            raise FullbleedRunnerError(
                f"scaffold_python inspect_pdf failed: {type(exc).__name__}: {exc}"
            ) from exc
    else:
        payload = _run_verify_cli()
        duration_ms = int((utc_now() - started).total_seconds() * 1000)
        output_inspect_payload = _run_fullbleed_stage_task(
            job=job,
            attempt=attempt,
            runner=runner,
            stage=stage,
            task_name="fullbleed_inspect_output_pdf",
            subcommand=["inspect", "pdf", out_pdf_path],
            expected_schema="fullbleed.inspect_pdf.v1",
            require_ok=True,
            idempotency_key=_idempotency_key(stage, "inspect_pdf", out_pdf_path),
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            backoff_multiplier=backoff_multiplier,
        )
    verify_outputs = payload.get("outputs") if isinstance(payload.get("outputs"), dict) else {}
    verify_jit_output_path = None
    if isinstance(verify_outputs, dict):
        raw_jit_path = verify_outputs.get("jit")
        if isinstance(raw_jit_path, str) and raw_jit_path.strip():
            verify_jit_output_path = Path(raw_jit_path.strip())
    verify_jit_artifact_path: Path | None = None
    if emit_jit:
        verify_jit_artifact_path = verify_jit_output_path or verify_jit_path
    elif verify_jit_output_path is not None:
        verify_jit_artifact_path = verify_jit_output_path
    verify_image_paths: list[Path] = []
    verify_image_output_dir = None
    if isinstance(verify_outputs, dict):
        raw_image_dir = verify_outputs.get("image")
        if isinstance(raw_image_dir, str) and raw_image_dir.strip():
            verify_image_output_dir = Path(raw_image_dir.strip())
        raw_image_paths = verify_outputs.get("image_paths")
        if isinstance(raw_image_paths, list):
            for image_path_raw in raw_image_paths:
                image_path_text = str(image_path_raw or "").strip()
                if not image_path_text:
                    continue
                verify_image_paths.append(Path(image_path_text))

    payload["verify_profile"] = "preflight"
    payload["pdf_profile"] = "tagged"
    payload["document_lang"] = "en-US"
    payload["observability"] = {
        "verify_manifest_path": str(verify_manifest_path),
        "verify_execution_mode": verify_execution_mode,
        "verify_jit_supported": True,
        "verify_jit_requested": bool(emit_jit),
        "verify_jit_path": (
            str(verify_jit_artifact_path) if verify_jit_artifact_path is not None else None
        ),
        "verify_template_overlay_enabled": bool(template_overlay_enabled),
        "verify_template_binding_path": template_binding_path or None,
        "verify_compose_plan_path": (
            str(verify_compose_plan_path)
            if template_overlay_enabled
            else None
        ),
        "verify_page_data_path": str(verify_page_data_path),
        "verify_glyph_report_path": str(verify_glyph_report_path),
        "verify_perf_path": str(verify_perf_path),
        "verify_image_dir": str(verify_image_output_dir or verify_image_dir),
        "verify_image_count": len(verify_image_paths),
        "verify_image_paths": [str(path) for path in verify_image_paths],
    }
    verify_output_page_count = None
    try:
        verify_output_page_count = int(output_inspect_payload.get("page_count"))
    except (TypeError, ValueError):
        verify_output_page_count = None
    if verify_output_page_count is not None:
        payload["output_page_count"] = verify_output_page_count

    source_page_count = None
    if isinstance(analysis_payload, dict):
        inspect_obj = analysis_payload.get("inspect")
        if isinstance(inspect_obj, dict):
            try:
                source_page_count = int(inspect_obj.get("page_count"))
            except (TypeError, ValueError):
                source_page_count = None
            if source_page_count is not None:
                payload["source_page_count"] = source_page_count
            source_pdf_hint = str(inspect_obj.get("path") or "").strip()
    authoring_integrity_obj = authoring_integrity if isinstance(authoring_integrity, dict) else {}
    if authoring_integrity_obj:
        payload["authoring_integrity"] = {
            "metric_gaming_suspected": bool(
                authoring_integrity_obj.get("metric_gaming_suspected")
            ),
            "reason_codes": list(authoring_integrity_obj.get("reason_codes") or [])[:8],
            "artifact_path": str(authoring_integrity_obj.get("artifact_path") or "").strip()
            or None,
        }

    parity_metrics_payload: dict[str, Any] | None = None
    text_diff_payload: dict[str, Any] | None = None
    source_pdf_path_obj = Path(source_pdf_hint) if source_pdf_hint else None
    output_pdf_path_obj = Path(out_pdf_path)
    if (
        source_pdf_path_obj is not None
        and source_pdf_path_obj.exists()
        and output_pdf_path_obj.exists()
    ):
        text_similarity = _compute_pdf_text_similarity(
            source_pdf_path=source_pdf_path_obj,
            output_pdf_path=output_pdf_path_obj,
        )
        visual_similarity, visual_diag = _compute_pdf_visual_similarity(
            source_pdf_path=source_pdf_path_obj,
            output_pdf_path=output_pdf_path_obj,
        )
        metrics_obj = payload.get("metrics")
        if not isinstance(metrics_obj, dict):
            metrics_obj = {}
        if text_similarity is not None:
            metrics_obj["text_similarity"] = round(text_similarity, 6)
        if visual_similarity is not None:
            metrics_obj["visual_similarity"] = round(visual_similarity, 6)
        if metrics_obj:
            payload["metrics"] = metrics_obj
        parity_obj = payload.get("parity")
        if not isinstance(parity_obj, dict):
            parity_obj = {}
        if text_similarity is not None:
            parity_obj["text_similarity"] = round(text_similarity, 6)
        if visual_similarity is not None:
            parity_obj["visual_similarity"] = round(visual_similarity, 6)
        if parity_obj:
            payload["parity"] = parity_obj
        parity_metrics_payload = {
            "schema": "org.the_librarian.parity_metrics.v1",
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "stage": stage,
            "created_ts": utc_now().replace(microsecond=0).isoformat(),
            "source_pdf_path": str(source_pdf_path_obj),
            "output_pdf_path": str(output_pdf_path_obj),
            "source_page_count": payload.get("source_page_count"),
            "output_page_count": payload.get("output_page_count"),
            "text_similarity": text_similarity,
            "visual_similarity": visual_similarity,
            "visual_diagnostics": visual_diag,
        }
        text_diff_payload = _compute_pdf_text_diff_report(
            source_pdf_path=source_pdf_path_obj,
            output_pdf_path=output_pdf_path_obj,
        )

    coverage_metrics = _compute_source_output_ink_coverage_metrics(
        source_pdf_path=source_pdf_path_obj,
        output_image_paths=verify_image_paths,
    )
    metrics_obj = payload.get("metrics")
    if not isinstance(metrics_obj, dict):
        metrics_obj = {}
    for metric_key in (
        "source_ink_coverage",
        "output_ink_coverage",
        "ink_coverage_ratio",
    ):
        metric_value = coverage_metrics.get(metric_key)
        if metric_value is None:
            continue
        metrics_obj[metric_key] = round(float(metric_value), 6)
    if metrics_obj:
        payload["metrics"] = metrics_obj

    accessibility_observability = _collect_fullbleed_accessibility_observability(
        html_path=Path(html_path),
        css_path=Path(css_path),
        output_pdf_path=output_pdf_path_obj,
        document_title=document_title,
        source_page_count=source_page_count,
        output_page_count=verify_output_page_count,
    )
    accessibility_paths_obj = (
        accessibility_observability.get("paths")
        if isinstance(accessibility_observability.get("paths"), dict)
        else {}
    )
    payload["accessibility"] = {
        "available": bool(accessibility_observability.get("available")),
        "a11y_verify_ok": accessibility_observability.get("a11y_gate_ok"),
        "pmr_ok": accessibility_observability.get("pmr_gate_ok"),
        "pmr_score": accessibility_observability.get("pmr_score"),
        "pdf_ua_seed_ok": accessibility_observability.get("pdf_ua_seed_ok"),
        "warnings": accessibility_observability.get("warnings") or [],
    }
    a11y_issue_count = _to_int(accessibility_observability.get("a11y_issue_count"))
    if a11y_issue_count is not None:
        payload["a11y"] = {
            "issue_count": int(max(a11y_issue_count, 0)),
            "fail_count": int(
                max(_to_int(accessibility_observability.get("a11y_fail_count")) or 0, 0)
            ),
            "warn_count": int(
                max(_to_int(accessibility_observability.get("a11y_warn_count")) or 0, 0)
            ),
            "manual_needed_count": int(
                max(
                    _to_int(accessibility_observability.get("a11y_manual_needed_count")) or 0,
                    0,
                )
            ),
        }
    pmr_score = _to_float(accessibility_observability.get("pmr_score"))
    if pmr_score is not None:
        payload["pmr"] = {
            "score": pmr_score,
            "ok": accessibility_observability.get("pmr_gate_ok"),
        }
    observability_obj = payload.get("observability")
    if not isinstance(observability_obj, dict):
        observability_obj = {}
    for key, value in accessibility_paths_obj.items():
        text_value = str(value or "").strip()
        if text_value:
            observability_obj[key] = text_value
    payload["observability"] = observability_obj

    verify_payload_path = Path(out_pdf_path).with_suffix(".verify_payload.json")
    _write_json(verify_payload_path, payload)
    inspect_verify_payload_path = Path(out_pdf_path).with_suffix(".inspect_pdf.json")
    _write_json(inspect_verify_payload_path, output_inspect_payload)
    parity_metrics_path = Path(out_pdf_path).with_suffix(".parity_metrics.json")
    text_diff_path = Path(out_pdf_path).with_suffix(".text_diff.json")
    text_diff_markdown_path = Path(out_pdf_path).with_suffix(".text_diff.md")
    if parity_metrics_payload is not None:
        _write_json(parity_metrics_path, parity_metrics_payload)
        observability_obj = payload.get("observability")
        if not isinstance(observability_obj, dict):
            observability_obj = {}
        observability_obj["parity_metrics_path"] = str(parity_metrics_path)
        payload["observability"] = observability_obj
        _write_json(verify_payload_path, payload)
    if text_diff_payload is not None:
        _write_json(text_diff_path, text_diff_payload)
        text_diff_markdown_path.write_text(
            _render_pdf_text_diff_markdown(text_diff_payload),
            encoding="utf-8",
        )
        observability_obj = payload.get("observability")
        if not isinstance(observability_obj, dict):
            observability_obj = {}
        observability_obj["text_diff_json_path"] = str(text_diff_path)
        observability_obj["text_diff_markdown_path"] = str(text_diff_markdown_path)
        payload["observability"] = observability_obj
        _write_json(verify_payload_path, payload)

    output_paths = [
        Path(out_pdf_path),
        Path(f"{out_pdf_path}.sha256"),
        Path(f"{out_pdf_path}.repro.record.json"),
        verify_payload_path,
        inspect_verify_payload_path,
        verify_manifest_path,
        verify_page_data_path,
        verify_glyph_report_path,
        verify_perf_path,
        verify_compose_plan_path,
        parity_metrics_path,
        text_diff_path,
        text_diff_markdown_path,
    ]
    if verify_jit_artifact_path is not None:
        output_paths.append(verify_jit_artifact_path)
    output_paths.extend(verify_image_paths)
    for raw_path in accessibility_paths_obj.values():
        candidate = Path(str(raw_path))
        output_paths.append(candidate)
    deduped_output_paths: list[Path] = []
    seen_output_paths: set[str] = set()
    for source_path in output_paths:
        normalized = str(source_path)
        if normalized in seen_output_paths:
            continue
        seen_output_paths.add(normalized)
        deduped_output_paths.append(source_path)
    persisted_artifacts: list[Artifact] = []
    for source_path in deduped_output_paths:
        if not source_path.exists():
            continue
        if source_path.name == verify_payload_path.name:
            schema_id = "fullbleed.verify_result.v1"
        elif source_path.name == inspect_verify_payload_path.name:
            schema_id = "fullbleed.inspect_pdf.v1"
        elif source_path.name == text_diff_path.name:
            schema_id = "org.the_librarian.verify.text_diff.v1"
        elif source_path.name.endswith(".a11y_verify_engine.json"):
            schema_id = "fullbleed.a11y.verify.v1"
        elif source_path.name.endswith(".pmr_engine.json"):
            schema_id = "fullbleed.pmr.v1"
        elif source_path.name.endswith(".pdf_ua_seed_verify.json"):
            schema_id = "fullbleed.pdf.ua_seed_verify.v1"
        elif source_path.name.endswith(".reading_order_trace.json"):
            schema_id = "fullbleed.pdf.reading_order_trace.v1"
        elif source_path.name.endswith(".pdf_structure_trace.json"):
            schema_id = "fullbleed.pdf.structure_trace.v1"
        else:
            schema_id = ""
        persisted_artifacts.append(
            _persist_artifact(
                attempt=attempt,
                stage=stage,
                source_path=source_path,
                destination_key=(
                    f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{source_path.name}"
                ),
                artifact_store=artifact_store,
                schema_id=schema_id,
            )
        )

    quality_eval = evaluate_quality_gates(
        analysis_payload=analysis_payload,
        verify_payload=payload,
    )
    quality_status = str(quality_eval.get("overall_status") or "passed")
    if quality_status == "failed":
        stage_status = "failed"
    elif quality_status == "needs_review":
        stage_status = "needs_review"
    else:
        stage_status = "passed"
    gate_results = quality_eval.get("gate_results") or []
    scores = quality_eval.get("scores") or {}
    score_total = float(scores.get("total") or 0.0)
    score_parity = float(scores.get("parity") or 0.0)
    score_a11y = float(scores.get("a11y") or 0.0)

    ended = utc_now()
    quality_gate_payload = {
        "schema": "org.the_librarian.quality_gate_report.v1",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "stage": stage,
        "created_ts": ended.replace(microsecond=0).isoformat(),
        "overall_status": quality_status,
        "gate_results": gate_results,
        "scores": {
            "total": score_total,
            "parity": score_parity,
            "a11y": score_a11y,
        },
        "summary": quality_eval.get("summary") or {},
        "inputs": {
            "analysis_schema": (
                analysis_payload.get("schema")
                if isinstance(analysis_payload, dict)
                else None
            ),
            "verify_schema": payload.get("schema"),
            "verify_ok": bool(payload.get("ok")),
            "analysis_compliance_ok": quality_eval.get("signals", {}).get(
                "analysis_compliance_ok"
            ),
            "authoring_integrity": payload.get("authoring_integrity"),
        },
        "thresholds": quality_eval.get("thresholds") or {},
    }
    ContractValidator().validate("quality.gate_report.v1", quality_gate_payload)

    quality_gate_path = Path(out_pdf_path).with_suffix(".quality_gate_report.json")
    _write_json(quality_gate_path, quality_gate_payload)
    quality_gate_artifact = _persist_artifact(
        attempt=attempt,
        stage=stage,
        source_path=quality_gate_path,
        destination_key=(
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{quality_gate_path.name}"
        ),
        artifact_store=artifact_store,
        schema_id="org.the_librarian.quality_gate_report.v1",
    )
    persisted_artifacts.append(quality_gate_artifact)

    created_issue_count = _materialize_quality_gate_issues(
        attempt=attempt,
        stage=stage,
        gate_results=gate_results,
    )
    attempt.score_total = score_total
    attempt.score_parity = score_parity
    attempt.score_a11y = score_a11y
    quality_signals = quality_eval.get("signals") if isinstance(quality_eval, dict) else {}
    if not isinstance(quality_signals, dict):
        quality_signals = {}
    attempt_meta = dict(attempt.metadata or {})
    attempt_meta["quality_gate_status"] = quality_status
    attempt_meta["quality_gate_summary"] = quality_eval.get("summary") or {}
    attempt_meta["verify_execution_mode"] = verify_execution_mode
    attempt_meta["visual_similarity"] = quality_signals.get("visual_similarity")
    attempt_meta["text_similarity"] = quality_signals.get("text_similarity")
    attempt_meta["source_page_count"] = quality_signals.get("source_page_count")
    attempt_meta["output_page_count"] = quality_signals.get("output_page_count")
    attempt_meta["authoring_metric_gaming_suspected"] = bool(
        quality_signals.get("authoring_metric_gaming_suspected")
    )
    attempt_meta["authoring_metric_gaming_reason_codes"] = list(
        quality_signals.get("authoring_metric_gaming_reason_codes") or []
    )[:8]
    attempt_meta["authoring_integrity_artifact_path"] = (
        str(quality_signals.get("authoring_integrity_artifact_path") or "").strip()
    )
    attempt_meta["template_overlay_enabled"] = bool(template_overlay_enabled)
    attempt_meta["template_overlay_binding_path"] = (
        template_binding_path if template_overlay_enabled else ""
    )
    attempt_meta["template_overlay_templates_path"] = (
        template_templates_json_path if template_overlay_enabled else ""
    )
    attempt_meta["verify_compose_plan_path"] = (
        str(verify_compose_plan_path)
        if template_overlay_enabled and verify_compose_plan_path.exists()
        else ""
    )
    attempt.metadata = attempt_meta
    attempt.save(
        update_fields=[
            "score_total",
            "score_parity",
            "score_a11y",
            "metadata",
            "updated_at",
        ]
    )

    ended = utc_now()
    stage_result = {
        "schema": "org.the_librarian.obs.stage_result.v1",
        "run_id": run_id,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "stage": stage,
        "started_ts": started.replace(microsecond=0).isoformat(),
        "ended_ts": ended.replace(microsecond=0).isoformat(),
        "duration_ms": duration_ms,
        "status": stage_status,
        "score_total": score_total,
        "score_parity": score_parity,
        "score_a11y": score_a11y,
        "gate_results": gate_results,
        "outputs": [_artifact_output_entry(artifact) for artifact in persisted_artifacts],
    }
    assert_stage_result_contract(stage_result)

    stage_result_path = Path(out_pdf_path).with_suffix(".stage_result.json")
    _write_json(stage_result_path, stage_result)
    stage_result_artifact = _persist_artifact(
        attempt=attempt,
        stage=stage,
        source_path=stage_result_path,
        destination_key=(
            f"jobs/{job.id}/attempts/{attempt.attempt_number}/{stage}/{stage_result_path.name}"
        ),
        artifact_store=artifact_store,
        schema_id="org.the_librarian.obs.stage_result.v1",
    )
    persisted_artifacts.append(stage_result_artifact)
    _register_attempt_manifest_runtime_paths(
        job=job,
        attempt=attempt,
        records=[
            {"path": str(Path(html_path)), "kind": "file", "scope": "attempt", "label": "verify_html_input"},
            {"path": str(Path(css_path)), "kind": "file", "scope": "attempt", "label": "verify_css_input"},
            {"path": str(Path(out_pdf_path)), "kind": "file", "scope": "attempt", "label": "verify_output_pdf"},
            {"path": str(verify_manifest_path), "kind": "file", "scope": "attempt", "label": "verify_manifest"},
            {"path": str(verify_page_data_path), "kind": "file", "scope": "attempt", "label": "verify_page_data"},
            {"path": str(verify_glyph_report_path), "kind": "file", "scope": "attempt", "label": "verify_glyph_report"},
            {"path": str(verify_perf_path), "kind": "file", "scope": "attempt", "label": "verify_perf"},
            {"path": str(verify_compose_plan_path), "kind": "file", "scope": "attempt", "label": "verify_compose_plan"},
            {"path": str(verify_image_dir), "kind": "dir", "scope": "attempt", "label": "verify_image_dir"},
            {"path": str(verify_jit_path), "kind": "file", "scope": "attempt", "label": "verify_jit"},
            {"path": str(text_diff_path), "kind": "file", "scope": "attempt", "label": "verify_text_diff_json"},
            {"path": str(text_diff_markdown_path), "kind": "file", "scope": "attempt", "label": "verify_text_diff_markdown"},
            {"path": str(stage_result_path), "kind": "file", "scope": "attempt", "label": "verify_stage_result"},
        ],
    )
    _record_attempt_manifest_stage_summary(
        job=job,
        attempt=attempt,
        stage=stage,
        summary={
            "schema": payload.get("schema"),
            "ok": payload.get("ok"),
            "status": stage_status,
            "quality_gate_status": quality_status,
            "score_total": score_total,
            "score_parity": score_parity,
            "score_a11y": score_a11y,
            "visual_similarity": quality_signals.get("visual_similarity"),
            "text_similarity": quality_signals.get("text_similarity"),
            "source_page_count": quality_signals.get("source_page_count"),
            "output_page_count": quality_signals.get("output_page_count"),
        },
    )

    mark_attempt_success(job, attempt)
    AuditEvent.objects.create(
        event_name="stage.completed",
        job=job,
        attempt=attempt,
        status=attempt.status,
        severity="info",
        payload={
            "stage": stage,
            "artifact_count": len(persisted_artifacts),
            "schema": payload.get("schema"),
            "ok": payload.get("ok"),
            "template_overlay_enabled": bool(template_overlay_enabled),
            "compose_plan_path": (
                str(verify_compose_plan_path) if verify_compose_plan_path.exists() else None
            ),
            "quality_gate_status": quality_status,
            "quality_gate_artifact_path": quality_gate_artifact.path,
            "quality_gate_issues_created": created_issue_count,
            "score_total": score_total,
            "score_parity": score_parity,
            "score_a11y": score_a11y,
            "visual_similarity": quality_signals.get("visual_similarity"),
            "text_similarity": quality_signals.get("text_similarity"),
            "source_page_count": quality_signals.get("source_page_count"),
            "output_page_count": quality_signals.get("output_page_count"),
            "authoring_metric_gaming_suspected": bool(
                quality_signals.get("authoring_metric_gaming_suspected")
            ),
            "authoring_metric_gaming_reason_codes": list(
                quality_signals.get("authoring_metric_gaming_reason_codes") or []
            )[:8],
            "attempt_manifest_path": str(_attempt_manifest_path(job, attempt)),
        },
    )
    return payload | {
        "_quality_gate_status": quality_status,
        "_quality_gate_report_path": quality_gate_artifact.path,
        "_score_total": score_total,
        "_score_parity": score_parity,
        "_score_a11y": score_a11y,
        "_visual_similarity": quality_signals.get("visual_similarity"),
        "_text_similarity": quality_signals.get("text_similarity"),
        "_source_page_count": quality_signals.get("source_page_count"),
        "_output_page_count": quality_signals.get("output_page_count"),
        "_authoring_metric_gaming_suspected": bool(
            quality_signals.get("authoring_metric_gaming_suspected")
        ),
        "_authoring_metric_gaming_reason_codes": list(
            quality_signals.get("authoring_metric_gaming_reason_codes") or []
        )[:8],
        "_authoring_integrity_artifact_path": (
            str(quality_signals.get("authoring_integrity_artifact_path") or "").strip()
            or None
        ),
        "_a11y_verify_ok": accessibility_observability.get("a11y_gate_ok"),
        "_a11y_issue_count": a11y_issue_count,
        "_pmr_ok": accessibility_observability.get("pmr_gate_ok"),
        "_pmr_score": pmr_score,
        "_pdf_ua_seed_ok": accessibility_observability.get("pdf_ua_seed_ok"),
        "_verify_jit_path": (
            str(verify_jit_artifact_path) if verify_jit_artifact_path is not None else None
        ),
        "_verify_execution_mode": verify_execution_mode,
    }
