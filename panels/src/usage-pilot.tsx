import { PanelLayout } from './layout'
import { Card, EmptyState, ErrorState, Select, Table } from './primitives'

const periods = { day: 'Dzień', week: 'Tydzień', month: 'Miesiąc', quarter: 'Kwartał', year: 'Rok', ytd: 'Rok do dziś' }
// The static entry binds native controls in the existing Usage controller.
const nativeEvent = () => {}
const title = 'Koszt i zużycie tokenów'

export function UsagePilot({ notes }: { notes: string }) {
  return <html lang="pl"><head><meta charSet="utf-8"/>
    <meta name="viewport" content="width=device-width, initial-scale=1"/>
    <title>{title + ' · LetThemCook'}</title><link rel="icon" href="/favicon.ico"/>
    <link rel="preload" href="/fonts/InterVariable.woff2" as="font" type="font/woff2" crossOrigin="anonymous"/>
    <link rel="stylesheet" href="/usage.css"/><link rel="stylesheet" href="/usage-panel/panel.css"/>
    <script src="/usage.js" defer/>
  </head><body data-renderer="shared">
    <PanelLayout title={title} light="/brand/let-them-cook-light.png" dark="/brand/let-them-cook-dark.png"
      skipLabel="Przejdź do treści" navigation={<a className="classic-link" href="/">Widok klasyczny</a>}
      controls={<fieldset id="usage-filters" className="controls" disabled><legend className="sr-only">Filtry zużycia</legend>
        <Select id="filter" label="Źródło i model" value="[]" options={{'[]': 'Wszystkie'}} onChange={nativeEvent}/>
        <Select id="period" label="Okres" value="week" options={periods} onChange={nativeEvent}/>
      </fieldset>} footer={<span>Lokalne liczniki · Tylko odczyt</span>}>
      <p id="status" className="notice" role="status">Odczytywanie lokalnych liczników…</p>
      <div id="usage-error" hidden><ErrorState title="Dane chwilowo niedostępne" retryLabel="Spróbuj ponownie" onRetry={nativeEvent}>
        Kolejna próba za minutę.
      </ErrorState></div>
      <div id="dashboard" hidden>
        <section aria-label="Zużycie w wybranym okresie" className="metrics"><div>
          <h2>Szacowane zużycie · USD</h2><strong id="average"/><p id="current-period"/>
        </div><p id="pricing-status" role="status"/></section>
        <div id="empty-history" hidden><EmptyState title="Brak historii">Brak zarejestrowanych danych dla wybranego źródła.</EmptyState></div>
        <Card title="Historia"><div className="legend"><span id="tokens-label" className="token-key">Tokeny łącznie</span>
          <span className="cost-key">Szacowany koszt · USD</span></div><div id="plot"/>
          <div className="day-strip"><Select<string> id="day" label="Dzień" value="" options={{}} onChange={nativeEvent}/>
            <span id="day-total" aria-live="polite"/><details><summary>Szczegóły dnia</summary><div id="day-detail"/></details></div>
          <details id="history-table"><summary>Dane wykresu</summary>
            <Table caption="Dzienne zużycie w wybranym okresie" columns={['Dzień', 'Tokeny łącznie', 'Koszt API · USD']}>{null}</Table>
          </details>
        </Card>
        <Card title="Rozbicie na modele"><div id="models"/></Card>
        <div dangerouslySetInnerHTML={{__html: notes}}/>
      </div>
    </PanelLayout>
  </body></html>
}
