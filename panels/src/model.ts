import labels from './status.json'
export { labels }
export type Status = keyof typeof labels
export type Task = { id: number; title: string; description: string; status: Status }
export type Project = { id: number; name: string; description: string; tasks: Task[] }
export type SampleState = 'ready' | 'loading' | 'empty' | 'error'

export const scenarios = { ready: 'Populated', empty: 'Empty', loading: 'Loading', error: 'Unavailable' }
export const groups = ['Queue', 'Completed', 'Cancelled'] as const
export function queues(tasks: Task[]) {
  return {
    Queue: tasks.filter(t => t.status !== 'done' && t.status !== 'cancelled'),
    Completed: tasks.filter(t => t.status === 'done'),
    Cancelled: tasks.filter(t => t.status === 'cancelled'),
  }
}

export type UsageRow = { model: string; tokens: number; usd: number | null }
export function usageSummary(rows: UsageRow[]) {
  return {
    tokens: rows.reduce((sum, r) => sum + r.tokens, 0),
    priced: rows.some(r => r.usd !== null),
    cost: rows.reduce((sum, r) => sum + (r.usd ?? 0), 0),
    partial: rows.some(r => r.usd === null),
  }
}
