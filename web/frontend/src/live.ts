import { useEffect, useRef, useState } from 'react'

export type User = {id: number, name: string, username?: string}
export type Voter = User & {reaction: number}
export type Chat = {id: string, name: string}
type FileInfo = {src: string, kind: string, large: boolean}
export type Post = {
  id: number, chat: Chat, author: string, title: string, votes: number[],
  src: string, slides: string[], poster: string, link?: string, files?: FileInfo[],
  vote?: number, saved?: boolean, authorId?: number, watched?: boolean, seconds?: number
}
type Page = {posts: Post[], chats: Chat[], more: boolean, unseen:number, cursor:string}
type Leaders = [string, number][]
export type Stats = {watched:number, metrics: number[], authors: Leaders, fans: Leaders, recipients: Leaders, poop: Leaders}

export async function api<T>(url: string, method='GET', init?: string): Promise<T> {
  const headers: Record<string,string> = {'X-Vidik':'1'}
  if (init) headers['X-Telegram-Init-Data'] = init
  const response = await fetch(url, {method, headers, cache:'no-store', keepalive:url.includes('/progress?')})
  if (!response.ok) throw Error(response.status === 401 ? 'Открой Видик заново через Telegram.' :
    response.status === 403 ? 'Нет доступа к беседе. Проверь членство и права бота.' : 'Не удалось загрузить данные.')
  return response.json()
}

export function useTimeline(user: User | null, chat: string, tab: number, mode: string, days: number) {
  const [unseen,setUnseen] = useState(0)
  const cursor = useRef('')
  const writes = useRef(new Map<number,Promise<void>>())
  const [posts,setPosts] = useState<Post[]>([])
  const [selected,setSelected] = useState<Post|null>(null)
  const [chats,setChats] = useState<Chat[]>([])
  const [stats,setStats] = useState<Stats>()
  const [more,setMore] = useState(false)
  const [error,setError] = useState('')
  const generation = useRef(0)
  const pending = useRef(false)
  const offset = useRef(0)
  const scope = `chat=${chat || 0}&days=${tab===1 || tab===3 ? days : 0}`
  const sort = tab===2 ? 'saved' : tab===1 ? 'best' : tab===3 ? 'history' : mode
  function progress(p:Post, watched:boolean, seconds:number) {
    if (!user) return
    const active = generation.current
    const pending = writes.current
    const send = async () => {
      try {
        const {first} = await api<{first:boolean}>(`/api/posts/${p.id}/progress?watched=${watched}&seconds=${seconds.toFixed(2)}`, 'POST')
        if (active===generation.current) {
          update(p.id,{seconds,...(watched ? {watched:true} : {})})
          if (first) setUnseen(n=>Math.max(0,n-1))
        }
      } catch { /* Playback stays available during a temporary connection loss. */ }
    }
    const next = pending.get(p.id)?.then(send) ?? send()
    pending.set(p.id,next)
    void next.finally(()=>{ if(pending.get(p.id)===next) pending.delete(p.id) })
  }
  function fail(e: Error) {
    setPosts([]); setSelected(null); setStats(undefined); setMore(false); setError(e.message)
  }
  async function load(reset=false, random=false) {
    if (!user || (pending.current && !reset)) return
    const current = generation.current
    pending.current = true
    try {
      const page = await api<Page>(`/api/feed?${scope}&sort=${random?'random':sort}&offset=${reset?0:offset.current}&cursor=${reset?'':cursor.current}`)
      if (current !== generation.current) return
      setError('')
      cursor.current=page.cursor
      setUnseen(page.unseen)
      if (!chat) setChats(page.chats)
      const next = page.posts.map(p => {
        const files = p.files!
        const items = files.filter(f=>f.kind!=='audio')
        const video = items.length===1 && items[0].kind==='video'
        return {...p, src: video ? items[0].src : files.find(f=>f.kind==='audio')?.src || '',
          poster: items[0]?.kind==='photo' ? items[0].src : '',
          slides: video ? [] : items.map(f=>f.src)}
      })
      offset.current = (reset ? 0 : offset.current) + next.length
      setPosts(old => reset ? next : [...old,...next.filter(p=>!old.some(o=>o.id===p.id))])
      setMore(page.more)
    } catch (e) {
      if (current===generation.current) fail(e as Error)
    } finally {
      if (current===generation.current) pending.current=false
    }
  }
  useEffect(()=>{
    if (!user) return
    const current = ++generation.current
    setPosts([]); setError(''); setStats(undefined); setMore(false)
    void Promise.all(writes.current.values()).then(()=>{
      if (current!==generation.current) return
      void load(true)
      if (tab!==1 && tab!==3) return
      void api<Stats>(`/api/stats?${scope}`).then(data=>{
        if (generation.current===current) setStats(data)
      }).catch(e=>{ if (generation.current===current) fail(e) })
    })
    return ()=>{ generation.current++ }
  },[user,chat,tab,mode,days])
  function update(id:number, patch:Partial<Post>) {
    setPosts(old=>old.map(p=>p.id===id ? {...p,...patch} : p))
    setSelected(old=>old?.id===id ? {...old,...patch} : old)
  }
  const busy = useRef(false)
  async function votes(id:number, reaction?:number) {
    if (busy.current) return
    busy.current=true
    const current=generation.current
    try {
      const rows = await api<Voter[]>(`/api/posts/${id}/` +
        (reaction===undefined ? 'voters' : `vote?reaction=${reaction}`), reaction===undefined?'GET':'POST')
      if (current!==generation.current) return
      update(id,{vote:rows.find(v=>v.id===user?.id)?.reaction ?? -1,
        votes:[0,1,2,3].map(i=>rows.filter(v=>v.reaction===i).length)})
      return rows
    } catch (e) { if (current===generation.current) fail(e as Error) }
    finally { busy.current=false }
  }
  async function save(p:Post) {
    try {
      const saved = await api<boolean>(`/api/posts/${p.id}/bookmark?saved=${!p.saved}`, 'POST')
      update(p.id,{saved})
    } catch (e) { fail(e as Error) }
  }
  return {posts,chats,stats,more,error,load,votes,save,selected,setSelected,progress,unseen}
}
