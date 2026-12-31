import test from 'node:test';
import assert from 'node:assert/strict';
import {videoChoices} from './script-models.js';

const catalog=[{value:'h3',label:'自部署 H3'},{value:'seed',label:'Seedance'}];
const original={id:'original',model:'H3',preset_id:'h3',segments:31,completed:31};
const merged={id:'combined',model:'H3',preset_id:'h3',segments:19,completed:0};
const seed={id:'other',model:'Seedance',preset_id:'seed',segments:19,completed:0};

test('two plans share a single model option, with stable plan order',()=>{
  for(const tracks of [[merged,original],[original,merged]]){
    const {models,plans,current}=videoChoices(catalog,tracks,tracks[0].id);
    assert.deepEqual(models.map(m=>m.label),['自部署 H3','Seedance']);
    assert.deepEqual(plans.map(p=>p.label),['原版 · 31 段','合并版 · 19 段']);
    assert.equal(models[0].target,current.id);
    assert.equal(models[1].target,undefined);
  }
});

test('return to the last plan used for a model and keep archived models accessible',()=>{
  const {models,plans}=videoChoices([catalog[1]],[seed,original,merged],seed.id);
  assert.equal(models.length,2);
  assert.equal(models.find(m=>m.value==='h3').target,merged.id);
  assert.deepEqual(plans.map(p=>p.value),[seed.id]);
  assert.deepEqual(videoChoices(catalog,[{id:'original'}],'original').models,catalog);
});
