import type { ReactNode } from 'react'

type LayoutProps = {
  title: string
  light: string
  dark: string
  skipLabel: string
  navigation?: ReactNode
  kicker?: ReactNode
  description?: ReactNode
  controls: ReactNode
  children: ReactNode
  footer: ReactNode
}

// Shared by the interactive samples and the build-time Usage entry.
export function PanelLayout(props: LayoutProps) {
  return <><a className="skip" href="#main">{props.skipLabel}</a>
    <header className="mast"><div className="wrap mast-row">
      <span className="brand"><picture><source media="(prefers-color-scheme: dark)" srcSet={props.dark}/>
        <img src={props.light} width="26" height="26" alt=""/></picture>LetThemCook</span>
      {props.navigation}
    </div></header>
    <main className="wrap" tabIndex={-1} id="main"><div className="page-head"><div>
      {props.kicker && <p className="kicker">{props.kicker}</p>}
      <h1>{props.title}</h1>{props.description && <p className="subtitle">{props.description}</p>}
    </div>{props.controls}</div>{props.children}</main>
    <footer className="wrap foot">{props.footer}</footer></>
}
