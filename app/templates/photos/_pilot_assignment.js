 const drivers={{drivers|tojson}}, undated={{undated|tojson}};
 const roster=document.getElementById('roster'), search=document.getElementById('roster-search');
 const links=document.getElementById('session-links'), status=document.getElementById('roster-status');
 const fold=s=>s.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'').trim();
 let available=[], missingDate=false;
 function resetFields(){
   for(const input of fields.querySelectorAll('input'))input.value='';
   fields.elements.year.value=selected().find(b=>b.dataset.year)?.dataset.year||'';
   const cat=selected().map(b=>b.dataset.category).find(c=>c && c!=='Mundial de motociclismo');
   fields.elements.category.value=cat||'';
   links.replaceChildren();
 }
 function listDrivers(){
   roster.replaceChildren();
   const groups=new Map();
   const term=fold(search.value).replace(/^#/,'');
   let count=0;
   for(const index of available){
     const d=drivers[index];
     if(term && (/^\d+$/.test(term)?String(d.number)!==term:
        !fold([d.name,d.team,d.manufacturer,d.event,d.category].join(' ')).includes(term)))continue;
     const key=d.category+' · '+d.event+' · '+d.date;
     if(!groups.has(key)){
       const group=document.createElement('optgroup');
       group.label=key;groups.set(key,group);roster.append(group);
     }
     groups.get(key).append(new Option('#'+d.number+' · '+d.name+' · '+d.team,index));
     count++;
   }
   roster.selectedIndex=-1;
   roster.hidden=!count;
   search.hidden=!available.length;
   status.textContent=(count?count+' coincidencias. Selecciona una para rellenar la ficha.':
     available.length?'Sin coincidencias para este filtro.':'No hay una clasificación compatible con todas las fotos. Puedes usar una inscripción o escribir el nombre.')+
     (available.length && missingDate?' Falta la fecha de captura de alguna foto. Comprueba la prueba antes de confirmar.':'');
 }
 search.oninput=()=>{if(links.childElementCount){entry.value='';entry.onchange();}listDrivers();};
 search.onkeydown=e=>{if(e.key==='Enter')e.preventDefault();};
 roster.onchange=()=>{
   if(!roster.value)return;
   const d=drivers[Number(roster.value)];
   entry.value='new';fields.disabled=fields.hidden=false;
   for(const input of fields.querySelectorAll('input'))input.value=d[input.name]??'';
   links.replaceChildren();
   const info=document.createElement('strong');
   info.textContent='#'+d.number+' · '+d.name+' · '+d.circuit+' ';
   links.append(info);
   if(d.category==='ELMS'){
     fields.elements.namedItem('name').value='';
     info.textContent+=' · Dorsal compartido. Escribe el nombre del piloto al volante. ';
   }
   for(const [label,id] of Object.entries(d.sources)){
     const a=document.createElement('a');
     a.href={{url_for('.documents')|tojson}}+'#doc-'+id;
     a.target='_blank';a.rel='noopener';a.textContent=label;a.className='me-2';links.append(a);
   }
 };
 entry.onchange=()=>{roster.selectedIndex=-1;resetFields();fields.disabled=fields.hidden=entry.value!=='new'};
 function openAssignment(){
   const picks=selected(), first=picks.find(b=>b.dataset.year)?.dataset || picks[0].dataset;
   const compatible=(folder,cat)=>!folder || folder===cat || (folder==='Mundial de motociclismo' && ['MotoGP','Moto2','Moto3','MotoE','125 cc','250 cc','500 cc'].includes(cat));
   const cat=picks.find(b=>b.dataset.category && b.dataset.category!=='Mundial de motociclismo')?.dataset.category || first.category;
   if(picks.some(b=>(b.dataset.year && b.dataset.year!==first.year) || !compatible(b.dataset.category,cat))){
     alert('Elige fotos de la misma temporada y categoría para asignarlas juntas.');return;
   }
   for(const option of entry.options){
     if(option.dataset.year) option.disabled=option.hidden=(first.year && option.dataset.year!==first.year) || !compatible(cat,option.dataset.category);
   }
   document.getElementById('summary').textContent=picks.length+' fotos · '+first.year+' · '+cat;
   entry.value='';entry.disabled=false;entry.onchange();
   fields.elements.year.readOnly=!!first.year;
   fields.elements.year.value=first.year;
   fields.elements.category.value=cat==='Mundial de motociclismo'?'':cat;
   search.value='';
   available=drivers.map((d,i)=>i).filter(i=>picks.every(b=>drivers[i].eligible.includes(b.value)));
   missingDate=picks.some(b=>undated.includes(b.value));
   listDrivers();
   modal.showModal();
 };
 modal.onclose=()=>{entry.disabled=fields.disabled=true};
 document.getElementById('cancel').onclick=()=>modal.close();
