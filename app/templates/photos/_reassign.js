  const bulk = document.getElementById('bulk');
  if (bulk) {
    const all = document.getElementById('select-page');
    const boxes = Array.from(document.querySelectorAll('input[form="bulk"]'));
    function refresh() {
      const n = boxes.filter(box => box.checked).length;
      all.checked = n === boxes.length;
      all.indeterminate = n > 0 && n < boxes.length;
      const confirmPage=bulk.querySelector('button:not([type=button])');
      if(confirmPage)confirmPage.disabled = n === 0;
      document.getElementById('reassign-page').disabled = !n || boxes.some(b=>b.checked && !b.hasAttribute('data-year'));
      document.getElementById('selection-size').textContent = n;
      boxes.forEach(box => box.closest('.card').classList.toggle('border-success', box.checked));
    }
    {% if reassign %}
    const form=document.getElementById('reassign-form'), modal=document.getElementById('pilot');
    const entry=form.elements.entry, fields=document.getElementById('new');
    let selection=[];
    const selected=()=>selection;
    {% include 'photos/_pilot_assignment.js' %}
    function reassign(chosen){
      const keys=document.getElementById('reassign-keys');
      keys.replaceChildren();
      selection=chosen.map(box=>{
        const key=document.createElement('input');
        key.type='hidden';key.name='selected';key.value=box.value;keys.append(key);
        return {value:box.value.split(':')[1],dataset:box.dataset};
      });
      openAssignment();
      if(modal.open)document.getElementById('summary').textContent+=' · Propuesta anterior: '+
        [...new Set(chosen.map(b=>b.dataset.driver))].join(', ');
    }
    document.querySelectorAll('[data-reassign]').forEach(button=>{
      button.onclick=()=>reassign([button.closest('article').querySelector('input[form="bulk"]')]);
    });
    document.getElementById('reassign-page').onclick=()=>reassign(boxes.filter(b=>b.checked));
    {% endif %}
    boxes.forEach(box => box.addEventListener('change', refresh));
    all.addEventListener('change', () => { boxes.forEach(box => box.checked = all.checked); refresh(); });
    window.addEventListener('pageshow', refresh);
    refresh();
  }
