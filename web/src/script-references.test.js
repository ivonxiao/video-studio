import test from 'node:test';
import assert from 'node:assert/strict';
import {assetMarker,compilePrompt,namedPrompt,referencePreview,speakerBindings} from './script-references.js';

const assets = [
  {id:1,name:'王诚',kind:'character'}, {id:2,name:'王诚 / 外套',kind:'outfit',parent:1},
  {id:3,name:'马忠',kind:'character'}, {id:4,name:'公交站',kind:'location'},
];
test('reference labels and uploaded order stay together when editing or switching models',()=>{
  const template = '<Picture 1> and <Picture 2>, again <Picture 1>';
  const text = namedPrompt(template,'<Picture {}>',[assets[1],assets[3]]);
  assert.deepEqual(compilePrompt(text,'<Picture {}>',assets,[2,4]),{references:[2,4],prompt:template,error:''});
  const revised = text.replaceAll(assetMarker(assets[1]),assetMarker(assets[2]));
  assert.deepEqual(compilePrompt(revised,'@图片{}',assets,[2,4]),{references:[4,3],prompt:'@图片2 and @图片1, again @图片2',error:''});
  assert.ok(compilePrompt('@【未知】','图{}',assets,[]).error);
});
test('voice-only speaker has no image slot, visible actors resolve to their actual looks',()=>{
  assert.deepEqual(speakerBindings('王诚',[assets[3]],assets),[]);
  assert.deepEqual(speakerBindings('王诚、马忠',[assets[1],assets[3],assets[2]],assets),[0,2]);
});

test('retakes default to approved images and can compare immutable submission or draft snapshots',()=>{
  const actor = {...assets[0],ready:true,approved:true,image_revision:3,
    version_history:[{version:3,number:3},{version:0,number:1}]};
  const scene = {...assets[3],ready:true,approved:true,image_revision:2};
  const snapshots = [{id:4,revision:2},{id:1,revision:0}];
  const current = referencePreview([actor,scene],snapshots);
  assert.equal(current.canCompare,true);
  assert.deepEqual(current.items.map(i=>i.path),['/assets/1?v=3','/assets/4?v=2']);
  assert.deepEqual(current.items.map(i=>i.changed),[true,false]);
  assert.equal(current.items[0].number,3);
  const original = referencePreview([actor,scene],snapshots,true);
  assert.deepEqual(original.items.map(i=>i.path),['/assets/1/references/0','/assets/4/references/2']);
  assert.equal(original.items[0].number,1);
  assert.equal(referencePreview([actor],[{id:1,revision:3}]).items[0].changed,false);
});

test('legacy shots stay on current images and stale outfits can still show their saved snapshot',()=>{
  const look = {...assets[1],ready:false,approved:false,image_revision:2};
  const old = referencePreview([look],null,true);
  assert.equal(old.canCompare,false);
  assert.equal(old.items[0].unavailable,true);
  assert.equal(old.items[0].changed,false);
  const saved = referencePreview([look],[{id:2,revision:1}],true);
  assert.equal(saved.items[0].unavailable,false);
  assert.equal(saved.items[0].changed,false);
  assert.equal(saved.items[0].path,'/assets/2/references/1');
  assert.equal(referencePreview([],[],true).canCompare,false);
});
