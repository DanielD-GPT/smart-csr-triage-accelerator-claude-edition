import csv
import io
import json
import re
from html import escape
from xml.etree import ElementTree as XML
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi.responses import HTMLResponse, Response

from reviewer_app.auth import Actor
from triage.models import RunMode
from triage.records import DecisionRecord

_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(
    r"(?<!\w)(?:\+?1[\s.-]?)?(?:\([0-9]{3}\)|[0-9]{3})[\s.-]*[0-9]{3}[\s.-]*[0-9]{4}(?!\w)"
)
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,99}")
_TEXT_FIELDS = {"short_description", "description", "work_notes"}

REVIEW_LINKS = {"Review queue": "/review", "My recent reviews": "/review/recent"}
CONSOLE_LINKS = {
    "Dashboard": "/console",
    "All items": "/console/items",
    "Shadow vs Actual": "/console/reconciliation",
    "Bursts & Duplicates": "/console/bursts",
    "Feedback & Promotions": "/console/feedback",
    "Audit Trail": "/console/audit",
    "Settings": "/console/settings",
}

CSS = """
:root{font:1rem/1.5 system-ui,sans-serif;color:#142238;background:#f4f7fb}
body{margin:0} header{background:#152741;color:#fff;padding:1rem 1.5rem}
header a{color:#fff} main{max-width:84rem;margin:auto;padding:1.5rem}
a{color:#0a4b91;text-underline-offset:.2em}
:focus-visible{outline:3px solid #9c4600;outline-offset:4px}
.row,nav{display:flex;flex-wrap:wrap;gap:1rem;align-items:center}
header strong{flex:1}.banner{padding:.75rem 1rem;border-left:5px solid #215a9f;background:#e5efff}
.danger{border-color:#a32624;background:#fce7e5}.muted{color:#425773}
.panel,fieldset{padding:1rem;background:#fff;border:1px solid #aebdd0;
border-radius:.5rem;margin:.75rem 0}
.scroll{overflow:auto}table{border-collapse:collapse;width:100%;background:#fff;text-align:left}
th,td{padding:.5rem .75rem;border-bottom:1px solid #bbc6d5;vertical-align:top}
label{display:flex;flex-direction:column;gap:.2rem}input,select,textarea,button{font:inherit;
padding:.35rem .5rem;color:inherit;background:#fff;border:1px solid #51637c;border-radius:.25rem}
button{cursor:pointer;background:#154c88;color:#fff}
.row input[type=checkbox]{width:1.25rem;height:1.25rem}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#eef3f8;padding:.75rem}
.skip{position:absolute;top:-9rem}.skip:focus{top:0;background:#fff;padding:.5rem;z-index:1}
svg{width:100%;height:auto}
.pill{padding:.2rem .55rem;border-radius:.25rem;background:#fff;color:#152741}
"""


def page(
    title: str, content: str, actor: Actor, mode: RunMode, *, review: bool = False
) -> HTMLResponse:
    switcher = ('<a href="/review">Reviewer App</a>' if actor.can_review else "") + (
        '<a href="/console">Operations Console</a>'
    )
    links = REVIEW_LINKS if review else CONSOLE_LINKS
    nav = "".join(f'<a href="{href}">{escape(label)}</a>' for label, href in links.items())
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)} | Smart CSR</title>"
        '<link rel="stylesheet" href="/assets/console.css">'
        '<a class="skip" href="#content">Skip to content</a><header><div class="row">'
        f'<strong>Smart CSR</strong><span class="pill" aria-label="Run mode">{mode.upper()}</span>'
        f'<nav aria-label="Switch view">{switcher}</nav></div></header>'
        f'<main id="content"><nav aria-label="Pages">{nav}</nav><h1>{escape(title)}</h1>'
        f"{content}</main></html>"
    )


def scrub(text: str, sender: str = "") -> str:
    if sender:
        text = re.sub(re.escape(sender), "[hidden]", text, flags=re.IGNORECASE)
    return _PHONE.sub("[phone hidden]", _EMAIL.sub("[email hidden]", text))


def label(value: object, actor: Actor) -> str:
    if value is None or value == "":
        return "—"
    text = str(value)
    return text if actor.admin or _LABEL.fullmatch(text) or text.isdecimal() else "[hidden]"


def proposal(record: DecisionRecord, actor: Actor, *, review: bool = False) -> dict[str, str]:
    data = record.proposed_servicenow_payload or {}
    if actor.admin:
        return data
    result = {}
    for key, value in data.items():
        if key in _TEXT_FIELDS:
            result[key] = scrub(value, record.item.sender) if review else "[hidden]"
        elif key in (
            "category",
            "subcategory",
            "assignment_group",
            "priority",
            "urgency",
            "impact",
            "number",
        ):
            result[key] = label(value, actor)
    return result


def action_text(record: DecisionRecord, mode: RunMode) -> str:
    target = record.decision.related_ticket or "the existing incident"
    action = {
        "create": "created incident",
        "work_note": f"added work note to {target}",
        "suppress": "suppressed",
        "review": "sent to review",
    }[record.decision.policy_action]
    return ("Would have: " if RunMode.SHADOW in (mode, record.run_mode) else "Policy: ") + action


def json_section(title: str, body: object) -> str:
    return (
        f'<section class="panel"><h2>{escape(title)}</h2>'
        f"<pre>{escape(json.dumps(body, indent=2))}</pre></section>"
    )


def table(head: list[str], rows: list[list[str]], *, html_head: bool = False) -> str:
    headings = "".join(
        f'<th scope="col">{value if html_head else escape(value)}</th>' for value in head
    )
    content = "".join(
        "<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>" for row in rows
    )
    return (
        f'<div class="scroll"><table><thead><tr>{headings}</tr></thead>'
        f"<tbody>{content}</tbody></table></div>"
    )


def chart(values: list[tuple[str, int]]) -> str:
    if not values:
        return ""
    high = max(1, max(value for _, value in values))
    bars = "".join(
        f'<rect x="{8 + i * 18}" y="{96 - 86 * count / high:.1f}" '
        f'width="12" height="{86 * count / high:.1f}" fill="#215a9f">'
        f"<title>{escape(name)}: {count}</title></rect>"
        for i, (name, count) in enumerate(values)
    )
    return (
        f'<svg role="img" aria-label="Volume trend; values in the table below" '
        f'viewBox="0 0 {max(100, 18 * len(values) + 10)} 100">{bars}</svg>'
    )


def export_response(rows: list[list[str]], filetype: str) -> Response:
    if filetype == "csv":
        stream = io.StringIO()
        csv.writer(stream).writerows(
            [
                [
                    "'" + cell if cell.lstrip().startswith(("=", "+", "-", "@")) else cell
                    for cell in row
                ]
                for row in rows
            ]
        )
        return Response(
            stream.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="triage.csv"'},
        )
    return Response(
        _workbook(rows),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="triage.xlsx"'},
    )


def _workbook(rows: list[list[str]]) -> bytes:
    ss = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    result = io.BytesIO()
    with ZipFile(result, "w", ZIP_DEFLATED) as out:
        out.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        )
        out.writestr(
            "_rels/.rels",
            f'<Relationships xmlns="{package}"><Relationship Id="rId1" Type="{rel}/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        )
        out.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{package}"><Relationship Id="rId1" Type="{rel}/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        out.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{ss}" xmlns:r="{rel}"><sheets>'
            '<sheet name="Triage" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        sheet = XML.Element("worksheet", {"xmlns": ss})
        data = XML.SubElement(sheet, "sheetData")
        for pos, row in enumerate(rows, 1):
            row_el = XML.SubElement(data, "row", {"r": str(pos)})
            for index, cell in enumerate(row):
                elem = XML.SubElement(
                    row_el, "c", {"r": f"{chr(65 + index)}{pos}", "t": "inlineStr"}
                )
                text = XML.SubElement(XML.SubElement(elem, "is"), "t")
                text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                text.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", cell)
        out.writestr("xl/worksheets/sheet1.xml", XML.tostring(sheet, encoding="utf-8"))
    return result.getvalue()
