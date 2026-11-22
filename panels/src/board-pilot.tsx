import { PanelLayout } from './layout'
import { Badge, Card, EmptyState, ErrorState } from './primitives'
import { labels, type Status } from './model'

type Project = { id: string; name: string }
type Listing = Project & { description: string; total: number }
type Ticket = { id: string; title: string; updated: string; excerpt: string; outcome: string; member: string | null }
type Lane = Exclude<Status, 'cancelled'>
type Supervision = { supervisor: 'Boss' | 'Chef'; supervisorLabel: string }
type Board = Supervision & { view: 'board'; project: Project; total: number; description: string; space: string | null; lanes: Record<Lane, Ticket[]> }
type Detail = Supervision & { view: 'task'; project: Project; id: string; status: Status; updated: string; member: string | null
  sections: { title: string; markup: string }[]
  reports: { run: string; created: string; outcome: string; validation: string; url: string | null }[] }
type Catalog = { view: 'projects'; projects: Listing[] }
export type BoardModel = { title: string; projects: Project[] } & (
  Catalog | Board | Detail | { view: 'missing' | 'unavailable' }
)

const shared = '?renderer=shared'
const projectPath = (project: Project) => '/projects/' + project.id

function Projects({ projects }: Catalog) {
  if (!projects.length) return <EmptyState>Register a checkout with ltc-project to see its board here.</EmptyState>
  return <ul className="project-list">{projects.map(project => <li key={project.id}>
    <a href={projectPath(project) + shared}><span><strong>{project.name}</strong>
      {project.description && <small>{project.description}</small>}</span>
      <span className="project-count">{project.total} {project.total === 1 ? 'task' : 'tasks'}</span></a>
  </li>)}</ul>
}

function Lanes({ model }: { model: Board }) {
  return <>{!model.total && <EmptyState>Tasks saved by this project’s {model.supervisor} will appear here.</EmptyState>}
    <div className="lanes">{(Object.keys(model.lanes) as Lane[]).map(status => {
      const tasks = model.lanes[status]
      return <section className="lane" key={status}><h2><Badge status={status}/><span>{tasks.length}</span></h2>
        {tasks.length ? <ul>{tasks.map(task => <li key={task.id}>
          <a className="ticket" href={projectPath(model.project) + '/tasks/' + task.id + shared}>
            <small>#{task.id}{task.member && ' · ' + task.member}</small><strong>{task.title}</strong>
            {task.excerpt && <p>{task.excerpt}</p>}
            {task.outcome && <p><b>Cook report</b> {task.outcome}</p>}
            <small>Updated {task.updated}</small>
          </a></li>)}</ul> : <p className="empty-lane">No tasks here</p>}
      </section>
    })}</div></>
}

// Markup originates exclusively from ltc_board.format_brief, which escapes all registry text.
function Brief({ markup }: { markup: string }) {
  return <div className="brief-text" dangerouslySetInnerHTML={{ __html: markup }}/>
}

function Task({ model }: { model: Detail }) {
  return <div className="task-sections">
    {model.sections.map(section => <Card key={section.title} title={section.title}><Brief markup={section.markup}/></Card>)}
    {model.reports.map((report, index) => <Card key={index} title={'Cook report · Run ' + report.run}>
      <small>{report.created} UTC</small><Brief markup={report.outcome}/>
      <h3>Validation</h3><Brief markup={report.validation}/>
      {report.url && <a className="review-link" href={report.url}>Open review</a>}
    </Card>)}
    {!model.sections.length && !model.reports.length && <EmptyState>No brief or notes recorded for this task.</EmptyState>}
  </div>
}

export function BoardPilot({ model }: { model: BoardModel }) {
  const project = 'project' in model ? model.project : undefined
  const navigation = <nav aria-label="Project navigation">
    <a href={'/' + shared} aria-current={model.view === 'projects' ? 'page' : undefined}>All projects</a>
    {model.projects.map(p => <a key={p.id} href={projectPath(p) + shared}
      aria-current={p.id === project?.id ? model.view === 'task' ? 'location' : 'page' : undefined}>{p.name}</a>)}
  </nav>
  return <PanelLayout title={model.title} light="/board-panel/light.png" dark="/board-panel/dark.png"
    skipLabel="Skip to content" navigation={navigation}
    kicker={model.view === 'task' ? <a href={projectPath(model.project) + shared}>← {model.project.name} board</a>
      : model.view === 'board' ? 'Project board' : undefined}
    description={model.view === 'board' ? <>{model.description && <>{model.description}<br/></>}
      {model.supervisorLabel}{model.space && ' / Space ' + model.space}</>
      : model.view === 'task' ? <>#{model.id} · {model.supervisorLabel}{model.member && ' / ' + model.member}
        {' · Updated ' + model.updated + ' UTC'}</> : undefined}
    controls={model.view === 'task' ? (Object.hasOwn(labels, model.status) ? <Badge status={model.status}/> : model.status)
      : model.view === 'board' ? <span className="registered"><strong>{model.total}</strong> registered tasks</span> : null}
    footer={<><span id="sync" role="status">Read-only view</span><a href="?renderer=classic">Open classic view</a></>}>
    {model.view === 'projects' && <Projects {...model}/>}
    {model.view === 'board' && <Lanes model={model}/>}
    {model.view === 'task' && <Task model={model}/>}
    {model.view === 'missing' && <p>Check the project and task address or <a href={'/' + shared}>choose a project</a>.</p>}
    {model.view === 'unavailable' && <ErrorState onRetry={() => location.reload()}>Check the registry path and file permissions.</ErrorState>}
  </PanelLayout>
}
