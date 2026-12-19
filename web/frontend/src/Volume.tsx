import { useState } from 'react'
import { Volume1, Volume2, VolumeX } from 'lucide-react'

const key = 'vidik.volume'

export function useVolume() {
  const [systemOnly] = useState(()=>{
    // Some mobile WebViews only allow hardware volume control.
    const probe=document.createElement('video')
    try { probe.volume=.5; return probe.volume!==.5 } catch { return true }
  })
  const [level,setLevel] = useState(()=>{
    try {
      const saved = Number(localStorage.getItem(key))
      if (Number.isInteger(saved) && saved>0 && saved<=100) return saved
    } catch { /* Storage may be disabled in a WebView. */ }
    return 100
  })
  const [muted,setMuted] = useState(false)
  function change(value:number) {
    setMuted(value===0)
    if (!value) return
    setLevel(value)
    try { localStorage.setItem(key,String(value)) } catch { /* Session only. */ }
  }
  return {level,muted,change,systemOnly}
}

export type Sound = ReturnType<typeof useVolume>

export function Volume({sound}:{sound:Sound}) {
  const value = sound.muted ? 0 : sound.level
  const Icon = !value ? VolumeX : value<=50 ? Volume1 : Volume2
  return <div className="volume">
    {!sound.systemOnly && <div className="volume-controls">
      <input aria-label="Громкость" type="range" min="0" max="100" value={value}
        aria-valuetext={`${value}%`} style={{'--progress':`${value}%`} as React.CSSProperties}
        onChange={e=>sound.change(e.target.valueAsNumber)}/>
      <output>{value}%</output>
    </div>}
    <button aria-label={value?'Выключить звук':'Включить звук'}
      onClick={()=>sound.change(sound.muted ? sound.level : 0)}><Icon/></button>
  </div>
}
