import { useState } from 'react'
import { Select, Table } from './primitives'
import { scenarios, usageSummary, type SampleState, type UsageRow } from './model'
import { DataState, mount, Shell, useSample } from './shell'

function Usage() {
  const sample = useSample<UsageRow[]>('/samples/usage.json')
  const [scenario, setScenario] = useState<SampleState | 'partial'>('ready')
  const state = scenario === 'partial' || scenario === 'ready' ? sample.state : scenario
  const rows = (sample.data ?? []).map((r, i) => scenario === 'partial' && i === 1 ? {...r, usd: null} : r)
  const summary = usageSummary(rows)
  const number = new Intl.NumberFormat('en-US')
  const money = (usd: number | null) => usd === null ? 'Unpriced' : '$' + usd.toFixed(2)
  return <Shell active="Usage" title="Token usage" description="Model totals for the Atlas release sample."
    controls={<Select label="Sample state" value={scenario} options={{...scenarios, partial: 'Partial pricing'}} onChange={setScenario}/>}>
    <DataState state={state} retry={() => { setScenario('ready'); sample.retry() }} empty="No usage was recorded in this sample.">
      <dl className="metrics usage-metrics"><div><dt>Recorded tokens</dt><dd>{number.format(summary.tokens)}</dd></div>
        <div><dt>Estimated cost · USD</dt><dd>{money(summary.priced ? summary.cost : null)}</dd></div></dl>
      <h2>Model breakdown</h2>
      {summary.partial && <p role="status" className="pricing">The estimate excludes models without a price.</p>}
      <Table caption="Sample model totals" columns={['Model', 'Tokens', 'Cost · USD']}>{rows.map(r =>
        <tr key={r.model}><th scope="row">{r.model}</th><td>{number.format(r.tokens)}</td><td>{money(r.usd)}</td></tr>)}</Table>
    </DataState>
  </Shell>
}
mount(<Usage/>)
