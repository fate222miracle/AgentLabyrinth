const {chromium}=require(process.cwd()+'/apps/web/node_modules/playwright'),{pathToFileURL}=require('url')
const out = __dirname + '/../../artifacts/windpost-island'
;(async()=>{
 require('node:fs').mkdirSync(out+'/review',{recursive:true})
 const browser=await chromium.launch({channel:process.env.AGENTLABYRINTH_E2E_CHANNEL || 'chromium',headless:true,args:['--enable-unsafe-swiftshader']})
 try{
 const page=await browser.newPage({viewport:{width:1180,height:790},reducedMotion:'reduce'})
 const logs=[]
 page.setDefaultTimeout(25000)
 page.on('pageerror',e=>logs.push(e.message));page.on('console',m=>{if(m.type()==='error'||m.text().startsWith('Slots'))logs.push(m.text())})
 page.on('request',r=>{if(/^https?:/.test(r.url()))logs.push(r.url())})
 await page.goto(pathToFileURL(out+'/Island.html').href)
 await page.locator('#loading').waitFor({state:'detached',timeout:25000})
 const dusk = await page.screenshot({path:out+'/review/Island.png'})
 if(await page.locator('#motion').textContent()!=='播放动效')throw Error('reduced motion')
 await page.getByText('灯塔',{exact:true}).click()
 await page.screenshot({path:out+'/review/Beacon.png'})
 await page.getByText('白昼',{exact:true}).click()
 await page.locator('#reset').click()
 const daylight = await page.screenshot({path:out+'/review/Day.png'})
 if(daylight.equals(dusk))throw Error('Lighting did not change')
 await page.getByText('暮色',{exact:true}).click()
 for(const cap of ['风车坡','冷链港','杉木谷','观星台','海滨镇','俯瞰','山背邮站']){
  await page.getByText(cap,{exact:true}).click()
  if(await page.locator('nav [aria-pressed=true]').textContent()!==cap)throw Error(cap)
  if(cap==='风车坡'){
    await page.screenshot({path:out+'/review/Mill.png'})
    await page.locator('#motion').click()
    await page.waitForTimeout(1410)
    await page.locator('#motion').click()
    await page.screenshot({path:out+'/review/Turn.png'})
    const a=await page.locator('canvas').screenshot()
    await page.waitForTimeout(290)
    const b=await page.locator('canvas').screenshot()
    if(!a.equals(b))logs.push('not paused')
  }
  if(cap==='山背邮站')await page.screenshot({path:out+'/review/Dock.png'})
  if(cap==='杉木谷'){
   await page.screenshot({path:out+'/review/Valley.png'})
   await page.locator('#proxy').click()
   await page.screenshot({path:out+'/review/NoCrew.png'})
   await page.locator('#proxy').click()
  }
 }
 await page.locator('#reset').click()
 for(const [x,y] of [[332,529],[626,566],[480,286]]){
  await page.locator('#reset').click()
  await page.mouse.move(x,y)
  console.log('seal',x,y,await page.locator('canvas').getAttribute('title'))
  await page.mouse.click(x,y)
  if(!await page.locator('nav [aria-pressed=true]').count()||await page.locator('nav [aria-pressed=true]').textContent()!=='山背邮站')logs.push('missed '+x)
 }
 await page.locator('#reset').click()
 await page.getByText('杉木谷',{exact:true}).click();await page.mouse.click(332,364)
 if(!await page.locator('nav [aria-pressed=true]').count()||await page.locator('nav [aria-pressed=true]').textContent()!=='山背邮站')logs.push('valley marker')
 await page.locator('#reset').click()
 await page.setViewportSize({width:390,height:844})
 await page.screenshot({path:out+'/review/Mobile.png'})
 await page.getByText('灯塔',{exact:true}).click()
 await page.screenshot({path:out+'/review/MobileBeacon.png'})
 await page.setViewportSize({width:1080,height:740});await page.emulateMedia({reducedMotion:'no-preference'});await page.getByText('观星台',{exact:true}).click();await page.waitForTimeout(1100);await page.screenshot({path:out+'/review/Mountain.png'})
 await page.locator('#motion').click();await page.waitForTimeout(420);await page.locator('#motion').click()
 await page.goto(pathToFileURL(out+'/Compare.html').href)
 for(const title of ['只看V3','只看V4','对照']){await page.getByText(title,{exact:true}).click();console.log(title,await page.locator('input').inputValue())}
 await page.screenshot({path:out+'/review/Compare.png'})
 if(!await page.locator('img').evaluateAll(images=>images.length===2 && images.every(i=>i.naturalWidth>0)))throw Error('Missing renders')
 console.log('browser errors, wrong slot counts or network:',logs)
 if(logs.length)throw Error('inspection required')
 }finally{await browser.close()}
})()
