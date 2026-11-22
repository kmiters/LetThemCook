import { Badge, Card } from './primitives'

// Build-time slots. Python inserts escaped text or the classic renderer's safe fragments once.
export function ReportTemplate({ css }: { css: string }) {
  return <html lang="en">
    <head>
      <meta charSet="utf-8" />
      <meta name="viewport" content="width=device-width, initial-scale=1" />
      <meta name="referrer" content="no-referrer" />
      <title>{'{{title}} · Cook report #{{report_id}}'}</title>
      <style>{css}</style>
    </head>
    <body><main className="report">
      <header>
        <div className="identity"><Badge>{'Task #{{task_id}}'}</Badge><span>{'{{context}}'}</span></div>
        <h1>{'{{title}}'}</h1>
        <div className="byline"><span>{'Cook report #{{report_id}}'}</span><span>{'Run #{{run_id}}'}</span>{'{{date}}'}</div>
      </header>
      <Card title="Outcome" id="outcome-title">
        <div data-slot="card-content">{'{{outcome}}'}</div>{'{{review_link}}'}
      </Card>
      <Card title="Validation" id="validation-title">
        <div data-slot="card-content">{'{{validation}}'}</div>
      </Card>
    </main></body>
  </html>
}
