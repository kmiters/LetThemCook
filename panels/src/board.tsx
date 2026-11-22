import { useState } from 'react'
import { Badge, EmptyState, Select, Table, Tabs } from './primitives'
import { groups, queues, scenarios, type Project, type SampleState } from './model'
import { DataState, mount, Shell, useSample } from './shell'

function Board() {
  const sample = useSample<Project>('/samples/project.json')
  const [scenario, setScenario] = useState<SampleState>('ready')
  const [group, setGroup] = useState<typeof groups[number]>('Queue')
  const state = scenario === 'ready' ? sample.state : scenario
  const tasks = sample.data?.tasks ?? []
  const buckets = queues(tasks)
  return <Shell active="Board" title={sample.data?.name ?? 'Project board'}
    description={sample.data?.description ?? 'Reading the sample project.'}
    controls={<Select label="Sample state" value={scenario} options={scenarios} onChange={setScenario}/>}>
    <DataState state={state} retry={() => { setScenario('ready'); sample.retry() }} empty="There are no tasks in this project.">
      <dl className="metrics">
        {([['Registered tasks', tasks.length], ['In progress', tasks.filter(t => t.status === 'in_progress').length],
          ['Blocked', tasks.filter(t => t.status === 'blocked').length], ['Done', buckets.Completed.length]] as const)
          .map(([label, count]) => <div key={label}><dt>{label}</dt><dd>{count}</dd></div>)}
      </dl>
      <section aria-labelledby="tasks-heading"><h2 id="tasks-heading">Task register</h2>
        <Tabs label="Task groups" tabs={groups} selected={group} onSelect={setGroup}>
          {buckets[group].length ? <Table caption={group + ' tasks'} columns={['Task', 'Status']}>
            {buckets[group].map(t => <tr key={t.id}><th scope="row"><a href={'/projects/' + sample.data!.id + '/tasks/' + t.id}>
              <small>#{t.id}</small>{t.title}</a><p>{t.description}</p></th><td><Badge status={t.status}/></td></tr>)}
          </Table> : <EmptyState>No tasks in this group.</EmptyState>}
        </Tabs>
      </section>
    </DataState>
  </Shell>
}
mount(<Board/>)
