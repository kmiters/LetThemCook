"""Select and render one explicitly requested Cook report as inert HTML."""
from datetime import datetime
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from ltc_registry import has_reports, review_url

STYLESHEET = Path(__file__).resolve().parents[1] / 'reports' / 'cook-report.css'
PANEL = STYLESHEET.parent / 'panel'
SLOT = re.compile(r'\{\{(\w+)\}\}')


def saved_report(conn, project, member, task, report_id):
    if has_reports(conn):
        row = conn.execute('''SELECT t.id AS task_id, t.title, r.id AS run_id, p.id AS report_id,
                p.outcome, p.validation, p.created_at, p.review_url
            FROM tasks t JOIN cook_runs r ON r.task_id=t.id AND r.project_id=t.project_id
                AND r.member_id IS t.member_id
            JOIN cook_reports p ON p.run_id=r.id
            WHERE t.project_id=? AND t.member_id IS ? AND t.id=? AND (? IS NULL OR p.id=?)
            ORDER BY p.id DESC LIMIT 1''', (project, member, task, report_id, report_id)).fetchone()
        if row:
            return row
    raise ValueError('No saved Cook report matches this project, member, task and report selection')


def paragraphs(field, value):
    # Keep the Cook's own text and line boundaries. Each nonempty line is a stable target.
    return '\n'.join(f'<p id="{field}-{number}">{escape(line)}</p>' if line.strip() else '<br>'
                     for number, line in enumerate(value.split('\n'), 1))


def review_button(url):
    if not review_url(url):
        return ''
    try:
        if urlsplit(url).port == 0:
            return ''
    except ValueError:
        return ''
    return f'''<footer data-slot="card-footer"><a data-slot="button" data-variant="default"
href="{escape(url)}" target="_blank" rel="noopener noreferrer">Open review <span aria-hidden="true">↗</span></a></footer>'''


def report_fields(row, project, member):
    record = dict(row)

    def text(name):
        value = record.get(name)
        return '' if value is None else str(value)

    date = text('created_at')
    try:
        published = datetime.strptime(date, '%Y-%m-%d %H:%M:%S')
        stamp = f'<time datetime="{published.isoformat()}Z">{published:%d %b %Y · %H:%M} UTC</time>'
    except ValueError:
        stamp = escape(date)
    return {
        **{key: escape(text(key)) for key in ('title', 'task_id', 'report_id', 'run_id')},
        'context': escape(project) + (f' / {escape(member)}' if member else ''),
        'date': stamp,
        'outcome': paragraphs('outcome', text('outcome')),
        'validation': paragraphs('validation', text('validation')),
        'review_link': review_button(text('review_url')),
    }


def shared_report(fields):
    name = 'report.template.html'
    template = (PANEL / name).read_bytes()
    manifest = json.loads((PANEL / 'manifest.json').read_bytes())
    expected = {'version': 1, 'files': {name: sha256(template).hexdigest()}}
    if manifest != expected:
        raise ValueError('incompatible report pack or checksum mismatch')
    source = template.decode('utf-8')
    if set(SLOT.findall(source)) != fields.keys():
        raise ValueError('incompatible report fields')
    # A replacement is never scanned again, even if a report contains literal slots.
    return SLOT.sub(lambda match: fields[match[1]], source)


def render_report(row, project, member, renderer='classic'):
    fields = report_fields(row, project, member)
    if renderer == 'shared':
        try:
            return shared_report(fields)
        except (OSError, ValueError) as error:
            print(f'Shared report unavailable ({error}). Using classic renderer.', file=sys.stderr)
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><title>{fields['title']} · Cook report #{fields['report_id']}</title>
<style>{STYLESHEET.read_text(encoding='utf-8')}</style></head>
<body><main>
<header class="report-header">
<div class="identity"><span data-slot="badge" data-variant="secondary">Task #{fields['task_id']}</span>
<span class="project">{fields['context']}</span></div>
<h1>{fields['title']}</h1>
<div class="byline"><span>Cook report #{fields['report_id']}</span><span>Run #{fields['run_id']}</span>{fields['date']}</div>
</header>
<section data-slot="card" aria-labelledby="outcome-title">
<header data-slot="card-header"><h2 data-slot="card-title" id="outcome-title">Outcome</h2></header>
<div data-slot="card-content" class="outcome">{fields['outcome']}</div>
{fields['review_link']}</section>
<section data-slot="card" aria-labelledby="validation-title">
<header data-slot="card-header"><h2 data-slot="card-title" id="validation-title">Validation</h2></header>
<div data-slot="card-content" class="validation">{fields['validation']}</div>
</section></main></body></html>'''
