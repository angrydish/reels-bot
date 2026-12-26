import { useEffect, useRef, useState } from 'react'

export type User = {id: number, name: string, username?: string, preload?:number}
export type Voter = User & {reaction: number}
export type Chat = {id: string, name: string}
type FileInfo = {src: string, kind: string, large: boolean}
export type Post = {
  id: number, chat: Chat, author: string, title: string, votes: number[],
  src: string, slides: string[], poster: string, link?: string, files?: FileInfo[],
  vote?: number, saved?: boolean, authorId?: number, watched?: boolean
  shares?: number, others?: string[]
}
type Page = {posts: Post[], chats: Chat[], more: boolean, unseen:number, cursor:string, partial?:boolean}
type Leaders = [string, number][]
export type Stats = {watched:number, metrics: number[], authors: Leaders, fans: Leaders, recipients: Leaders, poop: Leaders, partial?:boolean}

const messages: Record<string,string> = {
  missing_init: 'Telegram не передал данные для входа. Закрой Видик и открой его из меню бота.',
  expired_init: 'Данные запуска устарели. Закрой Видик и открой снова через Telegram.',
  invalid_init: 'Не удалось подтвердить вход. Открой Видик через основного бота.',
  missing_cookie: 'Браузер не передал cookie входа. Проверь настройки cookies или открой Видик в приложении Telegram.',
  expired_session: 'Сеанс завершён. Открой Видик заново через Telegram.',
  membership_unavailable: 'Telegram не ответил на проверку доступа. Попробуй ещё раз.',
}

class RequestError extends Error {
  constructor(message:string, readonly status:number) { super(message) }
}

export async function api<T>(url: string, method='GET', init?: string, signal?:AbortSignal): Promise<T> {
  const headers: Record<string,string> = {'X-Vidik':'1'}
  if (init) headers['X-Telegram-Init-Data'] = init
  // Only retry reads and login, never replay a vote or another user action.
  const retry = method==='GET' || url==='/api/session'
  for (let attempt=0;;attempt++) {
    const controller = new AbortController()
    const abort = ()=>controller.abort()
    signal?.addEventListener('abort',abort)
    if (signal?.aborted) abort()
    const timer = window.setTimeout(()=>controller.abort(), url.startsWith('/api/feed') ? 15000 : 8000)
    let response:Response | undefined
    try {
      response = await fetch(url, {method, headers, signal:controller.signal,
        cache:'no-store', keepalive:url.includes('/progress?')})
      const body = await response.json()
      if (response.ok) return body
      throw new RequestError(messages[body?.detail] || (response.status===401 ? messages.expired_session :
        response.status===403 ? 'Нет доступа к беседе. Проверь членство и права бота.' : 'Не удалось загрузить данные.'),response.status)
    } catch (error) {
      if (signal?.aborted) throw error
      if (retry && !attempt && (!response || response.status>=500 || controller.signal.aborted)) {
        await new Promise(resolve=>setTimeout(resolve,500))
        continue
      }
      if (controller.signal.aborted) throw Error('Сервер долго не отвечает. Проверь подключение и VPN.')
      if (!response) throw Error('Нет связи с Видиком. Проверь интернет или попробуй другую сеть.')
      if (error instanceof SyntaxError) throw Error('Не удалось получить ответ от Видика. Проверь подключение.')
      throw error
    } finally { clearTimeout(timer); signal?.removeEventListener('abort',abort) }
  }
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
  const [notice,setNotice] = useState('')
  const [partial,setPartial] = useState(false)
  const [loading,setLoading] = useState(!!user)
  const generation = useRef(0)
  const pending = useRef(false)
  const request = useRef<AbortController|null>(null)
  const offset = useRef(0)
  const scope = `chat=${chat || 0}&days=${tab===1 || tab===3 ? days : 0}`
  const sort = tab===2 ? 'saved' : tab===1 ? 'best' : tab===3 ? 'history' : mode
  function progress(p:Post, watched:boolean) {
    if (!user) return
    const active = generation.current
    const pending = writes.current
    const send = async () => {
      try {
        const {first} = await api<{first:boolean}>(`/api/posts/${p.id}/progress?watched=${watched}`, 'POST')
        if (active===generation.current) {
          if (watched) update(p.id,{watched:true})
          if (first) setUnseen(n=>Math.max(0,n-1))
        }
      } catch (e) {
        if (active===generation.current && e instanceof RequestError && [401,403,404].includes(e.status))
          failure(e,'',p.id)
      }
    }
    const next = pending.get(p.id)?.then(send) ?? send()
    pending.set(p.id,next)
    void next.finally(()=>{ if(pending.get(p.id)===next) pending.delete(p.id) })
  }
  function fail(e: Error) {
    request.current?.abort()
    setPosts([]); setSelected(null); setStats(undefined); setMore(false); setError(e.message)
  }
  function failure(e:unknown, message:string, id?:number) {
    if (e instanceof RequestError && e.status===404 && id!==undefined) {
      setPosts(old=>old.filter(p=>p.id!==id))
      setSelected(old=>old?.id===id ? null : old)
      setNotice('Публикация больше недоступна')
    } else if (e instanceof RequestError && [401,403].includes(e.status)) fail(e)
    else setNotice(message)
  }
  useEffect(()=>{
    if (!notice) return
    const timer=window.setTimeout(()=>setNotice(''),4500)
    return ()=>clearTimeout(timer)
  },[notice])
  async function load(reset=false, random=false) {
    if (!user || (pending.current && !reset)) return
    if (reset) generation.current++
    const current = generation.current
    request.current?.abort()
    const controller=new AbortController()
    request.current=controller
    pending.current = true
    try {
      const page = await api<Page>(`/api/feed?${scope}&sort=${random?'random':sort}&offset=${reset?0:offset.current}&cursor=${reset?'':cursor.current}`,
        'GET',undefined,controller.signal)
      if (current !== generation.current || controller.signal.aborted) return
      setError('')
      setPartial(old=>!!page.partial || !reset && old)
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
      if (current===generation.current && !controller.signal.aborted) {
        if (!posts.length) fail(e as Error)
        else failure(e,reset?'Не удалось обновить ленту':'Не удалось загрузить продолжение ленты')
      }
    } finally {
      if (current===generation.current && request.current===controller) { pending.current=false;setLoading(false) }
    }
  }
  useEffect(()=>{
    if (!user) return
    const current = ++generation.current
    setPosts([]); setError(''); setNotice(''); setPartial(false); setStats(undefined); setMore(false); setLoading(true)
    void Promise.all(writes.current.values()).then(()=>{
      if (current!==generation.current) return
      void load(true)
      if (tab!==1 && tab!==3) return
      const revision=generation.current
      void api<Stats>(`/api/stats?${scope}`).then(data=>{
        if (generation.current===revision) setStats(data)
      }).catch(e=>{ if (generation.current===revision) failure(e,'Не удалось обновить статистику') })
    })
    return ()=>{ generation.current++; request.current?.abort() }
  },[user,chat,tab,mode,days])
  function update(id:number, patch:Partial<Post>) {
    setPosts(old=>old.map(p=>p.id===id ? {...p,...patch} : p))
    setSelected(old=>old?.id===id ? {...old,...patch} : old)
  }
  const voting = useRef(new Map<number,Promise<Voter[]>>())
  const reading = useRef(new Map<number,AbortController>())
  const intended = useRef(new Map<number,number>())
  const backoff = useRef({id:0,until:0})
  function react(p:Post, reaction:number) {
    const next = (intended.current.get(p.id) ?? p.vote)===reaction ? -1 : reaction
    intended.current.set(p.id,next)
    return votes(p.id,next)
  }
  function refresh(id:number) {
    if (reading.current.has(id) || voting.current.has(id) ||
        (backoff.current.id===id && Date.now()<backoff.current.until)) return
    void votes(id)
  }
  async function votes(id:number, reaction?:number) {
    const current=generation.current
    const write = reaction!==undefined
    const previous=voting.current.get(id)
    if (!write && previous) {
      const rows=await previous.catch(()=>undefined)
      if (current===generation.current && !voting.current.has(id)) return rows
      return
    }
    reading.current.get(id)?.abort()
    const controller=new AbortController()
    const send=()=>api<Voter[]>(`/api/posts/${id}/vote?reaction=${reaction}`,'POST')
    const operation=write ? (previous ? previous.then(send,send) : send()) :
      api<Voter[]>(`/api/posts/${id}/voters`,'GET',undefined,controller.signal)
    if (write) voting.current.set(id,operation)
    else reading.current.set(id,controller)
    try {
      const rows = await operation
      if (current!==generation.current || controller.signal.aborted ||
          (write && voting.current.get(id)!==operation)) return
      update(id,{vote:rows.find(v=>v.id===user?.id)?.reaction ?? -1,
        votes:[0,1,2,3].map(i=>rows.filter(v=>v.reaction===i).length)})
      return rows
    } catch (e) {
      if (current===generation.current && !controller.signal.aborted) {
        if (!write) backoff.current={id,until:Date.now()+45000}
        failure(e,write?'Не удалось подтвердить реакцию':'Не удалось обновить реакции',id)
      }
    } finally {
      if (reading.current.get(id)===controller) reading.current.delete(id)
      if (voting.current.get(id)===operation) {
        voting.current.delete(id)
        intended.current.delete(id)
      }
    }
  }
  const saving=useRef(new Set<number>())
  async function save(p:Post) {
    if (saving.current.has(p.id)) return
    saving.current.add(p.id)
    const current=generation.current
    try {
      const saved = await api<boolean>(`/api/posts/${p.id}/bookmark?saved=${!p.saved}`, 'POST')
      if (current===generation.current) update(p.id,{saved})
    } catch (e) { if (current===generation.current) failure(e,'Не удалось обновить избранное',p.id) }
    finally { saving.current.delete(p.id) }
  }
  return {posts,chats,stats,more,error,loading,load,votes,react,refresh,save,selected,setSelected,progress,unseen,
    notice:notice || (partial || stats?.partial ? 'Не все беседы удалось проверить' : '')}
}
