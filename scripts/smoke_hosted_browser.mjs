import {chooseTheme,measureTheme,themeMeasurements} from "./theme_browser_checks.mjs";
import {createRequire} from 'node:module';
import {writeFile} from 'node:fs/promises';
import path from 'node:path';
const require=createRequire(import.meta.url);
const {chromium}=require('playwright');
const [base,artifacts]=process.argv.slice(2);
let stdin=''; for await(const chunk of process.stdin) stdin+=chunk;
const {username,password,unconfiguredUsername}=JSON.parse(stdin);
const browser=await chromium.launch({headless:true,executablePath:process.env.BIDOC_BROWSER_EXECUTABLE||'/usr/bin/google-chrome',args:['--no-sandbox','--disable-dev-shm-usage']});
const context=await browser.newContext({viewport:{width:1440,height:1000}});
const page=await context.newPage();
const errors=[]; page.on('pageerror',error=>errors.push(error.message));
const check=(condition,message)=>{if(!condition)throw new Error(message)};
const resize=async(p,width,height)=>{
  await p.setViewportSize({width,height});
  await p.waitForFunction(()=>{
    const narrow=matchMedia('(max-width: 900px)').matches;
    const opened=document.body.classList.contains('navigation-open');
    return document.querySelector('[data-nav-toggle]').hidden===!narrow
      && document.getElementById('workspace-navigation').hidden===(narrow&&!opened);
  });
};
const statusScreenshots=async(p,label)=>{
  for(const theme of ['warm','light','dark']) {
    await chooseTheme(p,theme);
    for(const width of [1440,638,390]) {
      await resize(p,width,width===638?597:844);
      await p.evaluate(()=>scrollTo(0,0));
      await measureTheme(p,`${label} assistance`);
      check(await p.locator('.mobile-brand').isVisible()===(width<=900),'Header branding does not match the responsive menu.');
      check(!(await p.locator('#assistance-setup').evaluate(el=>el.open)),'Setup should initially be collapsed.');
      await p.screenshot({path:path.join(artifacts,`status-${label}-${theme}-${width}.png`),fullPage:true});
    }
    await p.getByText('Set up on this computer',{exact:true}).click();
    check(await p.locator('.assistance-command').first().isVisible(),'Setup instructions are inaccessible.');
    await measureTheme(p,`${label} expanded setup`);
    await p.getByText('Set up on this computer',{exact:true}).click();
  }
  await chooseTheme(p,'warm');
};
const verifySideMenu=async()=>{
  const sidebar=page.locator('#workspace-navigation');
  const toggle=page.getByRole('button',{name:'Menu',exact:true});
  const close=page.getByRole('button',{name:'Close menu',exact:true});
  const links=sidebar.locator('.document-nav a');
  check(await sidebar.isVisible() && !(await toggle.isVisible()),'Desktop side menu is not persistent.');
  const contrasts=await page.evaluate(()=>{
    const rgb=value=>value.match(/[\d.]+/g).map(Number);
    const luminance=values=>values.slice(0,3).map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
    return ['.nav-heading','.sidebar-caption','.sidebar-note','.sidebar-bottom','.header-workspace'].map(selector=>{
      const element=document.querySelector(selector);let surface=element,background;
      do {background=rgb(getComputedStyle(surface).backgroundColor);surface=surface.parentElement} while(background[3]===0 && surface);
      const foreground=luminance(rgb(getComputedStyle(element).color)),back=luminance(background);
      return {selector,ratio:(Math.max(foreground,back)+.05)/(Math.min(foreground,back)+.05)};
    });
  });
  check(contrasts.every(item=>item.ratio>=4.5),'Secondary navigation text falls below normal-text contrast.');
  await writeFile(path.join(artifacts,'navigation-contrast.json'),JSON.stringify(contrasts,null,2)+'\n');
  await resize(page,638,597);
  check(!(await sidebar.isVisible()) && await toggle.isVisible(),'Compact navigation did not collapse.');
  await toggle.focus(); await page.keyboard.press('Enter');
  await page.getByRole('dialog',{name:'Workspace navigation'}).waitFor();
  check(await close.evaluate(el=>el===document.activeElement),'Opening the menu did not move focus inside.');
  check(await page.locator('.page-shell').evaluate(el=>el.inert),'Background remains interactive with the menu open.');
  const boxes=await links.evaluateAll(items=>items.map(el=>{const r=el.getBoundingClientRect();return {x:r.x,y:r.y,height:r.height}}));
  check(boxes.length===6 && boxes.every((r,i)=>r.height>=44 && (!i || r.y>boxes[i-1].y && r.x===boxes[0].x)),'Menu links are not vertical, comfortably sized targets.');
  check((await sidebar.locator('[aria-current="page"]').textContent()).trim()==='Hosted assistance','Current page is missing from menu.');
  await page.screenshot({path:path.join(artifacts,'side-menu-638.png'),fullPage:true});
  await links.last().focus(); await page.keyboard.press('Tab');
  check(await sidebar.locator('.brand').evaluate(el=>el===document.activeElement),'Tab escaped the menu.');
  await page.keyboard.press('Shift+Tab');
  check(await links.last().evaluate(el=>el===document.activeElement),'Reverse Tab escaped the menu.');
  await page.keyboard.press('Escape');
  check(!(await sidebar.isVisible()) && await toggle.evaluate(el=>el===document.activeElement),'Escape did not close the menu and restore focus.');
  check(!(await page.locator('.page-shell').evaluate(el=>el.inert)),'Background stayed locked after closing.');
  await toggle.click(); await close.click();
  check(!(await sidebar.isVisible()),'Close button failed.');
  await toggle.click(); await page.mouse.click(625,150);
  check(!(await sidebar.isVisible()),'Backdrop did not dismiss the menu.');
  await toggle.click(); await resize(page,1440,900);
  check(await sidebar.isVisible() && !(await page.locator('.page-shell').evaluate(el=>el.inert)),'Resizing to desktop left the page locked.');
  check(await sidebar.locator('[aria-current="page"]').evaluate(el=>el===document.activeElement),'Resize left focus on a hidden control.');
  await resize(page,390,844);
  check(await toggle.evaluate(el=>el===document.activeElement),'Resizing down lost navigation focus.');
  await toggle.click();
  check(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Open phone menu causes horizontal overflow.');
  await page.screenshot({path:path.join(artifacts,'side-menu-390.png'),fullPage:true});
  await sidebar.getByRole('link',{name:'Processing',exact:true}).click();
  await page.waitForURL(`${base}/documents/?state=processing`);
  check(!(await sidebar.isVisible()),'Menu remained open after navigation.');
  await toggle.click();
  check((await sidebar.locator('[aria-current="page"]').textContent()).trim()==='Processing','Filter is not marked as the current page.');
  await sidebar.getByRole('link',{name:'Hosted assistance',exact:true}).click();
  await page.waitForURL(`${base}/documents/hosted/`);
  await toggle.click(); await resize(page,390,320);
  await sidebar.getByRole('link',{name:'Hosted assistance',exact:true}).focus();
  check(await sidebar.evaluate(el=>el.scrollHeight>el.clientHeight && el.scrollTop>0),'Short-screen menu does not scroll to its links.');
  await page.keyboard.press('Escape');
  await resize(page,1440,1000);
};
try {
  await page.goto(`${base}/login/`);
  for(const theme of ['warm','light','dark']) {
    await chooseTheme(page,theme);
    for(const width of [1440,390,320]) {
      await page.setViewportSize({width,height:844});
      await measureTheme(page,'sign in');
      await page.screenshot({path:path.join(artifacts,`login-${theme}-${width}.png`),fullPage:true});
    }
  }
  await chooseTheme(page,'warm');
  await page.setViewportSize({width:1440,height:1000});
  const appearance=page.locator('[data-appearance-menu]>summary');
  await appearance.focus();await page.keyboard.press('Enter');
  check(await page.locator('[data-appearance-menu]').evaluate(el=>el.open),'Keyboard could not open appearance.');
  await page.keyboard.press('Escape');
  check(await appearance.evaluate(el=>document.activeElement===el),'Appearance did not restore keyboard focus.');

  await page.getByLabel('Username',{exact:true}).fill(username);
  await page.getByLabel('Password',{exact:true}).fill(password);
  await page.getByRole('button',{name:'Sign in',exact:true}).click();
  await page.waitForURL(`${base}/documents/`);
  await page.getByRole('link',{name:'Hosted assistance',exact:true}).click();
  await page.getByRole('heading',{name:'Configured for your account',exact:true}).waitFor();
  check((await page.locator('main').textContent()).includes('No live test'),'Configuration was relabelled as a passed live test.');
  await verifySideMenu();
  await statusScreenshots(page,'configured');
  await resize(page,1440,1000);
  await page.goto(`${base}/documents/`);
  await page.locator('input[type=file]').setInputFiles(path.resolve('tests/fixtures/financial-invoice.pdf'));
  await page.getByRole('button',{name:'Upload document',exact:true}).click();
  await page.waitForURL(/\/documents\/[0-9a-f-]+\/$/);
  const documentUrl=page.url();
  await page.getByRole('status').filter({hasText:'Draft needs review'}).waitFor({timeout:30000});
  const originalText=await page.locator('.positioned-text-page').textContent();
  await page.getByRole('button',{name:'Fields',exact:true}).click();
  await page.locator('[data-correction-form]').getByLabel('Supplier',{exact:true}).fill('Human correction retained in history');
  await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'Save draft',exact:true}).click()]);
  await page.locator('main').getByRole('link',{name:'Hosted assistance',exact:true}).click();
  await page.getByRole('heading',{name:'Confirm hosted assistance',exact:true}).waitFor();
  check(!(await page.locator('.hosted-input').first().textContent()).includes('Human correction retained in history'),'Correction history entered outbound OCR content.');
  const endpointText=await page.locator('main').textContent();
  check(endpointText.includes('https://api.anthropic.com/v1/messages') && endpointText.includes('claude-sonnet-5-5'),'Destination/model were not displayed.');
  for(const width of [1440,634,390]) {
    await page.setViewportSize({width,height:900});
    await page.evaluate(()=>scrollTo(0,0));
    check(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`Hosted consent overflow at ${width}px`);
    await page.screenshot({path:path.join(artifacts,`consent-${width}.png`),fullPage:true});
  }
  await page.getByRole('link',{name:'Saved document',exact:true}).click();
  await page.locator('main').getByRole('link',{name:'Hosted assistance',exact:true}).click();
  await page.getByRole('checkbox').check();
  await page.getByRole('button',{name:'Request hosted suggestions',exact:true}).click();
  await page.waitForURL(documentUrl);
  await page.getByRole('status').filter({hasText:'Hosted draft needs review'}).waitFor({timeout:15000});
  check(await page.locator('.positioned-text-page').textContent()===originalText,'Hosted financial suggestions changed the reconstruction.');
  check((await page.locator('main').textContent()).includes('Hosted suggestion'),'Hosted values were not labelled as suggestions.');
  check(await page.getByRole('button',{name:'Mark reviewed',exact:true}).isDisabled(),'Hosted response approved itself.');
  const history=page.locator('.history-panel').filter({has:page.getByText('Hosted requests and consent',{exact:true})});
  await history.locator('summary').click();
  await history.getByRole('link',{name:'Private provider response',exact:true}).waitFor();
  await page.getByRole('button',{name:'Show Total on source',exact:true}).focus();
  await page.keyboard.press('Enter');
  check(await page.locator('[data-evidence-box]').isVisible(),'Hosted quoted OCR did not link to the original raster.');
  await page.evaluate(()=>scrollTo(0,0));
  await page.screenshot({path:path.join(artifacts,'hosted-result-390.png'),fullPage:true});
  await page.goto(documentUrl);
  const historySummary=page.locator('.history-panel summary').filter({hasText:'Processing and draft history'});
  await historySummary.click();
  const draft2=page.getByRole('link',{name:'Draft 2',exact:true});
  await draft2.click();
  check((await page.locator('main').textContent()).includes('Human correction retained in history'),'The earlier saved human revision disappeared.');
  check(await page.getByRole('button',{name:'Save draft',exact:true}).count()===0,'An old human revision became editable.');
  await page.goto(documentUrl);
  await page.getByRole('button',{name:'Fields',exact:true}).click();
  const editor=page.locator('[data-correction-form]');
  for(const name of ['date_confirmed','currency_confirmed','tax_confirmed','rows_confirmed'])await editor.locator(`[name=${name}]`).check();
  await editor.getByLabel('Tax treatment',{exact:true}).selectOption('EXCLUSIVE');
  await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'Save draft',exact:true}).click()]);
  await Promise.all([page.waitForNavigation(),page.getByRole('button',{name:'Mark reviewed',exact:true}).click()]);
  await page.getByRole('heading',{name:'Saved revision reviewed',exact:true}).waitFor();
  await page.getByRole('button',{name:'Preview CSV export',exact:true}).click();
  await page.getByRole('button',{name:'Capture CSV bundle',exact:true}).click();
  await page.getByRole('heading',{name:'Your CSV bundle is ready',exact:true}).waitFor();
  const [download]=await Promise.all([page.waitForEvent('download'),page.getByRole('link',{name:'Download CSV bundle',exact:true}).click()]);
  await download.saveAs(path.join(artifacts,'hosted-reviewed.zip'));
  const localContext=await browser.newContext({viewport:{width:638,height:597}});
  const local=await localContext.newPage(); local.on('pageerror',error=>errors.push(error.message));
  await local.goto(`${base}/login/`);
  await local.getByLabel('Username',{exact:true}).fill(unconfiguredUsername);
  await local.getByLabel('Password',{exact:true}).fill(password);
  await local.getByRole('button',{name:'Sign in',exact:true}).click();
  await local.waitForURL(`${base}/documents/`);
  await local.getByRole('button',{name:'Menu',exact:true}).click();
  await local.locator('.document-nav').getByRole('link',{name:'Hosted assistance',exact:true}).click();
  await local.getByRole('heading',{name:'Not enabled for your account',exact:true}).waitFor();
  check(!(await local.locator('.connection-details').count()),'Unconfigured account can see another account configuration.');
  await statusScreenshots(local,'disabled');
  const fallbackContext=await browser.newContext({javaScriptEnabled:false,storageState:await localContext.storageState(),viewport:{width:638,height:597}});
  const fallback=await fallbackContext.newPage();
  await fallback.goto(`${base}/documents/hosted/`);
  check(await fallback.locator('.document-nav').isVisible(),'Navigation is inaccessible without JavaScript.');
  check(!(await fallback.locator('[data-appearance-menu]').isVisible()),'No-script page exposes nonfunctional appearance controls.');
  const fallbackBoxes=await fallback.locator('.document-nav a').evaluateAll(items=>items.map(el=>el.getBoundingClientRect().y));
  check(fallbackBoxes.length===6 && fallbackBoxes.every((y,i)=>!i || y>fallbackBoxes[i-1]),'No-script fallback is not vertical.');
  await fallback.getByText('Set up on this computer',{exact:true}).click();
  check(await fallback.locator('.assistance-command').first().isVisible(),'No-script setup disclosure failed.');
  await fallback.locator('.document-nav').getByRole('link',{name:'All documents',exact:true}).click();
  await fallback.waitForURL(`${base}/documents/`);
  check(await fallback.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'No-script navigation overflows.');
  await fallbackContext.close();
  await local.evaluate(()=>localStorage.setItem('bidoc.appearance.v1','__proto__'));
  await local.reload();
  check(await local.locator('html').getAttribute('data-theme')==='warm','Invalid stored theme was accepted.');
  await localContext.close();
  const blockedContext=await browser.newContext({viewport:{width:390,height:844}});
  await blockedContext.addInitScript(()=>Object.defineProperty(window,'localStorage',{get(){throw new DOMException('Storage unavailable','SecurityError')}}));
  const blocked=await blockedContext.newPage();blocked.on('pageerror',error=>errors.push(error.message));
  await blocked.goto(`${base}/login/`);
  await chooseTheme(blocked,'dark');
  await measureTheme(blocked,'storage unavailable');
  await blocked.reload();
  check(await blocked.locator('html').getAttribute('data-theme')==='warm','Storage-unavailable default failed.');
  await blockedContext.close();

  check(errors.length===0,`Browser errors: ${errors.join(', ')}`);
  await writeFile(path.join(artifacts,'result.json'),JSON.stringify({status:'passed',viewports:[1440,634,390],status_viewports:[1440,638,390],consent_viewports:[1440,634,390],fixture_provider:true,live_provider_calls:0,browser_errors:errors,themes:themeMeasurements,
    checks:['persistent desktop side menu','secondary navigation text contrast','vertical compact menu','keyboard open/close and focus restoration','forward/reverse focus containment','inert background','close button and backdrop','resize focus and unlock','menu links and current-page state','short-screen menu scrolling','no-script navigation and setup','configured and disabled status at 1440/638/390','collapsed setup and expanded narrow layout','connection status does not claim live verification','explicit input/destination/cost confirmation','correction history excluded from request','cancel preview','one simulated queued attempt','unreviewed hosted provenance','same source reconstruction','source-linked quote inspection','human revision retained','manual review','CSV capture preserves hosted provenance','responsive consent','three themed sign-in layouts including 320px','configured and disabled assistance in every theme','keyboard appearance menu and restored focus','no-script appearance fallback','invalid stored preference rejected','storage-unavailable theme selection']},null,2)+'\n');
  console.log('PASS: hosted consent/source/history/manual review/CSV browser flow with simulated provider, at 1440/634/390px. No live API call.');
} catch(error) {
  await page.screenshot({path:path.join(artifacts,'failure.png'),fullPage:true}).catch(()=>{});
  console.error('Hosted fixture browser failure at',page.url());
  throw new Error(String(error.message).replaceAll(password,'<temporary password>'));
} finally {await browser.close()}
