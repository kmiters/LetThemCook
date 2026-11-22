import { useId, type ReactNode, type KeyboardEvent } from 'react'
import { labels, type Status } from './model'

export function Card({ title, children, id }: { title: string; children: ReactNode; id?: string }) {
  return <section data-slot="card" aria-labelledby={id}><h2 id={id}>{title}</h2>{children}</section>
}

export function Badge(props: { status: Status } | { children: ReactNode }) {
  if ('children' in props) return <span data-slot="badge" data-variant="secondary">{props.children}</span>
  const { status } = props
  return <span data-slot="badge" data-status={status}><i aria-hidden="true" />{labels[status]}</span>
}

export function Button({ children, onClick }: { children: ReactNode; onClick: () => void }) {
  return <button type="button" data-slot="button" onClick={onClick}>{children}</button>
}

export function Select<T extends string>({ label, value, options, onChange, id }: {
  label: string; value: T; options: Record<T, string>; id?: string; onChange: (value: T) => void
}) {
  return <label className="select-label">{label}<select id={id} value={value} onChange={e => onChange(e.target.value as T)}>
    {Object.entries<string>(options).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
  </select></label>
}

export function Tabs<T extends string>({ label, tabs, selected, onSelect, children }: {
  label: string; tabs: readonly T[]; selected: T; onSelect: (tab: T) => void; children: ReactNode
}) {
  const id = useId()
  function navigate(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const targets: Record<string, number> = { ArrowRight: (index + 1) % tabs.length,
      ArrowLeft: (index + tabs.length - 1) % tabs.length, Home: 0, End: tabs.length - 1 }
    if (!(event.key in targets)) return
    event.preventDefault()
    const next = targets[event.key]
    onSelect(tabs[next])
    document.getElementById(id + next)?.focus()
  }
  return <><div role="tablist" aria-label={label}>{tabs.map((tab, index) =>
    <button role="tab" key={tab} id={id + index} aria-selected={selected === tab}
      tabIndex={selected === tab ? 0 : -1} aria-controls={id + '-panel'}
      onClick={() => onSelect(tab)} onKeyDown={e => navigate(e, index)}>{tab}</button>
  )}</div><div role="tabpanel" id={id + '-panel'} aria-labelledby={id + tabs.indexOf(selected)} tabIndex={0}>{children}</div></>
}

export function Table({ caption, columns, children }: { caption: string; columns: string[]; children: ReactNode }) {
  return <table><caption className="sr-only">{caption}</caption><thead><tr>
    {columns.map(col => <th key={col} scope="col">{col}</th>)}
  </tr></thead><tbody>{children}</tbody></table>
}

export function EmptyState({ children, title = 'No records' }: { children: ReactNode; title?: string }) {
  return <div className="notice" role="status"><h2>{title}</h2><p>{children}</p></div>
}

export function ErrorState({ children, onRetry, title = 'Data unavailable', retryLabel = 'Try again' }: {
  children: ReactNode; onRetry: () => void; title?: string; retryLabel?: string
}) {
  return <div className="notice"><div role="alert"><h2>{title}</h2><p>{children}</p></div>
    <Button onClick={onRetry}>{retryLabel}</Button></div>
}
