// Use the compiled Web image and original demo media. No Telegram credentials.
const {chromium} = require('playwright-core')
const assert = require('node:assert/strict')

async function check(browser) {
  const page = await browser.newPage({viewport:{width:375,height:812}, isMobile:true, hasTouch:true})
  const errors = [], writes = [], feeds = [], external = []
  let health = 0, sdk = 0, logins = 0, rejectLogin = false, blockSdk = false
  page.on('pageerror', error => errors.push(error.message))
  page.setDefaultTimeout(15000)
  const chat = {id:'-101', name:'Друзья'}
  const posts = [1,-1,-2].map((id,i) => ({
    id, chat, author:'Саша', title:'instagram', link:'https://example.com',
    shares:i ? 1 : 3, others:i ? [] : ['Нина'],
    votes:[0,0,0,0], vote:-1, saved:false,
    files:[{src:`/ride.mp4?clip=${i}`, kind:'video'}],
  }))
  const origin = process.env.WEB_ORIGIN
  let failPreload=false
  let releaseMedia
  const delayed = new Promise(resolve=>{ releaseMedia=resolve })
  await page.addInitScript(()=>{
    const play = HTMLMediaElement.prototype.play
    HTMLMediaElement.prototype.play = function() {
      if ((this.src.includes('clip=1') || (this.src.includes('clip=0') && sessionStorage.blockStart)) && !this.muted)
        return Promise.reject(new DOMException('Gesture required','NotAllowedError'))
      return play.call(this)
    }
  })
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) { external.push(url.origin); return route.abort() }
    if (url.pathname.startsWith('/telegram-web-app.')) {
      if (++sdk===1 || blockSdk) return route.abort()
      return route.continue()
    }
    const reply = json => route.fulfill({json})
    switch (url.pathname) {
      case '/ride.mp4':
        if (url.searchParams.get('clip')==='0') await delayed
        if (failPreload && url.searchParams.get('clip')==='1')
          return route.fulfill({status:503,body:''})
        return route.continue()
      case '/slide.svg':
        return route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"/>'})
      case '/health': return ++health===1 ? route.abort() : reply({mode:'live'})
      case '/api/session':
        logins++
        if (rejectLogin) return route.fulfill({status:401,json:{detail:'expired_init'}})
        if (route.request().headers()['x-telegram-init-data']!=='test-only') return route.abort()
        return reply({id:123,name:'Нина',preload:2})
      case '/api/feed':
        feeds.push(url.searchParams.get('sort'))
        return reply({posts,unseen:3,cursor:'',more:false,chats:[chat]})
      case '/api/stats':
        return reply({watched:1,metrics:[0,0,0],authors:[],fans:[],recipients:[],poop:[]})
      default:
        if (url.pathname.endsWith('/progress')) {
          writes.push(url)
          return reply({first:writes.length===1})
        }
        return route.continue()
    }
  })
  await page.goto(origin+'/#tgWebAppData=test-only')
  await page.locator('#boot').waitFor()
  await page.getByLabel('Загрузка медиа').waitFor()
  assert.equal(await page.getByLabel('Воспроизвести',{exact:true}).count(),0)
  await page.locator('article').first().locator('.surface').tap()
  releaseMedia()
  await page.waitForFunction(()=>document.querySelectorAll('video')[1]?.buffered.length &&
    document.querySelectorAll('video')[2]?.buffered.length)
  assert.equal(feeds[0], 'personal')
  assert.equal(health,2)
  assert.equal(sdk,2)
  assert.deepEqual(external,[])
  const [current, next, third] = await page.locator('video').elementHandles()
  assert(await third.evaluate(el=>el.paused && el.currentTime===0))
  assert(await current.evaluate(el=>!el.muted && !el.paused))
  const first = page.locator('article').first()
  await first.getByText('Отправок: 3').waitFor()
  await first.getByText('Ещё делились: Нина').waitFor()
  await first.getByLabel('Громкость').fill('37')
  assert.equal(await current.evaluate(el=>el.volume),.37)
  await first.getByLabel('Выключить звук').tap()
  assert(await current.evaluate(el=>el.muted))
  await first.getByLabel('Включить звук').tap()
  assert(await current.evaluate(el=>!el.muted && el.volume===.37))
  assert(await next.evaluate(el=>el.paused && el.currentTime===0))
  await page.locator('sup:text-is("2")').waitFor()
  assert.equal(writes[0].searchParams.get('watched'),'true')
  assert(writes.every(url=>url.pathname==='/api/posts/1/progress'))
  await current.evaluate(el=>el.pause())
  const bar = first.getByLabel('Перемотка')
  const box = await bar.boundingBox()
  const cdp = await page.context().newCDPSession(page)
  const touch = (type,f,dy=0)=>cdp.send('Input.dispatchTouchEvent',{type,
    touchPoints:type==='touchEnd'?[]:[{x:box.x+box.width*f,y:box.y+box.height/2+dy}]})
  await touch('touchStart',.15)
  await touch('touchMove',.75,-30)
  await page.waitForFunction(el=>el.valueAsNumber/el.max>.7,await bar.elementHandle())
  await touch('touchMove',.4)
  await touch('touchEnd')
  await page.waitForFunction(el=>!el.seeking && Math.abs(el.currentTime/el.duration-.4)<.03,current)
  assert(await current.evaluate(el=>el.paused))
  assert.equal(await page.locator('.feed').evaluate(el=>el.scrollTop),0)
  await page.locator('.feed').evaluate(el=>el.scrollTop=el.clientHeight)
  await page.waitForFunction(el=>el.isConnected && el.currentTime>.2, next)
  assert.equal(await next.evaluate(el=>el.volume),.37)
  assert(await next.evaluate(el=>el.muted && !el.paused))
  await page.locator('article').nth(1).getByLabel('Включить звук').tap()
  assert(await next.evaluate(el=>!el.muted && el.volume===.37))
  await next.evaluate(el=>{el.currentTime=el.duration*.7})
  await page.waitForFunction(el=>!el.seeking && el.currentTime>1,next)
  await page.locator('.feed').evaluate(el=>el.scrollTop=0)
  await page.waitForFunction(el=>!el.paused && el.currentTime<1,current)
  await page.locator('.feed').evaluate(el=>el.scrollTop=el.clientHeight)
  await page.waitForFunction(el=>!el.paused && !el.seeking && el.currentTime<1,next)
  assert(writes.every(url=>!url.searchParams.has('seconds')))
  await page.getByText('Профиль').tap()
  await page.getByText('История просмотров · 1').waitFor()
  assert.equal(feeds.at(-1),'history')
  await page.evaluate(()=>{sessionStorage.blockStart='1'})
  rejectLogin=true
  await page.reload()
  await page.getByText(/Данные запуска устарели/).waitFor()
  assert.equal(logins,2)
  rejectLogin=false
  failPreload=true
  posts[2].files=Array.from({length:15},(_,i)=>({src:`/slide.svg?i=${i}`,kind:'photo'}))
  await page.getByText('Повторить').click()
  await page.locator('.feed').waitFor()
  await page.waitForFunction(()=>document.querySelector('video')?.volume===.37)
  await first.getByText('Коснись для звука').waitFor()
  await first.locator('.surface').tap()
  await page.waitForFunction(()=>{
    const el=document.querySelector('video')
    return !el.muted && !el.paused && el.volume===.37 && el.currentTime>0
  })
  await first.getByLabel('Выключить звук').tap()
  await first.locator('.surface').tap()
  await page.waitForFunction(()=>document.querySelector('video').paused)
  assert(await first.locator('video').evaluate(el=>el.muted))
  assert.equal(await first.locator('.soundPrompt').count(),0)
  await page.waitForFunction(()=>!!document.querySelectorAll('video')[1]?.error)
  failPreload=false
  await page.locator('.feed').evaluate(el=>el.scrollTop=el.clientHeight)
  await page.waitForFunction(()=>document.querySelectorAll('article')[1].querySelector('video').currentTime>.1)
  await page.locator('.feed').evaluate(el=>el.scrollTop=2*el.clientHeight)
  const album = page.locator('article').nth(2)
  await album.locator('img').first().waitFor()
  await album.getByLabel('Загрузка медиа').waitFor({state:'hidden'})
  assert.equal(await album.locator('.play').count(),0)
  blockSdk=true
  await page.reload()
  await page.getByText(/Не удалось загрузить библиотеку Telegram/).waitFor()
  assert.equal(logins,3)
  assert.deepEqual(errors,[])
}

async function main() {
  const browser = await chromium.launch({
    executablePath:process.env.CHROME_BIN,
    args:['--autoplay-policy=no-user-gesture-required'],
  })
  try { await check(browser) } finally { await browser.close() }
  console.log('Local SDK, retry, login errors, mobile feed, sound, buffer and history: OK')
}
main().catch(error=>{console.error(error); process.exitCode=1})
