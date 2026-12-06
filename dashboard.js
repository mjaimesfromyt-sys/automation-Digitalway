let job=null,discoveryJob=null;
const $=id=>document.getElementById(id);
const value=id=>{const element=$(id);return element?element.value:''};
const text=id=>{const element=$(id);return element?element.textContent:''};
function setText(id,value){const element=$(id);if(element)element.textContent=value;}
function toggleSidebar(){document.body.classList.toggle('collapsed');localStorage.setItem('citation-sidebar-collapsed',document.body.classList.contains('collapsed'));}
if(localStorage.getItem('citation-sidebar-collapsed')==='true')document.body.classList.add('collapsed');
async function api(url,opt){const r=await fetch(url,opt),d=await r.json();if(!r.ok)throw Error(d.error||r.statusText);return d}
function showTab(t){$('discover').classList.toggle('hidden',t!=='discover');$('businesses').classList.toggle('hidden',t!=='businesses');$('audit').classList.toggle('hidden',t!=='audit');$('discoverTab').classList.toggle('active',t==='discover');$('businessTab').classList.toggle('active',t==='businesses');$('auditTab').classList.toggle('active',t==='audit');$('pageTitle').textContent=t==='discover'?'Opportunity Discovery':t==='audit'?'Citation Audit':'Local Business Discovery';$('pageSubtitle').textContent=t==='discover'?'Find free, live directories not already used by the selected client.':t==='audit'?'Find existing listings and check NAP consistency.':'Find local businesses with opportunities to improve their Google Business presence.'}
let businessJob=null,cloudJob=null;
function cloudHeaders(){const token=$('cloudToken');return {'Authorization':'Bearer '+(token?.value||''),'Content-Type':'application/json'}}
function cloudUrl(){return window.location.origin}
function requireCloudToken(){if(!value('cloudToken')){setText('businessStatus','Enter the API token at the top right to start a search.');$('cloudToken').focus();return false}return true}
let progressTimer=null,progressStarted=0;
const PROGRESS_STEPS=['map','search','verify','done'];
function setStep(step){const i=PROGRESS_STEPS.indexOf(step);document.querySelectorAll('#businessProgress .progress-steps li').forEach((li,n)=>{li.classList.toggle('complete',n<i||step==='done');li.classList.toggle('active',n===i&&step!=='done')})}
function stepFromMessage(m){m=(m||'').toLowerCase();if(/openstreetmap|map lookup|looking up/.test(m)&&!/searching openstreetmap/.test(m))return 'map';if(/checking|qualified|contact/.test(m))return 'verify';return 'search'}
function setButtonBusy(busy){const b=$('businessStart');if(!b)return;b.disabled=busy;b.textContent=busy?'Searching…':'Find local businesses';if(!busy)window.__businessStartBusy=false}
function tickProgressTime(){const s=Math.floor((Date.now()-progressStarted)/1000);setText('businessProgressTime',Math.floor(s/60)+':'+String(s%60).padStart(2,'0'))}
function progressStart(target){const w=$('businessProgress');if(!w)return;w.classList.remove('done','failed');w.classList.add('active');progressStarted=Date.now();clearInterval(progressTimer);progressTimer=setInterval(tickProgressTime,1000);tickProgressTime();
setText('businessProgressCount','0');setText('businessProgressTarget','/ '+(target||0)+' leads');setText('businessProgressPercent','0%');setText('businessProgressStats','');
const bar=$('businessProgressBar');bar.style.width='';bar.classList.add('indeterminate');setButtonBusy(true);progressStep('map','Looking up the area on the map…','Finding the town and nearby businesses on OpenStreetMap')}
function progressStep(step,title,detail){setStep(step);if(title)setText('businessProgressText',title);setText('businessProgressDetail',detail||'')}
function progressStatsText(m){m=m||{};const s=[];if(m.queries)s.push(m.queries+' search'+(m.queries===1?'':'es'));
if(m.map_places!=null)s.push('map: '+m.map_places+' place'+(m.map_places===1?'':'s')+', '+(m.suburbs||0)+' suburb'+(m.suburbs===1?'':'s'));
if(m.rejected){const r=Object.entries(m.reasons||{}).filter(([,n])=>n>0).map(([k,n])=>n+' '+k).join(', ');s.push(m.rejected+' rejected'+(r?' ('+r+')':''))}
if(m.out_of_area)s.push(m.out_of_area+' out of area');return s.join(' · ')}
function progressUpdate(d){const w=$('businessProgress');if(!w)return;const total=d.total||0,cur=Math.max(0,d.current||0),m=d.metrics||{};
setText('businessProgressCount',String(cur));setText('businessProgressTarget','/ '+total+' leads');
const bar=$('businessProgressBar');if(total&&cur>0){const p=Math.min(100,Math.round(cur*100/total));bar.classList.remove('indeterminate');bar.style.width=p+'%';setText('businessProgressPercent',p+'%')}else{bar.classList.add('indeterminate');setText('businessProgressPercent',d.status==='queued'?'Queued':'Starting…')}
setText('businessProgressStats',progressStatsText(m));
if(d.status==='queued')return progressStep('search','Queued on the server…','Your search will start in a moment');
const step=stepFromMessage(d.message);progressStep(step,step==='verify'?'Checking websites and contact details…':'Searching for businesses…',d.message||'')}
function progressFinish(ok,message,d){const w=$('businessProgress');if(!w)return;clearInterval(progressTimer);tickProgressTime();setButtonBusy(false);w.classList.add(ok?'done':'failed');
const bar=$('businessProgressBar');bar.classList.remove('indeterminate');bar.style.width='0%';setText('businessProgressPercent','0%');
if(d){const total=d.total||0,cur=d.current||0;setText('businessProgressCount',String(cur));if(total){const p=Math.min(100,Math.round(cur*100/total));bar.style.width=p+'%';setText('businessProgressPercent',p+'%')}}
if(d&&d.metrics)setText('businessProgressStats',progressStatsText(d.metrics));if(ok){setStep('done');progressStep('done',d&&d.total&&d.current<d.total?'Search finished':'Search complete',message)}else{document.querySelectorAll('#businessProgress .progress-steps li.active').forEach(li=>li.classList.remove('active'));setText('businessProgressText','Search failed');setText('businessProgressDetail',message||'')}}
function setBusinessProgress(status,current,total){progressUpdate({status,current,total})}
async function withTimeout(promise,ms){let t;const timer=new Promise((_,rej)=>{t=setTimeout(()=>rej(Error('timeout')),ms)});try{return await Promise.race([promise,timer])}finally{clearTimeout(t)}}
function kmBetween(a,b,c,d){const r=x=>x*Math.PI/180,h=Math.sin(r(c-a)/2)**2+Math.cos(r(a))*Math.cos(r(c))*Math.sin(r(d-b)/2)**2;return 12742*Math.asin(Math.sqrt(h))}
async function fetchNearbyPlaces(plan,lat,lon,firstServer){/* suburb names around the town, closest first, for the server's locality check and suburb search */
const town=value('businessTown').trim().toLowerCase();const servers=[firstServer].concat(plan.servers.filter(s=>s!==firstServer));
for(const server of servers){try{const res=await withTimeout(fetch(server,{method:'POST',body:new URLSearchParams({data:plan.suburbs_query})}),20000);if(!res.ok)continue;const data=await res.json();const seen=new Set([town]);
return (data.elements||[]).filter(e=>e.tags&&e.tags.name&&e.lat!=null).map(e=>({name:e.tags.name.slice(0,120),km:Math.round(kmBetween(lat,lon,e.lat,e.lon)*10)/10})).sort((a,b)=>a.km-b.km).filter(p=>{const k=p.name.toLowerCase();if(seen.has(k))return false;seen.add(k);return true}).slice(0,300)}catch(_){}}
return []}
async function fetchOsmInBrowser(){/* OpenStreetMap is queried from the browser: public Overpass servers throttle shared cloud servers like Render. Any failure just skips this step. */
try{setText('businessStatus','Looking up businesses on OpenStreetMap...');progressStep('map','Looking up the area on the map…','Checking OpenStreetMap for mapped businesses');
const q=encodeURIComponent([value('businessTown'),value('businessState'),value('businessCountry')].join(', '));
const g=await withTimeout(fetch('https://nominatim.openstreetmap.org/search?format=json&limit=1&q='+q).then(r=>r.json()),12000);
if(!g||!g.length)return null;const lat=Number(g[0].lat),lon=Number(g[0].lon);
const p=new URLSearchParams({category:value('businessCategory'),lat,lon,radius_km:value('businessRadius')||10});
const qr=await fetch(cloudUrl()+'/api/osm-query?'+p,{headers:cloudHeaders()});if(!qr.ok)return {osm_center:[lat,lon]};const plan=await qr.json();
for(const server of plan.servers){try{const res=await withTimeout(fetch(server,{method:'POST',body:new URLSearchParams({data:plan.query})}),30000);if(!res.ok)continue;const data=await res.json();const elements=(data.elements||[]).slice(0,1000);const nearby=await fetchNearbyPlaces(plan,lat,lon,server);setText('businessStatus','Found '+elements.length+' place(s) on OpenStreetMap, starting search...');progressStep('map','Found '+elements.length+' place(s) and '+nearby.length+' nearby suburb(s) on the map','Starting the search…');return {osm_center:[lat,lon],osm_elements:elements,nearby}}catch(_){}}
return {osm_center:[lat,lon]}}catch(_){return null}}
async function startBusinesses(){if(window.__businessStartBusy)return;if(!requireCloudToken())return;window.__businessStartBusy=true;const results=$('businessResults');if(results){results.innerHTML='';results.classList.add('hidden')}hideEmpty('businessEmpty');setText('businessStatus','Starting a new search...');progressStart(Number(value('businessTarget')));try{const osm=await fetchOsmInBrowser();const r=await fetch(cloudUrl()+'/api/online/local-businesses',{method:'POST',headers:cloudHeaders(),body:JSON.stringify(Object.assign({category:value('businessCategory'),town:value('businessTown'),state:value('businessState'),country:value('businessCountry'),provider:value('businessProvider'),target:Number(value('businessTarget')),mode:value('businessMode'),radius_km:Number(value('businessRadius')),expand_suburbs:value('expandSuburbs')==='true'},osm||{}))}),d=await r.json();if(!r.ok)throw Error(d.detail||'Could not create online search');cloudJob=d.id;businessJob=null;progressStep('search','Searching for businesses…','Search started on the server');pollCloudBusiness()}catch(e){setText('businessStatus',e.message||e);progressFinish(false,e.message||String(e))}}
let lastResults=null;
function saveBlob(blob,name){const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=safeDownloadName(name,'download');link.rel='noopener';document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),10000)}
function leadsCsv(rows){const cols=Object.keys(rows[0]||{});const esc=v=>{const t=v==null?'':String(v);return /[",\r\n]/.test(t)?'"'+t.replace(/"/g,'""')+'"':t};return '﻿'+[cols.map(esc).join(',')].concat(rows.map(r=>cols.map(c=>esc(r[c])).join(','))).join('\r\n')}
async function downloadExport(format){if(format!=='csv'&&format!=='xlsx'){setText('businessStatus','Unsupported export format.');return}if(!lastResults||!lastResults.length){setText('businessStatus','No leads to export yet.');return}const name=safeDownloadName('local-business-leads-'+new Date().toISOString().slice(0,10)+'.'+format,'local-business-leads.'+format);try{if(format==='csv'){saveBlob(new Blob([leadsCsv(lastResults)],{type:'text/csv;charset=utf-8'}),name);setText('businessStatus','Exported CSV');return}if(!requireCloudToken())return;setText('businessStatus','Preparing XLSX export...');const r=await fetch(cloudUrl()+'/api/export.xlsx',{method:'POST',headers:cloudHeaders(),body:JSON.stringify({rows:lastResults})});if(!r.ok){let m=r.statusText;try{m=(await r.json()).detail||m}catch(_){}throw Error('Export failed ('+r.status+'): '+m)}saveBlob(await r.blob(),name);setText('businessStatus','Exported XLSX')}catch(e){setText('businessStatus',(e.message||e)+' (CSV export still works offline)')}}
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function safeEmail(raw){const t=String(raw||'').trim();return /^[^\s@<>"']+@[^\s@<>"']+\.[A-Za-z]{2,}$/.test(t)?t:''}
function found(v){const t=String(v??'').trim();return t&&!/^(not found|none found|not checked|not publicly named)$/i.test(t)?t:''}
function renderLeads(rows){if(!Array.isArray(rows))rows=[];const pill=p=>{const k=String(p||'').toUpperCase();const c=k==='VERY HIGH'?'vhigh':k==='HIGH'?'high':k==='MEDIUM'?'medium':'unknown';return `<span class="pill ${c}">${esc(k||'UNKNOWN')}</span>`};
const dash='<span class="muted">—</span>';
const body=rows.map(r=>{const site=found(r.Website),phone=found(r.Phone),email=found(r.Email),rating=Number(r['Est. Google Rating'])||0,reviews=Number(r['Est. Google Reviews'])||0;
let host='';try{host=site?new URL(site.includes('://')?site:'https://'+site).hostname.replace(/^www\./,''):''}catch(_){host=site}
const href=site?(site.includes('://')?site:'https://'+site):'';
const pid=found(r['Google Place ID']);
const gbp=found(r['GBP Link']),gbpOk=/^verified/i.test(r['GBP Link Status']||''),maps=found(r['Google Maps URL']),mapsSearch=/\/maps\/search\//.test(maps||'');
const safe=u=>/^https:\/\//i.test(u||'')?u:'';
const links=(safe(gbp)||safe(maps))?`<span class="lead-links">${safe(gbp)?`<a class="chip ${gbpOk?'ok':''}" href="${esc(gbp)}" target="_blank" rel="noopener noreferrer" title="${esc(r['GBP Link Status']||'')}">${gbpOk?'GBP profile':'Find GBP'} ↗</a>`:''}${safe(maps)?`<a class="chip ${mapsSearch?'':'ok'}" href="${esc(maps)}" target="_blank" rel="noopener noreferrer" title="${mapsSearch?'Google Maps search - listing not confirmed':'Google Maps listing'}">${mapsSearch?'Find on Maps':'Map'} ↗</a>`:''}</span>`:'';
return `<tr><td class="num">${esc(r['Lead #'])}</td><td class="name">${esc(r['Business Name'])}${href&&/^https?:/i.test(href)?`<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(host)}</a>`:''}${links}${pid?`<span class="pid"><span class="pid-label">Place ID</span><code title="${esc(pid)}">${esc(pid)}</code><button type="button" class="copy" data-copy="${esc(pid)}" onclick="copyText(this)" aria-label="Copy Place ID">Copy</button></span>`:''}</td><td>${found(r['Full Address'])?esc(r['Full Address']):esc(r.Town)+(r.State?', '+esc(r.State):'')}</td><td class="nowrap">${phone?esc(phone):dash}</td><td>${email&&safeEmail(email)?`<a href="mailto:${esc(safeEmail(email))}">${esc(email)}</a>`:dash}</td><td class="nowrap">${rating?esc(rating)+' ★ · '+esc(reviews)+' reviews':dash}</td><td>${pill(r.Priority)}</td><td class="issues">${esc([...new Set(String(r['SEO Opportunity Summary']||r['Top GBP Issues']||'').split(/;\s*/).filter(Boolean))].join('; '))||dash}</td></tr>`}).join('');
return `<div class="lead-bar"><div><div class="kicker">LEAD RESULTS</div><span class="lead-count">${rows.length} lead${rows.length===1?'':'s'} found</span></div><div class="actions"><button class="secondary" onclick="downloadExport('xlsx')">Export XLSX</button><button class="secondary" onclick="downloadExport('csv')">Export CSV</button></div></div><div class="lead-table-wrap"><table class="lead-table"><thead><tr><th>#</th><th>BUSINESS</th><th>ADDRESS</th><th>PHONE</th><th>EMAIL</th><th>RATING</th><th>PRIORITY</th><th>WEBSITE ISSUES</th></tr></thead><tbody>${body}</tbody></table></div>`}
async function pollCloudBusiness(){if(!cloudJob)return;try{const r=await fetch(cloudUrl()+'/api/jobs/'+cloudJob,{headers:cloudHeaders()}),d=await r.json();if(!r.ok)throw Error(d.detail||'Could not read cloud job');setText('businessStatus',['completed','failed','stopped'].includes(d.status)?`${d.status}: ${d.message}`:'');setText('bottomStatus',d.message);if(d.status==='completed')progressFinish(true,d.message,d);else if(['failed','stopped'].includes(d.status))progressFinish(false,d.message,d);else progressUpdate(d);if(d.results){hideEmpty('businessEmpty');lastResults=d.results;$('businessResults').classList.remove('hidden');$('businessResults').classList.add('lead-results');$('businessResults').innerHTML=renderLeads(d.results)}if(!['completed','failed','stopped'].includes(d.status))setTimeout(pollCloudBusiness,2000)}catch(e){setText('businessStatus',e.message||e);progressFinish(false,'Lost contact with the server: '+(e.message||e))}}
if(typeof refreshBooks==='function')refreshBooks();
(async function(){try{const r=await fetch(cloudUrl()+'/api/providers');if(!r.ok)return;const p=await r.json();const sel=$('businessProvider');if(!sel)return;const opt=[...sel.options].find(o=>o.value==='Google Places');if(!opt)return;if(p.google_places){opt.disabled=false;opt.textContent='Google Places (recommended)'+(p.web_search?' + web backup':'');sel.value='Google Places'}else{opt.disabled=true;opt.textContent='Google Places (not set up)'}}catch(_){}})();

/* ---- Discover Directories: upload a client workbook, find new citation sites, download the updated workbook ---- */
let workbookUpload=null,mappingUploadId=null,mappingFileName='',uploadAttempt=0,dirJob=null,dirResults=[];
function syncToken(src){['cloudToken','cloudToken2'].forEach(id=>{const el=$(id);if(el&&el!==src)el.value=src.value});updateConnection()}
function updateConnection(){const pill=$('agentText');if(!pill)return;const ok=!!(value('cloudToken')||value('cloudToken2'));pill.textContent=ok?'Connected':'Token needed';pill.classList.toggle('ok',ok)}
updateConnection();
function safeUrl(raw){try{const u=new URL(String(raw||''),window.location.origin);return ['http:','https:'].includes(u.protocol)?u.href:''}catch(_){return ''}}
function safeDownloadName(raw,fallback){const name=String(raw||'').replace(/[\\/\0-\x1f\x7f]/g,'_').replace(/[^\p{L}\p{N}\p{M}_ .()-]/gu,'_').trim();return (name||fallback).slice(0,120)}
function hideEmpty(id){const el=$(id);if(el)el.classList.add('hidden')}
function tokenValue(){return value('cloudToken')||value('cloudToken2')}
function dirHeaders(extra){return Object.assign({'Authorization':'Bearer '+tokenValue()},extra||{})}
function setDirStatus(t){setText('discoverstatus',t);setText('bottomStatus',t)}
async function fillFromWorkbook(c,d){
 if(!dirLocation){return}
 const catOk=dirCategory?await dirCategory.fill(c.category||''):true;
 await dirLocation.ready;
 const country=dirLocation.guessCountry(c.address||'',d.state||'');
 const res=await dirLocation.fill({country,state:d.state||'',town:d.town||''});
 const notes=[];if(!country)notes.push('country');else if(!res.country)notes.push('country');
 if(!d.state)notes.push('state');else if(res.state===false)notes.push('state');
 if(!d.town)notes.push('suburb');else if(res.town===false)notes.push('suburb');
 if(!c.category)notes.push('category');else if(!catOk)notes.push('category (kept as written)');
 window._dirFillNote=notes.length?`Filled from the workbook. Please check: ${notes.join(', ')}.`:'Filled from the workbook: category, country, state and suburb all matched.'}
const MAP_FIELDS=[['site','Directory site (required)'],['type','Citation type'],['website','Client website'],['name','Business name'],['description','Description'],['category','Category'],['phone','Phone'],['address','Address'],['email','Email'],['remarks','Remarks']];
function showWorkbookMapping(d,file){
 mappingUploadId=d.upload_id;mappingFileName=file.name;$('workbookMapping').classList.remove('hidden');
 $('mapSheet').innerHTML=d.sheets.map(name=>`<option value="${esc(name)}">${esc(name)}</option>`).join('');
 const citation=d.sheets.find(name=>/citation/i.test(name));if(citation)$('mapSheet').value=citation;
 const cols=Array.from({length:52},(_,i)=>i<26?String.fromCharCode(65+i):'A'+String.fromCharCode(65+i-26));
 $('mapColumns').innerHTML=MAP_FIELDS.map(([key,label])=>`<div class="field"><label for="map-${key}">${label}</label><select id="map-${key}"><option value="">Choose column</option>${cols.map(col=>`<option value="${col}">${col}</option>`).join('')}</select></div>`).join('');
 $('workbookLabel').innerHTML='<b>'+esc(file.name)+'</b><small>Column mapping needed</small>';setText('validation',d.detail);setText('mapStatus','Open the workbook to check its column letters. Only the directory-site column is required.')}
async function acceptWorkbook(d,fileName,attempt){
 if(attempt!==uploadAttempt)return;workbookUpload=d;mappingUploadId=null;$('workbookMapping').classList.add('hidden');
 const drop=$('workbookDrop');drop.classList.add('loaded');drop.querySelector('.upload-icon').textContent='✓';
 $('workbookLabel').innerHTML='<b>'+esc(fileName)+'</b><small>'+esc(d.sheet)+': '+d.existing_count+' directories already used'+(d.client.name?' · '+esc(d.client.name):'')+(d.client.category?' ('+esc(d.client.category)+')':'')+'</small>';
 await fillFromWorkbook(d.client||{},d);if(attempt!==uploadAttempt)return;
 setText('validation','Ready. New directories will be added to the "'+d.sheet+'" tab as a new month group; everything else in the file stays exactly as it is.');setDirStatus((window._dirFillNote||'Workbook loaded.')+' Then click Discover directories.')}
async function uploadWorkbook(file){if(!file)return;if(!tokenValue()){setText('validation','Enter the API token at the top right first, then choose the file again.');$('cloudToken').focus();return}
 const attempt=++uploadAttempt,drop=$('workbookDrop');workbookUpload=null;mappingUploadId=null;$('workbookMapping').classList.add('hidden');drop.classList.remove('loaded');drop.querySelector('.upload-icon').textContent='⬆';$('workbookLabel').innerHTML='<b>'+esc(file.name)+'</b><small>Uploading…</small>';setText('validation','Uploading '+file.name+' ('+(file.size/1048576).toFixed(1)+' MB)… large workbooks can take a minute.');
 try{const r=await fetch(cloudUrl()+'/api/citations/upload',{method:'POST',headers:dirHeaders({'Content-Type':'application/octet-stream','X-Filename':encodeURIComponent(file.name).slice(0,200)}),body:file});const d=await r.json();if(attempt!==uploadAttempt)return;if(!r.ok)throw Error(d.detail||r.statusText);
  if(d.needs_mapping){showWorkbookMapping(d,file);return}await acceptWorkbook(d,file.name,attempt)}
 catch(e){if(attempt!==uploadAttempt)return;workbookUpload=null;drop.classList.remove('loaded');drop.querySelector('.upload-icon').textContent='⬆';$('workbookLabel').innerHTML='<b>'+esc(file.name)+'</b><small>Upload failed · choose the file again</small>';setText('validation','Could not use '+file.name+': '+(e.message||e))}}
async function mapWorkbook(){if(!mappingUploadId)return;const columns={};for(const [key] of MAP_FIELDS){const col=value('map-'+key);if(col)columns[key]=col}
 if(!columns.site){setText('mapStatus','Choose the directory-site column.');return}
 const attempt=uploadAttempt;setText('mapStatus','Checking the selected columns…');
 try{const r=await fetch(cloudUrl()+'/api/citations/'+mappingUploadId+'/map',{method:'POST',headers:dirHeaders({'Content-Type':'application/json'}),body:JSON.stringify({sheet:value('mapSheet'),header_row:Number(value('mapHeaderRow')),columns})});const d=await r.json();if(attempt!==uploadAttempt)return;if(!r.ok)throw Error(d.detail||r.statusText);await acceptWorkbook(d,mappingFileName,attempt)}
 catch(e){if(attempt===uploadAttempt)setText('mapStatus',e.message||String(e))}}
(function(){const drop=$('workbookDrop');if(!drop)return;['dragenter','dragover'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.add('drag')}));['dragleave','drop'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.remove('drag')}));drop.addEventListener('drop',e=>{const f=e.dataTransfer.files[0];if(f)uploadWorkbook(f)})})();
/* ---- progress card for Discover Directories ---- */
let dirTimer=null,dirStarted=0;
const DIR_STEPS=['upload','search','verify','done'];
function dirStep(step,title,detail){document.querySelectorAll('#dirProgress .progress-steps li').forEach((li,n)=>{const i=DIR_STEPS.indexOf(step);li.classList.toggle('complete',n<i||step==='done');li.classList.toggle('active',n===i&&step!=='done')});if(title)setText('dirProgressText',title);setText('dirProgressDetail',detail||'')}
function dirTick(){const s=Math.floor((Date.now()-dirStarted)/1000);setText('dirProgressTime',Math.floor(s/60)+':'+String(s%60).padStart(2,'0'))}
function dirStats(m){if(!m)return '';const s=[];if(m.searches_total)s.push(m.searches_done+' of '+m.searches_total+' searches');if(m.checked)s.push(m.checked+' site'+(m.checked===1?'':'s')+' checked');if(m.found!=null)s.push(m.found+' found'+(m.free?' ('+m.free+' confirmed free)':''));if(m.paid_skipped)s.push(m.paid_skipped+' paid skipped');return s.join(' · ')}
function dirProgressStart(target){const w=$('dirProgress');if(!w)return;w.classList.remove('done','failed');w.classList.add('active');dirStarted=Date.now();clearInterval(dirTimer);dirTimer=setInterval(dirTick,1000);dirTick();
 setText('dirProgressCount','0');setText('dirProgressTarget','/ '+target+' directories');setText('dirProgressPercent','Starting…');setText('dirProgressStats','');
 const bar=$('dirProgressBar');bar.style.width='';bar.classList.add('indeterminate');dirStep('search','Starting the search…','Workbook loaded · '+(workbookUpload?workbookUpload.existing_count+' directories already used':''))}
function dirProgressUpdate(d){const m=d.metrics||{},found=Math.max(0,d.current||0),target=d.total||m.target||0;
 setText('dirProgressCount',String(found));setText('dirProgressTarget','/ '+target+' directories');setText('dirProgressStats',dirStats(m));
 const share=Math.max(target?found/target:0,m.searches_total?m.searches_done/m.searches_total:0);const bar=$('dirProgressBar');
 if(share>0){const p=Math.min(99,Math.round(share*100));bar.classList.remove('indeterminate');bar.style.width=p+'%';setText('dirProgressPercent',p+'%')}else{bar.classList.add('indeterminate');setText('dirProgressPercent',d.status==='queued'?'Queued':'Starting…')}
 const msg=d.message||'';if(d.status==='queued')return dirStep('search','Queued on the server…','Starting in a moment');
 if(/^checking|^found /i.test(msg))dirStep('verify','Checking directories…',msg+' — live, free, and has an add-business page?');else dirStep('search','Searching for directories…',msg)}
function dirProgressFinish(ok,message,d){const w=$('dirProgress');if(!w)return;clearInterval(dirTimer);dirTick();w.classList.add(ok?'done':'failed');
 const bar=$('dirProgressBar');bar.classList.remove('indeterminate');
 if(d&&ok){const m=d.metrics||{};setText('dirProgressCount',String(d.current||0));setText('dirProgressStats',dirStats(m));bar.style.width='100%';setText('dirProgressPercent','100%');dirStep('done',(d.current?'Discovery complete':'Discovery finished'),message)}
 else{bar.style.width='0%';setText('dirProgressPercent','');document.querySelectorAll('#dirProgress .progress-steps li.active').forEach(li=>li.classList.remove('active'));setText('dirProgressText',d&&d.status==='stopped'?'Discovery stopped':'Discovery failed');setText('dirProgressDetail',message||'')}}
async function startDiscovery(){if(window.__dirStartBusy)return;if(!workbookUpload){setDirStatus('Upload the client workbook first.');return}if(!tokenValue()){setDirStatus('Enter the API token at the top right.');$('cloudToken').focus();return}
 window.__dirStartBusy=true;
 const btn=$('discoverStart');btn.disabled=true;btn.textContent='Discovering…';$('results').classList.add('hidden');hideEmpty('discoverEmpty');dirResults=[];dirProgressStart(Number(value('target'))||20);
 try{const r=await fetch(cloudUrl()+'/api/citations/discover',{method:'POST',headers:dirHeaders({'Content-Type':'application/json'}),body:JSON.stringify({upload_id:workbookUpload.upload_id,category:value('category'),city:value('city'),state:value('dirState'),country:value('country'),competitors:value('competitors'),provider:value('provider'),target:Number(value('target'))||20})});const d=await r.json();if(!r.ok)throw Error(d.detail||r.statusText);dirJob=d.id;setDirStatus('Searching for directories…');pollDiscovery()}
 catch(e){setDirStatus(e.message||String(e));dirProgressFinish(false,e.message||String(e));btn.disabled=false;btn.textContent='Discover directories';window.__dirStartBusy=false}}
async function stopDiscovery(){if(!dirJob)return;try{await fetch(cloudUrl()+'/api/jobs/'+dirJob+'/stop',{method:'POST',headers:dirHeaders()});setDirStatus('Stopping…');dirStep('verify','Stopping…','Finishing the sites being checked, then showing what was found')}catch(_){}}
async function pollDiscovery(){if(!dirJob)return;try{const r=await fetch(cloudUrl()+'/api/jobs/'+dirJob,{headers:dirHeaders()}),d=await r.json();if(!r.ok)throw Error(d.detail||'Could not read the search');setDirStatus(d.message||d.status);
 if(d.status==='completed')dirProgressFinish(true,d.message,d);else if(['failed','stopped'].includes(d.status))dirProgressFinish(false,d.message,d);else dirProgressUpdate(d);
 if(['completed','failed','stopped'].includes(d.status)){const btn=$('discoverStart');btn.disabled=false;btn.textContent='Discover directories';if(d.results){dirResults=d.results;renderDirectories()}return}
 setTimeout(pollDiscovery,1500)}catch(e){setDirStatus(e.message||String(e));dirProgressFinish(false,'Lost contact with the server: '+(e.message||e));const btn=$('discoverStart');btn.disabled=false;btn.textContent='Discover directories'}}
function renderDirectories(){if(!Array.isArray(dirResults))dirResults=[];hideEmpty('discoverEmpty');const box=$('results');box.classList.remove('hidden');box.classList.add('lead-results');
 if(!dirResults.length){box.innerHTML='<p class="help">No new directories found. Try a broader category, add competitors, or another country spelling.</p>';return}
 const freeCls=f=>f==='Yes'?'free-yes':f==='Freemium'?'free-yes':f==='No'?'free-no':'free-unclear';const freeLabel=r=>r.free==='Yes'?'Free':r.free==='Freemium'?'Freemium':r.free==='No'?'Paid':'Not confirmed';
 const rows=dirResults.map((r,i)=>{const siteUrl=safeUrl(r.site),submitUrl=safeUrl(r.submission_url);return `<tr><td class="check"><input type="checkbox" class="opp" value="${i}" ${r.free==='Yes'?'checked':''} aria-label="Add ${esc(r.domain)}"></td><td class="name">${esc(r.title||r.domain)}${siteUrl?`<a href="${esc(siteUrl)}" target="_blank" rel="noopener noreferrer">${esc(r.domain)}</a>`:esc(r.domain)}</td><td>${submitUrl?`<a href="${esc(submitUrl)}" target="_blank" rel="noopener noreferrer">${r.has_submit?'Add-business page':'Homepage'}</a>`:esc(r.has_submit?'Add-business page':'Homepage')}</td><td><span class="${freeCls(r.free)}">${freeLabel(r)}</span><small class="cost-note">${esc(r.cost||'')}</small></td><td>${esc(r.country_fit)}</td><td class="muted">${esc(r.found_via)}</td></tr>`}).join('');
 box.innerHTML=`<div class="lead-bar"><div><div class="kicker">NEW DIRECTORIES</div><span class="lead-count">${dirResults.length} not yet used by this client · ${dirResults.filter(r=>r.free==='Yes').length} confirmed free (ticked) · check the others before adding</span></div><div class="dir-actions"><button class="secondary" onclick="toggleAllDirs(true)">Select all</button><button class="secondary" onclick="toggleAllDirs(false)">Clear</button><button class="primary" onclick="applyDirectories()">Add selected to workbook &amp; download</button></div></div><div class="lead-table-wrap"><table class="lead-table dir-table"><thead><tr><th></th><th>DIRECTORY</th><th>SUBMIT</th><th>LISTING COST</th><th>COUNTRY</th><th>FOUND VIA</th></tr></thead><tbody>${rows}</tbody></table></div>`}
function toggleAllDirs(on){document.querySelectorAll('#results .opp').forEach(c=>c.checked=on)}
async function applyDirectories(){if(window.__dirApplyBusy)return;const indexes=[...document.querySelectorAll('#results .opp:checked')].map(x=>Number(x.value));if(!indexes.length){setDirStatus('Tick at least one directory.');return}
 window.__dirApplyBusy=true;
 setDirStatus('Adding '+indexes.length+' director'+(indexes.length===1?'y':'ies')+' to the workbook…');
 try{const r=await fetch(cloudUrl()+'/api/citations/'+workbookUpload.upload_id+'/apply',{method:'POST',headers:dirHeaders({'Content-Type':'application/json'}),body:JSON.stringify({job_id:dirJob,indexes})});
  if(!r.ok){let m=r.statusText;try{m=(await r.json()).detail||m}catch(_){}throw Error(m)}
  const cd=r.headers.get('Content-Disposition')||'';const enc=cd.match(/filename\*=utf-8''([^;]+)/i),plain=cd.match(/filename="([^"]+)"/i);const name=enc?decodeURIComponent(enc[1]):(plain?plain[1]:'workbook - updated.xlsx');saveBlob(await r.blob(),name);
  setDirStatus('Downloaded '+name+' with '+indexes.length+' new director'+(indexes.length===1?'y':'ies')+' in the Local Citations tab.')}
 catch(e){setDirStatus('Could not update the workbook: '+(e.message||e))}finally{window.__dirApplyBusy=false}}
async function copyText(btn){const text=btn.getAttribute('data-copy')||'';let ok=false;try{await navigator.clipboard.writeText(text);ok=true}catch(_){try{const t=document.createElement('textarea');t.value=text;t.style.position='fixed';t.style.opacity='0';document.body.appendChild(t);t.select();ok=document.execCommand('copy');t.remove()}catch(_){}}
 const old=btn.textContent;btn.textContent=ok?'Copied':'Copy failed';btn.classList.toggle('copied',ok);setTimeout(()=>{btn.textContent=old;btn.classList.remove('copied')},1400)}
/* ---- Clear workspace ---- */
async function clearWorkspace(){
  if(window.__clearWorkspaceBusy)return;
  const btn=$('clearWorkspaceBtn');if(!btn)return;
  if(!tokenValue()){setText('discoverstatus','Enter the API token first.');$('cloudToken').focus();return}
  if(!confirm('Clear your temporary workspace?\n\nUploaded workbooks, search results and exported files will be removed. Active searches will be stopped. This cannot be undone.'))return;
  window.__clearWorkspaceBusy=true;btn.disabled=true;btn.textContent='Clearing…';
  try{
    const r=await fetch(cloudUrl()+'/api/workspace/clear',{method:'POST',headers:dirHeaders()});
    const d=await r.json();if(!r.ok)throw Error(d.detail||r.statusText);
    workbookUpload=null;mappingUploadId=null;mappingFileName='';uploadAttempt=0;dirJob=null;dirResults=[];
    cloudJob=null;businessJob=null;lastResults=null;
    const drop=$('workbookDrop');if(drop){drop.classList.remove('loaded');drop.querySelector('.upload-icon').textContent='⬆'}
    const lbl=$('workbookLabel');if(lbl)lbl.innerHTML='<b>Upload client workbook</b><small>.xlsx · drop here or click to choose</small>';
    const val=$('validation');if(val)val.textContent='Workspace cleared.';
    const res=$('results');if(res){res.classList.add('hidden');res.innerHTML=''}
    const bres=$('businessResults');if(bres){bres.classList.add('hidden');bres.innerHTML=''}
    const dEmpty=$('discoverEmpty');if(dEmpty)dEmpty.classList.remove('hidden');
    const bEmpty=$('businessEmpty');if(bEmpty)bEmpty.classList.remove('hidden');
    const bProg=$('businessProgress');if(bProg){bProg.classList.remove('active','done','failed');bProg.classList.add('hidden')}
    const dProg=$('dirProgress');if(dProg){dProg.classList.remove('active','done','failed');dProg.classList.add('hidden')}
    const sBtn=$('businessStart');if(sBtn){sBtn.disabled=false;sBtn.textContent='Find local businesses'}
    const dBtn=$('discoverStart');if(dBtn){dBtn.disabled=false;dBtn.textContent='Discover directories'}
    setText('businessStatus','Workspace cleared.');setText('discoverstatus','Workspace cleared.');setText('bottomStatus','Ready');
  }catch(e){alert('Failed to clear workspace: '+(e.message||e))}
  finally{window.__clearWorkspaceBusy=false;btn.disabled=false;btn.textContent='Clear workspace'}
}

/* ---- Location pickers: country -> state/region -> town (searchable, from the app's built-in place data) ---- */
const placeCache={};
function placeJSON(path){if(!placeCache[path])placeCache[path]=fetch(cloudUrl()+path).then(r=>r.ok?r.json():[]).catch(()=>[]);return placeCache[path]}
const cbNorm=s=>String(s||'').normalize('NFD').replace(/[̀-ͯ]/g,'').toLowerCase().trim();
function cbHighlight(text,q){if(!q)return esc(text);const i=cbNorm(text).indexOf(cbNorm(q));return i<0?esc(text):esc(text.slice(0,i))+'<mark>'+esc(text.slice(i,i+q.length))+'</mark>'+esc(text.slice(i+q.length))}
function makeCombo(id,opts){
 const input=$(id),field=$(id+'Field'),list=$(id+'List'),meta=$(id+'Meta'),clear=field.querySelector('.cb-clear');
 let items=[],shown=[],active=-1,value=null;
 const api={setItems(next,note){items=next||[];meta.textContent=note||''},enable(on,ph){input.disabled=!on;if(ph)input.placeholder=ph},
  reset(){value=null;input.value='';clear.hidden=true;close()},set(item){value=item;input.value=item?item.label:'';clear.hidden=!item},get value(){return value},get items(){return items},focus(){input.focus()}};
 function render(){const q=input.value,nq=cbNorm(q);
  const exact=nq?items.filter(it=>it.alias&&it.alias.includes(nq)):[];
  let matches=nq?exact.concat(items.filter(it=>!exact.includes(it)&&cbNorm(it.label).startsWith(nq))):items.slice();
  if(nq){const words=items.filter(it=>!matches.includes(it)&&cbNorm(it.label).split(/[\s\-/&,]+/).some(w=>w.startsWith(nq)));matches=matches.concat(words);matches=matches.concat(items.filter(it=>!matches.includes(it)&&cbNorm(it.label).includes(nq)))}   // whole name, then any word, then anywhere
  shown=matches.slice(0,80);
  let html=shown.map((it,i)=>`<li role="option" id="${id}-o${i}" data-i="${i}" class="${i===active?'active':''}" aria-selected="${i===active}"><span>${cbHighlight(it.label,q)}</span>${it.hint?`<small>${esc(it.hint)}</small>`:''}</li>`).join('');
  if(!shown.length)html=`<li class="cb-note">${items.length?'No match for “'+esc(q)+'”':esc(opts.emptyNote||'Nothing to choose from yet')}</li>`;
  if(opts.allowCustom&&nq&&!items.some(it=>cbNorm(it.label)===nq))html+=`<li role="option" class="cb-custom" data-custom="1" id="${id}-oc">Use “${esc(q.trim())}” as typed</li>`;
  if(matches.length>shown.length)html+=`<li class="cb-note">${(matches.length-shown.length).toLocaleString()} more. Keep typing to narrow it down.</li>`;
  list.innerHTML=html;list.hidden=false;input.setAttribute('aria-expanded','true');input.setAttribute('aria-activedescendant',active>=0?`${id}-o${active}`:'')}
 function close(){list.hidden=true;active=-1;input.setAttribute('aria-expanded','false');input.removeAttribute('aria-activedescendant')}
 function choose(it){value=it;input.value=it.label;clear.hidden=false;close();opts.onChange(it,true)}
 function chooseCustom(){const t=input.value.trim();if(!t)return;const n=cbNorm(t);const match=items.find(it=>cbNorm(it.label)===n)||items.find(it=>it.alias&&it.alias.includes(n));choose(match||{label:t,custom:true})}
 function pickActive(){const li=list.querySelectorAll('li[role=option]')[active];if(li){li.dataset.custom?chooseCustom():choose(shown[+li.dataset.i])}else if(opts.allowCustom)chooseCustom()}
 input.addEventListener('focus',()=>{if(!input.disabled){active=-1;render()}});
 input.addEventListener('input',()=>{const had=value;value=null;clear.hidden=!input.value;active=0;render();if(had)opts.onChange(null,true)});
 input.addEventListener('keydown',e=>{const n=list.querySelectorAll('li[role=option]').length;
  if(e.key==='ArrowDown'){e.preventDefault();if(list.hidden){render();return}active=Math.min(n-1,active+1);render();list.querySelector('.active')?.scrollIntoView({block:'nearest'})}
  else if(e.key==='ArrowUp'){e.preventDefault();active=Math.max(0,active-1);render();list.querySelector('.active')?.scrollIntoView({block:'nearest'})}
  else if(e.key==='Enter'){if(!list.hidden){e.preventDefault();pickActive()}}
  else if(e.key==='Escape'){close()}
  else if(e.key==='Tab'&&!list.hidden&&input.value&&!value){pickActive()}});
 list.addEventListener('mousedown',e=>{const li=e.target.closest('li[role=option]');if(!li)return;e.preventDefault();li.dataset.custom?chooseCustom():choose(shown[+li.dataset.i])});
 input.addEventListener('blur',()=>setTimeout(()=>{close();if(!value&&input.value.trim()&&opts.allowCustom)chooseCustom()},150));
 clear.addEventListener('click',()=>{api.reset();opts.onChange(null,true);input.focus()});
 return api}
const REGION_ABBR={AU:{act:'Australian Capital Territory',nsw:'New South Wales',nt:'Northern Territory',qld:'Queensland',sa:'South Australia',tas:'Tasmania',vic:'Victoria',wa:'Western Australia'},
 CA:{ab:'Alberta',bc:'British Columbia',mb:'Manitoba',nb:'New Brunswick',nl:'Newfoundland and Labrador',ns:'Nova Scotia',on:'Ontario',pe:'Prince Edward Island',qc:'Quebec',sk:'Saskatchewan'},
 GB:{england:'England',scotland:'Scotland',wales:'Wales','northern ireland':'Northern Ireland'}};
function createCategoryPicker(id){
 if(!$(id+'Field'))return null;
 const K=makeCombo(id,{allowCustom:true,emptyNote:'Loading categories…',onChange:()=>{}});
 const ready=placeJSON('/api/categories').then(list=>K.setItems(list.map(n=>({label:n})),list.length?`${list.length} categories · or type your own`:''));
 return {K,async fill(text){await ready;if(!text){K.reset();return true}const hit=K.items.find(it=>cbNorm(it.label)===cbNorm(text));K.set(hit||{label:text,custom:true});return !!hit}}}
function createLocationPickers(ids,storageKey){
 if(!$(ids.c+'Field'))return null;
 const fmt=n=>Number(n).toLocaleString();
 let C,R,T;
 function remember(){try{localStorage.setItem(storageKey,JSON.stringify({c:C.value,r:R.value,t:T.value}))}catch(_){}}
 async function loadRegions(country,focusNext){
  R.reset();T.reset();T.enable(false,'Choose a state or region first');T.setItems([],'');
  if(!country){R.enable(false,'Choose a country first');R.setItems([],'');return}
  R.enable(false,'Loading states / regions…');
  const regions=country.code?await placeJSON('/api/places/regions?country='+encodeURIComponent(country.code)):[];
  if(C.value!==country)return;
  R.setItems(regions.map(r=>({label:r.name,code:r.code,hint:r.places?fmt(r.places)+' places':''})),regions.length?`${regions.length} states / regions in ${country.label}`:'No list for this country. Type a state or region.');
  R.enable(true,regions.length?`Search ${regions.length} states / regions`:'Type a state or region');if(focusNext)setTimeout(()=>R.focus(),0)}
 async function loadTowns(country,region,focusNext){
  T.reset();
  if(!country||!region){T.enable(false,'Choose a state or region first');T.setItems([],'');return}
  T.enable(false,'Loading towns…');
  const towns=(country.code&&!region.custom)?await placeJSON(`/api/places/towns?country=${encodeURIComponent(country.code)}&region=${encodeURIComponent(region.code||region.label)}`):[];
  if(R.value!==region)return;
  T.setItems(towns.map(n=>({label:n})),towns.length?`${fmt(towns.length)} towns and suburbs in ${region.label}, largest first`:'No list for this region. Type a town or city.');
  T.enable(true,towns.length?`Search ${fmt(towns.length)} towns and suburbs`:'Type a town or city');if(focusNext)setTimeout(()=>T.focus(),0)}
 C=makeCombo(ids.c,{allowCustom:true,emptyNote:'Loading countries…',onChange:(it,user)=>{loadRegions(it,user);remember()}});
 R=makeCombo(ids.r,{allowCustom:true,onChange:(it,user)=>{loadTowns(C.value,it,user);remember()}});
 T=makeCombo(ids.t,{allowCustom:true,onChange:()=>remember()});
 let countries=[];
 const ready=placeJSON('/api/places/countries').then(async list=>{countries=list;
  C.setItems(list.map(c=>({label:c.name,code:c.code,hint:c.code,alias:c.aliases||[]})),list.length?`All ${list.length} countries`:'');
  let saved=null;try{saved=JSON.parse(localStorage.getItem(storageKey)||'null')}catch(_){}
  if(saved&&saved.c&&!C.value){const c=list.find(x=>x.code===saved.c.code);const cItem=c?{label:c.name,code:c.code}:saved.c;C.set(cItem);await loadRegions(cItem,false);
   if(saved.r){R.set(saved.r);await loadTowns(cItem,saved.r,false);if(saved.t)T.set(saved.t)}}});
 // Fill from text (e.g. a workbook address): match each value to its list, keep anything unmatched as written.
 async function fill({country,state,town}){
  await ready;const out={country:null,state:null,town:null};
  const cHit=country?C.items.find(it=>cbNorm(it.label)===cbNorm(country)||(it.alias&&it.alias.includes(cbNorm(country)))):null;
  const cItem=cHit?{label:cHit.label,code:cHit.code}:(country?{label:country,custom:true}:null);
  C.set(cItem);await loadRegions(cItem,false);out.country=!!cHit;
  if(cItem&&state){const n=cbNorm(state),full=(REGION_ABBR[cItem.code]||{})[n];
   const rHit=R.items.find(it=>cbNorm(it.label)===n||(it.code||'').toLowerCase()===n||(full&&cbNorm(it.label)===cbNorm(full)));
   const rItem=rHit?{label:rHit.label,code:rHit.code}:{label:state,custom:true};R.set(rItem);await loadTowns(cItem,rItem,false);out.state=!!rHit;
   if(town){const tHit=T.items.find(it=>cbNorm(it.label)===cbNorm(town));T.set(tHit||{label:town,custom:true});out.town=!!tHit}}
  remember();return out}
 function guessCountry(address,state){
  const text=' '+cbNorm(address)+' ';
  const named=countries.slice().sort((a,b)=>b.name.length-a.name.length).find(c=>text.includes(' '+cbNorm(c.name)+' ')||text.includes(' '+cbNorm(c.name)+','));
  if(named)return named.name;
  for(const [cc,map] of Object.entries(REGION_ABBR)){const n=cbNorm(state);if(map[n]||Object.values(map).some(x=>cbNorm(x)===n)){const c=countries.find(x=>x.code===cc);if(c)return c.name}}
  return ''}
 return {C,R,T,fill,guessCountry,ready}}
const leadCategory=createCategoryPicker('businessCategory');
const leadLocation=createLocationPickers({c:'businessCountry',r:'businessState',t:'businessTown'},'cw-location');
const dirCategory=createCategoryPicker('category');
const dirLocation=createLocationPickers({c:'country',r:'dirState',t:'city'},'cw-location-dir');

/* ---- Citation Audit ---- */
let auditJob=null,auditPollTimer=null;
function showAuditTab(){$('audit').classList.remove('hidden');$('discover').classList.add('hidden');$('businesses').classList.add('hidden');$('auditTab').classList.add('active');$('discoverTab').classList.remove('active');$('businessTab').classList.remove('active');$('pageTitle').textContent='Citation Audit';$('pageSubtitle').textContent='Find existing listings and check NAP consistency.'}
function showTab2(t){showTab(t);if(t==='audit')showAuditTab()}
async function startAudit(){if(window.__auditBusy)return;if(!tokenValue()){setText('auditStatus','Enter the API token first.');$('cloudToken').focus();return}
  const name=value('auditName').trim();if(!name){setText('auditStatus','Business name is required.');return}
  window.__auditBusy=true;const btn=$('auditStart');btn.disabled=true;btn.textContent='Running…';
  $('auditResults').classList.add('hidden');setText('auditStatus','Starting citation audit…');
  try{const body={name,website:value('auditWebsite').trim(),address:value('auditAddress').trim(),phone:value('auditPhone').trim(),
    country:value('auditCountry').trim(),state:value('auditState').trim(),city:value('auditCity').trim(),category:value('auditCategory').trim()};
  const r=await fetch(cloudUrl()+'/api/audit/run',{method:'POST',headers:dirHeaders({'Content-Type':'application/json'}),body:JSON.stringify(body)});
  const d=await r.json();if(!r.ok)throw Error(d.detail||'Could not start audit');
  auditJob=d.id;pollAudit()}
  catch(e){setText('auditStatus','Failed: '+(e.message||e));btn.disabled=false;btn.textContent='Run citation audit';window.__auditBusy=false}}
async function stopAudit(){if(!auditJob)return;try{await fetch(cloudUrl()+'/api/jobs/'+auditJob+'/stop',{method:'POST',headers:dirHeaders()});setText('auditStatus','Stopping…')}catch(_){}}
async function pollAudit(){if(!auditJob)return;try{const r=await fetch(cloudUrl()+'/api/audit/'+auditJob,{headers:dirHeaders()}),d=await r.json();if(!r.ok)throw Error(d.detail||'Could not read audit');
  setText('auditStatus',d.message||d.status);
  if(d.status==='completed'||d.status==='stopped'||d.status==='failed'){clearInterval(auditPollTimer);auditJob=null;window.__auditBusy=false;
    const btn=$('auditStart');if(btn){btn.disabled=false;btn.textContent='Run citation audit'}
    if(d.status==='completed')renderAuditResults(d)}
  else setTimeout(pollAudit,2000)}catch(e){setText('auditStatus','Lost contact: '+(e.message||e))}}
function renderAuditResults(d){const box=$('auditResults');box.classList.remove('hidden');
  const listings=d.results||[],opps=d.opportunities||[];
  const consistent=listings.filter(r=>r.nap_status==='Consistent').length;
  const inconsistent=listings.filter(r=>r.nap_status==='Inconsistent').length;
  const needsReview=listings.filter(r=>r.nap_status==='Needs Review'||r.nap_status==='Unable to Verify').length;
  let html='<div class="lead-bar"><div><div class="kicker">AUDIT SUMMARY</div><span class="lead-count">'+listings.length+' listings · '+consistent+' consistent · '+inconsistent+' inconsistent · '+opps.length+' opportunities</span></div><div class="dir-actions"><button class="secondary" onclick="downloadAuditExport(\'csv\')">Export CSV</button><button class="secondary" onclick="downloadAuditExport(\'xlsx\')">Export XLSX</button></div></div>';
  html+='<h3 style="margin:16px 0 8px;font-size:14px">Existing Citations</h3>';
  if(listings.length){html+='<table class="lead-table"><thead><tr><th>DIRECTORY</th><th>NAP STATUS</th><th>DUPLICATE</th><th>EVIDENCE</th></tr></thead><tbody>'+
    listings.map(r=>'<tr><td class="name">'+esc(r.site||r.domain||'')+'</td><td><span class="pill '+(r.nap_status==='Consistent'?'medium':r.nap_status==='Inconsistent'?'vhigh':'unknown')+'">'+esc(r.nap_status||'')+'</span></td><td>'+esc(r.duplicate||'')+'</td><td class="muted">'+esc(r.evidence||'')+'</td></tr>').join('')+'</tbody></table>'}
  else{html+='<p class="help">No existing listings found.</p>'}
  if(opps.length){html+='<h3 style="margin:16px 0 8px;font-size:14px">Proposed Opportunities</h3><table class="lead-table"><thead><tr><th>DIRECTORY</th><th>FREE</th><th>COST</th><th>NOTES</th></tr></thead><tbody>'+
    opps.map(o=>'<tr><td class="name">'+esc(o.title||o.domain||'')+'</td><td><span class="pill '+(o.free==='Yes'||o.free==='Freemium'?'medium':'unknown')+'">'+esc(o.free||'')+'</span></td><td>'+esc(o.cost||'')+'</td><td class="muted">'+esc(o.note||'')+'</td></tr>').join('')+'</tbody></table>'}
  box.innerHTML=html}
async function downloadAuditExport(fmt){if(!auditJob)return;setText('auditStatus','Preparing '+(fmt==='csv'?'CSV':'XLSX')+' export…');
  try{const url=fmt==='csv'?cloudUrl()+'/api/audit/'+auditJob+'/export.csv':cloudUrl()+'/api/audit/'+auditJob+'/export.xlsx';
   const r=fmt==='csv'?await fetch(url,{headers:dirHeaders()}):await fetch(url,{method:'POST',headers:dirHeaders({'Content-Type':'application/json'}),body:'{}'});
   if(!r.ok){let m=r.statusText;try{m=(await r.json()).detail||m}catch(_){}throw Error(m)}
   saveBlob(await r.blob(),safeDownloadName('citation-audit.'+fmt,'citation-audit.'+fmt));setText('auditStatus','Exported '+(fmt==='csv'?'CSV':'XLSX'))}
  catch(e){setText('auditStatus','Export failed: '+(e.message||e))}}
// Override showTab to handle audit tab
const _origShowTab=showTab;
showTab=function(t){_origShowTab(t);if(t==='audit'){$('audit').classList.remove('hidden');$('discoverTab').classList.remove('active');$('businessTab').classList.remove('active');$('auditTab').classList.add('active')}};
// Make audit tab visible
$('auditTab')&&$('auditTab').classList.remove('hidden');
function fetchAppVersion() {
    try {
        return fetch(cloudUrl() + '/health', { cache: 'no-store' });
    } catch (_) {
        return null;
    }
}

(async function () {
    try {
        const response = await fetchAppVersion();
        if (!response || !response.ok) return;
        const data = await response.json();
        const el = $("appVersion");
        if (el && typeof data.version === 'string' && /^\d+\.\d+\.\d+$/.test(data.version)) {
            el.textContent = 'v' + data.version;
        }
    } catch (_) {
        // Silent failure: retain 'Version unavailable'
    }
})();
