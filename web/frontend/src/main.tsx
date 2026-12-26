import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Bookmark, ChevronDown, Clapperboard, CircleUserRound, Dices, Maximize, MessagesSquare, Minimize, Music2, Play, Trophy } from 'lucide-react'
import { Sound, useVolume, Volume } from './Volume'
import './style.css'
import { demoVoters, Profile, reactions, VoteButton, Voters } from './Voters'
import { api, Post, User, useTimeline, Voter } from './live'

type MiniApp = {
  initData: string
  ready(): void
  expand(): void
  isVersionAtLeast(version: string): boolean
  disableVerticalSwipes(): void
  platform: string
  isFullscreen?: boolean
  requestFullscreen?(): void
  setHeaderColor(color: string): void
}
function loadTelegram():Promise<MiniApp> {
  const host = window as Window & { Telegram?: {WebApp: MiniApp} }
  if (host.Telegram?.WebApp) return Promise.resolve(host.Telegram.WebApp)
  return new Promise((resolve,reject)=>{
    const timer = window.setTimeout(()=>reject(Error('Не удалось загрузить библиотеку Telegram. Проверь подключение.')),8000)
    function load(retry:boolean) {
      const script = document.createElement('script')
      script.src = '/telegram-web-app.baa788a6.js'
      script.onload = ()=>{
        clearTimeout(timer)
        if (host.Telegram?.WebApp) resolve(host.Telegram.WebApp)
        else reject(Error('Не удалось запустить библиотеку Telegram. Обнови приложение Telegram.'))
      }
      script.onerror = ()=>{
        if (retry) { window.setTimeout(()=>load(false),500); return }
        clearTimeout(timer)
        reject(Error('Не удалось загрузить библиотеку Telegram. Проверь подключение.'))
      }
      document.head.appendChild(script)
    }
    load(true)
  })
}

function Retry({message}:{message:string}) {
  return <div className="retry" role="alert">{message}
    <button onClick={()=>location.reload()}>Повторить</button>
  </div>
}

const demoChats = [
  {id: 'work', name: 'После работы'},
  {id: 'friends', name: 'Свои люди'},
]
const demoPosts = [
  {id: 0, chat: demoChats[0], author: 'Саша', title: 'Когда в пятницу закрыл последний таск', src: '/ride.mp4',
    poster: '/ride.jpg', slides: [] as string[], votes: [18, 5, 6, 1]},
  {id: 1, chat: demoChats[1], author: 'Лера', title: 'Режим «Не беспокоить»', src: '/night.m4a',
    poster: '/cat0.jpg', slides: ['/cat0.jpg', '/cat1.jpg'], votes: [9, 32, 7, 0]},
  {id: 2, chat: demoChats[0], author: 'Даня', title: 'Кто перемотал субботу?', src: '/night.m4a',
    poster: '/weekend0.jpg', slides: ['/weekend0.jpg', '/weekend1.jpg'], votes: [5, 11, 2, 1]},
  {id: 3, chat: demoChats[1], author: 'Саша', title: 'Быстрая зарядка', src: '/night.m4a',
    poster: '/energy0.jpg', slides: ['/energy0.jpg', '/energy1.jpg'], votes: [7, 8, 6, 2]},
]
const tabs = ['Лента', 'Рейтинг', 'Избранное', 'Профиль']
const icons = [Clapperboard, Trophy, Bookmark, CircleUserRound]
type Actions = {saved: boolean, vote: number, save(): void, react(i: number): void, inspect(i: number): void}
const time = (t: number) => `${Math.floor(t/60)}:${String(Math.floor(t%60)).padStart(2, '0')}`

function Card({post, active, preload, ready, sound, actions, progress, congested}: {
  preload:boolean, ready():void, congested():void
  progress(p:Post, watched:boolean):void
  post: Post, active: boolean, sound: Sound, actions: Actions
}) {
  const media = useRef<HTMLVideoElement>(null)
  useLayoutEffect(()=>{
    if (!sound.systemOnly) media.current!.volume=sound.level/100
  },[sound.level,sound.systemOnly])
  const [slide, setSlide] = useState(0)
  const [playback,setPlayback] = useState<'loading'|'playing'|'paused'>('loading')
  const [autoMuted,setAutoMuted] = useState(false)
  const attempt = useRef(0)
  const [elapsed, setElapsed] = useState(0)
  const [duration, setDuration] = useState(0)
  const [dragTime,setDragTime] = useState<number|null>(null)
  const position = dragTime ?? elapsed
  function seek(seconds:number) {
    if (!duration || !media.current) return
    setElapsed(seconds)
    media.current.currentTime = seconds
  }
  function scrub(e:React.PointerEvent<HTMLInputElement>) {
    const bar = e.currentTarget
    if (!bar.hasPointerCapture(e.pointerId)) return
    const {left,width} = bar.getBoundingClientRect()
    const seconds = duration * Math.min(1,Math.max(0,(e.clientX-left)/width))
    setDragTime(seconds)
    // Keep the thumb responsive even while a previous Range request is pending.
    if (e.type==='pointerup' || !media.current?.seeking) seek(seconds)
  }
  const [failed, setFailed] = useState(false)
  const [loadedPhoto,setLoadedPhoto] = useState('')
  const photoReady = !!loadedPhoto && loadedPhoto===post.slides[slide]
  const album = post.slides.length > 0
  const file = post.files?.[slide]
  const videoSlide = album && file?.kind === 'video'
  const src = videoSlide ? file.src : post.src
  const warm = preload && (!album || videoSlide)
  // Keep the buffered element on a swipe. Promote a rejected or still
  // unstarted preload to a foreground request instead of retrying at low priority.
  const warmed = useRef('')
  const [promoted,setPromoted] = useState(false)
  const background = warm && !active || active && warmed.current===src && !promoted
  const mediaUrl = background && src.startsWith('/api/') ?
    `${src}${src.includes('?')?'&':'?'}preload=1` : src
  useLayoutEffect(()=>{
    const el=media.current!
    if (!active) {
      warmed.current=warm ? src : ''
      setPromoted(false)
      if (!warm && el.currentSrc) el.load()
    } else if (background && (!el.readyState || el.error)) setPromoted(true)
  },[active,warm,src,background])
  const poster = videoSlide ? '' : post.slides[slide] ?? post.poster
  const report = useRef(progress)
  report.current = progress
  const latest = useRef(post)
  latest.current = post
  const mark = useRef(()=>{})
  useEffect(()=>{
    if (!active || !post.files || file?.large) return
    const el = media.current!
    let seen = false, played = 0, last = el.currentTime
    let saved:boolean|undefined
    const entered = performance.now()
    function flush() {
      if (saved===seen) return
      saved=seen
      report.current(latest.current,seen)
    }
    mark.current=()=>{
      if (seen || document.hidden) return
      seen=true
      flush()
    }
    function tick() {
      const current = el.currentTime
      if (current>last && current-last<1 && !el.seeking && !document.hidden && !el.paused) {
        played+=current-last
        if (played>=Math.min(3,el.duration/2)) mark.current()
      }
      last=current
    }
    function hidden() { if (document.hidden && (seen || played>0)) flush() }
    if (!album) el.addEventListener('timeupdate',tick)
    document.addEventListener('visibilitychange',hidden)
    return ()=>{
      el.removeEventListener('timeupdate',tick)
      document.removeEventListener('visibilitychange',hidden)
      mark.current=()=>{}
      if (!el.error && (seen || played>0 || performance.now()-entered>80)) flush()
    }
  },[active,post.id])
  useEffect(()=>{
    if (!active || !photoReady || post.slides.length!==1 || videoSlide) return
    let timer:number
    function restart() {
      clearTimeout(timer)
      if (!document.hidden) timer=window.setTimeout(()=>mark.current(),2000)
    }
    restart()
    document.addEventListener('visibilitychange',restart)
    return ()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',restart)}
  },[active,photoReady])
  useEffect(()=>{
    if (active && ((!src && photoReady) || failed || file?.large || playback==='paused')) ready()
  },[active,src,photoReady,failed,file?.large,playback])
  async function play() {
    const el = media.current!
    const id = ++attempt.current
    setPlayback('loading')
    try {
      await el.play()
    } catch (error) {
      if (id!==attempt.current) return
      if (error instanceof DOMException && error.name==='NotAllowedError' && !el.muted) {
        // A WebView may allow silent autoplay only. Keep the saved volume intact.
        el.muted=true
        setAutoMuted(true)
        try { await el.play(); return } catch {
          if (id!==attempt.current) return
          // A manual Play gesture can start directly with sound.
          el.muted=false
          setAutoMuted(false)
        }
      }
      if (id===attempt.current) setPlayback('paused')
    }
  }
  useLayoutEffect(() => {
    const el = media.current!
    // A card ahead of the current one can retain a decoded, paused video.
    if (active && src && el.readyState && el.currentTime) el.currentTime=0
    function sync() {
      ++attempt.current
      if (active && src && !file?.large && !document.hidden) {
        if (el.error) el.load() // Retry a failed speculative preload on activation.
        void play()
      } else {
        el.pause()
        setAutoMuted(false)
        setPlayback('loading')
      }
    }
    sync()
    document.addEventListener('visibilitychange', sync)
    return () => { ++attempt.current; document.removeEventListener('visibilitychange', sync); el.pause() }
  }, [active,mediaUrl,file?.large])
  useEffect(()=>{
    const el=media.current!
    setDragTime(null)
    setElapsed(el.currentTime)
    setDuration(el.duration || 0)
    setFailed(!!el.error)
  },[mediaUrl,active])
  function restoreSound() {
    // Unmute synchronously inside the gesture, before React's next render.
    const el = media.current!
    ++attempt.current
    el.muted=false
    setAutoMuted(false)
    if (el.paused) void play()
  }
  function toggle() {
    if (autoMuted && !failed) { restoreSound(); return }
    if (!src || (playback==='loading' && !failed)) return
    if (failed) { setFailed(false); media.current?.load() }
    if (media.current?.paused) void play()
    else media.current?.pause()
  }
  const volume = autoMuted ? {...sound, muted:true, change:(value:number)=>{
    if (value>0) restoreSound()
    else setAutoMuted(false)
    sound.change(value)
  }} : sound
  const loading = src ? playback==='loading' : album && !photoReady
  return <article aria-label={post.title} style={{'--poster': poster && active ? `url("${poster}")` : 'none'} as React.CSSProperties}>
    <video ref={media} muted={volume.muted} loop playsInline preload={warm || active ? 'auto' : 'none'}
      src={(active || warm) && !file?.large && mediaUrl || undefined}
      poster={!album && post.poster || undefined} className={album && !videoSlide ? 'soundtrack' : ''}
      onTimeUpdate={e => setElapsed(e.currentTarget.currentTime)}
      onLoadedMetadata={e=>setDuration(e.currentTarget.duration)}
      onPlaying={()=>{if(active){setPlayback('playing');ready()}}}
      onWaiting={e=>{if(active && !e.currentTarget.paused) setPlayback('loading')}}
      onPause={e=>{if(active && !document.hidden && e.currentTarget.paused) setPlayback('paused')}}
      onError={() => {
        if (background) {
          congested()
          if (active && mediaUrl!==src) { setPromoted(true);return }
        }
        setFailed(true)
      }} />
    {album && <div className="slides" style={{position:'absolute',inset:0}} onScroll={e => {
      const el = e.currentTarget
      const next=Math.round(el.scrollLeft / el.clientWidth)
      if (next!==slide && next>=0 && next<post.slides.length) {
        mark.current()
        setSlide(next)
      }
    }}>
      {post.slides.map((src,i) => <button key={src} onClick={toggle} aria-label={`Слайд ${i+1}, воспроизведение`}>
        {post.files?.[i].kind !== 'video' && (!post.files || active && Math.abs(i-slide)<=1) &&
          <img src={src} alt={`Слайд ${i+1}`} ref={el=>{
            if (i===slide && el?.complete && el.naturalWidth && !photoReady) setLoadedPhoto(src)
          }} onLoad={()=>{if(i===slide) setLoadedPhoto(src)}} onError={()=>{if(i===slide) setFailed(true)}}/>}
      </button>)}
    </div>}
    {!album && <button className="surface" onClick={toggle}
      aria-label={autoMuted ? 'Коснись видео для звука' : playback==='playing' ? 'Пауза' : 'Смотреть'} />}
    {active && autoMuted && playback==='playing' && !failed &&
      <button className="soundPrompt" onClick={restoreSound}>Коснись для звука</button>}
    {post.link && (failed || file?.large) ? <a className="play" href={post.link}>Открыть оригинал</a> :
    active && loading && !failed ? <span className="play buffering" role="status" aria-label="Загрузка медиа"/> :
    src && (playback==='paused' || failed) && <button className="play" onClick={toggle} aria-label="Воспроизвести">
      {failed ? 'Повторить' : <Play fill="white" size={32}/>}
    </button>}
    {album && <div className="dots">{post.slides.map((s,i) =>
      <i key={s} className={slide === i ? 'current' : ''}/>)}</div>}
    <aside>
      {reactions.map((emoji,i) => {
        const count = post.votes[i]+Number(!post.files && actions.vote === i)
        return <VoteButton key={emoji} index={i} count={count} selected={actions.vote === i}
          onVote={() => actions.react(i)} onInspect={() => actions.inspect(i)}/>
      })}
      <button onClick={actions.save} aria-pressed={actions.saved} aria-label="Сохранить">
        <Bookmark fill={actions.saved ? 'currentColor' : 'none'}/>
      </button>
    </aside>
    <section>
      <strong><b>{post.author[0]}</b>{post.author}<small>· {post.chat.name}</small></strong>
      <p>{post.title}{(post.shares ?? 0)>1 && ` · Отправок: ${post.shares}`}</p>
      {!!post.others?.length && <small className="shared">Ещё делились: {post.others.join(', ')}</small>}
      {post.link ? <a href={post.link}>К публикации ↗</a> : <small><Music2 size={14}/> Ночной маршрут · Видик</small>}
    </section>
    {src && !file?.large && <footer>
      <input type="range" min="0" max={duration || 1} step=".01" value={position}
        style={{'--progress': `${duration ? position/duration*100 : 0}%`} as React.CSSProperties}
        aria-label="Перемотка" onChange={e => seek(e.target.valueAsNumber)}
        onPointerDown={e=>{
          if (!e.isPrimary || e.button!==0 || !duration) return
          e.preventDefault()
          e.currentTarget.setPointerCapture(e.pointerId)
          scrub(e)
        }}
        onPointerMove={scrub} onPointerUp={scrub} onLostPointerCapture={()=>setDragTime(null)}/>
      <small>{time(position)}</small>
      <Volume sound={volume}/>
    </footer>}
  </article>
}

function App({user}: {user: User|null}) {
  const [tab, setTab] = useState(0)
  const [chat, setChat] = useState('')
  const [mode, setMode] = useState(user?'personal':'new')
  const [index, setIndex] = useState(0)
  const sound = useVolume()
  const [clean, setClean] = useState(false)
  const [days,setDays] = useState(0)
  const live = useTimeline(user, chat, tab, mode, days)
  const {selected,setSelected} = live
  const chats = user ? live.chats : demoChats
  const posts: Post[] = user ? live.posts : demoPosts
  const [votes, setVotes] = useState(demoPosts.map(() => -1))
  const [saved, setSaved] = useState(demoPosts.map(() => false))
  const [rows,setRows] = useState<Voter[]>([])
  const [sheet, setSheet] = useState<{id:number, filter:number} | null>(null)
  const visible = posts.filter(p => !chat || p.chat.id === chat)
  const people = user ? [] : visible.map(p => ({id: p.id, author: p.author, voters: demoVoters(p.votes, votes[p.id], p.id)}))
  const savedCount = visible.filter(p => saved[p.id]).length
  const feed = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const el = feed.current
    if (!el) return
    let height = el.clientHeight
    const resize = new ResizeObserver(() => {
      if (height === el.clientHeight) return
      const current = Math.round(el.scrollTop / height)
      height = el.clientHeight
      el.scrollTop = current * height
    })
    resize.observe(el)
    return () => resize.disconnect()
  }, [tab, chat])
  const score = (p: Post) => p.votes.reduce((a,b) => a+b) + Number(!user && votes[p.id] !== -1)
  const ranked = user ? visible : [...visible].sort((a,b) => score(b)-score(a))
  const authors = new Map<string, number>()
  for (const post of visible) authors.set(post.author, (authors.get(post.author) ?? 0) + score(post))
  const order = selected && user && !live.error ? [visible.find(p=>p.id===selected.id) ?? selected,
    ...visible.filter(p=>p.id!==selected.id)] : mode==='best' ? ranked : visible
  const current = order[index]?.id
  const [buffered,setBuffered] = useState<number>()
  const [prefetch,setPrefetch] = useState<number[]>([])
  const ahead = new Set<number>()
  const [slow,setSlow] = useState(false)
  useEffect(()=>{
    if (!slow) return
    const timer=window.setTimeout(()=>setSlow(false),30000)
    return ()=>clearTimeout(timer)
  },[slow])
  const depth = Math.min(slow ? 1 : 3, user ? user.preload ?? 1 : 0)
  for (let i=index+1; i<order.length && ahead.size<depth; i++) {
    const file = order[i].files?.[0]
    if (file?.kind==='video' && !file.large) ahead.add(i)
  }
  const upcoming = [...ahead].map(i=>order[i].id).join(',')
  useEffect(()=>{
    let timer:number
    function schedule() {
      clearTimeout(timer)
      const ids = upcoming ? upcoming.split(',').map(Number) : []
      if (document.hidden || tab!==0 || !user) { setPrefetch([]);return }
      setPrefetch(previous=>previous.filter(id=>ids.includes(id)))
      if (current===buffered) timer=window.setTimeout(()=>setPrefetch(ids),350)
    }
    schedule()
    document.addEventListener('visibilitychange',schedule)
    return ()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',schedule)}
  },[current,buffered,tab,user,upcoming])
  useEffect(()=>{
    if (!user || tab!==0 || !current) return
    const refresh = ()=>{ if (!document.hidden) live.refresh(current) }
    const timer = window.setInterval(refresh,20000)
    document.addEventListener('visibilitychange',refresh)
    return ()=>{clearInterval(timer);document.removeEventListener('visibilitychange',refresh)}
  },[user,tab,current])
  useEffect(()=>{
    if (user && tab===0 && live.more && index>=order.length-3) void live.load()
  },[user,tab,index,order.length,live.more])
  function open(i: number) {
    setTab(0)
    setIndex(i)
    requestAnimationFrame(() => {
      if (feed.current) feed.current.scrollTop = feed.current.clientHeight * i
    })
  }
  return <main className={clean ? 'clean' : ''}>
    <div className="viewport">
      <label className={`scope ${tab === 0 ? 'onFeed' : ''}`}>
        <MessagesSquare size={16}/>
        <span>{chats.find(c => c.id === chat)?.name ?? 'Все беседы'}</span>
        <ChevronDown size={16}/>
        <select aria-label="Беседа" value={chat} onChange={e => {
          setChat(e.target.value)
          setSelected(null)
          setIndex(0)
          setSheet(null)
        }}>
          <option value="">Все беседы</option>
          {chats.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
        </select>
      </label>
      {tab === 0 ? <>
        <div className="feed" key={chat} ref={feed} onScroll={e => {
          const el = e.currentTarget
          setIndex(Math.round(el.scrollTop / el.clientHeight))
        }}>
          {!order.length && <div className="empty">{live.error ? <Retry message={live.error}/> :
            live.loading ? 'Загружаем ленту…' : 'Пока нет публикаций'}</div>}
          {order.map((post,i) => user && Math.abs(i-index)>1 && !ahead.has(i) ? <article key={post.id}/> :
            <Card key={post.id} post={post} active={order[index] === post} progress={live.progress}
            ready={()=>setBuffered(post.id)} preload={ahead.has(i) && prefetch.includes(post.id)}
            congested={()=>setSlow(true)}
            sound={sound} actions={{
              saved: post.saved ?? saved[post.id], vote: post.vote ?? votes[post.id],
              inspect: async filter => {
                if (user) {
                  const result = await live.votes(post.id)
                  if (!result) return
                  setRows(result)
                }
                setSheet({id:post.id, filter})
              },
              save: () => user ? live.save(post) : setSaved(saved.map((v,i) => i === post.id ? !v : v)),
              react: n => user ? live.react(post,n) :
                setVotes(votes.map((v,i) => i === post.id ? (v === n ? -1 : n) : v)),
            }}/>)}
        </div>
        <header className={user?'personal':''}>
          {Object.entries({personal:'Для тебя',new:'Новые',best:'Лучшие'}).map(([key,title]) =>
            (user || key!=='personal') && <button key={key} aria-pressed={mode===key}
            onClick={() => {setSelected(null);setMode(key); open(0);if(user && mode===key) void live.load(true)}}>
              {title}{key==='personal' && live.unseen>0 && <sup aria-label={`Не просмотрено: ${live.unseen}`}>{live.unseen}</sup>}
            </button>)}
          <button aria-label="Случайный пост" disabled={!user && order.length < 2}
            onClick={() => {
              if(user) {setSelected(null);void live.load(true,true);open(0)}
              else open((index+1+Math.floor(Math.random()*(order.length-1)))%order.length)
            }}><Dices/></button>
        </header>
        <button className="focusToggle" aria-label={clean ? 'Показать панели' : 'Скрыть панели'}
          onClick={() => setClean(!clean)}>{clean ? <Minimize size={19}/> : <Maximize size={19}/>}</button>
      </> : <div className="page" key={`${tab}-${chat}`}>
        {!user && <em>Демо</em>}<h1>{tabs[tab]}</h1>
        {live.error && <Retry message={live.error}/>}
        {user && (tab===1 || tab===3) && <select aria-label="Период" value={days} onChange={e=>setDays(+e.target.value)}>
          <option value="0">За всё время</option><option value="7">За неделю</option><option value="30">За месяц</option>
        </select>}
        {tab === 1 && <>
          <div className="leaders"><strong>Авторы · получено реакций</strong>
            {(user ? live.stats?.authors ?? [] : [...authors].sort((a,b) => b[1]-a[1])).map(([name,total], i) =>
              <p key={i}>{i+1}. {name}<span>{total}</span></p>)}
          </div>
          <h2>Публикации</h2>
        </>}
        {tab === 3 && (!user || live.stats) && <Profile posts={people} saved={savedCount} user={user} stats={live.stats}/>}
        {tab===3 && user && <h2>История просмотров · {live.stats?.watched ?? 0}</h2>}
        {tab === 2 && !live.error && (user ? !visible.length : savedCount === 0) && <p>{chat ? 'В этой беседе нет сохранённых публикаций. ' : ''}Нажми на закладку в ленте, чтобы добавить сюда первый мем.</p>}
        {(tab !== 3 || user) && ranked.filter(p => tab !== 2 || p.saved || saved[p.id]).map((p,i) =>
          <button key={p.id} onClick={() => {if(user) setSelected(p);open(user ? 0 : order.indexOf(p))}}>
            {tab === 1 && <b>{i+1}</b>}{p.poster && <img loading="lazy" src={p.poster} alt=""/>}
            <div><strong>{p.author}</strong><p>{p.title}</p><small>{p.chat.name} · Реакции: {score(p)}</small></div>
          </button>)}
        {tab===1 && user && <button onClick={()=>live.load(true)}>Обновить рейтинг публикаций</button>}
        {live.more && <button onClick={()=>live.load()}>Показать ещё</button>}
      </div>}
      {live.notice && !live.error && <div role="status" className="notice">{live.notice}</div>}
    </div>
    <nav>{icons.map((Icon,i) => <button key={i} aria-pressed={tab===i}
      onClick={() => {setSelected(null);i === 0 ? open(0) : setTab(i)}}><Icon size={22}/>{tabs[i]}</button>)}</nav>
    {sheet && !live.error && <Voters posts={people} id={sheet.id} initial={sheet.filter} close={() => setSheet(null)}
      user={user} liveRows={rows}/>}
  </main>
}

const root = createRoot(document.getElementById('root')!)
async function start() {
  const ready = loadTelegram().then(telegram=>{
    // Let Telegram reveal the loading screen even while /health is retrying.
    telegram.ready()
    telegram.expand()
    if (telegram.isVersionAtLeast('7.7')) telegram.disableVerticalSwipes()
    if (telegram.isVersionAtLeast('8.0') && ['android', 'android_x', 'ios'].includes(telegram.platform)) {
      telegram.setHeaderColor('#101114')
      if (!telegram.isFullscreen) telegram.requestFullscreen?.()
    }
    return telegram
  })
  const [telegram,{mode}] = await Promise.all([ready,api<{mode:string}>('/health')])
  const user = mode==='demo' ? null : await api<User>('/api/session','POST',telegram.initData)
  root.render(<App user={user}/>)
}
start().catch(e=>root.render(<main><div className="empty"><Retry message={e.message}/></div></main>))
