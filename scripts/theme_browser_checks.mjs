export const themeMeasurements=[];
export const chooseTheme=async(page,theme)=>{
  await page.locator('[data-appearance-menu]>summary').click();
  await page.getByRole('button',{name:`${theme[0].toUpperCase()+theme.slice(1)} theme`,exact:true}).click();
  if(await page.locator('html').getAttribute('data-theme')!==theme)throw new Error(`Theme selection failed: ${theme}`);
  if(await page.locator('[data-appearance-menu]').evaluate(el=>el.open))throw new Error('Theme menu did not close after selection.');
  const selected=await page.locator('[data-theme-choice][aria-pressed="true"]').count();
  if(selected!==1)throw new Error('Theme selection has no single pressed state.');
};
export const measureTheme=async(page,label,{whitePages=false}={})=>{
  const result=await page.evaluate(()=>{
    const rgba=value=>{const a=value.match(/[\d.]+/g)?.map(Number)||[0,0,0,0];return [...a.slice(0,3),a.length===4?a[3]:1]};
    const blend=(a,b)=>a.slice(0,3).map((v,i)=>v*a[3]+b[i]*(1-a[3]));
    const luminance=values=>values.map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
    const selectors='main h1,main h2,main h3,main p,main label,.nav-link,.sidebar-caption,.nav-heading,.sidebar-note strong,.sidebar-note p,.sidebar-bottom,.header-workspace,.candidate-state,.small-badge,.connection-badge,.candidate-table-heading,.field-help';
    const texts=[...document.querySelectorAll(selectors)].filter(el=>el.getClientRects().length && el.textContent.trim() && !el.closest('.source-sheet,.recognition-paper'));
    const contrast=texts.map(el=>{
      const chain=[];for(let p=el;p;p=p.parentElement)chain.unshift(p);
      let background=[255,255,255];for(const ancestor of chain)background=blend(rgba(getComputedStyle(ancestor).backgroundColor),background);
      const foreground=blend(rgba(getComputedStyle(el).color),background);
      const a=luminance(foreground),b=luminance(background);
      return {tag:el.tagName,className:typeof el.className==='string'?el.className:'',ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)};
    });
    return {theme:document.documentElement.dataset.theme,overflow:document.documentElement.scrollWidth>innerWidth,
      minimumContrast:Math.min(...contrast.map(c=>c.ratio)),contrastFailures:contrast.filter(c=>c.ratio<4.5),
      interfaceTextSamples:contrast.length,bodyFont:parseFloat(getComputedStyle(document.body).fontSize),
      sourcePages:[...document.querySelectorAll('.source-sheet,.recognition-paper')].map(el=>getComputedStyle(el).backgroundColor),
      surface:getComputedStyle(document.body).backgroundColor};
  });
  if(result.overflow)throw new Error(`Theme overflow (${label}/${result.theme}).`);
  if(result.contrastFailures.length)throw new Error(`Text contrast failed (${label}/${result.theme}): ${JSON.stringify(result.contrastFailures)}`);
  if(result.bodyFont<17)throw new Error(`Theme reduced readable body text (${label}).`);
  if(whitePages && (!result.sourcePages.length || result.sourcePages.some(c=>c!=='rgb(255, 255, 255)')))throw new Error(`Theme recoloured source paper (${label}).`);
  themeMeasurements.push({label,width:page.viewportSize().width,...result});
};
