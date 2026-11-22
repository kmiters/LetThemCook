import { useEffect, useState, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import light from './brand/light.png'
import dark from './brand/dark.png'
import { EmptyState, ErrorState } from '@/primitives'
import './style.css'
import type { SampleState } from './model'

const routes = { Board: '/projects/1?renderer=shared', Usage: '/samples/usage', Report: '/samples/report' }
export function Nav({ active }: { active: keyof typeof routes }) {
  return <nav aria-label="Sample panels">{Object.entries(routes).map(([name, href]) =>
    <a key={name} href={href} aria-current={name === active ? 'page' : undefined}>{name}</a>)}</nav>
}

export function Shell({ active, title, description, controls, children }: {
  active: keyof typeof routes; title: string; description: string; controls: ReactNode; children: ReactNode
}) {
  useEffect(() => { document.title = title + ' · LetThemCook' }, [title])
  return <><a className="skip" href="#main">Skip to content</a><header className="mast"><div className="wrap mast-row">
    <span className="brand"><picture><source media="(prefers-color-scheme: dark)" srcSet={dark}/><img src={light} width="26" height="26" alt=""/></picture>LetThemCook</span>
    <Nav active={active}/></div></header>
    <main className="wrap" tabIndex={-1} id="main"><div className="page-head"><div>
    {active === 'Board' && <p className="kicker">Project board</p>}
    <h1>{title}</h1><p className="subtitle">{description}</p></div>{controls}</div>{children}</main>
    <footer className="wrap foot"><span>Synthetic data · Read only</span><a href="/projects/1">Open classic board <span aria-hidden="true">↗</span></a></footer></>
}

export function DataState({ state, retry, empty, children }: {
  state: SampleState; retry: () => void; empty: string; children: ReactNode
}) {
  if (state === 'empty') return <EmptyState>{empty}</EmptyState>
  if (state === 'error') return <ErrorState onRetry={retry}>The sample could not be read.</ErrorState>
  if (state === 'loading') return <p className="notice" role="status">Reading sample data…</p>
  return children
}

export function useSample<T>(url: string) {
  const [data, setData] = useState<T | null>(null)
  const [state, setState] = useState<SampleState>('loading')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    fetch(url, { signal: controller.signal }).then(response => {
      if (!response.ok) throw Error('Unavailable')
      return response.json()
    }).then(value => {
      if (!controller.signal.aborted) { setData(value); setState('ready') }
    }).catch(() => { if (!controller.signal.aborted) setState('error') })
    return () => controller.abort()
  }, [url, attempt])
  function retry() { setState('loading'); setAttempt(n => n + 1) }
  return { data, state, retry }
}

export function mount(view: ReactNode) {
  createRoot(document.getElementById('root')!).render(view)
}
