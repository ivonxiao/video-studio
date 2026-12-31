import test from 'node:test';
import assert from 'node:assert/strict';
import {outfitAppearances, outfitAvailability} from './script-outfits.js';

const assets=[{id:1,kind:'character',name:'嫣然'},{id:2,kind:'location',name:'车厢'},
  {id:3,kind:'outfit',name:'嫣然 / 风衣',parent:1},{id:4,kind:'character',name:'王诚'}];
const shot=(number,references,editable=true)=>({number,references,editable,title:'场面 '+number,source:'原文 '+number});

test('an outfit can only be added for a character with an editable appearance',()=>{
  const run={assets,episodes:[{position:1,shots:[shot(1,[1,2],false),shot(2,[3,2]),shot(3,[4,2],false)]}]};
  const {appearances,editable}=outfitAvailability(run);
  assert.deepEqual([...appearances],[1,4]);
  assert.deepEqual([...editable],[1]);
});

test('explain an appearance using the matching cut, bind using the segment start',()=>{
  const merged={...shot(11,[4,1,2]),last_number:12,parts:[shot(11,[4,2]),shot(12,[1,2])]};
  const [ep]=outfitAppearances({assets,episodes:[{position:1,shots:[merged,shot(13,[4]),shot(14,[1],false)]}]},1);
  assert.equal(ep.entries.length,1);
  assert.equal(ep.entries[0].number,11);
  assert.equal(ep.entries[0].range,'11–12');
  assert.deepEqual(ep.entries[0].cuts.map(c=>c.source),['原文 12']);
  assert.equal(ep.groups[0].place,'车厢');
});
test('keep existing looks and episodes distinct for bulk selection',()=>{
  const run={assets,episodes:[{position:1,shots:[shot(1,[1,2]),shot(2,[3,2]),shot(3,[1,2])]},
    {position:2,shots:[shot(1,[1,2])]}]};
  const [first,second]=outfitAppearances(run,1);
  assert.deepEqual(first.groups.map(g=>g.entries.length),[2,1]);
  assert.equal(first.groups[1].look,'嫣然 / 风衣');
  assert.equal(second.entries[0].key,'2-1');
  assert.deepEqual(outfitAppearances(run,4),[]);
});
