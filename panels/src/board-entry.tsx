import { createRoot } from 'react-dom/client'
import { useEffect } from 'react'
import { BoardPilot, type BoardModel } from './board-pilot'
import './board-pilot.css'

const model: BoardModel = JSON.parse(document.getElementById('board-model')!.textContent!)
function App() {
  useEffect(() => {
    // The classic poller binds its live status element once, after the first render.
    const script = document.createElement('script')
    script.src = '/board-panel/refresh.js'
    document.body.append(script)
  }, [])
  return <BoardPilot model={model}/>
}
createRoot(document.getElementById('root')!).render(<App/>)
