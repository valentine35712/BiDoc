import {createRequire} from 'node:module';
import {readFile, writeFile} from 'node:fs/promises';
import {randomBytes} from 'node:crypto';
import path from 'node:path';
import {chooseTheme, measureTheme, themeMeasurements} from './theme_browser_checks.mjs';
const require=createRequire(import.meta.url);
const {chromium}=require('playwright');
const [base,artifacts]=process.argv.slice(2);
const browser=await chromium.launch({headless:true,executablePath:process.env.BIDOC_BROWSER_EXECUTABLE||'/usr/bin/google-chrome',args:['--no-sandbox','--disable-dev-shm-usage']});
const context=await browser.newContext({viewport:{width:1440,height:1000}});
const page=await context.newPage(), failures=[], checks=[];
page.on('pageerror',e=>failures.push(e.message));
const verify=(value,message)=>{if(!value)throw new Error(message);checks.push(message);};
const filename='delete-only-this-long-receipt-from-the-disposable-workspace.pdf';
try {
  await page.goto(`${base}/signup/`);
  const password=randomBytes(24).toString('base64url');
  await page.getByLabel('Username',{exact:true}).fill(`delete-qa-${randomBytes(5).toString('hex')}`);
  await page.getByLabel('Password',{exact:true}).fill(password);
  await page.getByLabel('Confirm password',{exact:true}).fill(password);
  await page.getByRole('button',{name:'Create account',exact:true}).click();
  await page.waitForURL(`${base}/documents/`);
  const upload=async(name)=>{
    await page.locator('input[type=file]').setInputFiles({name,mimeType:'application/pdf',buffer:await readFile('tests/fixtures/native-one-page.pdf')});
    await page.getByRole('button',{name:'Upload document',exact:true}).click();
    await page.waitForURL(/\/documents\/[0-9a-f-]+\/$/);
    await page.getByRole('status').filter({hasText:'Draft needs review'}).waitFor({timeout:30000});
    const url=page.url(), source=await page.getByRole('link',{name:'Original',exact:true}).getAttribute('href');
    return {url,source};
  };
  const keep=await upload('keep-this-receipt.pdf');
  await page.goto(`${base}/documents/`);
  const target=await upload(filename);
  verify(await page.locator('.detail-actions').getByRole('link',{name:'Delete document',exact:true}).isVisible(),'Delete is visible at the top of the document');
  await page.goto(`${base}/documents/`);
  for(const theme of ['warm','light','dark']) {
    await chooseTheme(page,theme);
    await page.waitForTimeout(250);
    for(const width of [1440,638,390,320]) {
      await page.setViewportSize({width,height:844});
      await measureTheme(page,'document list with Delete');
      const link=page.getByRole('link',{name:`Delete ${filename}`,exact:true});
      verify(await link.isVisible(),'Named Delete action is visible in the list');
      const box=await link.boundingBox();
      verify(box.height>=44 && box.width>=44,'Delete has an accessible touch target');
      await page.screenshot({path:path.join(artifacts,`list-${theme}-${width}.png`),fullPage:true});
    }
  }
  await page.getByRole('link',{name:`Delete ${filename}`,exact:true}).click();
  await page.getByRole('heading',{name:'Delete this document?',exact:true}).waitFor();
  const confirmation=page.url();
  verify((await context.request.get(target.url)).status()===200,'Opening confirmation keeps the document accessible');
  await page.getByRole('button',{name:'Permanently delete document',exact:true}).click();
  verify(page.url()===confirmation && await page.locator('input[name=confirm]').evaluate(el=>!el.validity.valid),'Unchecked confirmation prevents submission');
  for(const theme of ['warm','light','dark']) {
    await chooseTheme(page,theme);
    await page.waitForTimeout(250);
    for(const width of [1440,638,390,320]) {
      await page.setViewportSize({width,height:844});
      await measureTheme(page,'delete confirmation');
      await page.screenshot({path:path.join(artifacts,`confirmation-${theme}-${width}.png`),fullPage:true});
    }
  }
  await page.getByRole('link',{name:'Keep document',exact:true}).click();
  await page.waitForURL(`${base}/documents/`);
  verify((await context.request.get(target.url)).status()===200,'Keep document cancels deletion');
  await page.getByRole('link',{name:`Delete ${filename}`,exact:true}).click();
  const version=await page.locator('input[name=version]').inputValue();
  const token=await page.locator('input[name=csrfmiddlewaretoken]').last().inputValue();
  const stale=await context.request.post(confirmation,{form:{csrfmiddlewaretoken:token,version:String(Number(version)+999),confirm:'on'}});
  verify(stale.status()===409 && (await stale.text()).includes('Reload confirmation'),'Stale confirmation is refused without deletion');
  verify((await context.request.get(target.url)).status()===200,'Stale request keeps document accessible');
  await page.reload();
  await page.getByRole('checkbox',{name:'I understand this permanently deletes this document and its associated files.',exact:true}).check();
  await page.getByRole('button',{name:'Permanently delete document',exact:true}).click();
  await page.waitForURL(`${base}/documents/`);
  verify((await context.request.get(target.url)).status()===404,'Confirmed deletion immediately revokes document access');
  verify((await context.request.get(`${base}${target.source}`)).status()===404,'Confirmed deletion immediately revokes original download');
  verify((await context.request.get(keep.url)).status()===200 && (await context.request.get(`${base}${keep.source}`)).status()===200,'Unrelated document and original stay accessible');
  const deadline=Date.now()+15000;
  while(await page.locator('.document-list').getByText(filename,{exact:true}).count()) {
    if(Date.now()>deadline)throw new Error('Worker did not finish fixture deletion');
    await page.waitForTimeout(250);await page.reload();
  }
  verify(failures.length===0,'No browser script errors');
  await writeFile(path.join(artifacts,'result.json'),JSON.stringify({passed:true,checks,themeMeasurements,failures,disposableDataOnly:true},null,2));
  console.log(`PASS: ${checks.length} browser assertions; ${themeMeasurements.length} theme/viewport checks; selected fixture only.`);
} finally { await browser.close(); }
