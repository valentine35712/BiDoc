import {chooseTheme,measureTheme,themeMeasurements} from "./theme_browser_checks.mjs";
import { createRequire } from "node:module";
import { readFile, writeFile } from "node:fs/promises";
import { randomBytes } from "node:crypto";
import path from "node:path";
const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const [base, artifacts] = process.argv.slice(2);
const username = `qa-${randomBytes(5).toString("hex")}`;
const password = randomBytes(24).toString("base64url");
const browser = await chromium.launch({ headless: true, executablePath: process.env.BIDOC_BROWSER_EXECUTABLE || "/usr/bin/google-chrome", args: ["--no-sandbox", "--disable-dev-shm-usage"] });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
const page = await context.newPage();
const failures = [];
const layoutMeasurements = [];
page.on("pageerror", error => failures.push(error.message));
const verify = (value, message) => { if (!value) throw new Error(message); };
const navigateSidebar = async (name) => {
  const toggle = page.getByRole("button", { name: "Menu", exact: true });
  if (await toggle.isVisible()) await toggle.click();
  await page.locator(".document-nav").getByRole("link", { name, exact: true }).click();
};
const verifyPositionedText = async () => {
  await page.locator('.positioned-text-page[data-fitted="true"]').waitFor();
  const result = await page.evaluate(() => {
    const svg = document.querySelector(".positioned-text-page");
    const source = document.querySelector("#source-raster");
    const context = document.createElement("canvas").getContext("2d");
    context.font = `1000px "${svg.dataset.fontFamily || "BiDoc OCR"}"`;
    const inverse = svg.getScreenCTM().inverse();
    let maximumError = 0;
    for (const group of svg.querySelectorAll("[data-word-box], [data-layout-quad]")) {
      const text = group.querySelector("text");
      const measured = context.measureText(text.textContent);
      const transform = inverse.multiply(text.getScreenCTM());
      const left = Number(text.getAttribute("x")) - measured.actualBoundingBoxLeft;
      const top = Number(text.getAttribute("y")) - measured.actualBoundingBoxAscent;
      const inkWidth = measured.actualBoundingBoxLeft + measured.actualBoundingBoxRight;
      const inkHeight = measured.actualBoundingBoxAscent + measured.actualBoundingBoxDescent;
      let expected;
      if (group.dataset.layoutQuad) {
        expected = group.dataset.layoutQuad.split(",").map(Number);
      } else {
        const [x, y, width, height] = group.dataset.wordBox.split(",").map(Number);
        expected = [x, y, x+width, y, x+width, y+height, x, y+height];
      }
      const corners = [[left, top], [left+inkWidth, top], [left+inkWidth, top+inkHeight], [left, top+inkHeight]];
      corners.forEach(([x, y], index) => {
        const point = new DOMPoint(x, y).matrixTransform(transform);
        maximumError = Math.max(maximumError, Math.abs(point.x-expected[index*2]), Math.abs(point.y-expected[index*2+1]));
      });
    }
    const original = source.getBoundingClientRect(), positioned = svg.getBoundingClientRect();
    return { sameRaster: svg.dataset.layoutRaster === source.dataset.rasterId,
      words: svg.querySelectorAll("[data-word-box], [data-layout-quad]").length, maximumError,
      sameScale: Math.abs(original.width - positioned.width) < 1,
      aligned: innerWidth <= 1100 || Math.abs(original.top - positioned.top) < 1 };
  });
  verify(result.sameRaster && result.words > 0 && result.maximumError < .05,
    `Source-positioned text geometry failed: ${JSON.stringify(result)}`);
  verify(result.sameScale && result.aligned, `Source and OCR page scales differ: ${JSON.stringify(result)}`);
  layoutMeasurements.push({ viewportWidth: page.viewportSize().width, ...result });
};
const typographyMeasurements=[];
const verifyTypography=async(label)=>{
  const measurement=await page.evaluate(()=>{
    const visible=el=>el.getClientRects().length>0;
    const fields=[...document.querySelectorAll('main input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=file]), main select, main textarea')].filter(visible);
    const captions=[...document.querySelectorAll('.layout-note,.provenance-note,.small-badge,.draft-caption,.field label')].filter(visible);
    return {body:parseFloat(getComputedStyle(document.body).fontSize),
      controls:fields.map(el=>parseFloat(getComputedStyle(el).fontSize)),
      captions:captions.map(el=>parseFloat(getComputedStyle(el).fontSize)),
      overflow:document.documentElement.scrollWidth>innerWidth};
  });
  verify(measurement.body>=17 && measurement.controls.every(size=>size>=16) && measurement.captions.every(size=>size>=14),`Readable typography failed (${label}): ${JSON.stringify(measurement)}`);
  verify(!measurement.overflow,`Typography caused overflow (${label}).`);
  typographyMeasurements.push({label,width:page.viewportSize().width,...measurement});
};
const reconstructionDownloads=[];
const verifyReconstruction = async (documentUrl,label,tableExpected) => {
  await page.goto(documentUrl);
  await page.getByRole("button",{name:"Create reconstructed copy",exact:true}).click();
  await page.getByRole("status").filter({hasText:"Reconstruction saved"}).waitFor({timeout:30000});
  await page.locator('a[href*="/reconstruction/"]').first().click();
  const snapshotUrl=page.url();
  await page.getByRole("heading",{name:"Saved reconstruction",exact:true}).waitFor();
  verify((await page.locator(".availability-note").textContent()).includes("not human reviewed"),"A machine snapshot appeared reviewed.");
  const pdfHref=await page.getByRole("link",{name:"Download reconstructed PDF",exact:true}).getAttribute("href");
  const manifestHref=await page.getByRole("link",{name:"Reconstruction manifest",exact:true}).getAttribute("href");
  const pdf=await context.request.get(`${base}${pdfHref}`),manifestResponse=await context.request.get(`${base}${manifestHref}`);
  verify(pdf.status()===200 && (await pdf.body()).subarray(0,5).toString()==="%PDF-","Private reconstruction PDF was not delivered.");
  verify(pdf.headers()["cache-control"].includes("no-store"),"Reconstruction download was cacheable.");
  const manifest=await manifestResponse.json();
  verify(manifest.human_reviewed===false && manifest.machine_reconstruction===true,"Manifest lost machine/approval status.");
  await writeFile(path.join(artifacts,`${label}-reconstructed.pdf`),await pdf.body());
  await writeFile(path.join(artifacts,`${label}-manifest.json`),JSON.stringify(manifest,null,2)+"\n");
  for(const width of [1440,634,390]) {
    await page.setViewportSize({width,height:width===390?844:1000});
    await verifyPositionedText();
    await verifyTypography(`${label} reconstruction`);
    verify(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`Reconstruction overflows at ${width}px.`);
    await page.screenshot({path:path.join(artifacts,`${label}-reconstruction-${width}.png`),fullPage:true});
  }
  for(const theme of ['light','dark']) {
    await chooseTheme(page,theme);
    for(const width of [1440,390]) {
      await page.setViewportSize({width,height:844});
      await verifyPositionedText();
      await measureTheme(page,`${label} reconstruction`,{whitePages:true});
      await page.screenshot({path:path.join(artifacts,`${label}-${theme}-${width}.png`),fullPage:true});
    }
  }
  await chooseTheme(page,'warm');
  await page.getByRole("checkbox",{name:"Show source behind reconstruction",exact:true}).check();
  verify(await page.locator(".recognition-source-overlay").isVisible(),"Reconstruction overlay is absent.");
  for(const opacity of await page.locator(".layout-artwork").evaluateAll(images=>images.map(image=>image.getAttribute("opacity"))))verify(opacity==="0","Source patch obscures comparison overlay.");
  await page.getByRole("checkbox",{name:"Show source behind reconstruction",exact:true}).uncheck();
  await page.getByRole("button",{name:"Text and tables",exact:true}).click();
  if(tableExpected)verify(await page.locator(".semantic-layout table").count()===1,"Saved semantic table is absent.");
  await chooseTheme(page,'dark');
  await measureTheme(page,`${label} semantic text and tables`,{whitePages:true});
  await chooseTheme(page,'warm');

  const sourceLink=page.getByRole("button",{name:"Show this region on source",exact:true}).first();
  await sourceLink.focus();await page.keyboard.press("Enter");
  verify(await page.locator("[data-evidence-box]").isVisible(),"Semantic source link did not highlight its source.");
  await page.locator('[data-appearance-menu]>summary').click();
  await page.keyboard.press('Escape');
  verify(await page.locator('[data-evidence-box]').isVisible(),'Dismissing appearance cleared the source highlight.');

  await page.keyboard.press("Escape");
  await page.locator('.rebuild-panel>summary').click();
  await page.getByRole("button",{name:"Rebuild saved copy",exact:true}).click();
  await page.getByRole("status").filter({hasText:"Reconstruction saved"}).waitFor({timeout:30000});
  await page.goto(snapshotUrl);
  await page.locator('.rebuild-panel>summary').click();
  await page.getByText(/Layout matches: yes · PDF matches: yes · Preview matches: yes/).waitFor();
  verify((await context.request.get(`${base}${pdfHref}`)).status()===200,"Rebuild replaced the retained PDF.");
  reconstructionDownloads.push({snapshotUrl,pdfUrl:`${base}${pdfHref}`});
  await page.goto(documentUrl);
};
try {
  await page.goto(`${base}/login/`);
  await verifyTypography("sign in");
  await page.screenshot({ path: path.join(artifacts, "login-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 634, height: 587 });
  await page.screenshot({ path: path.join(artifacts, "login-634.png"), fullPage: true });
  verify(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "Login has horizontal overflow.");
  await page.getByRole("link", { name: "Create an account", exact: true }).click();
  await page.getByLabel("Username", { exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(password);
  const reveal = page.getByRole("button", { name: "Show password" });
  await reveal.click();
  verify(await page.getByLabel("Password", { exact: true }).getAttribute("type") === "text", "Password reveal did not work.");
  await page.getByRole("button", { name: "Hide password" }).click();
  await page.getByLabel("Confirm password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Create account", exact: true }).click();
  await page.waitForURL(`${base}/documents/`);
  await page.getByRole("heading", { name: "No documents yet" }).waitFor();
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({ path: path.join(artifacts, "workspace-empty-desktop.png"), fullPage: true });
  await verifyTypography('workspace');
  verify(await page.locator('html').getAttribute('data-theme')==='warm','Warm theme is not the default.');
  for(const theme of ['light','dark','warm']) {
    await chooseTheme(page,theme);
    await page.reload();
    verify(await page.locator('html').getAttribute('data-theme')===theme,'Appearance preference was not retained on reload.');
    for(const width of [1440,390,320]) {
      await page.setViewportSize({width,height:844});
      await measureTheme(page,'workspace');
      await page.screenshot({path:path.join(artifacts,`workspace-${theme}-${width}.png`),fullPage:true});
    }
    await page.setViewportSize({width:1440,height:1000});
  }

  for(const width of [390,320]) {
    await page.setViewportSize({width,height:844});
    await verifyTypography('narrow workspace');
  }
  await page.setViewportSize({width:390,height:844});
  await page.evaluate(()=>{document.documentElement.style.fontSize='34px'});
  verify(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'200% text size causes horizontal overflow.');
  await page.screenshot({path:path.join(artifacts,'workspace-text-200-percent.png'),fullPage:true});
  await page.evaluate(()=>{document.documentElement.style.removeProperty('font-size')});
  await page.setViewportSize({width:1440,height:1000});

  const pdf = await readFile(path.resolve("tests/fixtures/native-one-page.pdf"));
  const transfer = await page.evaluateHandle(bytes => {
    const data = new DataTransfer();
    data.items.add(new File([new Uint8Array(bytes)], "browser-invoice.pdf", { type: "application/pdf" }));
    return data;
  }, Array.from(pdf));
  await page.locator("[data-dropzone]").dispatchEvent("drop", { dataTransfer: transfer });
  verify((await page.locator("[data-file-description]").textContent()).includes("browser-invoice.pdf"), "Drag-and-drop did not select the file.");
  const multiple = await page.evaluateHandle(bytes => {
    const data = new DataTransfer();
    for (const name of ["first.pdf", "second.pdf"]) data.items.add(new File([new Uint8Array(bytes)], name, { type: "application/pdf" }));
    return data;
  }, Array.from(pdf));
  await page.locator("[data-dropzone]").dispatchEvent("drop", { dataTransfer: multiple });
  verify(await page.locator('input[type="file"]').evaluate(input => input.files.length === 0), "Invalid multi-file drop kept a stale selected file.");
  verify(await page.locator("[data-upload-error]").isVisible(), "Invalid multi-file drop did not explain the limit.");
  await page.locator("[data-dropzone]").dispatchEvent("drop", { dataTransfer: transfer });
  await page.getByRole("button", { name: "Upload document", exact: true }).click();
  await page.waitForURL(/\/documents\/[0-9a-f-]+\/$/);
  const documentUrl = page.url();
  await page.getByRole("status").filter({ hasText: "Draft needs review" }).waitFor({ timeout: 30000 });
  verify((await page.locator("pre").textContent()).includes("FICTIONAL TEST INVOICE"), "Live OCR text was not displayed.");
  await verifyPositionedText();
  await page.getByRole("checkbox", { name: "Show source behind text" }).check();
  verify(await page.locator(".recognition-source-overlay").isVisible(), "Source comparison overlay was not displayed.");
  await page.getByRole("checkbox", { name: "Show source behind text" }).uncheck();
  await page.getByRole("button", { name: "Plain text", exact: true }).click();
  verify(await page.locator("pre").isVisible(), "Plain text view was not accessible.");
  verify(!(await page.locator("#recognition-layout-view").isVisible()), "Layout did not switch to plain text.");
  await page.getByRole("button", { name: "Page layout", exact: true }).click();
  await verifyPositionedText();
  await page.locator(".evidence-tools summary").click();
  await page.locator(".token-button").first().focus();
  verify(await page.locator("[data-evidence-box]").isVisible(), "Keyboard focus did not highlight the word on the page.");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: path.join(artifacts, "ocr-draft-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 634, height: 900 });
  await verifyPositionedText();
  verify(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "OCR layout overflows at 634px.");
  await page.screenshot({ path: path.join(artifacts, "ocr-draft-634.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await verifyPositionedText();
  verify(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "OCR layout overflows at 390px.");
  await page.screenshot({ path: path.join(artifacts, "ocr-draft-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  const textLink = await page.getByRole("link", { name: "Download plain text", exact: true }).getAttribute("href");
  const download = await context.request.get(`${base}${textLink}`);
  verify(download.status() === 200 && (await download.text()).includes("FICTIONAL TEST INVOICE"), "Private OCR text download failed.");
  await navigateSidebar("All documents");
  await page.locator('input[type="file"]').setInputFiles(path.resolve("tests/fixtures/layout-rotated-artwork.pdf"));
  await page.getByRole("button", { name: "Upload document", exact: true }).click();
  await page.waitForURL(/\/documents\/[0-9a-f-]+\/$/);
  await page.getByRole("status").filter({ hasText: "Draft needs review" }).waitFor({ timeout: 30000 });
  verify(await page.locator(".layout-artwork").count() === 1, "Source artwork layer is absent.");
  const nativeUrl=page.url();
  const native = await page.locator(".positioned-word").evaluateAll(groups => groups.map(group => ({
    text: group.textContent.trim(), quad: group.dataset.layoutQuad.split(",").map(Number),
    fill: getComputedStyle(group.querySelector("text")).fill,
  })));
  const left = native.find(run => run.text === "VERTICAL LEFT"), right = native.find(run => run.text === "RIGHT LABEL");
  verify(left && right && left.quad[3] < left.quad[1] && right.quad[3] > right.quad[1], "Opposite native text rotations were not preserved.");
  verify(left.fill === "rgb(102, 102, 102)", "Native text colour was replaced by the default colour.");
  const nativeTextLink = await page.getByRole("link", { name: "Download plain text", exact: true }).getAttribute("href");
  const nativeDownload = await context.request.get(`${base}${nativeTextLink}`);
  const transcript = await nativeDownload.text();
  verify(nativeDownload.status() === 200 && transcript.includes("VERTICAL LEFT") && transcript.includes("RIGHT LABEL"), "Native text transcript lost a rotated label.");
  await page.getByRole("checkbox", { name: "Show source behind text" }).check();
  verify(await page.locator(".layout-artwork").getAttribute("opacity") === "0", "Source comparison is obscured by the artwork layer.");
  await page.getByRole("checkbox", { name: "Show source behind text" }).uncheck();
  verify(await page.locator(".layout-artwork").getAttribute("opacity") === "1", "Artwork did not return after source comparison.");
  for (const width of [1440, 634, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
    await verifyPositionedText();
    verify(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Native layout overflows at ${width}px.`);
    await page.screenshot({ path: path.join(artifacts, `native-layout-${width}.png`), fullPage: true });
  }
  await page.getByRole("button", { name: "Plain text", exact: true }).click();
  verify((await page.locator("pre").textContent()).includes("VERTICAL LEFT"), "Native text is missing in the plain view.");
  await page.getByRole("button", { name: "Page layout", exact: true }).click();
  await verifyReconstruction(nativeUrl,"native",false);
  await navigateSidebar("All documents");
  await page.locator('input[type="file"]').setInputFiles(path.resolve("tests/fixtures/financial-invoice.pdf"));
  await page.getByRole("button", { name: "Upload document", exact: true }).click();
  await page.waitForURL(/\/documents\/[0-9a-f-]+\/$/);
  const financialUrl = page.url();
  await page.getByRole("status").filter({ hasText: "Draft needs review" }).waitFor({ timeout: 30000 });
  await page.getByRole("heading", { name: "Financial details", exact: true }).waitFor();
  verify((await page.locator('[data-field="total"] [data-field-value]').textContent()).trim() === "13.80", "Financial total candidate is incorrect.");
  verify((await page.locator('[data-field="currency"] [data-field-value]').textContent()).trim() === "USD", "Explicit currency candidate is absent.");
  verify(await page.locator("[data-financial-row]").count() === 2, "Supported line-item rows were not displayed.");
  await page.locator(".financial-checks summary").click();
  const arithmetic = await page.locator(".financial-checks .candidate-state").allTextContents();
  verify(arithmetic.length === 4 && arithmetic.every(status => status.trim() === "Matches"), "Amount checks did not preserve exact relationships.");
  const totalEvidence = page.getByRole("button", { name: "Show Total on source", exact: true });
  await totalEvidence.focus();
  await page.keyboard.press("Enter");
  await page.mouse.move(0, 0);
  verify(await page.locator("[data-evidence-box]").isVisible(), "Keyboard activation did not retain financial evidence on the source.");
  await page.setViewportSize({width:390,height:844});
  const menu=page.getByRole("button",{name:"Menu",exact:true});
  await menu.waitFor({state:"visible"});
  await menu.click();
  await page.keyboard.press("Escape");
  verify(await page.locator("[data-evidence-box]").isVisible(),"Closing the menu cleared the saved source highlight.");
  await page.keyboard.press("Escape");
  verify(!(await page.locator("[data-evidence-box]").isVisible()), "Escape did not clear the financial source highlight.");
  for (const width of [1440, 634, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
    verify(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Financial candidates overflow at ${width}px.`);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: path.join(artifacts, `financial-candidates-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({width:1440,height:1000});
  await page.getByRole("button", {name:"Fields",exact:true}).click();
  const editor = page.locator("[data-correction-form]");
  const originalRevision = await editor.locator('[name="revision"]').inputValue();
  await editor.getByLabel("Supplier",{exact:true}).fill("North Star Traders (checked)");
  for (const name of ["date_confirmed","currency_confirmed","tax_confirmed","rows_confirmed"]) await editor.locator(`[name="${name}"]`).check();
  await editor.getByLabel("Correction note",{exact:true}).fill("Checked the fictional source and corrected one line description.");
  await editor.getByRole("button",{name:"Add line item",exact:true}).click();
  const newRow = editor.locator("[data-edit-row]").last();
  for (const [label,value] of [["Description","Archive folders"],["Quantity","1"],["Unit price","7.00"],["Row amount","7.00"]]) await newRow.getByLabel(label,{exact:true}).fill(value);
  await editor.locator("[data-edit-row]").first().getByRole("button",{name:"Remove line item 1",exact:true}).click();
  await page.getByRole("button",{name:"Show Total on source",exact:true}).click();
  await page.getByRole("button",{name:"Return to fields",exact:true}).click();
  verify(await editor.getByLabel("Supplier",{exact:true}).inputValue()==="North Star Traders (checked)","Source inspection lost unsaved field values.");
  for (const width of [634,390]) {
    await page.setViewportSize({width,height:1000});
    await editor.getByLabel("Supplier",{exact:true}).scrollIntoViewIfNeeded();
    verify(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`Correction form overflows at ${width}px.`);
    await page.screenshot({path:path.join(artifacts,`editor-fields-${width}.png`)});
  }
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Save draft",exact:true}).click()]);
  verify(await page.locator("[data-financial-row]").count()===2,"Add/remove row changes were not saved.");
  verify((await page.locator('[data-field="supplier"] [data-field-value]').textContent()).includes("(checked)"),"Saved supplier correction is missing.");
  verify(!(await page.locator(".positioned-text-page").textContent()).includes("(checked)"),"Financial correction changed the source reconstruction.");
  verify(await page.getByRole("button",{name:"Mark reviewed",exact:true}).isEnabled(),"Checked saved fields did not become reviewable.");
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Mark reviewed",exact:true}).click()]);
  await page.getByRole("heading",{name:"Saved revision reviewed",exact:true}).waitFor();
  await page.getByRole("button",{name:"Fields",exact:true}).click();
  await page.locator('[data-correction-form] [name="total"]').fill("18.80");
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Save draft",exact:true}).click()]);
  verify(await page.getByRole("button",{name:"Mark reviewed",exact:true}).isDisabled(),"Unacknowledged discrepancy allowed review.");
  await page.getByLabel("Reason for accepting this discrepancy",{exact:true}).fill("The source discrepancy is retained for this demonstration.");
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Acknowledge discrepancy",exact:true}).click()]);
  verify((await page.locator('[data-field="total"] [data-field-value]').textContent()).trim()==="18.80","Acknowledgment rewrote the printed amount.");
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Mark reviewed",exact:true}).click()]);
  await page.getByRole("heading",{name:"Saved revision reviewed",exact:true}).waitFor();
  await page.locator(".history-panel summary").click();
  verify(await page.getByRole("link",{name:"Draft 1",exact:true}).count()===1,"The original extraction revision was lost.");
  await page.getByRole("link",{name:"Draft 1",exact:true}).click();
  verify(page.url().includes(originalRevision),"Historical navigation selected another revision.");
  verify(await page.getByRole("button",{name:"Save draft",exact:true}).count()===0,"A historical revision was editable.");
  await page.goto(financialUrl);
  await verifyReconstruction(financialUrl,"financial",true);
  await navigateSidebar("All documents");
  await page.locator('input[type="file"]').setInputFiles(path.resolve("tests/fixtures/financial-invoice.pdf"));
  await page.getByRole("button",{name:"Upload document",exact:true}).click();
  await page.waitForURL(/\/documents\/[0-9a-f-]+\/$/);
  await page.getByRole("status").filter({hasText:"Draft needs review"}).waitFor({timeout:30000});
  await page.getByRole("heading",{name:"Possible duplicates",exact:true}).waitFor();
  await page.locator(".duplicate-case").getByLabel("Reason",{exact:true}).fill("Copied source; retain both test records separately.");
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Save duplicate decision",exact:true}).click()]);
  await page.goto(financialUrl);
  await page.getByRole("heading",{name:"Review this saved revision",exact:true}).waitFor();
  verify(await page.getByRole("heading",{name:"Saved revision reviewed",exact:true}).count()===0,"A duplicate decision silently restored prior approval.");
  await page.screenshot({path:path.join(artifacts,"review-reopened-mobile.png"),fullPage:true});
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Mark reviewed",exact:true}).click()]);
  await page.getByRole("heading",{name:"Saved revision reviewed",exact:true}).waitFor();
  await navigateSidebar("All documents");
  const exportChoices=page.locator('input[name="documents"]');
  verify(await exportChoices.count()>1,"Export collection selection was missing.");
  for (const choice of await exportChoices.all()) await choice.check();
  await page.getByRole("button",{name:"Preview CSV export",exact:true}).click();
  await page.getByRole("heading",{name:"Preview CSV export",exact:true}).waitFor();
  verify(/1 eligible/.test(await page.locator('main').textContent()),"Export preview did not distinguish the one reviewed record.");
  await page.getByLabel("Exclude the blocked records listed above",{exact:true}).check();
  for (const width of [1440,634,390]) {
    await page.setViewportSize({width,height:900});
    await page.evaluate(()=>window.scrollTo(0,0));
    verify(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`CSV preview overflowed at ${width}px.`);
    await page.screenshot({path:path.join(artifacts,`export-preview-${width}.png`),fullPage:true});
  }
  await Promise.all([page.waitForNavigation(),page.getByRole("button",{name:"Capture CSV bundle",exact:true}).click()]);
  await page.getByRole("heading",{name:"Your CSV bundle is ready",exact:true}).waitFor();
  const exportUrl=page.url();
  const [bundleDownload]=await Promise.all([page.waitForEvent("download"),page.getByRole("link",{name:"Download CSV bundle",exact:true}).click()]);
  verify(/^bidoc-reviewed-[0-9a-f-]+\.zip$/.test(bundleDownload.suggestedFilename()),"Bundle attachment name was unexpected.");
  await bundleDownload.saveAs(path.join(artifacts,"reviewed-bundle.zip"));
  verify((await readFile(path.join(artifacts,"reviewed-bundle.zip"))).subarray(0,2).toString()==="PK","Downloaded bundle was not a ZIP.");
  await page.screenshot({path:path.join(artifacts,"export-ready-390.png"),fullPage:true});
  await navigateSidebar("CSV exports");
  await page.getByRole("link",{name:"Download CSV bundle",exact:true}).waitFor();
  await page.goto(financialUrl);
  await navigateSidebar("All documents");
  await navigateSidebar("OCR drafts");
  await page.getByRole("link", { name: "browser-invoice.pdf", exact: true }).waitFor();
  await page.getByRole("searchbox").fill("no-match-expected");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await page.getByRole("heading", { name: "No matching documents" }).waitFor();
  await page.goto(`${base}/documents/`);
  await page.setViewportSize({ width: 634, height: 900 });
  await page.screenshot({ path: path.join(artifacts, "workspace-634.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  verify(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "Workspace has horizontal overflow at 390px.");
  await page.screenshot({ path: path.join(artifacts, "workspace-mobile.png"), fullPage: true });
  await page.locator(".account-menu summary").click();
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await page.waitForURL(`${base}/login/`);
  await page.getByLabel("Username", { exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.waitForURL(`${base}/documents/`);
  await page.getByRole("link", { name: "browser-invoice.pdf", exact: true }).waitFor();
  const outsider = await browser.newContext();
  const other = await outsider.newPage();
  await other.goto(`${base}/signup/`);
  await other.getByLabel("Username", { exact: true }).fill(`other-${username}`);
  await other.getByLabel("Password", { exact: true }).fill(password);
  await other.getByLabel("Confirm password", { exact: true }).fill(password);
  await other.getByRole("button", { name: "Create account", exact: true }).click();
  await other.waitForURL(`${base}/documents/`);
  verify(!(await other.locator("main").textContent()).includes("browser-invoice.pdf"), "Another account saw a private document.");
  verify((await outsider.request.get(documentUrl)).status() === 404, "Another account accessed a private document URL.");
  verify((await outsider.request.get(financialUrl)).status() === 404, "Another account accessed financial candidates.");
  verify((await outsider.request.get(exportUrl)).status()===404,"Another account accessed a captured export.");
  verify((await outsider.request.get(`${exportUrl}download/`)).status()===404,"Another account downloaded a CSV bundle.");
  for(const item of reconstructionDownloads) {
    verify((await outsider.request.get(item.snapshotUrl)).status()===404,"Another account opened a reconstruction.");
    verify((await outsider.request.get(item.pdfUrl)).status()===404,"Another account downloaded a reconstructed PDF.");
  }
  await outsider.close();
  verify(failures.length === 0, `Browser errors: ${failures.join(", ")}`);
  const result = { status: "passed", viewports: [1440, 634, 390], checks: ["signup", "password reveal", "drag and drop", "live OCR draft", "source-positioned word geometry", "native text quadrilaterals", "opposite vertical text directions", "native text colour", "separate source artwork", "native text download", "matched source/OCR scale", "source overlay", "plain text switch", "financial header candidates", "two extracted line items", "exact amount checks", "keyboard financial source links", "responsive financial candidates", "source inspection preserves unsaved inputs", "add/remove line items", "immutable financial corrections", "explicit saved review", "discrepancy acknowledgment retains values", "historical revision is read-only", "duplicate invalidates approval", "reasoned duplicate decision", "responsive correction forms", "responsive layout geometry", "keyboard evidence highlight", "private downloads", "sidebar filters", "filename search", "sign out and back in", "account isolation", "horizontal overflow"], themes:themeMeasurements, typography:typographyMeasurements, layoutGeometry: layoutMeasurements, browserErrors: failures, fictionalDataOnly: true };
  result.checks.push("reviewed CSV selection", "explicit blocked-record exclusion", "CSV preview at 1440/634/390", "immutable CSV capture", "CSV bundle download", "export history", "export account isolation");
  result.checks.push("saved native/financial reconstruction", "visible PDF download", "saved-font browser geometry", "semantic table/source links", "source comparison", "saved-layout PDF/preview replay equality", "reconstruction account isolation");
  result.checks.push("menu dismissal preserves source evidence");
  result.checks.push("readable interface text and form sizes", "320px workspace reflow", "200% text resize", "collapsed rebuild and result disclosure");
  result.checks.push("warm default and three selectable themes", "appearance persists after reload", "all themes at 1440/390/320", "theme text contrast", "source paper and geometry preserved across themes", "dark semantic text and tables", "appearance dismissal retains source highlight");
  await writeFile(path.join(artifacts, "result.json"), JSON.stringify(result, null, 2) + "\n");
  console.log("PASS: isolated Chrome source/OCR/review/duplicate and CSV selection/preview/capture/download workflow, responsive controls and account isolation.");
} catch (error) {
  await page.screenshot({ path: path.join(artifacts, "failure.png"), fullPage: true }).catch(() => {});
  console.error("Browser check failed at", page.url());
  throw new Error(String(error.message).replaceAll(password, "<temporary test password>"));
} finally { await browser.close(); }
