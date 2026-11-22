"""Write a pair of standalone reports from a fictional record for offline comparison."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
from ltc_lavish_report import render_report

SAMPLE = dict(
    task_id=14, report_id=3, run_id=9, title='Package the local typefaces',
    created_at='2026-04-18 09:30:00', review_url='https://example.test/atlas?edition=print&proof=3',
    outcome='Bundled the reading and display weights with the offline edition.\n\n'
            'The index preserves the label “Maps & trails” and the literal <draft> marker.',
    validation='Opened the guide with networking disabled.\n'
               'Checked **bold**, [index](index.md) and {{title}} as literal text.\n'
               'Reference: ' + 'atlas-map-' * 18 + 'print',
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    for renderer in ('classic', 'shared'):
        doc = render_report(SAMPLE, 'Atlas release', 'Field guide', renderer)
        if renderer == 'shared' and '<main class="report">' not in doc:
            raise SystemExit('Build the shared template before comparing reports')
        path = args.directory / f'{renderer}.html'
        path.write_text(doc, encoding='utf-8')
        print(path.resolve().as_uri())


if __name__ == '__main__':
    main()
